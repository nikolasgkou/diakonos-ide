"""Exercise the Git bridge using only fixture files, a Unix socket and fake IDE handlers."""
import contextlib
import importlib.util
import io
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import uuid

SCRIPT = Path(__file__).resolve().parents[1] / 'src/runtime/diakonos-git.py'
spec = importlib.util.spec_from_file_location('git_bridge', SCRIPT)
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)


class GitBridgeTest(unittest.TestCase):
    def test_external_message_file_is_scoped_to_ide_temp_and_ends_at_pathspec(self):
        project = Path('/managed')
        message = Path('/tmp/git-commit-msg-fixture.txt')
        self.assertEqual([(2, message)], bridge.message_options(['commit', '-F', str(message)], project, {Path('/tmp')}))
        self.assertEqual([], bridge.message_options(['add', '--', '-F', str(message)], project, {Path('/tmp')}))
        with self.assertRaises(ValueError):
            bridge.message_options(['tag', '-F', '/other/git-tag-message-fixture.txt'], project, {Path('/tmp')})

    def test_external_index_uses_git_lock_and_releases_only_its_own_lock(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root) / 'share'
            directory.mkdir()
            path = Path(root) / 'index'
            path.write_bytes(b'original')
            with contextlib.ExitStack() as stack:
                index = bridge.HostIndex(path, directory, stack)
                with self.assertRaises(FileExistsError):
                    bridge.HostIndex(path, directory, stack)
                self.assertEqual(b'original', index.input.read_bytes())
                index.receive(True, io.BytesIO(b'replacement'))
                index.finish()
                index.lock.write_bytes(b'another operation')
            self.assertEqual(b'replacement', path.read_bytes())
            self.assertEqual(b'another operation', index.lock.read_bytes())

    def test_external_index_failure_preserves_original_and_removes_its_lock(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'alt-index'
            path.write_bytes(b'original')
            with contextlib.ExitStack() as stack:
                index = bridge.HostIndex(path, Path(root), stack)
                with self.assertRaisesRegex(ValueError, 'without returning'):
                    index.finish()
            self.assertEqual(b'original', path.read_bytes())
            self.assertFalse(index.lock.exists())

    def test_guest_helpers_only_receive_their_command_specific_answer(self):
        with tempfile.TemporaryDirectory() as root, contextlib.ExitStack() as stack:
            directory = Path(root) / 'command'
            directory.mkdir()
            routes = {}
            handler_env = {}
            for kind, (handler, port, endpoint) in bridge.CALLBACKS.items():
                token = str(uuid.uuid4())
                handler_env.update({handler: token, port: '16000'})
                routes[kind] = (16000, f'/api/{endpoint}?handlerId={token}')
            self.assertEqual(routes, bridge.endpoints(handler_env))
            doc = Path(root) / 'guest-buffer'
            doc.write_text('unmodified')

            def ide_request(endpoint, body):
                if endpoint == routes['GIT_EDITOR']:
                    path, cwd = body.decode().split('\n')
                    self.assertEqual(str(Path(path).parent), cwd)
                    self.assertNotEqual(str(doc), path)
                    self.assertEqual('unmodified', Path(path).read_text())
                    Path(path).write_text('edited')
                    return b'0'
                self.assertEqual(b'fixture prompt', body)
                return b'fixture answer'

            with patch.object(bridge, 'GUEST', Path(root)), patch.object(bridge, 'ide_request', side_effect=ide_request):
                env = {}
                bridge.attach_callbacks(stack, directory, routes, env, None)
                for role in ('GIT_ASKPASS', 'SSH_ASKPASS'):
                    self.assertEqual(b'fixture answer\n', subprocess.check_output([env[role], 'fixture prompt']))
                subprocess.run([env['GIT_EDITOR'], doc], check=True)
                self.assertEqual('edited', doc.read_text())
                self.assertTrue(set(handler_env).isdisjoint(env))
