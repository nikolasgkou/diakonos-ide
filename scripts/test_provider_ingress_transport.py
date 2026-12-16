#!/usr/bin/env python3
"""Offline tests for the owner-only local Unix HTTP transport."""
import hashlib
import hmac
import http.client
import importlib.util
import json
import os
from pathlib import Path
import socket
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    'provider_transport', ROOT / 'src/runtime/diakonos-provider-ingress-transport.py')
transport = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(transport)


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__('localhost', timeout=2)
        self.path = str(path)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


class ProviderTransportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.config_path = self.root / 'provider-ingress.json'
        self.config = {
            'database': str(self.root / 'events.sqlite3'),
            'socket': str(self.root / 'ingress.sock'),
            'github': {'secret': 'fixture-github-secret-' + ('x' * 32), 'repository': 'trusted/repo'},
            'youtrack': {'token': 'fixture-youtrack-token-' + ('x' * 40),
                         'project': 'DEMO', 'project_id': 'project-fixture-42'},
        }
        self.write_config()
        self.loaded_config = transport.load_private_config(self.config_path)
        self.service = None
        self.thread = None
        self.start_service()

    def write_config(self):
        self.config_path.write_text(json.dumps(self.config))
        self.config_path.chmod(0o600)

    def start_service(self):
        self.service = transport.LocalIngressTransport(self.loaded_config)
        self.service.open()
        self.thread = threading.Thread(target=self.service.serve_forever, daemon=True)
        self.thread.start()
        deadline = time.monotonic() + 2
        while not self.service.serving:
            if time.monotonic() >= deadline:
                self.fail('server did not start')
            time.sleep(.005)

    def stop_service(self):
        if self.service is not None:
            self.service.close()
        if self.thread is not None:
            self.thread.join(timeout=3)
            self.assertFalse(self.thread.is_alive())
        self.service = None
        self.thread = None

    def tearDown(self):
        self.stop_service()
        self.temp.cleanup()

    @staticmethod
    def json_body(value):
        return json.dumps(value, separators=(',', ':'), sort_keys=True).encode()

    def github_request(self, *, body=None, delivery='8dd8164c-44e1-4f4d-a8ec-74b91de5d101',
                       repository='trusted/repo', action='opened'):
        if body is None:
            body = self.json_body({'action': action,
                                   'repository': {'full_name': repository},
                                   'issue': {'number': 42}})
        secret = self.config['github']['secret'].encode()
        signature = 'sha256=' + hmac.new(secret, body, hashlib.sha256).hexdigest()
        return self.request('/v1/github', body, {
            'X-Hub-Signature-256': signature, 'X-GitHub-Delivery': delivery,
            'X-GitHub-Event': 'issues'})

    def youtrack_request(self, *, body=None, token=None, summary='Before'):
        if body is None:
            body = self.json_body({'event': 'issueUpdated',
                'timestamp': '2026-12-08T11:12:13.123Z', 'id': '2-42', 'summary': summary,
                'project': {'id': 'project-fixture-42', 'shortName': 'DEMO'}})
        return self.request('/v1/youtrack', body, {
            'X-YouTrack-Token': token or self.config['youtrack']['token']})

    def request(self, path, body, headers):
        connection = UnixHTTPConnection(self.config['socket'])
        connection.request('POST', path, body=body, headers=headers)
        response = connection.getresponse()
        result = response.status, json.loads(response.read())
        connection.close()
        return result

    def test_owner_only_unix_socket_and_active_instance_refusal(self):
        path_stat = Path(self.config['socket']).lstat()
        self.assertTrue(stat.S_ISSOCK(path_stat.st_mode))
        self.assertEqual(0o600, stat.S_IMODE(path_stat.st_mode))
        self.assertEqual(0o700, stat.S_IMODE(self.root.stat().st_mode))
        self.assertEqual(socket.AF_UNIX, self.service.server.address_family)
        duplicate = transport.LocalIngressTransport(self.loaded_config)
        with self.assertRaisesRegex(RuntimeError, 'owns this socket'):
            duplicate.open()

    def test_github_accept_replay_wrong_auth_scope_and_no_dispatch(self):
        accepted = self.github_request()
        replay = self.github_request()
        raw = self.json_body({'action': 'opened', 'repository': {'full_name': 'trusted/repo'},
                              'issue': {'number': 42}})
        wrong_auth = self.request('/v1/github', raw, {
            'X-Hub-Signature-256': 'sha256=' + ('0' * 64),
            'X-GitHub-Delivery': '9dd8164c-44e1-4f4d-a8ec-74b91de5d101'})
        wrong_scope = self.github_request(delivery='0dd8164c-44e1-4f4f-a8ec-74b91de5d101',
                                          repository='other/repo')
        self.assertEqual((202, 'accepted'), (accepted[0], accepted[1]['status']))
        self.assertEqual((200, 'duplicate'), (replay[0], replay[1]['status']))
        self.assertEqual((401, 'authentication_failed'),
                         (wrong_auth[0], wrong_auth[1]['error']))
        self.assertNotIn(self.config['github']['secret'], json.dumps(wrong_auth[1]))
        self.assertEqual((403, 'provider_binding_mismatch'),
                         (wrong_scope[0], wrong_scope[1]['error']))
        with self.service.inbox._connection() as db:
            self.assertEqual(0, db.execute('SELECT COUNT(*) FROM dispatches').fetchone()[0])
            self.assertEqual(1, db.execute('SELECT COUNT(*) FROM deliveries').fetchone()[0])
            self.assertFalse(db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='jobs'").fetchone())

    def test_youtrack_auth_scope_and_distinct_payload_replay(self):
        accepted = self.youtrack_request(summary='One')
        replay = self.youtrack_request(summary='One')
        distinct = self.youtrack_request(summary='Two')
        bad_token = self.youtrack_request(token='wrong-token-' + ('x' * 40))
        wrong_project = self.json_body({'event': 'issueUpdated',
            'timestamp': '2026-12-08T11:12:13.123Z', 'id': '2-42',
            'project': {'id': 'wrong-project', 'shortName': 'DEMO'}})
        wrong_scope = self.youtrack_request(body=wrong_project)
        self.assertEqual((202, 'accepted'), (accepted[0], accepted[1]['status']))
        self.assertEqual((200, 'duplicate'), (replay[0], replay[1]['status']))
        self.assertEqual((202, 'accepted'), (distinct[0], distinct[1]['status']))
        self.assertEqual((401, 'authentication_failed'), (bad_token[0], bad_token[1]['error']))
        self.assertNotIn(self.config['youtrack']['token'], json.dumps(bad_token[1]))
        self.assertEqual((403, 'provider_binding_mismatch'), (wrong_scope[0], wrong_scope[1]['error']))
        self.assertEqual(2, len(self.service.inbox.pending('youtrack', 'DEMO')))

    def test_conflict_size_and_inbox_capacity_have_explicit_http_errors(self):
        first = self.github_request()
        conflict = self.github_request(action='closed')
        self.assertEqual((202, 'accepted'), (first[0], first[1]['status']))
        self.assertEqual((409, 'delivery_conflict'), (conflict[0], conflict[1]['error']))

        raw_socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        raw_socket.connect(self.config['socket'])
        raw_socket.sendall(b'POST /v1/github HTTP/1.0\r\nContent-Length: 1048577\r\n\r\n')
        chunks = []
        while True:
            chunk = raw_socket.recv(4096)
            if not chunk:
                break
            chunks.append(chunk)
        oversized = b''.join(chunks)
        raw_socket.close()
        self.assertIn(b'413', oversized)
        self.assertIn(b'body_too_large', oversized)

        with patch.object(self.service.inbox, 'accept',
                          side_effect=transport.InboxCapacityError('private internal detail')):
            capacity = self.github_request(delivery='aaaa164c-44e1-4f4d-a8ec-74b91de5a100')
        self.assertEqual((503, 'inbox_capacity'), (capacity[0], capacity[1]['error']))
        self.assertNotIn('private internal detail', json.dumps(capacity[1]))

    def test_duplicate_authentication_headers_are_rejected(self):
        body = self.json_body({'repository': {'full_name': 'trusted/repo'}})
        signature = 'sha256=' + hmac.new(self.config['github']['secret'].encode(), body, hashlib.sha256).hexdigest()
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.settimeout(2)
        client.connect(self.config['socket'])
        request = (b'POST /v1/github HTTP/1.0\r\nContent-Length: ' + str(len(body)).encode() +
                   b'\r\nX-Hub-Signature-256: ' + signature.encode() +
                   b'\r\nX-Hub-Signature-256: ' + signature.encode() +
                   b'\r\nX-GitHub-Delivery: duplicate-header\r\n\r\n' + body)
        client.sendall(request)
        response = bytearray()
        while True:
            chunk = client.recv(4096)
            if not chunk:
                break
            response.extend(chunk)
        client.close()
        self.assertIn(b'400', response)
        self.assertIn(b'duplicate_header', response)


    def test_more_than_old_request_limit_of_bad_signatures_does_not_block_valid_receipt(self):
        body = self.json_body({'action': 'opened', 'repository': {'full_name': 'trusted/repo'},
                               'issue': {'number': 42}})
        for index in range(transport.DEFAULT_ADMISSION_LIMIT + 5):
            response = self.request('/v1/github', body, {
                'X-Hub-Signature-256': 'sha256=' + ('0' * 64),
                'X-GitHub-Delivery': f'bad-signature-{index}'})
            self.assertEqual(401, response[0])
        accepted = self.github_request(delivery='valid-after-junk')
        self.assertEqual((202, 'accepted'), (accepted[0], accepted[1]['status']))
        self.assertEqual(1, len(self.service.inbox.pending('github', 'trusted/repo')))

    def test_durable_budget_only_charges_authenticated_new_writes(self):
        self.stop_service()
        self.service = transport.LocalIngressTransport(self.loaded_config, admission_limit=1)
        self.service.open()
        self.thread = threading.Thread(target=self.service.serve_forever, daemon=True)
        self.thread.start()
        deadline = time.monotonic() + 2
        while not self.service.serving and time.monotonic() < deadline:
            time.sleep(.005)
        raw = self.json_body({'action': 'opened', 'repository': {'full_name': 'trusted/repo'},
                              'issue': {'number': 42}})
        bad = self.request('/v1/github', raw, {'X-Hub-Signature-256': 'sha256=' + ('0' * 64),
                    'X-GitHub-Delivery': 'bad-auth'})
        self.assertEqual(401, bad[0])
        accepted = self.github_request(delivery='budget-first')
        replay = self.github_request(delivery='budget-first')
        blocked = self.github_request(delivery='budget-second')
        self.assertEqual(202, accepted[0])
        self.assertEqual(200, replay[0])
        self.assertEqual((503, 'inbox_capacity'), (blocked[0], blocked[1]['error']))
        self.assertEqual(1, len(self.service.inbox.pending('github', 'trusted/repo')))

    def test_transfer_encoding_presence_and_ascii_content_length_are_rejected(self):
        requests = [b'Content-Length: 1\r\nTransfer-Encoding:\r\n',
                    'Content-Length: ١\r\n'.encode('utf-8')]
        for headers in requests:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(2)
                client.connect(self.config['socket'])
                client.sendall(b'POST /v1/github HTTP/1.0\r\n' + headers + b'\r\n{')
                response = bytearray()
                while True:
                    chunk = client.recv(4096)
                    if not chunk:
                        break
                    response.extend(chunk)
            self.assertIn(b'400', response)
            self.assertIn(b'invalid_content_length', response)

    def test_header_time_is_not_reset_for_body(self):
        self.stop_service()
        request_timeout = 0.4
        with patch.object(transport, 'REQUEST_TIMEOUT', request_timeout):
            self.start_service()
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            client.settimeout(1)
            client.connect(self.config['socket'])
            started = time.monotonic()
            time.sleep(0.25)
            client.sendall(b'POST /v1/github HTTP/1.0\r\nContent-Length: 2\r\n\r\n{')
            response = bytearray()
            while True:
                try:
                    chunk = client.recv(4096)
                except TimeoutError:
                    break
                if not chunk:
                    break
                response.extend(chunk)
            elapsed = time.monotonic() - started
            client.close()
        self.assertLess(elapsed, 0.58, 'body timeout was reset after header parsing')
        self.assertGreaterEqual(elapsed, request_timeout * 0.75)
        self.assertIn(b'408', response)
        self.assertEqual(0, self.service.inbox.usage()['pending'])

    def test_sqlite_busy_timeout_is_short_and_receiver_local(self):
        locker = __import__('sqlite3').connect(self.config['database'], timeout=1)
        locker.execute('BEGIN EXCLUSIVE')
        started = time.monotonic()
        try:
            result = self.github_request(delivery='database-locked')
        finally:
            locker.rollback()
            locker.close()
        self.assertEqual((503, 'inbox_unavailable'), (result[0], result[1]['error']))
        self.assertLess(time.monotonic() - started, 2)

    def test_sigterm_closes_socket_and_exits_cleanly(self):
        self.stop_service()
        script = ROOT / 'src/runtime/diakonos-provider-ingress-transport.py'
        process = subprocess.Popen([sys.executable, str(script), '--config', str(self.config_path)],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        deadline = time.monotonic() + 3
        while not Path(self.config['socket']).exists() and time.monotonic() < deadline:
            if process.poll() is not None:
                self.fail('transport exited before binding fixture socket')
            time.sleep(.01)
        self.assertTrue(Path(self.config['socket']).exists())
        process.send_signal(signal.SIGTERM)
        _stdout, stderr = process.communicate(timeout=3)
        self.assertEqual(0, process.returncode, stderr)
        self.assertFalse(Path(self.config['socket']).exists())
        self.assertNotIn(self.config['github']['secret'], stderr)

    def test_incomplete_headers_are_closed_at_a_fixed_deadline(self):
        self.stop_service()
        with patch.object(transport, 'REQUEST_TIMEOUT', 0.3):
            self.start_service()
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(1)
                client.connect(self.config['socket'])
                client.sendall(b'POST /v1/github HTTP/1.0\r\n')
                for _ in range(8):
                    time.sleep(0.06)
                    try:
                        client.sendall(b'X-Test: incomplete\r\n')
                    except BrokenPipeError:
                        break
                self.assertEqual(b'', client.recv(4096))
            self.assertEqual(0, self.service.inbox.usage()['pending'])

    def test_slow_body_is_closed_by_absolute_request_deadline(self):
        self.stop_service()
        with patch.object(transport, 'REQUEST_TIMEOUT', 0.15):
            self.start_service()
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            client.settimeout(1)
            client.connect(self.config['socket'])
            client.sendall(b'POST /v1/github HTTP/1.0\r\nContent-Length: 2\r\n\r\n{')
            time.sleep(0.2)
            response = bytearray()
            while True:
                try:
                    chunk = client.recv(4096)
                except TimeoutError:
                    break
                if not chunk:
                    break
                response.extend(chunk)
            client.close()
        self.assertIn(b'408', response)
        self.assertIn(b'request_timeout', response)

    def test_oversize_config_and_unsafe_socket_are_refused(self):
        self.stop_service()
        self.config['github']['secret'] = 'too-short'
        self.write_config()
        with self.assertRaisesRegex(ValueError, 'GitHub binding is invalid'):
            transport.load_private_config(self.config_path)
        self.config['github']['secret'] = 'fixture-github-secret-' + ('x' * 32)
        self.write_config()
        unsafe_file = self.root / 'unsafe-config.json'
        unsafe_file.write_text(self.config_path.read_text())
        unsafe_file.chmod(0o644)
        with self.assertRaisesRegex(ValueError, 'private regular file'):
            transport.load_private_config(unsafe_file)

        socket_path = Path(self.config['socket'])
        socket_path.write_text('leave this file')
        replacement = transport.LocalIngressTransport(self.loaded_config)
        with self.assertRaisesRegex(ValueError, 'not an owned Unix socket'):
            replacement.open()
        self.assertEqual('leave this file', socket_path.read_text())

    def test_metadata_logger_uses_fixed_rate_limited_reasons_only(self):
        class Capture:
            def __init__(self):
                self.messages = []
            def warning(self, message, *args):
                self.messages.append(message % args)
        capture = Capture()
        now = [1.0]
        logger = transport.MetadataLogger(capture, window=60, clock=lambda: now[0])
        logger.emit('github', 'authentication')
        logger.emit('github', 'authentication')
        logger.emit('github', 'authentication')
        logger.emit('github', 'secret-value-is-not-a-reason')
        now[0] = 62.0
        logger.emit('github', 'authentication')
        self.assertEqual(['provider_ingress provider=github reason=authentication suppressed=0',
                          'provider_ingress provider=github reason=authentication suppressed=2'],
                         capture.messages)
        self.assertNotIn(self.config['github']['secret'], repr(capture.messages))

    def test_stale_socket_is_safely_replaced_but_symlink_is_not(self):
        self.stop_service()
        socket_path = Path(self.config['socket'])
        stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stale.bind(str(socket_path))
        stale.close()
        socket_path.chmod(0o600)
        replacement = transport.LocalIngressTransport(self.loaded_config)
        replacement.open()
        replacement.close()
        target = self.root / 'keep.txt'
        target.write_text('do not unlink target')
        socket_path.symlink_to(target)
        with self.assertRaisesRegex(ValueError, 'not an owned Unix socket'):
            transport.LocalIngressTransport(self.loaded_config).open()
        self.assertEqual('do not unlink target', target.read_text())

    def test_config_symlink_and_non_private_parent_are_rejected(self):
        alias = self.root / 'alias.json'
        alias.symlink_to(self.config_path)
        with self.assertRaises(OSError):
            transport.load_private_config(alias)
        self.root.chmod(0o755)
        with self.assertRaisesRegex(ValueError, 'mode 0700'):
            transport.load_private_config(self.config_path)


if __name__ == '__main__':
    unittest.main()
