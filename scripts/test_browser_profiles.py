"""Check project authorization independently of browser or Incus availability."""
from pathlib import Path
import os
import runpy
import subprocess
import tempfile
import unittest
import uuid
from unittest.mock import patch

BROWSER = Path(__file__).resolve().parents[1] / 'src/runtime/diakonos-browser.py'
browser = runpy.run_path(str(BROWSER))


class BrowserProfileTest(unittest.TestCase):
    def setUp(self):
        self.selection = {'state': 'running', 'profile': 'P'}
        env = {
            'config': dict,
            'effective_instructions': lambda settings, path: self.selection,
            'project_key': lambda path: (path, 'a' * 16),
        }
        loader = patch.object(runpy, 'run_path', return_value=env)
        loader.start()
        self.addCleanup(loader.stop)
        canonical = patch.dict(browser['project_profile'].__globals__, project_owner=lambda path: path)
        canonical.start()
        self.addCleanup(canonical.stop)

    def test_p_and_z_only_receive_own_persistent_profile(self):
        for identity, allowed, denied in (('P', 'personal', 'work'), ('Z', 'work', 'personal')):
            with self.subTest(identity=identity):
                self.selection['profile'] = identity
                self.assertEqual(browser['project_profile'](Path('/test'), allowed), allowed)
                self.assertEqual(browser['project_profile'](Path('/test')), allowed)
                with self.assertRaisesRegex(ValueError, 'outside'):
                    browser['project_profile'](Path('/test'), denied)

    def test_empty_uses_canonical_project_key(self):
        self.assertEqual(browser['project_profile'](Path('/test'), 'empty'), 'empty-' + 'a' * 16)
        with self.assertRaisesRegex(ValueError, 'outside'):
            browser['project_profile'](Path('/test'), 'empty-' + 'b' * 16)

    def test_missing_identity_or_stopped_project_is_refused(self):
        for selection in ({'state': 'unmanaged'}, {'profile': 'Z', 'state': 'stopped'},
                          {'profile': 'unknown', 'state': 'running'}):
            self.selection = selection
            with self.assertRaisesRegex(ValueError, 'running project'):
                browser['project_profile'](Path('/test'), 'empty')

    def test_persistent_browser_requires_the_attached_project(self):
        request = browser['project_request']
        with tempfile.TemporaryDirectory() as state:
            path = Path(state)
            (path / 'display').write_text(':7')
            (path / 'owner').write_text('b' * 16)
            with patch.dict(request.__globals__, runtime=lambda profile: path,
                            screenshot=lambda directory: b'test image',
                            properties=lambda profile: {'ActiveState': 'active', 'Result': 'success'}):
                with self.assertRaisesRegex(ValueError, 'not attached'):
                    request(Path('/test'), 'personal', 'screenshot', {})
                (path / 'owner').write_text('a' * 16)
                self.assertEqual(request(Path('/test'), 'personal', 'screenshot', {})['png'],
                                 'dGVzdCBpbWFnZQ==')

    def test_enter_tab_and_bounded_scroll_reach_private_display(self):
        request = browser['project_request']
        with tempfile.TemporaryDirectory() as state:
            path = Path(state)
            (path / 'owner').write_text('a' * 16)
            (path / 'display').write_text(':7')
            (path / 'frame.png').write_bytes(b'frame')
            sent = []
            output = {'type': 'output', 'name': 'HEADLESS-1', 'rect': {'x': 0, 'y': 0, 'width': 1600, 'height': 1000}}
            with patch.dict(request.__globals__, {
                    'runtime': lambda profile: path,
                    'properties': lambda profile: {'ActiveState': 'active', 'Result': 'success'},
                    'input_idle': lambda *ignored: 4,
                    'sway_tree': lambda directory: {'type': 'root', 'nodes': [output]},
                    'send_batches': lambda directory, batches, *ignored: sent.append(batches),
            }):
                for key, sym in (('Enter', 'Return'), ('Tab', 'Tab')):
                    self.assertEqual(request(Path('/test'), 'personal', 'press', {'key': key}), {'ok': True})
                    self.assertEqual(sent.pop(), [[{'op': 'key', 'sym': sym, 'down': True},
                                                   {'op': 'key', 'sym': sym, 'down': False}]])
                for direction, button in (('up', 4), ('down', 5)):
                    self.assertEqual(request(Path('/test'), 'personal', 'scroll',
                                             {'x': 20, 'y': 30, 'direction': direction,
                                              'amount': 3}), {'ok': True})
                    self.assertEqual(sent.pop(), [[{'op': 'move', 'x': 20, 'y': 30},
                                                   {'op': 'wheel', 'n': button, 'count': 3}]])
                for arguments in ({'key': 'F1'}, {'key': ['Enter']},
                                  {'x': -1, 'y': 0, 'direction': 'up', 'amount': 1},
                                  {'x': 1600, 'y': 0, 'direction': 'up', 'amount': 1},
                                  {'x': 0, 'y': 1000, 'direction': 'up', 'amount': 1},
                                  {'x': True, 'y': 0, 'direction': 'up', 'amount': 1},
                                  {'x': 0, 'y': 0, 'direction': 'left', 'amount': 1},
                                  {'x': 0, 'y': 0, 'direction': 'up', 'amount': True},
                                  {'x': 0, 'y': 0, 'direction': 'down', 'amount': 11}):
                    action = 'press' if 'key' in arguments else 'scroll'
                    with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                        request(Path('/test'), 'personal', action, arguments)
                self.assertEqual(sent, [])


class BrowserProjectOwnerTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.project = self.base/'project'
        self.init_repo(self.project)
        self.scope = str(uuid.uuid4())
        self.worktree = self.project/'.worktrees'/'issues'/self.scope/'codex'
        self.git(self.project, 'worktree', 'add', '-qb', f'agent/issues/{self.scope}/codex', str(self.worktree))

    def git(self, root, *args):
        subprocess.run(['git', '-C', str(root), *args], check=True, stdout=subprocess.DEVNULL,
                       stderr=subprocess.PIPE, text=True)

    def init_repo(self, path):
        path.mkdir(parents=True)
        subprocess.run(['git', '-C', str(path), 'init', '-q', '-b', 'main'], check=True)
        self.git(path, 'config', 'user.name', 'Test')
        self.git(path, 'config', 'user.email', 'test@localhost')
        self.git(path, 'commit', '--allow-empty', '-qm', 'Base')

    def test_issue_worktree_resolves_to_the_canonical_project(self):
        owner = browser['project_owner']
        self.assertEqual(owner(self.worktree), self.project.resolve())
        self.assertEqual(owner(self.project), self.project.resolve())
        cli_owner = subprocess.check_output(['/usr/bin/python3', '-I', str(BROWSER),
                                             'project-owner', str(self.worktree)], text=True).strip()
        self.assertEqual(Path(cli_owner), self.project.resolve())
        with patch.dict(os.environ, {'DIAKONOS_AIR_PROJECT': str(self.project)}):
            self.assertEqual(owner(self.worktree), self.project.resolve())

    def test_cross_project_and_malformed_worktrees_are_rejected(self):
        owner = browser['project_owner']
        other = self.base/'other'
        self.init_repo(other)
        with patch.dict(os.environ, {'DIAKONOS_AIR_PROJECT': str(self.project)}):
            with self.assertRaisesRegex(ValueError, 'outside the Air project'):
                owner(other)

        foreign_scope = str(uuid.uuid4())
        foreign_path = self.project/'.worktrees'/'issues'/foreign_scope/'codex'
        self.git(other, 'worktree', 'add', '-qb', f'agent/issues/{foreign_scope}/codex', str(foreign_path))
        with self.assertRaisesRegex(ValueError, 'another project'):
            owner(foreign_path)

        malformed = self.project/'.worktrees'/'issues'/'not-a-uuid'/'codex'
        malformed.mkdir(parents=True)
        with self.assertRaises(ValueError):
            owner(malformed)

        fake_legacy = self.project/'.worktrees'/'claude'
        fake_legacy.mkdir(parents=True)
        with self.assertRaises(ValueError):
            owner(fake_legacy)

    def test_empty_browser_keeps_per_project_identity_for_non_git_projects(self):
        non_git = self.base/'notes'
        non_git.mkdir()
        self.assertEqual(browser['project_owner'](non_git), non_git.resolve())
