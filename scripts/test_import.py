"""Exercise the real volume import, including the pointers in linked worktrees."""
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / 'src/runtime/diakonos-import.py'
spec = importlib.util.spec_from_file_location('project_import', SCRIPT)
runtime = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runtime)


class ImportTest(unittest.TestCase):
    def setUp(self):
        # The pilot store and the source share the user's Btrfs filesystem.
        self.tmp = tempfile.TemporaryDirectory(dir=Path.home())
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / 'source with spaces'
        self.source.mkdir()
        self.store = self.root / 'store'
        self.git(self.source, 'init', '-q', '-b', 'main')
        (self.source/'tracked').write_text('base')
        (self.source/'.gitignore').write_text('.worktrees/\nignored\n')
        self.git(self.source, 'add', '.')
        self.git(self.source, 'commit', '-qm', 'Base')

    def git(self, cwd, *args):
        env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1', GIT_OPTIONAL_LOCKS='0')
        return subprocess.check_output(['git', '-c', 'user.name=Fixture', '-c', 'user.email=test@example.invalid',
                                        '-C', cwd, *args], env=env)

    def test_copy_preserves_all_changes_and_rebinds_linked_worktree(self):
        if not shutil.which('btrfs') or subprocess.check_output(['stat','-f','-c','%T',self.root]).strip()!=b'btrfs':
            self.skipTest('requires a Btrfs pilot volume')
        sub = Path('.worktrees/agent')
        self.git(self.source, 'worktree', 'add', '-q', '-b', 'agent/test', self.source/sub)
        (self.source/'tracked').write_text('staged')
        self.git(self.source, 'add', 'tracked')
        (self.source/'tracked').write_text('unstaged')
        (self.source/sub/'draft').write_text('worktree draft')
        (self.source/'ignored').write_text('ignored bytes')
        (self.source/'untracked').symlink_to('tracked')
        before = runtime.inventory(self.source)[0]
        project = Path(runtime.import_project(self.source, self.store)['project'])
        self.assertEqual(before, runtime.inventory(self.source)[0])
        for rel in (Path('.'), sub):
            for args in [('status','--porcelain','--ignored'), ('diff','--cached'), ('diff',), ('rev-parse','HEAD')]:
                self.assertEqual(self.git(project/rel,*args),self.git(self.source/rel,*args))
        self.assertEqual(self.git(project/sub,'rev-parse','--show-toplevel').decode().strip(),str(project/sub))
        self.assertEqual((project/'ignored').read_text(),'ignored bytes')
        self.assertEqual((project/sub/'draft').read_text(),'worktree draft')
        self.assertEqual(os.readlink(project/'untracked'),'tracked')
        tree_list = self.git(project, 'worktree', 'list', '--porcelain')
        self.assertIn(b'worktree ' + os.fsencode(project/sub) + b'\n', tree_list)
        self.assertNotIn(b'prunable', tree_list)
        self.assertEqual(project.stat().st_ino,256)
        self.git(project/sub,'add','draft')
        self.git(project/sub,'commit','-qm','Changed only in imported project')
        (project/'tracked').write_text('separate')
        self.assertEqual(before, runtime.inventory(self.source)[0])

    def test_snapshot_rebinds_without_access_to_original(self):
        if not shutil.which('btrfs') or subprocess.check_output(['stat','-f','-c','%T',self.root]).strip()!=b'btrfs':
            self.skipTest('requires a Btrfs pilot volume')
        self.git(self.source, 'worktree', 'add', '-q', '-b', 'agent/test', self.source/'.worktrees/test')
        (self.source/'.worktrees/test/draft').write_text('unsaved worktree file')
        first = Path(runtime.import_project(self.source, self.store)['project'])
        volume = Path(runtime.snapshot_project(first, self.root/'snapshots')['volume'])
        self.addCleanup(subprocess.run, ['btrfs','property','set',volume,'ro','false'], check=True)
        self.assertEqual(subprocess.check_output(['btrfs','property','get',volume,'ro']).strip(), b'ro=true')
        first.rename(first.with_name('original-now-offline'))
        restored = Path(runtime.import_project(volume, self.store)['project'])
        listing = self.git(restored, 'worktree', 'list', '--porcelain')
        self.assertIn(os.fsencode(restored/'.worktrees/test'), listing)
        self.assertNotIn(b'prunable', listing)
        self.assertNotIn(os.fsencode(first), listing)
        self.assertEqual((restored/'.worktrees/test/draft').read_text(), 'unsaved worktree file')
        (restored/'.worktrees/test/draft').write_text('changed')
        self.assertEqual((volume/'.worktrees/test/draft').read_text(), 'unsaved worktree file')

    def test_rejects_external_dependencies_before_creating_volume(self):
        hazards = [(self.source/'.git/objects/info/alternates','/some/objects'),
                   (self.source/'.gitmodules','[submodule]')]
        for path, text in hazards:
            path.write_text(text)
            with self.assertRaises(ValueError):
                runtime.import_project(self.source, self.store)
            path.unlink()
        for link in ('../outside', '../source with spaces/tracked'):
            (self.source/'escape').symlink_to(link)
            with self.assertRaises(ValueError):
                runtime.import_project(self.source, self.store)
            (self.source/'escape').unlink()
        self.git(self.source, 'worktree', 'add', '-q', '-b', 'outside', self.root/'other')
        with self.assertRaisesRegex(ValueError,'outside'):
            runtime.import_project(self.source, self.store)
        self.assertFalse(self.store.exists())

    def test_config_audit_has_no_git_process_and_honors_comments_quotes_and_continuations(self):
        config = self.source/'.git/config'
        config.write_bytes(
            b'\xef\xbb\xbf[CoRe]\r\n\tbare = false\r\n'
            b'[remote "quoted\\"name"] url = "some#;value" # comment\\\n'
            b'[alias]\nrepeat = "across\\\n'
            b'[include] without closing the quoted value until here"\n'
            b'value = unquoted\\\n[includeIf "not a header"]\n'
            b'[core.sub]\nworktree = value\n'
            b'[core ""] worktree = value\n'
            b'[include]\n# empty section\n[other] bare\n')
        with patch.object(subprocess, 'Popen', side_effect=AssertionError('audit started a process')):
            self.assertEqual({}, runtime.audit(self.source, {self.source/'.git'}))

    def test_config_audit_refuses_path_directives_in_each_worktree_config(self):
        self.git(self.source, 'worktree', 'add', '-q', '-b', 'agent', self.source/'.worktrees/agent')
        _, gitfiles = runtime.inventory(self.source)
        git = self.source/'.git'
        configs = [git/'config', git/'config.worktree', git/'worktrees/agent/config.worktree']
        for config in configs:
            original = config.read_bytes() if config.exists() else b''
            for directive in (b'[INCLUDE]path = excluded', b'[IncludeIf "gitdir:test"]\nPath = excluded',
                              b'[IncludeIf.gitdir]\nPath', b'[CoRe]workTree = ../elsewhere',
                              b'[other]\na = x # comment\\\n[core]\nworktree=../elsewhere'):
                with self.subTest(file=config.name, directive=directive):
                    config.write_bytes(original + b'\n' + directive)
                    with self.assertRaisesRegex(ValueError, 'needs review'):
                        runtime.audit(self.source, gitfiles)
            config.write_bytes(original)

    def test_config_audit_rejects_unsupported_or_malformed_syntax(self):
        path = self.source/'.git/config.worktree'
        for content in (b'[core "unterminated]\na=b', b'[a]\nb = "unterminated\n',
                        b'[other]a = invalid\\escape', b'[a]\0\nkey=x', b'[a]\nkey! = x'):
            with self.subTest(content=content):
                path.write_bytes(content)
                with self.assertRaisesRegex(ValueError, 'Malformed or unsupported'):
                    runtime.audit(self.source, {self.source/'.git'})
