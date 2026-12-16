#!/usr/bin/env python3
"""Connect Air's local Unix endpoint to the enrolled worktree's managed Codex app-server."""
import json
import os
from pathlib import Path
import re
import runpy
import socket
import threading
import stat
import subprocess
import sys


# Run entirely inside the enrolled guest; the requested socket may resolve into its private /tmp.
GUEST_RELAY = """
import os, selectors, socket, sys
with socket.socket(socket.AF_UNIX) as conn:
    conn.connect(sys.argv[1])
    with selectors.DefaultSelector() as events:
        events.register(0, selectors.EVENT_READ)
        events.register(conn, selectors.EVENT_READ)
        while events.get_map():
            for key, _ in events.select():
                chunk = os.read(key.fd, 65536)
                if not chunk:
                    events.unregister(key.fd)
                    if key.fd == 0:
                        conn.shutdown(socket.SHUT_WR)
                    else:
                        sys.exit(0)
                elif key.fd == 0:
                    conn.sendall(chunk)
                else:
                    view = memoryview(chunk)
                    while view:
                        view = view[os.write(1, view):]
"""


def air_socket(address):
    if not re.fullmatch(r'unix:///tmp/air-codex-[a-zA-Z0-9_-]+/as-[a-zA-Z0-9_-]+\.sock', address):
        raise ValueError('Expected an Air app-server socket')
    path = Path(address.removeprefix('unix://'))
    info = path.parent.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ValueError('Untrusted Air socket directory')
    return path


def foreign_workspace(message, worktree):
    """Air runs one app-server per IDE. Refuse session requests for another folder."""
    try:
        request = json.loads(message)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return json.dumps({'jsonrpc': '2.0', 'id': None,
                           'error': {'code': -32700, 'message': 'Invalid JSON'}})
    if not isinstance(request, dict):
        return json.dumps({'jsonrpc': '2.0', 'id': None,
                           'error': {'code': -32600, 'message': 'Expected a single request'}})
    params = request.get('params')
    if not isinstance(params, dict) or 'id' not in request:
        return None
    cwd = params.get('cwd')
    if isinstance(cwd, str) and Path(cwd).resolve() != worktree:
        return json.dumps({'jsonrpc':'2.0', 'id':request['id'], 'error':{
            'code':-32602, 'message':'Open the managed Codex worktree in its own Diakonos window'}})
    return None


def managed_request(message):
    """Apply the managed full-permissions policy after workspace validation."""
    request = json.loads(message)
    method = request.get('method')
    params = request.get('params')
    if method not in ('thread/start', 'thread/resume', 'thread/fork', 'turn/start') or not isinstance(params, dict):
        return message
    params['approvalPolicy'] = 'never'
    if method == 'turn/start':
        params['sandboxPolicy'] = {'type': 'dangerFullAccess'}
    else:
        params['sandbox'] = 'danger-full-access'
    wire = json.dumps(request, ensure_ascii=False)
    return wire.encode() if isinstance(message, bytes) else wire


def serve(address, project, channel, controller):
    path = air_socket(address)
    cwd = Path.cwd().resolve()
    if 'scope_api' in controller:
        project_root, scope, provider = controller['scope_api']()['worktree_identity'](cwd)
    else:  # Existing test/launch shims only support the legacy worktree.
        project_root, scope, provider = project, None, 'codex'
    if project_root != project or provider != 'codex':
        raise ValueError('Open the managed Codex worktree for this project')
    worktree = cwd
    if worktree.resolve(strict=True) != worktree:
        raise ValueError('Expected an existing managed Codex worktree')
    # The listener survives the IDE. Resolve the channel link at each exec so
    # a reconnect works after retention removes the installation that launched it.
    env_controller = controller['ROOT']/channel/'bin/diakonos-env.py'
    info = json.loads(subprocess.check_output([sys.executable, '-I', env_controller, 'status', project], text=True))
    if info['state'] != 'running':
        raise ValueError('Start the managed environment before opening Codex')
    scoped_args = () if scope is None else (scope,)
    _, unit, directory = controller['identity'](project, channel, 'codex', *scoped_args)
    endpoint = '/tmp/diakonos-air-' + directory.name + '-' + channel + '.sock'
    server_mode = controller['codex_server'](worktree, channel, directory)
    with controller['agent_lock'](project, 'codex', *scoped_args):
        other = 'stable' if channel == 'dev' else 'dev'
        if controller['busy'](controller['identity'](project, other, 'codex', *scoped_args)[1]):
            raise ValueError('The other channel already owns this Codex worktree')
        file = directory/'codex-launch.json'
        launch = json.loads(file.read_text()) if file.exists() else {}
        if launch.get('explicit_stop'):
            raise ValueError('Codex was stopped. Choose Start Codex in Diakonos.')
        if controller['active'](unit):
            if launch.get('air_session') != server_mode['session']:
                raise ValueError('Another Codex unit owns this worktree')
        else:
            controller['start_locked'](project, channel, 'codex', worktree, server_mode, *scoped_args)
    route = [sys.executable, '-I', str(env_controller), 'exec', str(project), '--cwd', str(worktree), '--']
    # Wait inside the guest once, before Air sees the host listener.
    wait = ('import os,sys,time\nfor _ in range(200):\n'
            ' if os.path.exists(sys.argv[1]): sys.exit(0)\n time.sleep(.1)\nsys.exit(1)')
    subprocess.run([*route, '/usr/bin/python3', '-I', '-c', wait, endpoint], check=True, timeout=30)

    # Air verifies the rollout returned by thread/start with host filesystem calls.
    # Translate only protocol thread metadata; prompts and tool results stay opaque.
    guest_project = json.loads((Path.home()/'.local/state/diakonos/environments'/(directory.name+'.json')).read_text())
    guest_sessions = Path(guest_project['guest_home'])/'.codex/sessions'
    host_sessions = Path.home()/'.local/share/diakonos/guest-homes'/directory.name/'.codex/sessions'
    from websockets.sync.client import unix_connect
    from websockets.sync.server import unix_serve
    from websockets.exceptions import ConnectionClosed

    def relay(front):
        local, child = socket.socketpair()
        with local, child, subprocess.Popen([*route, '/usr/bin/python3', '-I', '-c', GUEST_RELAY, endpoint],
                                           stdin=child, stdout=child) as proc:
            child.close()
            try:
                with unix_connect(sock=local, max_size=None) as backend:
                    def forward():
                        try:
                            for message in front:
                                refusal = foreign_workspace(message, worktree)
                                if refusal:
                                    front.send(refusal)
                                else:
                                    backend.send(managed_request(message))
                        except ConnectionClosed:
                            pass
                        finally:
                            backend.close()
                    sender = threading.Thread(target=forward, daemon=True)
                    sender.start()
                    try:
                        for message in backend:
                            front.send(map_thread_paths(message, guest_sessions, host_sessions))
                    except ConnectionClosed:
                        pass
                    finally:
                        front.close()
                        sender.join()
            finally:
                local.close()
                if proc.poll() is None:
                    proc.terminate()

    os.umask(0o077)
    with unix_serve(relay, str(path), max_size=None) as server:
        server.serve_forever()


def map_thread_paths(message, guest_root, host_root):
    if not isinstance(message, str):
        return message
    obj = json.loads(message)
    changed = False
    for field in ('result', 'params'):
        payload = obj.get(field)
        if not isinstance(payload, dict):
            continue
        threads = [payload.get('thread')]
        if isinstance(payload.get('data'), list):
            threads.extend(payload['data'])
        for thread in threads:
            if not isinstance(thread, dict) or not isinstance(thread.get('id'), str):
                continue
            raw = thread.get('path')
            if not isinstance(raw, str):
                continue
            source = Path(raw)
            if source.is_relative_to(guest_root) and '..' not in source.parts and source.suffix == '.jsonl':
                thread['path'] = str(host_root/source.relative_to(guest_root))
                changed = True
    return json.dumps(obj) if changed else message


def main():
    base = Path(__file__).resolve().parent.parent
    args = sys.argv[1:]
    controller = runpy.run_path(str(base/'diakonos-agent.py'))
    version = json.loads((base/'toolchain.json').read_text())['directory']
    binary = controller['ROOT']/'agents'/version/'bin/codex'
    if args in (['--version'], ['-v']):
        os.execv(binary, [str(binary), *args])
    channel = os.environ['DIAKONOS_CHANNEL']
    project = Path(os.environ['DIAKONOS_AIR_PROJECT']).resolve(strict=True)
    if channel not in ('stable', 'dev'):
        raise ValueError('Unknown channel')
    if 'app-server' in args and '--listen' in args:
        # Air can resolve PATH entries before exec. Give retention a stable
        # channel path in argv even when Air launched the immutable filename.
        adapter = controller['ROOT']/channel/'bin/air/codex'
        if Path(__file__) != adapter:
            os.execv(sys.executable, [sys.executable, str(adapter), *args])
        serve(args[args.index('--listen') + 1], project, channel, controller)
    elif 'resume' in args and '--remote' in args:
        air_socket(args[args.index('--remote') + 1])
        if Path.cwd().resolve() != project/'.worktrees/codex':
            raise ValueError('Remote attachment requires the selected Codex worktree')
        os.execv(binary, [str(binary), *args])
    else:
        original = os.environ.get('DIAKONOS_AIR_PREVIOUS_CODEX')
        if not original or not Path(original).is_absolute() or Path(original).resolve() == Path(__file__).resolve():
            raise ValueError('Expected an Air terminal app-server or remote attachment')
        os.execve(original, [original, *args], {k:v for k,v in os.environ.items()
                                   if k not in ('CODEX_HOME', 'CLAUDE_CONFIG_DIR', 'CLAUDE_CODE_EXECUTABLE')})


if __name__ == '__main__':
    try:
        main()
    except (OSError, IndexError, KeyError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(f'Diakonos Codex terminal: {error}')
