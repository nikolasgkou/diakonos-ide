import json
from pathlib import Path
import runpy
import unittest

RUNTIME = Path(__file__).resolve().parents[1]/'src/runtime/air'


class AirProtocolTest(unittest.TestCase):
    def test_listener_reconnects_after_the_launch_build_is_removed(self):
        from websockets.exceptions import ConnectionClosed
        from websockets.sync.client import unix_connect
        from websockets.sync.server import unix_serve
        import shutil
        import os
        import sys
        import subprocess
        from contextlib import ExitStack
        from uuid import uuid4
        import threading
        import time

        with ExitStack() as cleanup:
            home = Path('/tmp') / f'air-codex-{uuid4().hex}'
            home.mkdir(mode=0o700)
            cleanup.callback(shutil.rmtree, home)
            root = home/'.local/lib/diakonos'
            project = home/'project'
            worktree = project/'.worktrees/codex'
            worktree.mkdir(parents=True)
            key = home.name.removeprefix('air-codex-')
            state = home/'.local/state/diakonos/environments'
            state.mkdir(parents=True)
            (state/(key+'.json')).write_text(json.dumps({'guest_home':'/home/ubuntu'}))
            launch = home/key
            launch.mkdir()
            (launch/'codex-launch.json').write_text(json.dumps({'air_session':'test-session'}))
            build = root/'builds/first'
            adapter = build/'bin/air/codex'
            adapter.parent.mkdir(parents=True)
            shutil.copy2(RUNTIME/'codex-terminal.py',adapter)
            (build/'bin/toolchain.json').write_text('{"directory":"test"}')
            (build/'bin/diakonos-agent.py').write_text(
                'from pathlib import Path\nfrom contextlib import nullcontext\n'
                'ROOT=Path.home()/".local/lib/diakonos"\n'
                f'def identity(project,channel,agent): return project,"owned",Path({str(launch)!r})\n'
                'def codex_server(*args): return {"session":"test-session"}\n'
                'def agent_lock(*args): return nullcontext()\n'
                'def busy(unit): return False\ndef active(unit): return True\n')
            # Simulate the process boundary only. The installed adapter and both
            # websocket connections run normally, including reconnect and teardown.
            (build/'bin/diakonos-env.py').write_text(
                'import os,sys\nfrom pathlib import Path\n'
                'if sys.argv[1]=="status": print(\'{"state":"running"}\')\n'
                'else:\n'
                ' with (Path.home()/"executions").open("a") as log: print(Path(__file__).resolve(),file=log)\n'
                ' args=sys.argv[sys.argv.index("--")+1:]\n'
                ' os.execv(args[0],args)\n')
            second = root/'builds/second'
            shutil.copytree(build,second)
            channel = root/'dev'
            channel.symlink_to(build)
            front = home/'as-test.sock'
            backend = Path('/tmp')/f'diakonos-air-{key}-dev.sock'
            def echo(client):
                try:
                    for message in client:
                        client.send(message)
                except ConnectionClosed:
                    pass
            with unix_serve(echo,str(backend)) as server:
                worker = threading.Thread(target=server.serve_forever)
                worker.start()
                try:
                    env = dict(os.environ, HOME=str(home),DIAKONOS_CHANNEL='dev',DIAKONOS_AIR_PROJECT=str(project))
                    proc = subprocess.Popen([sys.executable,adapter,'app-server',
                                             '--listen','unix://'+str(front)],env=env)
                    try:
                        deadline = time.monotonic()+10
                        while not front.is_socket():
                            self.assertIsNone(proc.poll())
                            self.assertLess(time.monotonic(),deadline)
                            time.sleep(.02)
                        argv = Path(f"/proc/{proc.pid}/cmdline").read_bytes().split(b"\0")
                        self.assertEqual(argv[1], os.fsencode(channel/"bin/air/codex"))
                        for expected in (build,second):
                            if expected == second:
                                replacement = root/'next'
                                replacement.symlink_to(second)
                                replacement.replace(channel)
                                shutil.rmtree(build)
                            with unix_connect(str(front), open_timeout=5) as client:
                                request = json.dumps({'id':1,'method':'ping'})
                                client.send(request)
                                self.assertEqual(client.recv(timeout=5),request)
                            self.assertIn(str(expected/'bin/diakonos-env.py'),
                                          (home/'executions').read_text().splitlines())
                    finally:
                        proc.terminate()
                        proc.wait(timeout=5)
                finally:
                    server.shutdown()
                    worker.join(timeout=5)
                    backend.unlink(missing_ok=True)

    def test_foreign_project_request_gets_its_own_rpc_error(self):
        guard = runpy.run_path(str(RUNTIME/'codex-terminal.py'))['foreign_workspace']
        root = Path('/owned/.worktrees/codex')
        request = {'id':12, 'method':'thread/start', 'params':{'cwd':str(root)}}
        self.assertIsNone(guard(json.dumps(request), root))
        request['params']['cwd'] = '/another/.worktrees/codex'
        error = json.loads(guard(json.dumps(request), root))
        self.assertEqual(error['id'], 12)
        self.assertEqual(error['error']['code'], -32602)
        self.assertEqual(json.loads(guard(json.dumps(request).encode(), root)), error)
        for frame, code in ((b'{', -32700), (b'\xff', -32700), ('[]', -32600)):
            self.assertEqual(json.loads(guard(frame, root))['error']['code'], code)
        request['params']['cwd'] = str(root)
        self.assertIsNone(guard(json.dumps(request).encode(), root))

    def test_managed_air_requests_apply_product_permissions(self):
        apply = runpy.run_path(str(RUNTIME/'codex-terminal.py'))['managed_request']
        for method in ('thread/start', 'thread/resume', 'thread/fork', 'turn/start'):
            key = 'sandboxPolicy' if method == 'turn/start' else 'sandbox'
            msg = json.dumps({'method':method,'params':{key:None,'approvalPolicy':'on-request','cwd':'/owned'}}).encode()
            params = json.loads(apply(msg))['params']
            self.assertEqual(params[key], {'type':'dangerFullAccess'} if method == 'turn/start' else 'danger-full-access')
            self.assertEqual(params['approvalPolicy'], 'never')
            self.assertEqual(params['cwd'], '/owned')
        self.assertEqual(apply('{"id":2,"result":{}}'), '{"id":2,"result":{}}')

    def test_only_rollout_metadata_crosses_filesystem_boundary(self):
        translate = runpy.run_path(str(RUNTIME/'codex-terminal.py'))['map_thread_paths']
        guest = Path('/home/ubuntu/.codex/sessions')
        host = Path('/managed/guest/.codex/sessions')
        path = str(guest/'2026/thread.jsonl')
        thread = {'id': 't', 'path': path, 'preview': path}
        for payload in ({'result': {'thread': thread}}, {'params': {'thread': thread}},
                        {'result': {'data': [thread]}}):
            translated = json.loads(translate(json.dumps(payload), guest, host))
            fields = next(iter(translated.values()))
            item = fields['thread'] if 'thread' in fields else fields['data'][0]
            self.assertEqual(item['path'], str(host/'2026/thread.jsonl'))
            self.assertEqual(item['preview'], path)
        for payload in ({'result': {'output': path}},
                        {'params': {'thread': {'path': path}}},
                        {'result': {'thread': {'id': 't', 'path': str(guest/'../private.jsonl')}}}):
            message = json.dumps(payload)
            self.assertEqual(translate(message, guest, host), message)
