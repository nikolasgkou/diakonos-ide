"""Readiness captures a clean worktree commit or reports a visible error; it never mutates Git."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import uuid
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / 'src/runtime/diakonos-ready.py'


class ReadyTest(unittest.TestCase):
    def setUp(self):
        base = Path.home() / '.local/lib/diakonos-dev/tests'
        base.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=base)
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.project = self.home / 'project'
        self.project.mkdir()
        self.worktree = self.project / '.worktrees/codex'
        self.git(self.project, 'init', '-b', 'main')
        signing_key = self.home / 'fixture-key'
        subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(signing_key)], check=True)
        for key, value in [('user.name', 'exampledev'), ('user.email', 'reviewer@example.test'),
                           ('gpg.format', 'ssh'), ('commit.gpgsign', 'true'),
                           ('user.signingkey', str(signing_key))]:
            self.git(self.project, 'config', '--local', key, value)
        (self.project / 'README').write_text('base\n')
        (self.project / '.git/info/exclude').write_text('/.worktrees/\n')
        self.git(self.project, 'add', 'README')
        self.git(self.project, 'commit', '-m', 'Initialize readiness test fixture')
        self.git(self.project, 'worktree', 'add', '-b', 'agent/codex', str(self.worktree))
        self.runtime = self.home / 'runtime'
        self.runtime.mkdir()
        self.env = dict(os.environ, DIAKONOS_STATE_HOME=str(self.runtime / "state"), DIAKONOS_AGENT='codex',
                        DIAKONOS_CHANNEL='dev', DIAKONOS_PROJECT=str(self.project),
                        XDG_STATE_HOME=str(self.runtime / 'collab'))

    def git(self, root, *arguments):
        return subprocess.check_output(['git', '-C', str(root), *arguments], stderr=subprocess.PIPE, text=True).strip()

    def commit(self, name):
        (self.worktree / name).write_text(name + '\n')
        self.git(self.worktree, 'add', name)
        self.git(self.worktree, 'commit', '-m', 'Complete ' + name)
        return self.git(self.worktree, 'rev-parse', 'HEAD')

    def ready(self, summary='A complete unit', env=None, cwd=None):
        return subprocess.run(['/usr/bin/python3', str(SCRIPT), summary], cwd=cwd or self.worktree,
                              env=env or self.env, text=True, capture_output=True, timeout=5)

    def test_not_ahead_is_visible_error_and_no_event(self):
        result = self.ready()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('already included in main', result.stderr)
        self.assertFalse(list(self.runtime.rglob('*.event')))

    def test_dirty_worktree_is_visible_error_and_no_event(self):
        self.commit('first')
        (self.worktree / 'uncommitted').write_text('preserve me')
        result = self.ready()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('uncommitted changes', result.stderr)
        self.assertEqual((self.worktree / 'uncommitted').read_text(), 'preserve me')
        self.assertFalse(list(self.runtime.rglob('*.event')))

    def test_ready_captures_exact_head_and_literal_summary_before_later_commit(self):
        first = self.commit('first')
        summary = 'Ship "$HOME"; Ελληνικά stays literal'
        result = self.ready(summary)
        self.assertEqual(result.returncode, 0, result.stderr)
        event = next(self.runtime.rglob('*.event'))
        before = event.read_text()
        fields = before.rstrip('\n').split('\t')
        self.assertEqual((fields[0], fields[1], fields[4], fields[5], fields[6]), ('codex', 'READY', first, summary, ''))
        later = self.commit('later')
        self.assertNotEqual(first, later)
        self.assertEqual(event.read_text(), before)
        self.assertEqual(self.git(self.worktree, 'status', '--porcelain'), '')
        self.assertEqual(self.git(self.project, 'rev-list', '--count', 'HEAD'), '1')


    def bound_scope(self):
        collab = SCRIPT.with_name('diakonos-collab.py')
        return subprocess.check_output(['/usr/bin/python3', str(collab), 'brief', 'Goal', '--claude', 'Review',
                                        '--codex', 'Write', '--issue', 'DEMO-1'],
                                       cwd=self.project, env=self.env, text=True).strip()

    def test_a_former_or_other_writer_is_refused_before_any_event(self):
        scope = self.bound_scope()
        worktree = self.project / '.worktrees/issues' / scope / 'claude'
        self.git(self.project, 'worktree', 'add', '-b', f'agent/issues/{scope}/claude', str(worktree))
        (worktree / 'issue').write_text('not the writer\n')
        self.git(worktree, 'add', 'issue')
        self.git(worktree, 'commit', '-m', 'Work by the reviewer')
        result = self.ready('Not mine', env=dict(self.env, DIAKONOS_AGENT='claude'), cwd=worktree)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('codex writes this issue now; run diakonos-collab take', result.stderr)
        self.assertFalse(list(self.runtime.rglob('*.event')))

    def test_the_guest_runtime_layout_without_py_suffixes_still_checks_the_writer(self):
        import shutil
        runtime = self.home / 'guest-runtime'
        runtime.mkdir()
        for name in ('diakonos-ready', 'diakonos-collab', 'diakonos-hook.sh', 'diakonos-scope.py'):
            source = SCRIPT.with_name(name if name.endswith(('.sh', 'scope.py')) else name + '.py')
            shutil.copy2(source, runtime / name)
        scope = self.bound_scope()
        worktree = self.project / '.worktrees/issues' / scope / 'claude'
        self.git(self.project, 'worktree', 'add', '-b', f'agent/issues/{scope}/claude', str(worktree))
        (worktree / 'issue').write_text('not the writer\n')
        self.git(worktree, 'add', 'issue')
        self.git(worktree, 'commit', '-m', 'Work by the reviewer')
        result = subprocess.run(['/usr/bin/python3', str(runtime / 'diakonos-ready'), 'Not mine'], cwd=worktree,
                                env=dict(self.env, DIAKONOS_AGENT='claude'), text=True, capture_output=True, timeout=10)
        self.assertIn('codex writes this issue now', result.stderr)
        codex = self.project / '.worktrees/issues' / scope / 'codex'
        self.git(self.project, 'worktree', 'add', '-b', f'agent/issues/{scope}/codex', str(codex))
        (codex / 'issue').write_text('writer\n')
        self.git(codex, 'add', 'issue')
        self.git(codex, 'commit', '-m', 'Work by the writer')
        result = subprocess.run(['/usr/bin/python3', str(runtime / 'diakonos-ready'), 'Mine'], cwd=codex,
                                env=self.env, text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_issue_worktree_publishes_canonical_scope_and_branch(self):
        scope = self.bound_scope()
        worktree = self.project / '.worktrees/issues' / scope / 'codex'
        self.git(self.project, 'worktree', 'add', '-b', f'agent/issues/{scope}/codex', str(worktree))
        (worktree / 'issue').write_text('scoped\n')
        self.git(worktree, 'add', 'issue')
        self.git(worktree, 'commit', '-m', 'Complete scoped issue')
        head = self.git(worktree, 'rev-parse', 'HEAD')
        result = self.ready('Scoped unit', cwd=worktree)
        self.assertEqual(result.returncode, 0, result.stderr)
        event = next(self.runtime.rglob('*.event'))
        fields = event.read_text().rstrip('\n').split('\t')
        self.assertEqual((fields[0], fields[1], fields[4], fields[5], fields[6]),
                         ('codex', 'READY', head, 'Scoped unit', scope))

    def test_issue_path_with_noncanonical_uuid_is_rejected(self):
        worktree = self.project / '.worktrees/issues' / 'NOT-A-UUID' / 'codex'
        self.git(self.project, 'worktree', 'add', '-b', 'agent/codex-bad-test', str(worktree))
        result = self.ready(cwd=worktree)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(list(self.runtime.rglob('*.event')))

    def test_unwritable_spool_is_visible_error_not_silent_success(self):
        self.commit('first')
        blocked = self.home / 'blocked'
        blocked.write_text('not a directory')
        result = self.ready(env=dict(self.env, DIAKONOS_STATE_HOME=str(blocked)))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Cannot persist READY', result.stderr)
        self.assertFalse(list(self.runtime.rglob('*.event')))

    def test_wrong_unit_project_cannot_publish(self):
        self.commit('first')
        result = self.ready(env=dict(self.env, DIAKONOS_PROJECT=str(self.home)))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('does not belong', result.stderr)

    def test_multiline_summary_is_rejected(self):
        result = self.ready('first\nsecond')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('one non-empty line', result.stderr)
        self.assertFalse(list(self.runtime.rglob('*.event')))


if __name__ == '__main__':
    unittest.main()
