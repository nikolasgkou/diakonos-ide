#!/usr/bin/env python3
"""Detached agent service control. No credentials are read, copied or rewritten here."""
import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import pty
import select
import signal
import runpy
import shlex
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import termios
import time
import uuid

ROOT = Path.home() / '.local/lib/diakonos'
AGENTS = ('claude', 'codex')
# One product launch policy; profile-specific policy can replace this in M5.
LAUNCH_SETTINGS = {'permissions': 'full'}


def scope_api():
    helper = Path(__file__).with_name('diakonos-scope.py')
    if not helper.is_file():
        raise RuntimeError('Issue-scoped agents require the installed diakonos-scope.py helper')
    return runpy.run_path(str(helper))


def scoped_worktree(project, agent, scope=None):
    if scope is None:
        return Path(project) / '.worktrees' / agent
    return scope_api()['agent_worktree'](project, agent, scope)


def event_key(project):
    path = Path(project).resolve(strict=True)
    return hashlib.sha256(os.fsencode(path)).hexdigest()[:16]


def permission_flags(agent, permissions):
    if permissions != 'full':
        raise RuntimeError(f'Unsupported agent permissions policy: {permissions}')
    return ['--dangerously-skip-permissions' if agent == 'claude'
            else '--dangerously-bypass-approvals-and-sandbox']


def fail_open_hook(command):
    """Any producer failure is silent/exit-zero; delivery itself has no deadline."""
    return ['/bin/sh', '-c',
            '{ "$@"; } >/dev/null 2>&1; exit 0',
            'diakonos-hook', *command]


def idle_hook(worktree, agent):
    return ['/bin/sh', '-c', 'cd "$1" 2>/dev/null || exit 0; shift; "$@" >/dev/null 2>&1; exit 0',
            'diakonos-hook', str(worktree), '/usr/bin/python3', '-I',
            str(Path(__file__).resolve().with_name('diakonos-collab')), 'idle', agent]


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, prefix='.', delete=False) as out:
        temp = Path(out.name)
        json.dump(value, out)
        out.write('\n')
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def identity(project, channel, agent, scope=None):
    path = Path(project).resolve(strict=True)
    if not path.is_dir():
        raise RuntimeError('Project must be a directory')
    if scope is not None:
        scope = scope_api()['canonical_scope'](scope)
    identity_bytes = os.fsencode(path) if scope is None else os.fsencode(path) + b'\0' + scope.encode()
    key = hashlib.sha256(identity_bytes).hexdigest()[:16]
    unit = f'diakonos-agent-{channel}-{key}-{agent}.service'
    directory = Path.home() / '.cache/Diakonos/agents' / channel / key
    return path, unit, directory


def active(unit):
    return subprocess.run(['systemctl', '--user', 'is-active', '--quiet', unit]).returncode == 0


def busy(unit):
    state = subprocess.check_output(['systemctl', '--user', 'show', unit,
                                     '--property=ActiveState', '--value'], text=True).strip()
    return state not in ('inactive', 'failed', '')


def codex_overrides(binary, cwd, env=None, approved=None):
    """Read and verify the native inventory in the selected execution context."""
    try:
        result = subprocess.run([str(binary), 'mcp', 'list', '--json'], cwd=cwd,
                                env=env, capture_output=True, text=True, timeout=30, check=True)
        servers = json.loads(result.stdout)
        if not isinstance(servers, list) or any(not isinstance(s, dict) or not isinstance(s.get('name'), str) for s in servers):
            raise ValueError('Invalid inventory')
        names = sorted({s['name'] for s in servers})
    except (subprocess.SubprocessError, ValueError) as error:
        raise RuntimeError('Cannot read Codex MCP inventory; agent was not started') from error
    flags = []
    if approved is None and all(re.fullmatch(r'[A-Za-z0-9_-]+', name) for name in names):
        for name in names:
            flags += ['-c', f'mcp_servers.{name}.enabled=false']
    else:
        # Codex splits dotted override paths. One TOML table preserves literal
        # ambient names and includes all owned definitions in the same override.
        allowed = approved or {}
        table = [f'{json.dumps(name)}={{enabled=false}}' for name in names if name not in allowed]
        for name, server in sorted(allowed.items()):
            command = json.dumps(server['command'], ensure_ascii=False)
            args = json.dumps(server['args'], ensure_ascii=False)
            table.append(f'{json.dumps(name)}={{enabled=true,command={command},args={args}}}')
        flags = ['-c', 'mcp_servers={' + ','.join(table) + '}']
    flags += ['-c', 'features.hooks=false',
              '-c', 'check_for_update_on_startup=false', '-c', 'features.in_app_updates=false',
              '-c', 'forced_login_method="chatgpt"']
    try:
        effective = subprocess.run([str(binary), *flags, 'mcp', 'list', '--json'], cwd=cwd,
                                   env=env, capture_output=True, text=True, timeout=30, check=True)
        inventory = json.loads(effective.stdout)
        if not isinstance(inventory, list) or len({s['name'] for s in inventory}) != len(inventory):
            raise ValueError('Invalid effective MCP inventory')
        enabled = {s['name']: s for s in inventory if s.get('enabled', True)}
        if enabled.keys() != (approved or {}).keys():
            raise ValueError('Unexpected effective MCP servers')
        for name, server in (approved or {}).items():
            transport = enabled[name]['transport']
            if (transport.get('type') != 'stdio' or transport.get('command') != server['command'] or
                    transport.get('args', []) != server['args'] or any(transport.get(key) for key in ('env', 'env_vars', 'cwd'))):
                raise ValueError('Unexpected effective MCP transport')
    except (subprocess.SubprocessError, ValueError, AttributeError, KeyError, TypeError) as error:
        raise RuntimeError('Cannot verify Codex MCP isolation; agent was not started') from error
    return flags, [name for name in names if name not in (approved or {})]


def guest_servers(servers):
    validated = {}
    for name, server in servers.items():
        path = Path(server['command'])
        target = path.resolve(strict=True)
        if not target.is_file() or not os.access(target, os.X_OK):
            raise RuntimeError(f'MCP entry {name} requires a guest executable')
        # Permit system-owned interpreter aliases. The launch uses the checked
        # canonical executable, so a later symlink replacement cannot retarget it.
        for component in {path, *path.parents, target, *target.parents}:
            info = component.lstat()
            if info.st_uid != 0 or (not stat.S_ISLNK(info.st_mode) and info.st_mode & 0o022):
                raise RuntimeError(f'MCP entry {name} executable is outside the owned guest toolchain')
        validated[name] = {'command': str(target), 'args': server['args']}
    return validated


def prepare(agent, channel, directory, project=None, worktree=None, air=None, scope=None, issue=None):
    if project is not None:
        controller = Path(__file__).with_name('diakonos-env.py')
        response = subprocess.run([sys.executable, '-I', str(controller), 'instructions', str(project)],
                                  capture_output=True, text=True, check=False)
        if response.returncode:
            raise RuntimeError(response.stderr.strip() or 'Cannot load project instructions')
        selection = json.loads(response.stdout)
        if selection['state'] != 'unmanaged':
            if selection['state'] != 'running':
                raise RuntimeError('Start the managed environment before launching an agent')
            return prepare_in_environment(agent, channel, directory, project, worktree, controller, selection, air, scope, issue)
    if air:
        raise RuntimeError("Air terminal requires an enrolled environment")
    version = json.loads(Path(__file__).with_name('toolchain.json').read_text())['directory']
    if not isinstance(version, str) or Path(version).name != version or version in ('.', '..'):
        raise RuntimeError('Invalid toolchain manifest')
    binary = (ROOT / 'agents' / version).resolve(strict=True) / 'bin' / agent
    if not binary.is_file():
        raise RuntimeError(f'Install the {channel} agent toolchain first')
    neutral = ROOT / 'agents/neutral'
    neutral.mkdir(exist_ok=True)
    helper = ['/bin/sh', str(Path(__file__).with_name('diakonos-hook.sh')),
              event_key(project) if project is not None else directory.name, agent, channel]
    if scope is not None:
        helper.append(scope)
    instructions = Path(__file__).with_name('agent-instructions.md').read_text()
    return render_launch(agent, channel, directory, project, worktree, binary, neutral, helper, instructions,
                         scope=scope, issue=issue, scope_session=(scope is not None and air is None))


def render_launch(agent, channel, directory, project, worktree, binary, neutral, helper, instructions,
                  instruction_revision=None, mcp_servers=None, managed_channel=False, scope=None, issue=None,
                  resume_session=False, scope_session=True):
    instructions += f'\nThis product channel is {channel}. Build command: diakonos-build --channel {channel} <command>.\n'
    # Render visible product-owned files; never put settings or credentials in the repository.
    if instruction_revision:
        instructions += ('\nFor a shared scope, use diakonos-collab read <scope> for your assignment and corrections. '
                         'Use wait <scope> --after <last-id> when you need another agent, and message for updates. '
                         'When asked to link this conversation to an issue, run diakonos-collab join ISSUE. '
                         'For a linked cross-review, the author commits and publishes diakonos-ready. '
                         'The coordinator requests review. The reviewer reads the named commit and issue criteria, '
                         'acknowledges criteria, then records diakonos-collab verdict SCOPE REQUEST_ID approve|reject "reason". '
                         'Use review <scope> <recipient> <summary> for an informal handoff. '
                         'Read attached conversation pages with transcript <scope> <review-event-id>. '
                         'Review and acceptance of a review do not publish READY.\n')
        if scope is not None:
            instructions += ('\nThis issue has one writer at a time; the other agent reviews. ')
            if agent == 'codex':
                instructions += 'When the user sends you a message, first run diakonos-collab catch-up. '
            instructions += ('It prints nothing when you are up to date. If the user asks you to work on the issue and '
                             'you are not its writer, run diakonos-collab take first and check the code you take over. '
                             'If take names inherited work, check it and run the accept command it prints. A question does not need take. When a turn of yours moved the issue, commit, then run '
                             'diakonos-collab note "what is done; what is left", in a few short sentences.\n')
        mcp_servers = guest_servers(mcp_servers or {})
        browser_client = Path('/usr/local/bin/diakonos-build')
        if channel == 'dev' and browser_client.is_file():
            probe = subprocess.run([str(browser_client), '--browser-mcp-version'], capture_output=True,
                                   text=True, timeout=5)
            if probe.returncode == 0 and probe.stdout.strip() == '1':
                if 'diakonos-browser' in mcp_servers:
                    raise ValueError('The diakonos-browser MCP name is reserved')
                mcp_servers.update(guest_servers({
                    'diakonos-browser': {'command': str(browser_client), 'args': ['browser-mcp']},
                }))
        youtrack_socket = Path.home() / (f'.diakonos-youtrack-{scope}.sock' if scope else '.diakonos-youtrack.sock')
        if channel == 'dev' and (scope is not None or youtrack_socket.is_socket()):
            if 'youtrack' in mcp_servers:
                raise ValueError('Project has two YouTrack MCP definitions')
            mcp_servers['youtrack'] = {'command':'/usr/bin/python3','args':[
                '-I',str(Path(__file__).resolve().with_name('diakonos-collab')),'youtrack-mcp']}
    (directory / 'agent-instructions.md').write_text(instructions)
    if agent == 'codex':
        inventory_env = dict(os.environ)
        if instruction_revision:
            inventory_env['CODEX_HOME'] = str(Path.home() / '.codex')
        else:
            inventory_env.pop('CODEX_HOME', None)
        if instruction_revision:
            flags, names = codex_overrides(binary, worktree, inventory_env, mcp_servers or {})
        else:
            flags, names = codex_overrides(binary, neutral, inventory_env)
        if instruction_revision:
            flags += ['-c', 'features.memories=false', '-c', 'features.external_agent_memory_import=false']
        finished = [*helper, 'notify']
        if scope is not None and instruction_revision:
            # Codex appends its payload to notify; "$@" keeps it away from both commands.
            finished = ['/bin/sh', '-c', shlex.join([*helper, 'notify']) + '; ' + shlex.join(idle_hook(worktree, agent)),
                        'diakonos-hook']
        flags += ['-c', 'notify=' + json.dumps(fail_open_hook(finished)),
                  '-c', 'developer_instructions=' + json.dumps(instructions)]
        policy = {'mcp_disabled': names, 'hooks': False}
    else:
        preferences = {}
        for source in (() if instruction_revision else (Path.home() / '.claude.json', Path.home() / '.claude/settings.json')):
            if source.is_file():
                try:
                    settings = json.loads(source.read_text())
                except ValueError as error:
                    raise RuntimeError('Cannot read Claude preferences') from error
                preferences.update({k: settings[k] for k in ('model', 'theme') if isinstance(settings.get(k), str)})
        owned_settings = directory
        if LAUNCH_SETTINGS['permissions'] == 'full':
            preferences['skipDangerousModePermissionPrompt'] = True
        preferences['hooks'] = {
            event: [{'hooks': [{'type': 'command', 'command': shlex.join(fail_open_hook([*helper, event]))}]}]
            for event in ('UserPromptSubmit', 'PreToolUse', 'PostToolUse', 'PermissionRequest',
                          'Stop', 'StopFailure', 'SessionStart', 'SessionEnd')
        }
        preferences['hooks']['Notification'] = [
            {'matcher': subtype, 'hooks': [{'type': 'command', 'command': shlex.join(
                fail_open_hook([*helper, 'Notification.' + subtype]))}]}
            for subtype in ('permission_prompt', 'idle_prompt', 'elicitation_dialog')]
        if scope is not None and instruction_revision:
            for event in ('Stop', 'StopFailure', 'SessionEnd'):
                preferences['hooks'][event][0]['hooks'].append(
                    {'type': 'command', 'timeout': 10, 'command': shlex.join(idle_hook(worktree, agent))})
            # Standard output of this hook becomes context for the prompt; failures stay silent.
            preferences['hooks']['UserPromptSubmit'][0]['hooks'].append({
                'type': 'command', 'timeout': 10, 'command': shlex.join([
                    '/bin/sh', '-c', 'cd "$1" 2>/dev/null || exit 0; shift; "$@" 2>/dev/null; exit 0',
                    'diakonos-hook', str(worktree), '/usr/bin/python3', '-I',
                    str(Path(__file__).resolve().with_name('diakonos-collab')), 'catch-up'])})
        if managed_channel:
            # One launch can switch native conversations without restarting its MCP child.
            for stale in owned_settings.glob('channel-*.sqlite'):
                stale.unlink(missing_ok=True)
            identity_file = owned_settings / ('channel-' + uuid.uuid4().hex + '.sqlite')
            collab = str(Path(__file__).resolve().with_name('diakonos-collab'))
            for event in ('SessionStart', 'SessionEnd', 'UserPromptSubmit'):
                record = ['/usr/bin/python3', '-I', collab, 'channel-session', str(identity_file), event]
                preferences['hooks'][event][0]['hooks'].append(
                    {'type':'command','command':shlex.join(fail_open_hook(record))})
        settings = owned_settings / 'claude-settings.json'
        write_json(settings, preferences)
        if managed_channel:
            mcp_servers = dict(mcp_servers or {})
            if 'diakonos' in mcp_servers:
                raise ValueError('The diakonos channel name is reserved')
            mcp_servers['diakonos'] = {'command':'/usr/bin/python3','args':[
                '-I',collab,'channel',str(identity_file)]}
        mcp = owned_settings / 'claude-mcp.json'
        write_json(mcp, {'mcpServers': mcp_servers or {}})
        if instruction_revision and json.loads(mcp.read_text()) != {'mcpServers': mcp_servers}:
            raise RuntimeError('Cannot verify the generated Claude MCP configuration')
        flags = ['--setting-sources', 'project,local', '--strict-mcp-config',
                 '--mcp-config', str(mcp), '--settings', str(settings),
                 '--append-system-prompt', instructions]
        if managed_channel:
            flags += ['--dangerously-load-development-channels', 'server:diakonos']
        if scope is not None and scope_session:
            session_file = directory / 'claude-session.json'
            if resume_session or session_file.exists():
                flags += ['--resume', scope]
            else:
                flags += ['--session-id', scope]
                if issue:
                    flags += ['diakonos-collab join ' + issue]
        policy = {'mcp': sorted(mcp_servers or {}), 'user_hooks': False, 'setting_sources': 'project,local'}
    permissions = LAUNCH_SETTINGS['permissions']
    command = [str(binary), *permission_flags(agent, permissions), *flags]
    if instruction_revision is not None:
        policy['mcp_enabled'] = sorted(mcp_servers or {})
        policy['instruction_revision'] = instruction_revision
    policy['permissions'] = permissions
    (directory / f'{agent}-policy.json').write_text(json.dumps(policy, indent=2) + '\n')
    file = directory / f'{agent}-launch.json'
    file.write_text(json.dumps({'command': command, 'guest': instruction_revision is not None, 'agent': agent, 'channel': channel,
                                'project': str(project) if project is not None else None,
                                'worktree': str(worktree) if worktree is not None else None,
                                'scope': scope, 'issue': issue}) + '\n')
    file.chmod(0o600)
    return file


# Only product-owned files enter the guest. Everything returned by this process
# is guest-controlled and can only be used as an argument to a guest command.
GUEST_PREPARE = """
import json, os, sys
from pathlib import Path
bundle = json.load(sys.stdin)
runtime = Path.home()/'.local/share/diakonos/runtime'/bundle['build']
runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
for name, content in bundle['files'].items():
    target = runtime/name
    temp = target.with_suffix('.tmp.' + str(os.getpid()))
    temp.write_text(content)
    os.chmod(temp, 0o700)
    os.replace(temp, target)
os.execv(sys.executable, [sys.executable, '-I', str(runtime/'diakonos-agent.py'), '_prepare-guest',
                          json.dumps(bundle['selection'])])
"""


def prepare_in_environment(agent, channel, directory, project, worktree, controller, selection, air=None, scope=None, issue=None):
    subprocess.run([sys.executable, '-I', str(controller), 'event-bridge', str(project), channel],
                   check=True, stdout=subprocess.DEVNULL, timeout=95)
    module = Path(__file__).resolve()
    files = {name: module.with_name(name).read_text() for name in ('diakonos-agent.py', 'diakonos-login.py', 'diakonos-hook.sh', 'diakonos-scope.py')}
    files['diakonos-collab'] = module.with_name('diakonos-collab.py').read_text()
    files['diakonos-ready'] = module.with_name('diakonos-ready.py').read_text()
    build = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()
    token = uuid.uuid4().hex
    bundle = {'files': files, 'build': build, 'selection': {
        'launch_token': token, 'air': air,
        'agent': agent, 'channel': channel, 'key': directory.name, 'project': str(project),
        'scope': scope, 'issue': issue, 'event_key': event_key(project),
        'scope_session': scope is not None and (air is None or air.get('scope_bootstrap', False)),
        'resume_session': (directory/'claude-session.json').exists(),
        'subscription': runpy.run_path(str(module.with_name('diakonos-login.py')))['selection'](project),
        'mcp_servers': selection.get('mcp', {}).get('servers', {}),
        'worktree': str(worktree), 'instructions': selection['instructions'], 'revision': selection['revision']}}
    route = [sys.executable, '-I', str(controller), 'exec', str(project), '--cwd', str(worktree), '--']
    result = subprocess.run([*route, '/usr/bin/python3', '-I', '-c', GUEST_PREPARE],
                            input=json.dumps(bundle), capture_output=True, text=True, timeout=95)
    if result.returncode:
        raise RuntimeError('Guest agent preparation failed: ' + result.stderr.strip()[-1200:])
    guest = json.loads(result.stdout)
    file = directory / f'{agent}-launch.json'
    guest_prefix = [*route, '/usr/bin/python3', '-I', guest['controller']]
    write_json(file, {'agent': agent, 'channel': channel, 'project': str(project), 'worktree': str(worktree),
                      'command': [*guest_prefix, '_launch-guest', guest['launch'], token],
                      'guest_stop': [guest['controller'], guest['launch'], token],
                      'environment_config': os.environ.get('DIAKONOS_ENV_CONFIG'),
                      'air_session': air['session'] if air else None, 'scope': scope, 'issue': issue})
    return file


def prepare_guest(selection):
    agent, channel = selection['agent'], selection['channel']
    os.environ.pop('CLAUDE_SECURESTORAGE_CONFIG_DIR', None)
    login = runpy.run_path(str(Path(__file__).with_name('diakonos-login.py')))
    os.environ.update(login['guest_environment'](selection['subscription'], agent))
    native_home = Path.home() / ('.codex' if agent == 'codex' else '.claude')
    native_home.mkdir(mode=0o700, exist_ok=True)
    directory = native_home/'diakonos'/channel/selection['key']
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    neutral = Path.home()/'.local/share/diakonos/neutral'
    neutral.mkdir(exist_ok=True)
    binary = Path('/opt/diakonos/agents/bin') / agent
    if not os.access(binary, os.X_OK):
        raise RuntimeError(f'Missing owned guest CLI: {binary}')
    helper = ['/bin/sh', str(Path(__file__).with_name('diakonos-hook.sh')),
              selection.get('event_key', event_key(selection['project'])), agent, channel]
    if selection.get('scope') is not None:
        helper.append(selection['scope'])
    file = render_launch(agent, channel, directory, selection['project'], selection['worktree'], binary,
                         neutral, helper, selection['instructions'], selection['revision'], selection.get('mcp_servers', {}),
                         managed_channel=(agent == 'claude' and channel == 'dev' and bool(selection.get('air'))),
                         scope=selection.get('scope'), issue=selection.get('issue'),
                         resume_session=selection.get('resume_session', False),
                         scope_session=selection.get('scope_session', False))
    launch = json.loads(file.read_text())
    if selection.get('air'):
        launch['command'].extend(selection['air']['arguments'])
        launch['air_session'] = selection['air']['session']
    launch['subscription'] = selection['subscription']
    launch['launch_token'] = selection['launch_token']
    write_json(file, launch)
    print(json.dumps({'controller': str(Path(__file__).resolve()), 'launch': str(file)}))


@contextmanager
def agent_lock(project, agent, scope=None):
    locks = Path.home() / '.cache/Diakonos/agent-start-locks'
    locks.mkdir(parents=True, exist_ok=True, mode=0o700)
    identity_bytes = os.fsencode(project) if scope is None else os.fsencode(project) + b'\0' + scope.encode()
    with (locks / (hashlib.sha256(identity_bytes).hexdigest()[:16] + '-' + agent)).open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def codex_server(worktree, channel, directory):
    endpoint = f'/tmp/diakonos-air-{directory.name}-{channel}.sock'
    return {'session': 'air-app-server:' + str(worktree),
            'arguments': ['-c', 'forced_login_method="chatgpt"', 'app-server', '--listen', 'unix://' + endpoint]}


def start(project, channel, agent, worktree=None, scope=None, issue=None):
    if scope is not None:
        scope = scope_api()['canonical_scope'](scope)
    if issue is not None and (not isinstance(issue, str) or not issue or any(c in issue for c in '\0\r\n')):
        raise RuntimeError('Issue must be a non-empty single-line identifier')
    project, unit, directory = identity(project, channel, agent, scope)
    if worktree is None:
        if scope is None and issue is None:
            return start_locked(project, channel, agent)
        return start_locked(project, channel, agent, scope=scope, issue=issue)
    cwd = Path(worktree).resolve(strict=True)
    if cwd != scoped_worktree(project, agent, scope):
        raise RuntimeError('Agent working directory must be its prepared project worktree')
    with agent_lock(project, agent, scope):
        other = 'stable' if channel == 'dev' else 'dev'
        if busy(identity(project, other, agent, scope)[1]):
            raise RuntimeError(f'{agent} is already running for this worktree in {other}; left untouched')
        air = None
        if scope is not None:
            air = (codex_server(cwd, channel, directory) if agent == 'codex'
                   else {'session': scope, 'arguments': [], 'scope_bootstrap': True})
        file = directory / 'codex-launch.json'
        if air is None and agent == 'codex' and file.exists():
            previous = json.loads(file.read_text())
            server = codex_server(cwd, channel, directory)
            if previous.get('air_session') == server['session']:
                air = server
        if active(unit):
            current = subprocess.check_output(['systemctl', '--user', 'show', unit,
                                               '--property=WorkingDirectory', '--value'], text=True).strip()
            if current != str(cwd):
                raise RuntimeError('Running agent uses another directory; stop it explicitly before starting in a worktree')
            if scope is not None and issue is not None:
                bound = directory / 'issue.json'
                if not bound.is_file() or json.loads(bound.read_text()).get('issue') != issue:
                    raise RuntimeError('Running issue scope is not bound to the requested issue')
        else:
            if scope is None and issue is None:
                start_locked(project, channel, agent, cwd, air)
            else:
                start_locked(project, channel, agent, cwd, air, scope, issue)
        if air and agent == 'codex':
            endpoint = next((arg for arg in air['arguments'] if arg.startswith('unix://')), '')
            print(f'air-app-server {air["session"]} {endpoint}')


def accept_managed_channel(dtach, endpoint):
    """Handle the Claude 2.1.322 startup selector before handing the PTY to Air."""
    pid, master = pty.fork()
    if pid == 0:
        try:
            fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack('HHHH', 40, 140, 0, 0))
            os.execv(dtach, [str(dtach), '-a', str(endpoint), '-r', 'winch', '-z'])
        finally:
            os._exit(127)
    output = b''
    try:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if not select.select([master], [], [], max(0, deadline-time.monotonic()))[0]:
                break
            chunk = os.read(master, 8192)
            if not chunk:
                break
            output = (output + chunk)[-65536:]
            plain = re.sub(rb'\x1b\[[0-?]*[ -/]*[@-~]', b'', output).decode(errors='replace')
            text = ''.join(plain.split())
            if ('WARNING:Loadingdevelopmentchannels' in text
                    and 'Channels:server:diakonos❯1.Iamusingthisforlocaldevelopment2.Exit' in text):
                os.write(master, b'\r')
                # dtach forwards input asynchronously. Wait for the selector to redraw
                # before detaching this temporary client.
                if not select.select([master], [], [], 3)[0] or not os.read(master, 8192):
                    raise RuntimeError('Managed Claude channel confirmation did not redraw')
                return
        raise RuntimeError('Managed Claude channel confirmation was not recognized')
    finally:
        os.close(master)
        try:
            os.kill(pid, signal.SIGHUP)
        except ProcessLookupError:
            pass
        os.waitpid(pid, 0)


def start_locked(project, channel, agent, cwd=None, air=None, scope=None, issue=None):
    project, unit, directory = identity(project, channel, agent, scope)
    if active(unit):
        return
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    record = directory / 'project.json'
    if record.exists() and json.loads(record.read_text())['project'] != str(project):
        raise RuntimeError('Project identity collision')
    issue_file = directory / 'issue.json'
    if scope is not None and issue_file.exists():
        previous_issue = json.loads(issue_file.read_text()).get('issue')
        if issue and previous_issue != issue:
            raise RuntimeError('Issue scope is already bound to another issue')
        issue = previous_issue
    elif scope is not None and issue:
        if agent == 'claude' and (directory/'claude-session.json').exists():
            raise RuntimeError('Claude issue session is already bound without an issue key')
        write_json(issue_file, {'scope': scope, 'issue': issue})
    record.write_text(json.dumps({'project': str(project), 'channel': channel, 'scope': scope}) + '\n')
    launch = prepare(agent, channel, directory, project, cwd or project, air, scope, issue)
    socket = directory / f'{agent}.sock'
    # Only a stopped unit's stale socket can be replaced.
    socket.unlink(missing_ok=True)
    dtach = ROOT / 'tools/dtach-0.9/bin/dtach'
    subprocess.run(['systemd-run', '--user', '--quiet', '--collect', '--service-type=exec',
                    '--unit=' + unit, '--slice=diakonos.slice',
                    '--property=MemoryMax=4G', '--property=MemorySwapMax=0',
                    '--property=OOMPolicy=continue', '--property=OOMScoreAdjust=250', '--property=Restart=no',
                    '--property=UMask=0077', '--working-directory=' + str(cwd or project),
                    str(dtach), '-N', str(socket), '-z', sys.executable,
                    str(Path(__file__).resolve()), '_exec', str(launch)], check=True)
    for _ in range(100):
        if socket.exists() and active(unit):
            if air and agent == 'claude' and channel == 'dev' and json.loads(launch.read_text()).get('guest_stop'):
                try:
                    accept_managed_channel(dtach, socket)
                except (OSError, RuntimeError):
                    stop(project, channel, agent, scope)
                    raise
            # Air may run its own conversation; only the scope's own can be resumed later.
            if scope is not None and agent == 'claude' and (
                    not air or air.get('scope_bootstrap') or air.get('session') == scope):
                write_json(directory/'claude-session.json', {'session': scope, 'issue': issue})
            return
        time.sleep(.05)
    raise RuntimeError(f'{unit} did not create an attach socket; inspect its user journal')


def guest_manager_env():
    runtime = f'/run/user/{os.getuid()}'
    env = {k: v for k, v in os.environ.items() if not k.startswith(('SYSTEMD_', 'DBUS_'))}
    env.update(XDG_RUNTIME_DIR=runtime, DBUS_SESSION_BUS_ADDRESS=f'unix:path={runtime}/bus')
    return env


def scope_name(launch):
    agent, channel = launch['agent'], launch['channel']
    if agent not in AGENTS or channel not in ('stable', 'dev'):
        raise RuntimeError('Invalid guest agent identity')
    scope = launch.get('scope')
    identity_bytes = os.fsencode(launch['project']) if scope is None else os.fsencode(launch['project']) + b'\0' + scope_api()['canonical_scope'](scope).encode()
    key = hashlib.sha256(identity_bytes).hexdigest()[:16]
    return f'diakonos-agent-{channel}-{key}-{agent}.scope'


def guest_scope(action, file, token):
    if Path('/run/systemd/container').read_text().strip() != 'lxc':
        raise RuntimeError('A managed guest is required')
    launch = json.loads(Path(file).read_text())
    if (not launch.get('guest') or not re.fullmatch('[0-9a-f]{32}', token) or launch.get('launch_token') != token
            or action != '_stop-guest' and launch.get('stopped')):
        raise RuntimeError('Guest launch has been superseded or stopped')
    unit = scope_name(launch)
    env = guest_manager_env()
    if action == '_stop-guest':
        # Invalidate pending dispatch before checking the scope. A delayed launch
        # then fails its second token check even if the scope did not yet exist.
        launch['stopped'] = True
        write_json(Path(file), launch)
        ctl = ['/usr/bin/systemctl', '--user']
        state = subprocess.check_output([*ctl, 'show', '-p', 'LoadState', '--value', unit], env=env, text=True)
        if state.strip() != 'not-found':
            subprocess.run([*ctl, 'stop', unit], env=env, check=True)
    elif action == '_launch-guest':
        runner = '/usr/bin/systemd-run'
        description = 'Diakonos guest agent ' + token
        command = [runner, '--user', '--scope', '--quiet', '--collect', '--slice=diakonos.slice',
                   '--unit=' + unit, '--description=' + description, '--property=MemoryMax=4G',
                   '--property=MemorySwapMax=0', '--property=OOMPolicy=continue', '--', '/usr/bin/python3',
                   '-I', str(Path(__file__).resolve()), '_scoped-guest', file, token]
        # Keep terminal descriptors and foreground process group intact. On normal
        # CLI exit, also clean up descendants that outlived their native parent.
        proc = subprocess.Popen(command, env=env)
        while proc.poll() is None:
            try:
                proc.wait()
            except KeyboardInterrupt:
                continue  # The foreground TUI receives Ctrl-C in the same group.
        ctl = ['/usr/bin/systemctl', '--user']
        owner = subprocess.check_output([*ctl, 'show', '-p', 'Description', '--value', unit], env=env, text=True)
        if owner.strip() == description:
            subprocess.run([*ctl, 'stop', unit], env=env, check=True)
        raise SystemExit(proc.returncode if proc.returncode >= 0 else 128 - proc.returncode)
    elif action == '_scoped-guest':
        uid = os.getuid()
        group = f'/user.slice/user-{uid}.slice/user@{uid}.service/diakonos.slice/{unit}'
        if f'0::{group}' not in Path('/proc/self/cgroup').read_text().splitlines():
            raise RuntimeError('Native agent is outside its guest scope')
        actual = Path('/sys/fs/cgroup') / group.lstrip('/')
        if ((actual / 'memory.max').read_text().strip() != str(4 * 1024**3)
                or (actual / 'memory.swap.max').read_text().strip() != '0'):
            raise RuntimeError('Native agent guest memory or swap limit was not applied')
        # A scope adopts the caller and cannot set per-process execution options.
        # Apply the positive adjustment before starting the native CLI and children.
        Path('/proc/self/oom_score_adj').write_text('250')
        execute(file, scoped=True)


def stop(project, channel, agent, scope=None):
    if scope is not None:
        scope = scope_api()['canonical_scope'](scope)
    project, unit, directory = identity(project, channel, agent, scope)
    file = directory / f'{agent}-launch.json'
    launch = json.loads(file.read_text()) if file.exists() else {}
    if not launch.get('guest_stop'):
        subprocess.run(['systemctl', '--user', 'stop', unit], check=True)
        return
    controller = str(Path(__file__).with_name('diakonos-env.py'))
    env = dict(os.environ)
    if launch.get('environment_config'):
        env['DIAKONOS_ENV_CONFIG'] = launch['environment_config']
    base = [sys.executable, '-I', controller]
    status = json.loads(subprocess.check_output([*base, 'status', str(project)], env=env, text=True))
    if status['state'] == 'running':
        guest, target, token = launch['guest_stop']
        subprocess.run([*base, 'exec', str(project), '--', '/usr/bin/python3', '-I', guest,
                        '_stop-guest', target, token], env=env, check=True)
    # The guest can close its PTY as a result of stopping the scope; in that
    # case dtach's transient host unit has already exited and been collected.
    if busy(unit):
        result = subprocess.run(['systemctl', '--user', 'stop', unit])
        if result.returncode and busy(unit):
            result.check_returncode()

    if agent == 'codex' and launch.get('air_session') == 'air-app-server:' + str(scoped_worktree(project, agent, scope)):
        launch['explicit_stop'] = True
        write_json(file, launch)


def execute(file, scoped=False):
    launch = json.loads(Path(file).read_text())
    if launch.get('guest') and not scoped:
        raise RuntimeError('Guest agent requires its resource scope')
    command = launch['command']
    # Child agents inherit only desktop and locale settings. Set provider state below.
    inherited = {
        'HOME', 'USER', 'LOGNAME', 'SHELL', 'PATH', 'LANG', 'TMPDIR', 'DISPLAY',
        'WAYLAND_DISPLAY', 'DBUS_SESSION_BUS_ADDRESS', 'SSH_AUTH_SOCK', 'XAUTHORITY',
        'TZ', 'DIAKONOS_ENV_CONFIG', 'SSL_CERT_FILE', 'SSL_CERT_DIR', 'NO_PROXY',
        'HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'http_proxy', 'https_proxy', 'no_proxy',
    }
    env = {k: v for k, v in os.environ.items() if k in inherited or k.startswith(('LC_', 'XDG_'))}
    if launch.get('agent') in AGENTS and launch.get('project') and launch.get('worktree'):
        env.update(DIAKONOS_AGENT=launch['agent'], DIAKONOS_PROJECT=launch['project'],
                   DIAKONOS_CHANNEL=launch['channel'], DIAKONOS_WORKTREE=launch['worktree'])
    if launch.get('environment_config'):
        env['DIAKONOS_ENV_CONFIG'] = launch['environment_config']
    if launch.get('guest'):
        env.pop('CLAUDE_SECURESTORAGE_CONFIG_DIR', None)
        login = runpy.run_path(str(Path(__file__).with_name('diakonos-login.py')))
        env.update(login['guest_environment'](launch.get('subscription', False), launch['agent']))
        key = hashlib.sha256(os.fsencode(launch['project'])).hexdigest()[:16]
        env['DIAKONOS_GUEST_PENDING'] = f"/run/diakonos-events/{launch['channel']}/{key}/pending"
        env['CLAUDE_CODE_DISABLE_AUTO_MEMORY'] = '1'
        env['CODEX_HOME'] = str(Path.home()/'.codex')
        env['CLAUDE_CONFIG_DIR'] = str(Path.home()/'.claude')
    env.update(TERM='xterm-256color', COLORTERM='truecolor', DISABLE_AUTOUPDATER='1')
    search = [str(Path(command[0]).parent), str(Path.home() / '.local/bin'), env.get('PATH', '/usr/bin:/bin')]
    if launch.get('guest'):
        search.insert(0, str(Path(__file__).resolve().parent))
    env['PATH'] = os.pathsep.join(search)
    os.execve(command[0], command, env)


def attach(dtach, path):
    # dtach 0.9's Linux protocol: type, length, native struct winsize (four ushorts).
    # Resize both dimensions before attaching (Claude ignores height-only changes);
    # dtach then restores the actual size while already
    # receiving output. This forces same-size redraw without typing into the TUI.
    size = fcntl.ioctl(0, termios.TIOCGWINSZ, bytes(8))
    rows, columns, xpixels, ypixels = struct.unpack('HHHH', size)
    if not rows or not columns:
        raise RuntimeError('Attach requires a terminal with a nonzero size')
    small = struct.pack('HHHH', rows - 1 if rows > 1 else 2,
                        columns - 1 if columns > 1 else 2, xpixels, ypixels)
    def resize(value):
        with socket.socket(socket.AF_UNIX) as client:
            client.connect(str(path))
            client.sendall(bytes([3, 0]) + value)  # MSG_WINCH; never MSG_PUSH.
    resize(small)
    time.sleep(.05)
    # Both pinned TUIs enable bracketed paste. dtach replays their screen by resize,
    # but not that terminal mode; tell the new terminal view, without sending TUI input.
    os.write(1, b'\x1b[?2004h')
    try:
        os.execv(dtach, [dtach, '-a', str(path), '-r', 'winch', '-z'])
    except OSError:
        resize(size)
        raise


def main():
    if len(sys.argv) == 4 and sys.argv[1] in ('_launch-guest', '_scoped-guest', '_stop-guest'):
        guest_scope(*sys.argv[1:])
        return
    if len(sys.argv) == 3 and sys.argv[1] == '_prepare-guest':
        prepare_guest(json.loads(sys.argv[2]))
        return
    if len(sys.argv) == 3 and sys.argv[1] == '_exec':
        execute(sys.argv[2])
        return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['start', 'stop', 'list', 'attach'])
    parser.add_argument('project')
    parser.add_argument('agent', nargs='?', choices=AGENTS)
    parser.add_argument('--channel', choices=['stable', 'dev'], default='stable')
    parser.add_argument('--worktree', help='Native Git-prepared working directory; required for start')
    parser.add_argument('--scope', help='Canonical issue-scope UUID')
    parser.add_argument('--issue', help='Issue key to bind and join on first scoped Claude launch')
    args = parser.parse_args()
    if args.command != 'list' and args.agent is None:
        parser.error('agent is required')
    if args.command == 'list':
        for agent in AGENTS:
            if active(identity(args.project, args.channel, agent, args.scope)[1]):
                print(agent)
    elif args.command == 'start':
        if args.worktree is None:
            parser.error('Start through Diakonos to prepare its worktree first')
        start(args.project, args.channel, args.agent, args.worktree, args.scope, args.issue)
    else:
        _, unit, directory = identity(args.project, args.channel, args.agent, args.scope)
        if args.command == 'stop':
            with agent_lock(Path(args.project).resolve(strict=True), args.agent,
                            scope_api()['canonical_scope'](args.scope) if args.scope else None):
                stop(args.project, args.channel, args.agent, args.scope)
        else:
            if not active(unit):
                raise RuntimeError('Agent is not running; start it explicitly in Diakonos')
            dtach = str(ROOT / 'tools/dtach-0.9/bin/dtach')
            attach(dtach, directory / f'{args.agent}.sock')


if __name__ == '__main__':
    try:
        main()
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        raise SystemExit(f'Diakonos agent: {error}')
