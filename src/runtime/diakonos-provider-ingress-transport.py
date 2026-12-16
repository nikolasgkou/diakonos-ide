#!/usr/bin/env python3
"""Owner-only Unix HTTP transport for the provider ingress receipt core.

This process binds only an AF_UNIX socket. It reads fixed GitHub/YouTrack
bindings and credentials from one private local JSON file, authenticates the
exact bounded request body through ProviderIngress, and records receipt in the
private EventInbox. It has no TCP listener and never dispatches payloads. A
single five-second wall-clock deadline begins at socket acceptance and covers
headers and body. New authenticated durable receipts share a 60-per-minute
admission budget; duplicates do not consume it. Receiver SQLite lock waits are
limited to 250 ms. Fixed provider/reason metadata is logged at most once per
minute per reason, with no request-derived values.

The config contains absolute `database` and `socket` paths, a `github` object
with `secret` and `repository`, and a `youtrack` object with `token`, `project`,
`project_id`, and optional `token_header`. Store it in an owner-only file beneath
an owner-only directory. The CLI accepts only the config path; credentials are
never arguments or request logs. Each request body is at most 1 MiB, the body
deadline is five seconds, and concurrency is capped at 16.
"""
import argparse
from collections import deque
from contextlib import contextmanager
import errno
import fcntl
import http.server
import json
import logging
import os
from pathlib import Path
import runpy
import socket
import socketserver
import signal
import sqlite3
import stat
import threading
import time


RUNTIME = Path(__file__).resolve().parent
inbox_runtime = runpy.run_path(str(RUNTIME / 'diakonos-event-inbox.py'))
ingress_runtime = runpy.run_path(str(RUNTIME / 'diakonos-provider-ingress.py'))
EventInbox = inbox_runtime['EventInbox']
InboxCapacityError = inbox_runtime['InboxCapacityError']
ProviderIngress = ingress_runtime['ProviderIngress']
ProviderAuthenticationError = ingress_runtime['ProviderAuthenticationError']
ProviderBindingError = ingress_runtime['ProviderBindingError']
ProviderPayloadError = ingress_runtime['ProviderPayloadError']
MAX_BODY = ingress_runtime['MAX_BODY']
CONFIG_LIMIT = 16 * 1024
REQUEST_TIMEOUT = 5.0
DEFAULT_ADMISSION_LIMIT = 60
ADMISSION_WINDOW_SECONDS = 60.0
MAX_CONCURRENT_REQUESTS = 16
MAX_SOCKET_PATH = 103


def _pairs_without_duplicates(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError('Private ingress config contains a duplicate key')
        value[key] = item
    return value


def _private_directory(path, label):
    path = Path(path)
    try:
        info = path.lstat()
        resolved = path.resolve(strict=True)
    except OSError as error:
        raise ValueError(f'{label} directory is unavailable') from error
    if (str(resolved) != str(path) or not stat.S_ISDIR(info.st_mode) or
            info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise ValueError(f'{label} directory must be canonical, owned, and mode 0700')


def load_private_config(path):
    """Read a bounded owner-only config without following a symlink."""
    config_path = Path(path).absolute()
    if str(config_path.parent.resolve(strict=True)) != str(config_path.parent):
        raise ValueError('Ingress config path must be canonical')
    _private_directory(config_path.parent, 'Ingress config parent')
    descriptor = os.open(config_path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    try:
        info = os.fstat(descriptor)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or
                info.st_mode & 0o077 or info.st_size > CONFIG_LIMIT):
            raise ValueError('Ingress config must be a private regular file no larger than 16 KiB')
        with os.fdopen(descriptor, 'rb', closefd=False) as stream:
            raw = stream.read(CONFIG_LIMIT + 1)
    finally:
        os.close(descriptor)
    if len(raw) > CONFIG_LIMIT:
        raise ValueError('Ingress config exceeds 16 KiB')
    try:
        config = json.loads(raw.decode('utf-8'), object_pairs_hook=_pairs_without_duplicates)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ValueError('Ingress config must be valid bounded JSON') from None
    if not isinstance(config, dict) or set(config) != {'database', 'socket', 'github', 'youtrack'}:
        raise ValueError('Ingress config must contain database, socket, github, and youtrack')
    github = config['github']
    youtrack = config['youtrack']
    if (not isinstance(github, dict) or set(github) != {'secret', 'repository'} or
            not isinstance(github.get('secret'), str) or len(github['secret'].encode('utf-8')) < 32 or
            not isinstance(github.get('repository'), str)):
        raise ValueError('Ingress GitHub binding is invalid')
    if (not isinstance(youtrack, dict) or
            set(youtrack) not in ({'token', 'project', 'project_id'},
                                  {'token', 'project', 'project_id', 'token_header'}) or
            not isinstance(youtrack.get('token'), str) or len(youtrack['token']) < 32 or
            not isinstance(youtrack.get('project'), str) or
            not isinstance(youtrack.get('project_id'), str)):
        raise ValueError('Ingress YouTrack binding is invalid')
    for name in ('database', 'socket'):
        item = config[name]
        if not isinstance(item, str) or not Path(item).is_absolute():
            raise ValueError(f'Ingress {name} path must be absolute')
        parent = Path(item).parent
        if str(parent.resolve(strict=True)) != str(parent):
            raise ValueError(f'Ingress {name} parent path must be canonical')
        _private_directory(parent, f'Ingress {name}')
    if Path(config['database']) == Path(config['socket']):
        raise ValueError('Ingress database and socket paths must be different')
    socket_path = Path(config['socket'])
    if len(os.fsencode(str(socket_path))) > MAX_SOCKET_PATH:
        raise ValueError('Ingress Unix socket path is too long')
    return config


class DurableAdmissionBudget:
    """Shared short-window budget charged only for new durable inbox writes."""
    def __init__(self, limit=DEFAULT_ADMISSION_LIMIT, window=ADMISSION_WINDOW_SECONDS,
                 clock=time.monotonic):
        if type(limit) is not int or not 1 <= limit <= 10_000 or window <= 0:
            raise ValueError('Ingress admission budget must be positive')
        self.limit, self.window, self.clock = limit, float(window), clock
        self.entries = deque()
        self.lock = threading.Lock()

    def reserve(self):
        now = self.clock()
        token = object()
        with self.lock:
            while self.entries and self.entries[0][1] <= now - self.window:
                self.entries.popleft()
            if len(self.entries) >= self.limit:
                raise InboxCapacityError('Authenticated durable ingress admission budget is full')
            self.entries.append((token, now))
        return _AdmissionReservation(self, token)

    def _release(self, token):
        with self.lock:
            self.entries = deque(entry for entry in self.entries if entry[0] is not token)


class _AdmissionReservation:
    def __init__(self, budget, token):
        self.budget, self.token, self.done = budget, token, False

    def commit(self):
        self.done = True

    def release(self):
        if not self.done:
            self.budget._release(self.token)
            self.done = True


class MetadataLogger:
    """Rate-limit fixed metadata reasons; never accept request-supplied log text."""
    REASONS = frozenset({'rate', 'route', 'size', 'content_length', 'timeout', 'headers',
                         'authentication', 'scope', 'payload', 'capacity', 'storage_busy',
                         'conflict', 'overload', 'internal', 'method'})

    def __init__(self, logger=None, window=60.0, clock=time.monotonic):
        self.logger = logger or logging.getLogger('diakonos.provider_ingress')
        self.window, self.clock = float(window), clock
        self.last = {}
        self.suppressed = {}
        self.lock = threading.Lock()

    def emit(self, provider, reason):
        if provider not in {'github', 'youtrack', 'unknown'} or reason not in self.REASONS:
            return
        now = self.clock()
        key = (provider, reason)
        with self.lock:
            if now - self.last.get(key, float('-inf')) < self.window:
                self.suppressed[key] = self.suppressed.get(key, 0) + 1
                return
            self.last[key] = now
            suppressed = self.suppressed.pop(key, 0)
        self.logger.warning('provider_ingress provider=%s reason=%s suppressed=%d',
                            provider, reason, suppressed)


class _IngressHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.0'
    server_version = 'DiakonosIngress'
    sys_version = ''

    def setup(self):
        self.request_deadline = self.client_address[1]
        remaining = max(0.001, self.request_deadline - time.monotonic())
        self.request.settimeout(remaining)
        super().setup()
        self.header_timer = threading.Timer(remaining, self._close_incomplete_headers)
        self.header_timer.daemon = True
        self.header_timer.start()

    def _close_incomplete_headers(self):
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def parse_request(self):
        try:
            return super().parse_request()
        finally:
            self.header_timer.cancel()

    def finish(self):
        self.header_timer.cancel()
        super().finish()

    def log_message(self, _format, *args):
        # Never log request headers, payloads, or provider credentials.
        return

    def _respond(self, status, value):
        body = json.dumps(value, ensure_ascii=True, sort_keys=True,
                          separators=(',', ':')).encode('utf-8')
        try:
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Connection', 'close')
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            self.close_connection = True

    def do_GET(self):
        self.server.metadata.emit('unknown', 'method')
        self._respond(405, {'status': 'error', 'error': 'method_not_allowed'})

    def do_POST(self):
        provider = self._provider()
        accept = {'github': self.server.ingress.accept_github,
                  'youtrack': self.server.ingress.accept_youtrack}.get(provider)
        if accept is None:
            self.server.metadata.emit('unknown', 'route')
            self._respond(404, {'status': 'error', 'error': 'not_found'})
            return
        lengths = self.headers.get_all('Content-Length', [])
        if (len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdigit() or
                len(lengths[0]) > 10 or self.headers.get_all('Transfer-Encoding') is not None):
            self.server.metadata.emit(provider, 'content_length')
            self._respond(400, {'status': 'error', 'error': 'invalid_content_length'})
            return
        length = int(lengths[0])
        if length <= 0:
            self.server.metadata.emit(provider, 'size')
            self._respond(400, {'status': 'error', 'error': 'empty_body'})
            return
        if length > MAX_BODY:
            self.server.metadata.emit(provider, 'size')
            self.close_connection = True
            self._respond(413, {'status': 'error', 'error': 'body_too_large',
                                'limit_bytes': MAX_BODY})
            return
        try:
            deadline = self.request_deadline
            body = bytearray()
            while len(body) < length:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError('request body deadline expired')
                self.connection.settimeout(remaining)
                chunk = self.rfile.read1(min(65536, length - len(body)))
                if not chunk:
                    break
                body.extend(chunk)
            body = bytes(body)
        except (OSError, TimeoutError):
            self.server.metadata.emit(provider, 'timeout')
            self.close_connection = True
            self._respond(408, {'status': 'error', 'error': 'request_timeout'})
            return
        if len(body) != length:
            self.server.metadata.emit(provider, 'size')
            self.close_connection = True
            self._respond(400, {'status': 'error', 'error': 'incomplete_body'})
            return
        header_items = self.headers.items()
        header_names = [name.strip().lower() for name, _value in header_items]
        if len(set(header_names)) != len(header_names):
            self.server.metadata.emit(provider, 'headers')
            self._respond(400, {'status': 'error', 'error': 'duplicate_header'})
            return
        try:
            result = accept(body, dict(header_items), admission_budget=self.server.admission_budget)
        except ProviderAuthenticationError:
            self.server.metadata.emit(provider, 'authentication')
            self._respond(401, {'status': 'error', 'error': 'authentication_failed'})
        except ProviderBindingError:
            self.server.metadata.emit(provider, 'scope')
            self._respond(403, {'status': 'error', 'error': 'provider_binding_mismatch'})
        except ProviderPayloadError:
            self.server.metadata.emit(provider, 'payload')
            self._respond(400, {'status': 'error', 'error': 'invalid_provider_event'})
        except InboxCapacityError:
            self.server.metadata.emit(provider, 'capacity')
            self._respond(503, {'status': 'error', 'error': 'inbox_capacity'})
        except ValueError:
            self.server.metadata.emit(provider, 'payload')
            self._respond(400, {'status': 'error', 'error': 'invalid_provider_event'})
        except (OSError, sqlite3.Error):
            self.server.metadata.emit(provider, 'storage_busy')
            self._respond(503, {'status': 'error', 'error': 'inbox_unavailable'})
        except Exception:
            self.server.metadata.emit(provider, 'internal')
            self._respond(500, {'status': 'error', 'error': 'internal_error'})
        else:
            if result['status'] == 'conflict':
                self.server.metadata.emit(provider, 'conflict')
                self._respond(409, {'status': 'conflict', 'error': 'delivery_conflict',
                                    'event_id': result['event_id'],
                                    'conflict_id': result['conflict_id']})
            elif result['status'] == 'duplicate':
                self._respond(200, {'status': 'duplicate', 'event_id': result['event_id']})
            else:
                self._respond(202, {'status': 'accepted', 'event_id': result['event_id']})

    def _provider(self):
        return {'/v1/github': 'github', '/v1/youtrack': 'youtrack'}.get(self.path, 'unknown')


class _UnixHTTPServer(http.server.ThreadingHTTPServer):
    address_family = socket.AF_UNIX
    request_queue_size = 16
    daemon_threads = True

    def __init__(self, socket_path, ingress, admission_budget, metadata):
        self.ingress = ingress
        self.admission_budget = admission_budget
        self.metadata = metadata
        self.request_slots = threading.BoundedSemaphore(MAX_CONCURRENT_REQUESTS)
        super().__init__(str(socket_path), _IngressHandler, bind_and_activate=False)

    def get_request(self):
        request, address = super().get_request()
        return request, (address, time.monotonic() + REQUEST_TIMEOUT)

    def server_bind(self):
        # HTTPServer.server_bind calls getfqdn(host); a socket path is not a DNS host.
        socketserver.TCPServer.server_bind(self)
        self.server_name = 'localhost'
        self.server_port = 0

    def process_request(self, request, client_address):
        if not self.request_slots.acquire(blocking=False):
            self.metadata.emit('unknown', 'overload')
            try:
                request.settimeout(REQUEST_TIMEOUT)
                request.sendall(b'HTTP/1.0 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.request_slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.request_slots.release()

    def handle_error(self, _request, _client_address):
        # Request processing errors must not print body/header data.
        return


class LocalIngressTransport:
    def __init__(self, config, *, admission_limit=DEFAULT_ADMISSION_LIMIT,
                 admission_window=ADMISSION_WINDOW_SECONDS,
                 metadata=None):
        self.config = config
        self.database = Path(config['database'])
        self.socket_path = Path(config['socket'])
        self.inbox = EventInbox(self.database, busy_timeout_ms=250)
        github = config['github']
        youtrack = config['youtrack']
        self.ingress = ProviderIngress(
            self.inbox, github_secret=github['secret'].encode('utf-8'),
            github_repository=github['repository'], youtrack_token=youtrack['token'],
            youtrack_project=youtrack['project'], youtrack_project_id=youtrack['project_id'],
            youtrack_token_header=youtrack.get('token_header', 'X-YouTrack-Token'))
        self.admission_budget = DurableAdmissionBudget(admission_limit, admission_window)
        self.metadata = metadata or MetadataLogger()
        self.server = None
        self.lock_fd = None
        self.bound_identity = None
        self.serving = False

    def _lock(self):
        lock_path = self.socket_path.with_name(self.socket_path.name + '.lock')
        descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            os.close(descriptor)
            raise ValueError('Ingress socket lock must be a private owned regular file')
        os.fchmod(descriptor, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(descriptor)
            raise RuntimeError('Another provider ingress process owns this socket') from None
        self.lock_fd = descriptor

    def _remove_stale_socket(self):
        try:
            before = self.socket_path.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISSOCK(before.st_mode) or before.st_uid != os.getuid():
            raise ValueError('Existing ingress path is not an owned Unix socket; left untouched')
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        probe.settimeout(0.25)
        try:
            probe.connect(str(self.socket_path))
        except OSError as error:
            if error.errno not in (errno.ECONNREFUSED, errno.ENOENT):
                raise RuntimeError('Could not prove existing ingress socket is stale; left untouched') from None
        else:
            raise RuntimeError('A provider ingress server already listens on this socket')
        finally:
            probe.close()
        try:
            current = self.socket_path.lstat()
        except FileNotFoundError:
            return
        if (not stat.S_ISSOCK(current.st_mode) or current.st_uid != os.getuid() or
                current.st_dev != before.st_dev or current.st_ino != before.st_ino):
            raise RuntimeError('Ingress socket changed during stale-path check; left untouched')
        self.socket_path.unlink()

    def open(self):
        if self.server is not None:
            raise RuntimeError('Provider ingress transport is already open')
        _private_directory(self.socket_path.parent, 'Ingress socket parent')
        if len(os.fsencode(str(self.socket_path))) > MAX_SOCKET_PATH:
            raise ValueError('Ingress Unix socket path is too long')
        self._lock()
        try:
            self._remove_stale_socket()
            server = _UnixHTTPServer(self.socket_path, self.ingress,
                                     self.admission_budget, self.metadata)
            try:
                with _temporary_umask(0o077):
                    server.server_bind()
                bound = self.socket_path.lstat()
                if not stat.S_ISSOCK(bound.st_mode) or bound.st_uid != os.getuid():
                    raise ValueError('Ingress bind did not create an owned Unix socket')
                self.bound_identity = (bound.st_dev, bound.st_ino)
                server.server_activate()
                os.chmod(self.socket_path, 0o600, follow_symlinks=False)
                info = self.socket_path.lstat()
                if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                    raise ValueError('Ingress socket is not a private owned Unix socket')
                if (info.st_dev, info.st_ino) != self.bound_identity:
                    raise RuntimeError('Ingress socket changed while setting permissions')
            except BaseException:
                server.server_close()
                self._remove_bound_socket()
                raise
            self.server = server
            return self
        except BaseException:
            self._release_lock()
            raise

    def serve_forever(self):
        if self.server is None:
            self.open()
        self.serving = True
        try:
            self.server.serve_forever(poll_interval=0.25)
        finally:
            self.serving = False

    def _release_lock(self):
        if self.lock_fd is not None:
            os.close(self.lock_fd)
            self.lock_fd = None

    def _remove_bound_socket(self):
        if self.bound_identity is not None:
            try:
                current = self.socket_path.lstat()
            except FileNotFoundError:
                current = None
            if (current is not None and stat.S_ISSOCK(current.st_mode) and
                    current.st_uid == os.getuid() and
                    (current.st_dev, current.st_ino) == self.bound_identity):
                self.socket_path.unlink()
            self.bound_identity = None

    def close(self):
        if self.server is not None:
            if self.serving:
                self.server.shutdown()
            self.server.server_close()
            self.server = None
        self._remove_bound_socket()
        self._release_lock()

    def __enter__(self):
        return self.open()

    def __exit__(self, _type, _value, _traceback):
        self.close()


@contextmanager
def _temporary_umask(mask):
    previous = os.umask(mask)
    try:
        yield
    finally:
        os.umask(previous)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=Path.home() / '.config/diakonos/provider-ingress.json',
                        help='private provider ingress configuration file')
    args = parser.parse_args(argv)
    config = load_private_config(args.config)
    previous_sigterm = signal.getsignal(signal.SIGTERM)
    def stop_on_sigterm(_signum, _frame):
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, stop_on_sigterm)
    try:
        with LocalIngressTransport(config) as transport:
            transport.serve_forever()
    finally:
        signal.signal(signal.SIGTERM, previous_sigterm)
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
        # Error strings never include configured credential values or request bodies.
        raise SystemExit(f'Diakonos provider ingress: {error}') from None
