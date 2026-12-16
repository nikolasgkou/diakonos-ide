"""Binary build relay and cancellation against an owned, fixed host worker fixture."""
import hashlib
import json
import os
from pathlib import Path
import runpy
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest

BIN = Path(__file__).resolve().parents[1]/'src/runtime'
host = runpy.run_path(str(BIN/'diakonos-build-transport.py'))
wire = host['wire']

WORKER = """
import json, os, signal, sys, time
from pathlib import Path
assert 'DIAKONOS_FAKE_PRIVATE_VAR' not in os.environ
project = Path(sys.argv[2])
assert sys.argv[1] == 'run' and sys.argv[3] == '--cwd' and sys.argv[5] == '--'
args = sys.argv[6:]
if args == ['wait']:
    def cancel(*_):
        (project/'cancelled').touch()
        sys.exit(143)
    signal.signal(signal.SIGTERM, cancel)
    (project/'ready').touch()
    while True: time.sleep(1)
else:
    sys.stderr.buffer.write(json.dumps([sys.argv[4], args]).encode())
    sys.stdout.buffer.write(sys.stdin.buffer.read())
    sys.exit(19)
"""

# This controller fixture accepts one independently enrolled project. It never
# launches Git, Incus or anything from the received build command.
CONTROLLER = """
import hashlib, os
from pathlib import Path
def enrollment(key): return Path.home()/(key+'.json')
def project_key(path):
    root=Path(path).resolve(strict=True)
    return root,hashlib.sha256(os.fsencode(root)).hexdigest()[:16]
def config(): return {}
def status(_settings, project): return {'state': 'stopped' if (project/'stopped').exists() else 'running'}
"""


class BuildTransportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.project = self.home/'owned project'
        self.cwd = self.project/'sub dir'
        self.cwd.mkdir(parents=True)
        self.key = hashlib.sha256(os.fsencode(self.project)).hexdigest()[:16]
        (self.home/(self.key+'.json')).write_text(json.dumps({'project': str(self.project)}))
        for name in ('diakonos-build-transport.py', 'diakonos-guest-build.py'):
            shutil.copyfile(BIN/name, self.home/name)
        (self.home/'diakonos-env.py').write_text(CONTROLLER)
        (self.home/'diakonos-build-worker.py').write_text(WORKER)
        self.env = dict(os.environ, HOME=str(self.home), DIAKONOS_FAKE_PRIVATE_VAR='example')
        self.address = str(self.home/'socket')
        # The test uses a short-lived Unix listener and the same forking handler.
        code = """import runpy,sys
r=runpy.run_path(sys.argv[1])
with r['Server'](sys.argv[2], r['Handler']) as server:
    server.project_key = sys.argv[3]
    print('ready',flush=True)
    server.serve_forever()
"""
        self.server = subprocess.Popen([sys.executable,'-I','-c',code,self.home/'diakonos-build-transport.py',
                                        self.address,self.key], env=self.env, stdout=subprocess.PIPE)
        self.addCleanup(self.stop_server)
        self.assertTrue(select.select([self.server.stdout], [], [], 5)[0])
        self.assertEqual(b'ready\n', self.server.stdout.readline())

    def stop_server(self):
        self.server.terminate()
        self.server.wait(timeout=10)
        self.server.stdout.close()

    def request(self, data):
        channel = socket.socket(socket.AF_UNIX)
        channel.settimeout(8)
        channel.connect(self.address)
        wire['send'](channel, b'Q', json.dumps(data).encode())
        return channel

    def test_binary_io_exit_and_literal_argument_boundaries(self):
        sentinel = self.home/'never-execute'
        args = ['touch', str(sentinel), ' spaces ', ';', '--', '']
        payload = bytes(range(256)) * 300
        with self.request({'cwd':str(self.cwd), 'argv':args}) as channel, channel.makefile('rb') as stream:
            wire['send'](channel, b'I', payload[:64000])
            wire['send'](channel, b'I', payload[64000:])
            wire['send'](channel, b'F')
            output, error = bytearray(), bytearray()
            while True:
                kind, data = wire['receive'](stream, wire['CHUNK'])
                if kind == b'X':
                    self.assertEqual(data, bytes([19]))
                    break
                (output if kind == b'O' else error).extend(data)
        self.assertFalse(sentinel.exists())
        self.assertEqual(payload, output)
        self.assertEqual([str(self.cwd), args], json.loads(error))

    def test_guest_cannot_select_project_worker_or_host_paths(self):
        (self.project/'link').symlink_to(self.home, target_is_directory=True)
        base = {'cwd':str(self.cwd), 'argv':['wait']}
        for request in (dict(base, project=str(self.home)), dict(base, argv=[]), dict(base, cwd=str(self.home)),
                        dict(base, cwd=str(self.project/'link')), dict(base, cwd=str(self.cwd/'..'))):
            with self.request(request) as channel, channel.makefile('rb') as stream:
                self.assertEqual(wire['receive'](stream, wire['CHUNK'])[0], b'E')
                self.assertEqual(wire['receive'](stream, wire['CHUNK']), (b'X', bytes([1])))
        (self.project/'stopped').touch()
        with self.request(base) as channel, channel.makefile('rb') as stream:
            self.assertIn(b'running managed environment', wire['receive'](stream, wire['CHUNK'])[1])
        self.assertFalse((self.project/'ready').exists())

    def test_disconnect_cancels_worker_ignoring_stdin(self):
        def wait_for(name):
            for _ in range(100):
                if (self.project/name).exists():
                    return
                time.sleep(.03)
            self.fail('Worker failed to reach '+name)
        with self.request({'cwd':str(self.project), 'argv':['wait']}) as channel:
            wait_for('ready')
            wire['send'](channel, b'I', b'x' * wire['CHUNK'])
        wait_for('cancelled')
