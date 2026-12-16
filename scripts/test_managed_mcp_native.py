"""Opt-in native inventory probe with inert stdio commands and disposable client homes."""
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
import unittest
from unittest.mock import patch

MODULE = Path(__file__).resolve().parents[1]/'src/runtime'
FALSE = {'command': '/usr/bin/false', 'args': ['offline fixture']}


def verify_claude_mcp(binary, config, servers):
    # The pinned client's "mcp list" subcommand silently omits CLI-supplied servers.
    # Its native control inventory reports the dynamic strict-config selection. It
    # needs no model prompt, account, provider API call or connected MCP server.
    request = {'type': 'control_request', 'request_id': 'owned-inventory', 'request': {'subtype': 'mcp_status'}}
    with tempfile.TemporaryDirectory() as home:
        env = {'HOME': home, 'CLAUDE_CONFIG_DIR': home, 'PATH': '/usr/bin:/bin',
               'CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC': '1', 'DISABLE_AUTOUPDATER': '1'}
        try:
            result = subprocess.run([str(binary), '--print', '--verbose', '--no-session-persistence',
                                     '--input-format', 'stream-json', '--output-format', 'stream-json',
                                     '--strict-mcp-config', '--mcp-config', str(config)],
                                    input=json.dumps(request) + '\n', cwd=home, env=env, text=True,
                                    capture_output=True, timeout=30, check=True)
            responses = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
            response, = [line['response'] for line in responses if line.get('type') == 'control_response'
                         and line['response'].get('request_id') == request['request_id']]
            if response.get('subtype') != 'success':
                raise ValueError('Native inventory unavailable')
            actual = response['response']['mcpServers']
            if len(actual) != len(servers) or {s['name'] for s in actual} != set(servers):
                raise ValueError('Unexpected native MCP inventory')
            for item in actual:
                if item.get('config') != {'type': 'stdio', **servers[item['name']]} or item.get('scope') != 'dynamic':
                    raise ValueError('Unexpected native MCP transport')
        except (subprocess.SubprocessError, OSError, ValueError, KeyError, AttributeError, TypeError) as error:
            raise RuntimeError('Cannot verify Claude MCP inventory; agent was not started') from error


class NativeInventoryTest(unittest.TestCase):
    @unittest.skipUnless(os.environ.get('DIAKONOS_TEST_MCP_BIN_DIR'), 'requires the opt-in pinned guest toolchain')
    def test_pinned_native_inventories(self):
        clients = Path(os.environ['DIAKONOS_TEST_MCP_BIN_DIR'])
        agent = runpy.run_path(str(MODULE/'diakonos-agent.py'))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            native = root/'.codex'
            native.mkdir()
            (native/'config.toml').write_text('[mcp_servers.ambient]\ncommand="/usr/bin/false"\n')
            definitions = {'fixture': dict(FALSE, command='/bin/false')}
            with patch.dict(os.environ, {'HOME': str(root), 'PATH': '/usr/bin:/bin'}, clear=True):
                for name in ('claude', 'codex'):
                    output = root/name
                    output.mkdir()
                    launch = agent['render_launch'](name, 'dev', output, root, root, clients/name, root,
                                                    ['/usr/bin/false'], 'fixture', '1'*64, definitions)
                    policy = json.loads((output/f'{name}-policy.json').read_bytes())
                    self.assertEqual(policy['mcp_enabled'], ['fixture'])
                    if name == 'codex':
                        self.assertEqual(policy['mcp_disabled'], ['ambient'])
                    else:
                        args = json.loads(launch.read_bytes())['command']
                        self.assertIn('--strict-mcp-config', args)
                        config = Path(args[args.index('--mcp-config') + 1])
                        expected = {'fixture': dict(FALSE, command=str(Path('/bin/false').resolve()))}
                        verify_claude_mcp(clients/name, config, expected)
                        config.write_text('{"mcpServers":{}}')
                        verify_claude_mcp(clients/name, config, {})

    def test_claude_native_inventory_rejects_extra_servers_and_changed_transport(self):
        approved = {'fixture': FALSE}
        good = {'name': 'fixture', 'scope': 'dynamic', 'config': {'type': 'stdio', **FALSE}}
        for entries in ([good], [], [good, good], [dict(good, scope='project')],
                        [dict(good, config={'type': 'sse', 'url': 'invalid'})]):
            record = {'type': 'control_response', 'response': {'subtype': 'success', 'request_id': 'owned-inventory',
                                                              'response': {'mcpServers': entries}}}
            result = subprocess.CompletedProcess([], 0, json.dumps(record))
            with patch.object(subprocess, 'run', return_value=result) as probe:
                if entries == [good]:
                    verify_claude_mcp('/unused', '/fixture', approved)
                else:
                    with self.assertRaisesRegex(RuntimeError, 'Cannot verify Claude'):
                        verify_claude_mcp('/unused', '/fixture', approved)
                self.assertNotIn('ANTHROPIC_API_KEY', probe.call_args.kwargs['env'])
                self.assertEqual(json.loads(probe.call_args.kwargs['input'])['request']['subtype'], 'mcp_status')



if __name__ == '__main__':
    unittest.main()
