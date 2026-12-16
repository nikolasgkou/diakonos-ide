"""Use synthetic native transcripts in private scratch homes and a real project snapshot."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import unittest
from unittest.mock import patch

import test_import

runtime = test_import.runtime


class HistoryTest(unittest.TestCase):
    setUp = test_import.ImportTest.setUp
    git = test_import.ImportTest.git

    def test_transcripts_follow_restored_checkout(self):
        if not shutil.which('btrfs') or subprocess.check_output(['stat', '-f', '-c', '%T', self.root]).strip() != b'btrfs':
            self.skipTest('requires a Btrfs pilot volume')
        with patch.dict(os.environ, HOME=str(self.root)):
            original = Path(runtime.import_project(self.source, self.store)['project'])
            key = hashlib.sha256(os.fsencode(original)).hexdigest()[:16]
            home = runtime.guest_home(key)
            uid = '12345678-1234-1234-1234-123456789abc'
            codex = Path(f'.codex/sessions/2026/11/20/rollout-2026-11-20T16-00-00-{uid}.jsonl')
            claude = Path('.claude/projects')/runtime.claude_key(original)/f'{uid}.jsonl'
            records = {codex: {'type': 'session_meta', 'payload': {'cwd': str(original)}},
                       claude: {'sessionId': uid, 'cwd': str(original), 'message': str(original)}}
            for relative, record in records.items():
                (home/relative).parent.mkdir(parents=True)
                (home/relative).write_text(json.dumps(record) + '\n')
            for path in ('.codex/auth.json', '.claude/.credentials.json', '.codex/config.toml',
                         'ready-queue', '.ssh/id_rsa'):
                (home/path).parent.mkdir(parents=True, exist_ok=True)
                (home/path).write_text('synthetic excluded bytes')
            volume = Path(runtime.snapshot_project(original, self.root/'snapshots')['volume'])
            self.addCleanup(subprocess.run, ['btrfs','property','set',volume,'ro','false'], check=True)
            history = volume.parent.parent/'history'
            self.assertEqual(set(runtime.transcript_paths(history)), set(records))
            self.assertEqual({p.relative_to(history) for p in history.rglob('*') if p.is_file()},
                             set(records))
            restored = Path(runtime.import_project(volume, self.store, history, original)['project'])
            restored_home = runtime.guest_home(hashlib.sha256(os.fsencode(restored)).hexdigest()[:16])
            new_claude = claude.parent.parent/runtime.claude_key(restored)/claude.name
            self.assertEqual(json.loads((restored_home/new_claude).read_text())['cwd'], str(restored))
            self.assertEqual(json.loads((restored_home/new_claude).read_text())['message'], str(original))
            self.assertEqual(json.loads((restored_home/codex).read_text())['payload']['cwd'], str(restored))
            self.assertEqual(json.loads((home/codex).read_text())['payload']['cwd'], str(original))

    def test_project_child_and_archived_transcripts_rebind_without_foreign_history(self):
        original = self.root / 'project'
        restored = self.root / ('restored-' + 'x' * 195)
        sibling = self.root / 'project-other'
        home = self.root / 'guest'
        snapshot = self.root / 'snapshot'
        restored_home = self.root / 'restored-home'
        uid = '12345678-1234-1234-1234-123456789abc'
        rollout = f'rollout-2026-11-20T16-00-00-{uid}.jsonl'
        archived = Path('.codex/archived_sessions') / rollout
        claude = Path('.claude/projects') / runtime.claude_key(original)
        children = claude / uid / 'subagents'
        child = children / 'agent-a12345.jsonl'
        nested = children / 'workflow' / 'team-1' / 'agent-a98765.jsonl'
        worktree = original / '.worktrees' / 'claude'
        # Its own native project bucket, distinct from canonical-project history.
        worktree_bucket = Path('.claude/projects') / runtime.claude_key(worktree) / f'{uid}.jsonl'

        def write(path, *records):
            target = home / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(''.join(json.dumps(row) + '\n' for row in records))

        project_record = {'cwd': str(worktree), 'sessionId': uid, 'message': str(worktree)}
        for path in (child, nested, worktree_bucket):
            write(path, project_record)
        write(archived, {'type': 'session_meta', 'payload': {'cwd': str(original)}},
              {'type': 'turn_context', 'payload': {'cwd': str(worktree)}})
        foreign_rollout = Path('.codex/sessions/2026/11/20') / rollout
        write(foreign_rollout, {'type': 'session_meta', 'payload': {'cwd': str(sibling)}},
              {'type': 'turn_context', 'payload': {'cwd': str(worktree)}})
        write(archived.with_name(rollout.replace('16-00-00','17-00-00')),
              {'type': 'session_meta', 'payload': {'cwd': str(original)}},
              {'type': 'turn_context', 'payload': {'cwd': str(sibling)}})
        write(archived.with_name(rollout.replace('16-00-00','18-00-00')),
              {'type': 'response_item', 'payload': {'cwd': str(worktree)}})
        write(Path('.claude/projects') / runtime.claude_key(sibling) / f'{uid}.jsonl',
              dict(project_record, cwd=str(sibling)))
        write(children / 'agent-foreign.jsonl', dict(project_record, cwd=str(sibling)))
        write(children / 'agent-a12345.meta.json', project_record)
        for unrelated in ('.cache', 'cache', 'config', 'auth'):
            write(children / unrelated / 'agent-cache.jsonl', project_record)
        write(children / 'auth.json', project_record)

        runtime.copy_history(home, snapshot, original, original)
        self.assertEqual({f.relative_to(snapshot) for f in snapshot.rglob('*') if f.is_file()},
                         {child, nested, archived, worktree_bucket})
        runtime.copy_history(snapshot, restored_home, original, restored)
        for path in (child, nested):
            new_path = restored_home / '.claude/projects' / runtime.claude_key(restored) / path.relative_to(claude)
            record = json.loads(new_path.read_text())
            self.assertEqual(record['cwd'], str(restored / '.worktrees' / 'claude'))
            self.assertEqual(record['message'], str(worktree))
        rebound_key = runtime.claude_key(restored / '.worktrees' / 'claude')
        self.assertTrue((restored_home / '.claude/projects' / rebound_key / worktree_bucket.name).is_file())
        self.assertEqual(runtime.claude_key('/' + 'a' * 190 + '/something-long/🇬🇷'),
                         '-' + 'a' * 190 + '-somethin-dp7kqd')
        metadata = [json.loads(row)['payload'] for row in (restored_home / archived).read_text().splitlines()]
        self.assertEqual([m['cwd'] for m in metadata], [str(restored), str(restored / '.worktrees' / 'claude')])

    def test_allowlisted_symlink_is_rejected(self):
        home = self.root/'guest-home'
        home.mkdir()
        (home/'.codex').symlink_to(self.root)
        with self.assertRaisesRegex(ValueError, 'Invalid transcript directory'):
            list(runtime.transcript_paths(home))
