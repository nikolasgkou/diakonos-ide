"""Fail-closed policy, detached process limits, and real pinned Codex deny-list."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('agent_runtime', Path(__file__).resolve().parents[1] / 'src/runtime/diakonos-agent.py')
runtime = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runtime)


class AgentTest(unittest.TestCase):
    def test_stop_records_intent_only_for_the_managed_codex_server(self):
        project = self.home
        worktree = project / '.worktrees/codex'
        with patch.object(runtime.Path, 'home', return_value=self.home):
            directory = runtime.identity(project, 'dev', 'codex')[2]
            file = directory/'codex-launch.json'
            for session in ('air-app-server:' + str(worktree), None):
                runtime.write_json(file, {'air_session':session, 'guest_stop':['helper', 'file', 'token']})
                with patch.object(runtime.subprocess, 'check_output', return_value='{"state":"running"}'), \
                     patch.object(runtime.subprocess, 'run'), patch.object(runtime, 'busy', return_value=False):
                    runtime.stop(project, 'dev', 'codex')
                self.assertEqual(json.loads(file.read_text()).get('explicit_stop', False), bool(session))

    def test_explicit_start_preserves_codex_server_only_for_matching_worktree(self):
        project = self.home / 'project'
        cwd = project / '.worktrees/codex'
        cwd.mkdir(parents=True)
        with patch.object(runtime.Path, 'home', return_value=self.home):
            directory = runtime.identity(project, 'dev', 'codex')[2]
            directory.mkdir(parents=True)
            server = runtime.codex_server(cwd, 'dev', directory)
            for session, expected in ((server['session'], server), ('another', None), (None, None)):
                runtime.write_json(directory/'codex-launch.json', {'air_session':session, 'explicit_stop':True})
                with patch.object(runtime, 'active', return_value=False), patch.object(runtime, 'busy', return_value=False), \
                     patch.object(runtime, 'start_locked') as launch, patch('builtins.print') as output:
                    runtime.start(project, 'dev', 'codex', cwd)
                    launch.assert_called_once_with(project, 'dev', 'codex', cwd, expected)
                    self.assertEqual(output.called, expected is not None)

    def test_hook_wrapper_is_silent_and_zero_for_missing_unwritable_and_crashed_producer(self):
        helper = Path(runtime.__file__).with_name('diakonos-hook.sh')
        (self.home / 'unwritable-runtime').write_text('not a directory')
        commands = [
            [sys.executable, str(self.home / 'missing-helper.py')],
            ['/bin/sh', str(helper), '0123456789abcdef', 'claude', 'dev', 'UserPromptSubmit'],
            [sys.executable, '-c', 'import os,signal; os.kill(os.getpid(),signal.SIGKILL)'],
        ]
        for command in commands:
            # Execute the exact Claude settings command string, including its outer shell.
            import shlex
            result = subprocess.run(['/bin/sh', '-c', shlex.join(runtime.fail_open_hook(command))],
                                    input='{}', text=True, capture_output=True, timeout=1,
                                    env=dict(os.environ, DIAKONOS_STATE_HOME=str(self.home / 'unwritable-runtime')))
            self.assertEqual((result.returncode, result.stdout, result.stderr), (0, '', ''))
        # Codex appends native JSON as a positional argument; it must remain one literal argument.
        destination = self.home / 'notify-payload.json'
        payload = '{"type":"agent-turn-complete","text":"literal $HOME and quotes"}'
        script = 'import pathlib,sys; pathlib.Path(sys.argv[1]).write_text(sys.argv[2])'
        result = subprocess.run([*runtime.fail_open_hook([sys.executable, '-c', script, str(destination)]), payload],
                                capture_output=True, text=True, timeout=1)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, '', ''))
        self.assertEqual(destination.read_text(), payload)

    def test_owned_launch_flags_wire_hooks_and_notify_without_global_writes(self):
        root = self.home / 'install'
        version = json.loads(Path(runtime.__file__).with_name('toolchain.json').read_text())['directory']
        binaries = root / 'agents' / version / 'bin'
        binaries.mkdir(parents=True)
        directory = self.home / '0123456789abcdef'
        directory.mkdir()
        for agent in ('claude', 'codex'):
            (binaries / agent).touch()
            with patch.object(runtime, 'ROOT', root), patch.object(runtime.Path, 'home', return_value=self.home), \
                 patch.object(runtime, 'codex_overrides', return_value=(['-c', 'features.hooks=false'], [])):
                file = runtime.prepare(agent, 'dev', directory)
            command = json.loads(file.read_text())['command']
            self.assertNotIn('--bare', command)
            policy = json.loads((directory / f'{agent}-policy.json').read_text())
            self.assertEqual(policy['permissions'], 'full')
            expected = '--dangerously-skip-permissions' if agent == 'claude' else '--dangerously-bypass-approvals-and-sandbox'
            self.assertIn(expected, command)
            self.assertIn('diakonos-build --channel dev', (directory / 'agent-instructions.md').read_text())
            if agent == 'claude':
                settings = json.loads((directory / 'claude-settings.json').read_text())
                self.assertIn('PermissionRequest', settings['hooks'])
                self.assertIn('0123456789abcdef claude dev Stop', settings['hooks']['Stop'][0]['hooks'][0]['command'])
                self.assertIn('--append-system-prompt', command)
            else:
                self.assertIn('features.hooks=false', command)
                notify = json.loads(next(x[len('notify='):] for x in command if x.startswith('notify=')))
                self.assertEqual(notify[-1], 'notify')
                self.assertIn('0123456789abcdef', notify)
        self.assertFalse((self.home / '.claude').exists())
        self.assertFalse((self.home / '.codex').exists())

    def test_unknown_permissions_policy_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, 'Unsupported agent permissions'):
            runtime.permission_flags('codex', 'unknown')

    def test_attach_resizes_without_sending_tui_input(self):
        import socket
        import struct
        address = self.home / 'dtach.sock'
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(str(address))
            server.listen(1)
            with patch.object(runtime.fcntl, 'ioctl', return_value=struct.pack('HHHH', 40, 100, 0, 0)), \
                 patch.object(runtime.time, 'sleep'), \
                 patch.object(runtime.os, 'write') as output, \
                 patch.object(runtime.os, 'execv', side_effect=SystemExit) as execute:
                with self.assertRaises(SystemExit):
                    runtime.attach('/owned/dtach', address)
            with server.accept()[0] as client:
                packet = client.recv(100)
                self.assertEqual(packet, bytes([3, 0]) + struct.pack('HHHH', 39, 99, 0, 0))
                self.assertEqual(client.recv(100), b'')
        self.assertEqual(execute.call_args.args[1],
                         ['/owned/dtach', '-a', str(address), '-r', 'winch', '-z'])
        output.assert_called_once_with(1, b'\x1b[?2004h')

    def setUp(self):
        base = Path.home() / '.local/lib/diakonos-dev/tests'
        base.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=base)
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.project = self.home / 'project'
        self.project.mkdir()

    def test_identity_is_canonical_and_channels_do_not_collide(self):
        alias = self.home / 'alias'
        alias.symlink_to(self.project)
        stable = runtime.identity(self.project, 'stable', 'claude')
        dev = runtime.identity(self.project, 'dev', 'claude')
        self.assertEqual(stable, runtime.identity(alias, 'stable', 'claude'))
        self.assertNotEqual(stable[1:], dev[1:])

    def test_issue_scope_has_distinct_runtime_and_worktree_identity(self):
        scope = '37d6bcd5-90b4-45de-9f38-cfa9ce78c08b'
        project = self.project
        legacy = runtime.identity(project, 'dev', 'claude')
        scoped = runtime.identity(project, 'dev', 'claude', scope)
        other = runtime.identity(project, 'dev', 'claude', '9c5089d8-8525-4e84-9d8d-4c7aad3d5543')
        self.assertNotEqual(legacy[1:], scoped[1:])
        self.assertNotEqual(scoped[1:], other[1:])
        self.assertEqual(runtime.identity(project, 'dev', 'claude', scope.upper()), scoped)
        self.assertEqual(runtime.scoped_worktree(project, 'codex', scope),
                         project/'.worktrees/issues'/scope/'codex')
        self.assertEqual(runtime.scope_api()['agent_branch']('claude', scope),
                         f'agent/issues/{scope}/claude')

    def test_scoped_claude_starts_once_then_resumes_same_session(self):
        scope = '37d6bcd5-90b4-45de-9f38-cfa9ce78c08b'
        directory = self.home/'scope'
        directory.mkdir()
        binary = self.home/'claude'
        binary.touch()
        common = (directory, self.project, self.project, binary, self.home, [], 'instructions')
        first = runtime.render_launch('claude', 'dev', *common, scope=scope, issue='DEMO-9')
        first_command = json.loads(first.read_text())['command']
        self.assertEqual(first_command[first_command.index('--session-id') + 1], scope)
        self.assertIn('diakonos-collab join DEMO-9', first_command)
        runtime.write_json(directory/'claude-session.json', {'session': scope, 'issue': 'DEMO-9'})
        second = runtime.render_launch('claude', 'dev', *common, scope=scope, issue='DEMO-9')
        second_command = json.loads(second.read_text())['command']
        self.assertEqual(second_command[second_command.index('--resume') + 1], scope)
        self.assertNotIn('diakonos-collab join DEMO-9', second_command)

    def test_only_the_scope_conversation_is_recorded_for_resume(self):
        scope = '37d6bcd5-90b4-45de-9f38-cfa9ce78c08b'
        other = {'session': '11111111-2222-4333-8444-555555555555', 'arguments': []}
        for air, recorded in ((other, False), ({**other, 'session': scope}, True),
                              ({'scope_bootstrap': True}, True), (None, True)):
            with self.subTest(air=air), tempfile.TemporaryDirectory() as tmp:
                directory = Path(tmp)
                launch = directory/'launch.json'
                launch.write_text('{}')
                def started(*_args, **_kwargs):
                    (directory/'claude.sock').touch()
                with patch.object(runtime, 'identity', return_value=(self.project, 'unit', directory)), \
                     patch.object(runtime, 'active', side_effect=[False, True]), \
                     patch.object(runtime, 'prepare', return_value=launch), \
                     patch.object(runtime.subprocess, 'run', side_effect=started):
                    runtime.start_locked(self.project, 'dev', 'claude', self.project, air, scope)
                self.assertEqual((directory/'claude-session.json').exists(), recorded)

    def test_scoped_codex_air_server_uses_scoped_worktree_and_endpoint(self):
        scope = '37d6bcd5-90b4-45de-9f38-cfa9ce78c08b'
        directory = runtime.identity(self.project, 'dev', 'codex', scope)[2]
        server = runtime.codex_server(runtime.scoped_worktree(self.project, 'codex', scope), 'dev', directory)
        self.assertEqual(server['session'], 'air-app-server:' + str(self.project/'.worktrees/issues'/scope/'codex'))
        self.assertIn(directory.name, server['arguments'][-1])

    def test_scoped_hook_keeps_project_spool_key_and_appends_scope(self):
        scope = '37d6bcd5-90b4-45de-9f38-cfa9ce78c08b'
        tab = '0123456789abcdef'
        state = self.home/'state'
        helper = Path(runtime.__file__).with_name('diakonos-hook.sh')
        result = subprocess.run(['/bin/sh', str(helper), tab, 'claude', 'dev', scope, 'SessionStart'],
                                env=dict(os.environ, DIAKONOS_STATE_HOME=str(state)),
                                capture_output=True, text=True, timeout=2)
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = list((state/'events/dev'/tab/'pending').glob('*.event'))
        self.assertEqual(len(rows), 1)
        fields = rows[0].read_text().rstrip('\n').split('\t')
        self.assertEqual((fields[0], fields[1], fields[-1]), ('claude', 'SessionStart', scope))

    def test_inventory_failure_is_closed(self):
        with patch.object(runtime.subprocess, 'run', side_effect=subprocess.CalledProcessError(1, 'codex')):
            with self.assertRaisesRegex(RuntimeError, 'not started'):
                runtime.codex_overrides('/bin/false', self.home)

    def test_cannot_start_if_effective_inventory_is_enabled(self):
        response = subprocess.CompletedProcess([], 0, '[{"name":"new","enabled":true}]', '')
        with patch.object(runtime.subprocess, 'run', return_value=response):
            with self.assertRaisesRegex(RuntimeError, 'not started'):
                runtime.codex_overrides('/bin/false', self.home)

    def test_running_agent_is_never_started_twice(self):
        with patch.object(runtime, 'active', return_value=True), patch.object(runtime, 'prepare') as prepare:
            runtime.start(self.project, 'dev', 'claude')
            prepare.assert_not_called()

    def test_worktree_cannot_escape_the_project(self):
        outside = self.home / 'outside'
        outside.mkdir()
        with patch.object(runtime, 'prepare') as prepare:
            with self.assertRaisesRegex(RuntimeError, 'prepared project worktree'):
                runtime.start(self.project, 'dev', 'claude', outside)
            prepare.assert_not_called()

    def test_other_channel_cannot_start_a_competing_writer(self):
        path = self.project / '.worktrees/claude'
        path.mkdir(parents=True)
        with patch.object(Path, 'home', return_value=self.home), \
             patch.object(runtime, 'busy', return_value=True), \
             patch.object(runtime, 'prepare') as prepare:
            with self.assertRaisesRegex(RuntimeError, 'already running.*stable'):
                runtime.start(self.project, 'dev', 'claude', path)
            prepare.assert_not_called()

    def test_unit_has_limits_and_is_not_owned_by_terminal(self):
        calls = []
        with patch.object(Path, 'home', return_value=self.home), \
             patch.object(runtime, 'active', side_effect=[False, True]), \
             patch.object(runtime, 'prepare', return_value=self.home / 'launch.json'):
            def run(command, **kwargs):
                calls.append(command)
                _, _, directory = runtime.identity(self.project, 'dev', 'claude')
                (directory / 'claude.sock').touch()
                return subprocess.CompletedProcess(command, 0)
            with patch.object(runtime.subprocess, 'run', side_effect=run):
                runtime.start(self.project, 'dev', 'claude')
        command = calls[0]
        for option in ('--property=MemoryMax=4G', '--property=MemorySwapMax=0',
                       '--property=OOMPolicy=continue', '--slice=diakonos.slice', '--service-type=exec'):
            self.assertIn(option, command)
        self.assertIn('-N', command)

    def test_exec_uses_login_not_inherited_api_billing_or_launcher_flags(self):
        file = self.home / 'launch.json'
        file.write_text(json.dumps({'command': ['/owned/codex', '-c', 'features.hooks=false']}))
        env = {'OPENAI_API_KEY': 'fake', 'ANTHROPIC_API_KEY': 'fake',
               'EXAMPLE_LAUNCH_ID': 'fake', 'CODEX_HOME': '/other', 'PATH': '/usr/bin'}
        with patch.dict(os.environ, env, clear=True), patch.object(os, 'execve', side_effect=SystemExit) as execute:
            with self.assertRaises(SystemExit):
                runtime.execute(file)
        effective = execute.call_args.args[2]
        for key in ('OPENAI_API_KEY', 'ANTHROPIC_API_KEY', 'EXAMPLE_LAUNCH_ID', 'CODEX_HOME'):
            self.assertNotIn(key, effective)
        self.assertEqual(effective['DISABLE_AUTOUPDATER'], '1')
        self.assertIn(str(Path.home() / '.local/bin'), effective['PATH'].split(os.pathsep))

    def test_real_pinned_dynamic_deny_list(self):
        binary = Path.home() / '.local/lib/diakonos/agents/dev/bin/codex'
        if not binary.exists():
            self.skipTest('run build.sh agents for the real CLI integration check')
        (self.home / 'config.toml').write_text(
            '[mcp_servers.only_in_test]\ncommand="/usr/bin/false"\n'
            '[mcp_servers."with.dot"]\ncommand="/usr/bin/false"\n')
        env = dict(os.environ, CODEX_HOME=str(self.home))
        flags, names = runtime.codex_overrides(binary, self.project, env)
        result = subprocess.run([str(binary), *flags, 'mcp', 'list', '--json'],
                                cwd=self.project, env=env, capture_output=True, text=True, check=True)
        effective = json.loads(result.stdout)
        self.assertEqual(set(names), {'only_in_test', 'with.dot'})
        self.assertTrue(all(server['enabled'] is False for server in effective))
        self.assertFalse((self.home / 'auth.json').exists())
        logs = Path.home() / '.local/lib/diakonos-dev/logs/m3'
        logs.mkdir(parents=True, exist_ok=True)
        (logs / 'dynamic-deny-list.json').write_text(json.dumps(
            {'names': names, 'overrides': flags,
             'enabled': {s['name']: s['enabled'] for s in effective}}, indent=2))


if __name__ == '__main__':
    unittest.main()
