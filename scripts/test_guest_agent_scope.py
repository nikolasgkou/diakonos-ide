"""Disposable guest-only resource and terminal check. No native login or model session."""
import json
import os
from pathlib import Path
import pty
import subprocess
import tempfile
import time
import unittest
import uuid

RUNTIME = Path(__file__).resolve().parents[1] / 'src/runtime'
INCUS = ['sudo', '-n', 'incus', '--project', 'diakonos-m5']
IMAGE = '66dc89452c748b48765190f5cfd4179693c1b18f0f2b00218de1d4310f97daa1'
DTACH = Path.home() / '.local/lib/diakonos/tools/dtach-0.9/bin/dtach'
FIXTURE = """
import json, os, subprocess, sys, tty
from pathlib import Path
tty.setcbreak(0)
child = subprocess.Popen(['/bin/sleep', '200'])
cgroup = Path('/proc/self/cgroup').read_text().strip().split('::')[1]
base = Path('/sys/fs/cgroup') / cgroup.lstrip('/')
oom_adjust = int(Path('/proc/self/oom_score_adj').read_text())
record = dict(pid=os.getpid(), child=child.pid, g=cgroup, oom_adjust=oom_adjust, tty=os.ttyname(0),
              memory=(base/'memory.max').read_text().strip(), swap=(base/'memory.swap.max').read_text().strip())
def save():
    path = Path('/home/ubuntu') / (sys.argv[1] + '.json')
    stage = path.with_suffix('.tmp')
    stage.write_text(json.dumps(record))
    os.replace(stage, path)
save()
while True:
    b=os.read(0, 1)
    if not b or b == b'Q': break
    record['last'] = b.hex()
    save()
"""


def run(*args):
    result = subprocess.run([*INCUS, *map(str, args)], stdin=subprocess.DEVNULL, capture_output=True,
                            text=True, timeout=75)
    if result.returncode:
        raise RuntimeError(result.stderr.strip())
    return result.stdout.strip()


@unittest.skipUnless(os.environ.get('DIAKONOS_RUN_AGENT_SCOPE_QA') == '1', 'requires explicit disposable Incus QA')
class AgentScopeTests(unittest.TestCase):
    def test_two_interactive_scopes_attach_and_stop(self):
        name = 'dk-scope-' + uuid.uuid4().hex[:12]
        run('init', IMAGE, name, '-c', 'security.idmap.isolated=true', '-c', 'security.idmap.size=32768',
            '-c', 'limits.memory=20GiB', '-c', 'limits.memory.swap=false')
        self.addCleanup(run, 'delete', name, '--force')
        run('start', name)
        run('exec', name, '--', '/bin/sh', '-ec',
            'for i in $(seq 1 80); do loginctl enable-linger ubuntu && break; sleep .25; done; systemctl start user@1000.service')
        for asset in ('diakonos-agent.py', 'diakonos-login.py'):
            run('file', 'push', RUNTIME / asset, name + '/usr/local/lib/' + asset)
        user = ['exec', name, '--user', '1000', '--group', '1000', '--cwd', '/home/ubuntu', '--env', 'HOME=/home/ubuntu',
                '--env', 'XDG_RUNTIME_DIR=/run/user/1000', '--']
        guest = ['/usr/bin/python3', '-I', '/usr/local/lib/diakonos-agent.py']
        with tempfile.TemporaryDirectory() as tmp:
            host = Path(tmp)
            project = '/home/ubuntu/project'
            scopes = []
            for agent in ('claude', 'codex'):
                tok = uuid.uuid4().hex
                # Guest-local manifests are written under the guest developer UID.
                manifest = f'/home/ubuntu/{agent}-launch.json'
                data = dict(guest=True, agent=agent, channel='dev', project=project, worktree=project,
                            launch_token=tok, command=['/usr/bin/python3', '-I', '-c', FIXTURE, agent])
                run(*user, '/usr/bin/python3', '-I', '-c', 'from pathlib import Path;import sys;Path(sys.argv[1]).write_text(sys.argv[2])',
                    manifest, json.dumps(data))
                sock = host / (agent + '.sock')
                with (host / (agent + '.log')).open('w') as log:
                    process = subprocess.Popen([DTACH, '-N', sock, '-z', *INCUS, *user, *guest, '_launch-guest', manifest, tok],
                                               stdin=subprocess.DEVNULL, stdout=log, stderr=log)
                self.addCleanup(self.terminate, process)
                def state():
                    return json.loads(run(*user, '/bin/cat', '/home/ubuntu/' + agent + '.json'))
                for _ in range(50):
                    try:
                        original = state()
                        break
                    except RuntimeError:
                        if process.poll() is not None:
                            self.fail((host / (agent + '.log')).read_text())
                        time.sleep(.1)
                else:
                    self.fail('Guest fixture never entered its resource scope')
                self.assertEqual((original['memory'], original['swap']), (str(4 * 1024**3), '0'))
                self.assertEqual(original['oom_adjust'], 250)
                self.assertTrue(original['tty'].startswith('/dev/pts/'))
                self.assertTrue(original['g'].endswith('-' + agent + '.scope'))
                props = run(*user, '/usr/bin/systemctl', '--user', 'show', original['g'].split('/')[-1],
                            '-p', 'OOMPolicy', '--value')
                self.assertEqual(props, 'continue')
                for key in (b'X', b'Y'):
                    master, slave = pty.openpty()
                    try:
                        attach = subprocess.Popen([DTACH, '-a', sock, '-z'], stdin=slave, stdout=slave, stderr=slave)
                        try:
                            time.sleep(.2)
                            os.write(master, key)
                            for _ in range(25):
                                if state().get('last') == key.hex():
                                    break
                                time.sleep(.05)
                            else:
                                self.fail('Input did not reach the guest TUI')
                            os.write(master, b'\x1c')
                            attach.wait(timeout=5)
                        finally:
                            self.terminate(attach)
                    finally:
                        os.close(master)
                        os.close(slave)
                    self.assertEqual(state()['pid'], original['pid'])
                scopes.append((manifest, tok, original, process, sock))
            self.assertNotEqual(scopes[0][2]['g'], scopes[1][2]['g'])
            for index, (manifest, tok, original, process, sock) in enumerate(scopes):
                if index == 0:
                    run(*user, *guest, '_stop-guest', manifest, tok)
                else:
                    # Normal CLI exit must also collect the fixture's background child.
                    subprocess.run([DTACH, '-p', sock], input=b'Q', check=True, timeout=5)
                process.wait(timeout=10)
                run(*user, '/bin/sh', '-ec', 'test ! -e "$1"; test ! -e "$2"',
                    'check', '/proc/' + str(original['pid']), '/sys/fs/cgroup' + original['g'])
                run(*user, *guest, '_stop-guest', manifest, tok)
                with self.assertRaisesRegex(RuntimeError, 'stopped'):
                    run(*user, *guest, '_launch-guest', manifest, tok)

    @staticmethod
    def terminate(proc):
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5)
