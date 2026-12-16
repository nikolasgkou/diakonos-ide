#!/usr/bin/python3 -I
"""Socket-activated host relay for one enrolled project's managed builds."""
import json
import os
from pathlib import Path
import re
import runpy
import select
import signal
import socket
import socketserver
import stat
import subprocess
import sys
import threading

BIN = Path(__file__).resolve().parent
wire = runpy.run_path(str(BIN / 'diakonos-guest-build.py'))
GUEST_MOUNT = '/mnt/diakonos-build'
DEVICE = 'build-transport'


def directory(key):
    if not re.fullmatch(r'[0-9a-f]{16}', key):
        raise ValueError('Invalid build transport project key')
    base = Path(f'/run/user/{os.getuid()}/diakonos-build')
    for path in (base, base/key):
        path.mkdir(mode=0o700, exist_ok=True)
        info = path.lstat()
        if (not stat.S_ISDIR(info.st_mode) or path.resolve(strict=True) != path or
                info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700):
            raise ValueError('Invalid host build socket directory')
    return base/key


def device(key):
    return {'type': 'disk', 'source': str(directory(key)), 'path': GUEST_MOUNT,
            'shift': 'true', 'readonly': 'true'}


def unit(key):
    if not re.fullmatch(r'[0-9a-f]{16}', key):
        raise ValueError('Invalid build transport project key')
    return 'diakonos-guest-build-' + key


def start(key):
    name = unit(key)
    path = directory(key) / 'build.sock'
    if subprocess.run(['/usr/bin/systemctl', '--user', 'is-active', '--quiet', name + '.socket']).returncode == 0:
        return
    command = ['/usr/bin/systemd-run', '--user', '--collect', '--quiet', '--unit=' + name,
               '--socket-property=ListenStream=' + str(path), '--socket-property=SocketMode=0600',
               '--socket-property=RemoveOnStop=yes', '--property=TimeoutStopSec=180s']
    # These inputs belong to the invoking desktop controller; none is supplied by the guest.
    for variable in ('HOME', 'DIAKONOS_ENV_CONFIG', 'XDG_STATE_HOME'):
        if variable in os.environ:
            command.append('--setenv=' + variable + '=' + os.environ[variable])
    subprocess.run([*command, '--', '/usr/bin/python3', '-I', str(Path(__file__).resolve()), key], check=True)


def stop(key):
    name = unit(key)
    for suffix in ('.socket', '.service'):
        ident = name + suffix
        result = subprocess.run(['/usr/bin/systemctl', '--user', 'show', '--property=LoadState', '--value', ident],
                                capture_output=True, check=True, text=True)
        if result.stdout.strip() != 'not-found':
            subprocess.run(['/usr/bin/systemctl', '--user', 'stop', ident], check=True)


class InvalidBuildRequest(ValueError):
    pass


def checked_command(key, data):
    if not isinstance(data, dict) or set(data) != {'cwd', 'argv'}:
        raise InvalidBuildRequest('Expected a build working directory and argument list')
    args, cwd = data['argv'], data['cwd']
    if (not isinstance(args, list) or not args or len(args) > 4096 or
            any(not isinstance(arg, str) or '\0' in arg for arg in args) or not args[0] or
            not isinstance(cwd, str) or not Path(cwd).is_absolute() or '\0' in cwd):
        raise InvalidBuildRequest('Invalid build working directory or arguments')
    runtime = runpy.run_path(str(BIN / 'diakonos-env.py'))
    unit(key)
    record = json.loads(runtime['enrollment'](key).read_bytes())
    project, project_key = runtime['project_key'](record['project'])
    if project_key != key:
        raise InvalidBuildRequest('Build socket enrollment does not match its project')
    if runtime['status'](runtime['config'](), project)['state'] != 'running':
        raise InvalidBuildRequest('Build requires a running managed environment')
    working = Path(cwd)
    if '..' in working.parts or not working.is_relative_to(project):
        raise InvalidBuildRequest('Build working directory is outside the enrolled project')
    # Walk the relative path beneath the trusted root without following any
    # repository-controlled links into the host. Guest getcwd returns a physical path.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(project, flags)
    try:
        for component in working.relative_to(project).parts:
            child = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = child
    except OSError:
        raise InvalidBuildRequest('Build working directory is unavailable') from None
    finally:
        os.close(fd)
    return ['/usr/bin/python3', '-I', str(BIN/'diakonos-build-worker.py'), 'run',
            str(project), '--cwd', str(working), '--', *args]


def relay(channel, stream, command):
    # The only process spawned by the host relay is the installed worker.
    # Its CLI owns guest startup, teardown and validation of the active base.
    env = {key: os.environ[key] for key in ('HOME', 'USER', 'LOGNAME', 'LANG', 'LC_ALL', 'XDG_RUNTIME_DIR',
                                            'DBUS_SESSION_BUS_ADDRESS', 'DIAKONOS_ENV_CONFIG') if key in os.environ}
    env['PATH'] = '/usr/bin:/bin'
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          bufsize=0, env=env) as worker:
        failed = threading.Event()
        send_lock = threading.Lock()

        def output(pipe, kind):
            try:
                while data := os.read(pipe.fileno(), wire['CHUNK']):
                    with send_lock:
                        wire['send'](channel, kind, data)
            except OSError:
                failed.set()

        def input_stream():
            try:
                while True:
                    kind, data = wire['receive'](stream, wire['CHUNK'])
                    if kind == b'F' and not data:
                        worker.stdin.close()
                        return
                    if kind != b'I' or not data:
                        raise ValueError('Unexpected build input')
                    wire['write_all'](worker.stdin.fileno(), data)
            except BrokenPipeError:
                pass  # A command is allowed to ignore stdin.
            except (EOFError, OSError, ValueError):
                failed.set()

        readers = [threading.Thread(target=output, args=(pipe, kind), daemon=True)
                   for pipe, kind in ((worker.stdout, b'O'), (worker.stderr, b'E'))]
        threading.Thread(target=input_stream, daemon=True).start()
        for thread in readers:
            thread.start()
        poll = select.poll()
        poll.register(channel, select.POLLRDHUP)
        try:
            while worker.poll() is None or any(reader.is_alive() for reader in readers):
                # A separate hangup check catches cancellation even if the stdin pump
                # is blocked writing to a command that never reads its input.
                if failed.is_set() or poll.poll(100):
                    raise ConnectionError('Build client disconnected')
            code = worker.returncode
            wire['send'](channel, b'X', bytes([code if code >= 0 else 128-code]))
        finally:
            if worker.poll() is None:
                worker.terminate()
                worker.wait()


def browser_request(key, payload):
    if not isinstance(payload, dict) or set(payload) not in ({'profile'}, {'profile', 'action', 'arguments'}):
        raise ValueError('Expected a browser profile and optional action')
    profile = payload['profile']
    if profile not in ('personal', 'work', 'empty'):
        raise ValueError('Invalid browser profile')
    environment = runpy.run_path(str(BIN / 'diakonos-env.py'))
    record = json.loads(environment['enrollment'](key).read_bytes())
    project, actual_key = environment['project_key'](record['project'])
    if actual_key != key:
        raise ValueError('Browser socket enrollment does not match its project')
    browser = runpy.run_path(str(BIN / 'diakonos-browser.py'))
    return browser['project_request'](project, profile, payload.get('action', 'status'), payload.get('arguments'))


class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        # Explicit service stop must run relay's cleanup even if a downstream
        # build scope has a different cgroup from this connection handler.
        def stopping(signum, _frame):
            raise SystemExit(128 + signum)

        signal.signal(signal.SIGTERM, stopping)
        channel = self.request
        try:
            channel.settimeout(10)
            # Each forked handler exits independently of blocked stdin readers.
            stream = channel.makefile('rb')
            kind, payload = wire['receive'](stream, wire['REQUEST_LIMIT'])
            if kind == b'B':
                try:
                    result = browser_request(self.server.project_key, json.loads(payload))
                except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
                    result = {'error': str(error) if isinstance(error, ValueError) else 'Browser status unavailable'}
                wire['send'](channel, b'B', json.dumps(result).encode())
                return
            if kind != b'Q':
                raise ValueError('Missing build request')
            channel.settimeout(None)
            command = checked_command(self.server.project_key, json.loads(payload))
            relay(channel, stream, command)
        except (EOFError, OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
            try:
                message = str(error) if isinstance(error, InvalidBuildRequest) else 'Build transport unavailable'
                wire['send'](channel, b'E', ('Diakonos build: ' + message + '\n').encode())
                wire['send'](channel, b'X', bytes([1]))
            except OSError:
                pass


class Server(socketserver.ForkingMixIn, socketserver.UnixStreamServer):
    max_children = 32


def serve(key):
    address = str(directory(key) / 'build.sock')
    if os.environ.get('LISTEN_PID') != str(os.getpid()) or os.environ.get('LISTEN_FDS') != '1':
        raise ValueError('Expected one systemd build listener')
    listener = socket.socket(fileno=3)
    if listener.family != socket.AF_UNIX or listener.getsockname() != address:
        raise ValueError('Unexpected build listener')
    with Server(address, Handler, bind_and_activate=False) as server:
        server.socket.close()
        server.socket = listener
        server.project_key = key
        server.serve_forever()


if __name__ == '__main__':
    serve(sys.argv[1])
