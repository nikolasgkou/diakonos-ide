import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
import uuid

SCRIPT = Path(__file__).resolve().parents[1] / 'src/runtime/diakonos-signer.py'
SPEC = importlib.util.spec_from_file_location('project_signer', SCRIPT)
signer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(signer)


class SignerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.project = self.temp / 'repo'
        self.project.mkdir()
        patcher = patch.object(signer, 'root', return_value=self.temp / 'signers')
        patcher.start()
        self.addCleanup(patcher.stop)
        self.socket = signer.prepare(self.project) / 'agent.sock'
        self.env = {'SSH_AUTH_SOCK': str(self.socket), 'PATH': '/usr/bin:/bin', 'HOME': str(self.temp)}
        self.process = self.start_agent()
        self.key = self.generate('throwaway')
        self.load(self.key)
        self.public = Path(str(self.key) + '.pub').read_text().strip()
        self.record = dict(name='fixture', status='Stopped', config={'user.diakonos.project': str(self.project)}, devices={})

    def generate(self, name):
        key = self.temp / name
        subprocess.run(['/usr/bin/ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', key],
                       env=self.env, check=True, stdin=subprocess.DEVNULL)
        return key

    def start_agent(self):
        proc = subprocess.Popen(['/usr/bin/ssh-agent', '-D', '-a', str(self.socket)], env=self.env,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        def terminate():
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=5)
        self.addCleanup(terminate)
        for _ in range(100):
            if self.socket.exists():
                break
            time.sleep(.02)
        return proc

    def load(self, key):
        subprocess.run(['/usr/bin/ssh-add', key], env=self.env, check=True, stdin=subprocess.DEVNULL, capture_output=True)

    def test_rejects_other_keys_and_rechecks_at_cold_start(self):
        other = self.generate('other')
        with self.assertRaisesRegex(ValueError, 'exactly'):
            signer.enroll(self.project, Path(str(other) + '.pub').read_text())
        signer.enroll(self.project, self.public)
        self.load(other)
        endpoint = Mock()
        with self.assertRaisesRegex(ValueError, 'exactly'):
            signer.cold_start(endpoint, {}, self.record, self.project)
        endpoint.assert_not_called()

    def test_listener_replacement_and_project_boundary(self):
        signer.enroll(self.project, self.public)
        sibling = self.temp / 'sibling'
        sibling.mkdir()
        self.assertEqual(signer.git_environment(sibling), {})
        self.process.terminate()
        self.process.wait(timeout=5)
        self.start_agent()
        self.load(self.key)
        with self.assertRaises(OSError):
            signer.cold_start(Mock(), {}, self.record, self.project)
        signer.disable(self.project)
        self.assertEqual(signer.git_environment(self.project), {})

    @unittest.skipUnless(os.environ.get('DIAKONOS_RUN_SIGNER_QA') == '1', 'requires explicit disposable Incus QA')
    def test_guest_signed_commit(self):
        prefix = ['sudo', '-n', 'incus', '--project', 'diakonos-m5']
        def incus(*args):
            result = subprocess.run([*prefix, *args], capture_output=True, text=True,
                                    stdin=subprocess.DEVNULL, timeout=75)
            if result.returncode:
                raise RuntimeError(result.stderr.strip())
            return result.stdout.strip()
        name = 'dk-signer-' + uuid.uuid4().hex[:12]
        image = '66dc89452c748b48765190f5cfd4179693c1b18f0f2b00218de1d4310f97daa1'
        incus('init', image, name, '-c', 'security.idmap.isolated=true', '-c', 'security.idmap.size=32768',
              '-c', 'limits.memory=512MiB', '-c', 'limits.memory.swap=false', '-c', f'user.diakonos.project={self.project}')
        self.addCleanup(incus, 'delete', name, '--force')
        signer.enroll(self.project, self.public)
        record, = json.loads(incus('list', '^' + name + '$', '--format', 'json'))
        signer.cold_start(lambda settings, *args: incus(*args), {}, record, self.project)
        incus('start', name)
        argv = ['exec', name, '--user', str(os.getuid()), '--group', str(os.getgid())]
        for key, value in signer.git_environment(self.project).items():
            argv.extend(['--env', f'{key}={value}'])
        run = """
set -eu
export HOME=$(mktemp -d)
cd "$HOME"
git init -q
git -c user.name=Fixture -c user.email=fixture@invalid commit -q -S --allow-empty -m synthetic
echo "fixture@invalid $1" > allowed
git -c gpg.ssh.allowedSignersFile="$PWD/allowed" verify-commit HEAD
git rev-parse HEAD
"""
        sha = incus(*argv, '--', '/bin/sh', '-c', run, 'fixture', self.public)
        self.assertRegex(sha, r'^[a-f0-9]{40}$')
