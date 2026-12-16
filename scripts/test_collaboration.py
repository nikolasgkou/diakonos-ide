from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sqlite3
import runpy
import tempfile
import unittest
import uuid


CLI = Path(__file__).resolve().parents[1]/'src/runtime/diakonos-collab.py'


class IntegrationOrderTest(unittest.TestCase):
    def test_target_revalidated_after_both_review_paths(self):
        source = CLI.parents[1]/'modules/supervisor/src/org/diakonos/supervisor/AgentIntegration.kt'
        integration = source.read_text().split('override fun integrate(', 1)[1]
        after_review = integration.split('recheck()?.let', 1)[1].split('beforeMutation()', 1)[0]
        for guard in ('main.update()', 'main.currentBranch != branch', 'revision(project, main, "HEAD") != before',
                      'status(project, main) != beforeStatus', 'unsavedPaths()', 'return deferred('):
            self.assertIn(guard, after_review)
        self.assertLess(integration.index('check.exitValue()'), integration.index('recheck()?.let'))


class CollaborationTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.repo = self.home/'project'
        self.repo.mkdir()
        self.env = dict(os.environ, HOME=str(self.home), XDG_STATE_HOME=str(self.home/'state'),
                        GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL='/dev/null')
        for name in ('CODEX_THREAD_ID','CLAUDE_CODE_SESSION_ID','CLAUDE_CONFIG_DIR','CODEX_HOME'):
            self.env.pop(name, None)
        self.git('init','-q','-b','main')
        self.git('-c','user.email=test@localhost','-c','user.name=Test','commit','--allow-empty','-qm','Base')
        self.codex = self.repo/'.worktrees/codex'
        self.claude = self.repo/'.worktrees/claude'
        for path in (self.codex,self.claude):
            self.git('worktree','add','-qb','agent/'+path.name,str(path))
        self.scope = self.cli(self.repo,'brief','Goal','--claude','Check','--codex','Write')

    def git(self,*args):
        return subprocess.check_output(['git',*args],cwd=self.repo, env=self.env, text=True).strip()

    def cli(self,cwd,*args):
        return subprocess.check_output([CLI,*args],cwd=cwd,env=self.env,text=True,stderr=subprocess.PIPE).strip()

    def test_legacy_binding_migration_preserves_issue_and_cursor(self):
        migrate = runpy.run_path(str(CLI))['migrate_bindings']
        with closing(sqlite3.connect(':memory:')) as db:
            db.execute("CREATE TABLE binding(singleton INTEGER PRIMARY KEY, scope TEXT, issue TEXT, cursor TEXT)")
            db.execute("INSERT INTO binding VALUES (1,'legacy','DEMO-1','cursor-1')")
            migrate(db)
            migrate(db)
            self.assertEqual(db.execute('SELECT * FROM binding').fetchall(),
                             [('legacy','DEMO-1','cursor-1',0)])
            db.execute("INSERT INTO binding VALUES ('new','DEMO-2',NULL,1)")
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("INSERT INTO binding VALUES ('another','DEMO-1',NULL,1)")

    def test_concurrent_issue_bindings_keep_sessions_and_messages_separate(self):
        lanes = {}
        for issue in ('DEMO-7', 'DEMO-8'):
            request = ('brief', f'Goal for {issue}', '--claude', 'Review', '--codex', 'Write', '--issue', issue)
            scope = self.cli(self.repo, *request)
            self.assertEqual(self.cli(self.repo, *request), scope)
            worktree = self.repo/'.worktrees'/'issues'/scope/'codex'
            self.git('worktree','add','-qb',f'agent/issues/{scope}/codex',str(worktree))
            lanes[issue] = (scope, worktree)
        issue = 'DEMO-7'
        scope, worktree = lanes[issue]
        session = str(uuid.uuid4())
        self.env['CODEX_THREAD_ID'] = session
        folder = self.home/'.codex/sessions'
        folder.mkdir(parents=True)
        meta = dict(type='session_meta', payload=dict(id=session, cwd=str(worktree)))
        (folder/f'rollout-test-{session}.jsonl').write_text(json.dumps(meta)+'\n')
        self.cli(worktree,'join',issue)
        self.cli(self.repo,'message',scope,'codex','Scoped handoff')
        self.assertIn('Scoped handoff',self.cli(worktree,'pending',scope))
        with self.assertRaises(subprocess.CalledProcessError):
            self.cli(worktree,'pending',lanes['DEMO-8'][0])
        with self.assertRaises(subprocess.CalledProcessError):
            self.cli(lanes['DEMO-8'][1],'join',issue)
        self.assertEqual(json.loads(self.cli(self.repo,'cursor',lanes['DEMO-8'][0]))['participants'],{})

    def issue_lanes(self, issue='DEMO-60'):
        scope = self.cli(self.repo, 'brief', 'Goal', '--claude', 'Review', '--codex', 'Write', '--issue', issue)
        lanes = {}
        for role in ('claude', 'codex'):
            lanes[role] = self.repo/'.worktrees'/'issues'/scope/role
            self.git('worktree', 'add', '-qb', f'agent/issues/{scope}/{role}', str(lanes[role]))
        return scope, lanes

    def commit(self, lane, name):
        (lane/name).write_text(name)
        for args in (['add', name], ['-c', 'user.email=test@localhost', '-c', 'user.name=Test', 'commit', '-qm', name]):
            subprocess.run(['git', *args], cwd=lane, env=self.env, check=True)
        return subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=lane, env=self.env, text=True).strip()

    def refused(self, cwd, *args):
        with self.assertRaises(subprocess.CalledProcessError) as caught:
            self.cli(cwd, *args)
        return caught.exception.stderr

    def test_pointer_shows_one_bounded_note_and_nothing_when_current(self):
        scope, lanes = self.issue_lanes()
        self.assertEqual(self.cli(lanes['claude'], 'catch-up'), '')
        for number in range(30):
            self.cli(lanes['codex'], 'note', f'Step {number} done; ' + 'x'*800)
        self.assertEqual(self.cli(lanes['codex'], 'catch-up'), '')
        notice = self.cli(lanes['claude'], 'catch-up')
        self.assertIn('you last saw turn 0; it is now at turn 30', notice)
        self.assertIn('Step 29', notice)
        self.assertNotIn('Step 28', notice)
        self.assertLess(len(notice), 1300)
        self.assertEqual(self.cli(lanes['claude'], 'catch-up'), '')
        self.assertIn('bytes', self.refused(lanes['codex'], 'note', 'x'*901))

    def test_first_writer_and_latest_turn_reach_the_coordinator(self):
        scope = self.cli(self.repo, 'brief', 'Goal', '--claude', 'Write', '--codex', 'Review',
                         '--issue', 'DEMO-63', '--writer', 'claude')
        state = json.loads(self.cli(self.repo, 'cursor', scope))
        self.assertEqual((state['writer'], state['turn']), ('claude', None))
        self.assertEqual(self.cli(self.repo, 'brief', 'Goal', '--claude', 'x', '--codex', 'y',
                                  '--issue', 'DEMO-63', '--writer', 'codex'), scope)
        self.assertEqual(json.loads(self.cli(self.repo, 'cursor', scope))['writer'], 'claude')
        lane = self.repo/'.worktrees'/'issues'/scope/'claude'
        self.git('worktree', 'add', '-qb', f'agent/issues/{scope}/claude', str(lane))
        sha = self.commit(lane, 'one')
        self.cli(lane, 'note', 'One done; two left')
        self.assertEqual(json.loads(self.cli(self.repo, 'cursor', scope))['turn'],
                         {'turn': 1, 'role': 'claude', 'sha': sha, 'note': 'One done; two left'})
        default = self.cli(self.repo, 'brief', 'Goal', '--claude', 'x', '--codex', 'y', '--issue', 'DEMO-64')
        self.assertEqual(json.loads(self.cli(self.repo, 'cursor', default))['writer'], 'codex')

    def test_pointers_do_not_cross_issues_or_leave_issue_worktrees(self):
        _, first = self.issue_lanes('DEMO-61')
        _, second = self.issue_lanes('DEMO-62')
        self.cli(first['codex'], 'note', 'Only for the first issue')
        self.assertEqual(self.cli(second['claude'], 'catch-up'), '')
        for place in (self.repo, self.claude):
            self.assertIn('issue worktree', self.refused(place, 'catch-up'))

    def test_take_continues_from_the_other_agent_and_back(self):
        scope, lanes = self.issue_lanes()
        head = lambda role: subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=lanes[role], env=self.env, text=True).strip()
        first = self.commit(lanes['codex'], 'one')
        self.cli(lanes['codex'], 'note', 'One done; two left')
        self.assertIn('current writer', self.refused(lanes['claude'], 'note', 'Not mine yet'))
        self.assertIn('claude now writes', self.cli(lanes['claude'], 'take'))
        self.assertEqual(head('claude'), first)
        self.assertEqual(json.loads(self.cli(self.repo, 'cursor', scope))['writer'], 'claude')
        notice = self.cli(lanes['codex'], 'catch-up')
        self.cli(lanes['codex'], 'idle', 'codex')
        self.assertIn('claude took over. One done; two left', notice)
        self.assertIn('current writer', self.refused(lanes['codex'], 'note', 'Too late'))
        second = self.commit(lanes['claude'], 'two')
        self.cli(lanes['claude'], 'note', 'Two done')
        self.cli(lanes['codex'], 'take')
        self.assertEqual(head('codex'), second)
        self.assertIn('already writes', self.cli(lanes['codex'], 'take'))

    def test_take_refuses_unsaved_or_diverged_work_and_changes_nothing(self):
        scope, lanes = self.issue_lanes()
        draft = lanes['codex']/'draft'
        draft.write_text('unsaved')
        self.assertIn('codex has uncommitted work', self.refused(lanes['claude'], 'take'))
        draft.unlink()
        self.commit(lanes['codex'], 'one')
        own = self.commit(lanes['claude'], 'diverged')
        self.assertIn('refused merge', self.refused(lanes['claude'], 'take'))
        self.assertEqual(subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=lanes['claude'], env=self.env, text=True).strip(), own)
        self.assertEqual(json.loads(self.cli(self.repo, 'cursor', scope))['writer'], 'codex')

    def test_take_waits_for_a_working_agent_and_for_a_merge(self):
        scope, lanes = self.issue_lanes()
        self.cli(lanes['codex'], 'catch-up')
        self.assertIn('codex is still working', self.refused(lanes['claude'], 'take'))
        self.assertIn('only mark itself', self.refused(lanes['claude'], 'idle', 'codex'))
        self.assertIn('project root', self.refused(lanes['claude'], 'release', scope, 'codex'))
        held = self.commit(lanes['codex'], 'held')
        self.cli(lanes['codex'], 'idle', 'codex')
        path = next((self.home/'state/diakonos/collaboration').rglob('scopes.sqlite'))
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('INSERT INTO merge_holds (scope,sha,attempt) VALUES (?,?,?)', (scope, held, 'first'))
        self.assertIn('being merged', self.refused(lanes['claude'], 'take'))
        for attempt in ([], ['--attempt', 'second']):
            self.cli(self.repo, 'release', scope, 'merge', *attempt)
            self.assertIn('being merged', self.refused(lanes['claude'], 'take'))
        self.assertEqual(json.loads(self.cli(self.repo, 'cursor', scope))['hold'][1], 'first')
        self.cli(self.repo, 'release', scope, 'merge', '--attempt', 'first')
        self.assertIn('claude now writes', self.cli(lanes['claude'], 'take'))

    def test_merge_hold_ends_when_the_commit_reaches_main(self):
        scope, lanes = self.issue_lanes()
        sha = self.commit(lanes['codex'], 'merged')
        self.cli(lanes['codex'], 'note', 'Done')
        path = next((self.home/'state/diakonos/collaboration').rglob('scopes.sqlite'))
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('INSERT INTO merge_holds VALUES (?,?,?,?)', (scope, sha, 'first', 'refs/heads/main'))
        self.assertIn('being merged', self.refused(lanes['claude'], 'take'))
        self.git('switch', '-q', '-c', 'preview', sha)
        self.assertEqual(json.loads(self.cli(self.repo, 'cursor', scope))['hold'], [sha, 'first'])
        self.assertIn('being merged', self.refused(lanes['claude'], 'take'))
        self.git('switch', '-q', 'main')
        self.git('merge', '--ff-only', '-q', sha)
        self.assertIn('claude now writes', self.cli(lanes['claude'], 'take'))

    def test_take_never_overwrites_an_ignored_file(self):
        scope, lanes = self.issue_lanes()
        exclude = self.repo/'.git/info/exclude'
        exclude.write_text('local.conf\ncache/\n')
        for name in ('local.conf', 'cache/value'):
            mine = lanes['claude']/name
            mine.parent.mkdir(exist_ok=True)
            mine.write_text('mine')
            other = lanes['codex']/name
            other.parent.mkdir(exist_ok=True)
            other.write_text('theirs')
            for args in (['add', '-f', name], ['-c', 'user.email=t@localhost', '-c', 'user.name=T', 'commit', '-qm', name]):
                subprocess.run(['git', *args], cwd=lanes['codex'], env=self.env, check=True)
            self.assertIn('refused merge', self.refused(lanes['claude'], 'take'))
            self.assertEqual(mine.read_text(), 'mine')
            subprocess.run(['git', 'reset', '-q', '--hard', 'HEAD~1'], cwd=lanes['codex'], env=self.env, check=True)
            mine.unlink()

    def test_no_agent_is_the_only_reviewer_of_its_own_part(self):
        scope, lanes = self.issue_lanes()
        path = next((self.home/'state/diakonos/collaboration').rglob('scopes.sqlite'))
        with closing(sqlite3.connect(path)) as db, db:
            for role in lanes:
                db.execute('INSERT INTO participants VALUES (?,?,?)', (scope, role, str(uuid.uuid4())))

        def ingest(before, after, activity):
            page = {'from': before, 'afterCursor': after, 'activities': [{'id': activity, 'added': 'Criteria'}]}
            subprocess.run([CLI, 'ingest', scope, 'DEMO-60'], cwd=self.repo, env=self.env, check=True,
                           input=json.dumps(page), text=True)

        ingest(None, 'c1', 'a1')
        self.commit(lanes['codex'], 'codex-part')
        self.cli(lanes['codex'], 'note', 'Half done')
        self.assertIn('accept 2', self.cli(lanes['claude'], 'take'))
        sha = self.commit(lanes['claude'], 'claude-part')
        self.assertIn('inherited at turn 2', self.refused(self.repo, 'review-gate', scope, 'claude', sha))
        self.assertIn('Only the current writer', self.refused(lanes['codex'], 'accept', '2'))
        self.cli(lanes['claude'], 'accept', '2')
        self.assertEqual(self.cli(self.repo, 'review-gate', scope, 'claude', sha), 'pending')
        inherited = self.git('rev-parse', f'agent/issues/{scope}/codex')
        with closing(sqlite3.connect(path)) as db, db:
            request, text = db.execute("SELECT id,text FROM events WHERE kind='review-request'").fetchone()
            self.assertIn(f'git diff {inherited[:12]} {sha[:12]}', text)
            db.execute("UPDATE review_requests SET decision='approve' WHERE event=?", (request,))
        gate = ('review-gate', scope, 'claude', sha)
        self.assertEqual(self.cli(self.repo, *gate), 'approve')
        self.assertIsNone(json.loads(self.cli(self.repo, 'cursor', scope))['hold'])
        self.assertEqual(self.cli(self.repo, *gate, '--attempt', 'first'), 'approve')
        self.git('switch', '-q', '-c', 'preview', sha)
        self.assertEqual(json.loads(self.cli(self.repo, 'cursor', scope))['hold'], [sha, 'first'])
        self.git('switch', '-q', 'main')
        for other in ([], ['--attempt', 'second']):
            self.assertIn('Another merge attempt', self.refused(self.repo, *gate, *other))
        self.refused(self.repo, 'review-gate', scope, 'claude', 'f'*40, '--attempt', 'second')
        self.assertEqual(json.loads(self.cli(self.repo, 'cursor', scope))['hold'][1], 'first')
        self.assertIn('being merged', self.refused(lanes['codex'], 'take'))
        ingest('c1', 'c2', 'a2')
        self.assertIn('inherited at turn 2', self.refused(self.repo, 'review-gate', scope, 'claude', sha))
        self.cli(lanes['claude'], 'accept', '2')
        subprocess.run(['git', 'reset', '-q', '--hard', 'main'], cwd=lanes['claude'], env=self.env, check=True)
        rewritten = self.commit(lanes['claude'], 'rewritten')
        self.assertIn('was rewritten', self.refused(self.repo, 'review-gate', scope, 'claude', rewritten))

    def test_conflicts_and_reviews_follow_the_current_writer(self):
        scope, lanes = self.issue_lanes()
        self.cli(lanes['claude'], 'take')
        self.cli(self.repo, 'conflict', scope, 'a'*40, '1', 'b'*40)
        self.assertIn('could not integrate', self.cli(lanes['claude'], 'pending', scope))
        self.assertEqual(self.cli(lanes['codex'], 'pending', scope).count('could not integrate'), 0)
        path = next((self.home/'state/diakonos/collaboration').rglob('scopes.sqlite'))
        with closing(sqlite3.connect(path)) as db, db:
            for role in lanes:
                db.execute('INSERT INTO participants VALUES (?,?,?)', (scope, role, str(uuid.uuid4())))
        page = {'from': None, 'afterCursor': 'c1', 'activities': [{'id': 'a1', 'added': 'Criteria'}]}
        subprocess.run([CLI, 'ingest', scope, 'DEMO-60'], cwd=self.repo, env=self.env, check=True,
                       input=json.dumps(page), text=True)
        sha = self.commit(lanes['claude'], 'work')
        self.assertIn('current issue writer', self.refused(self.repo, 'review-gate', scope, 'codex', sha))
        self.assertEqual(self.cli(self.repo, 'review-gate', scope, 'claude', sha), 'pending')
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("SELECT recipient FROM events WHERE kind='review-request'").fetchall(), [('codex',)])

    def test_a_former_writer_is_refused_before_ready_and_at_the_merge_gate(self):
        scope, lanes = self.issue_lanes()
        self.cli(lanes['codex'], 'check-writer')
        self.assertIn('codex writes this issue now', self.refused(lanes['claude'], 'check-writer'))
        self.commit(lanes['codex'], 'one')
        self.cli(lanes['codex'], 'note', 'One done')
        self.cli(lanes['claude'], 'take')
        self.cli(lanes['claude'], 'check-writer')
        self.assertIn('claude writes this issue now', self.refused(lanes['codex'], 'check-writer'))
        path = next((self.home/'state/diakonos/collaboration').rglob('scopes.sqlite'))
        with closing(sqlite3.connect(path)) as db, db:
            for role in lanes:
                db.execute('INSERT INTO participants VALUES (?,?,?)', (scope, role, str(uuid.uuid4())))
        page = {'from': None, 'afterCursor': 'c1', 'activities': [{'id': 'a1', 'added': 'Criteria'}]}
        subprocess.run([CLI, 'ingest', scope, 'DEMO-60'], cwd=self.repo, env=self.env, check=True,
                       input=json.dumps(page), text=True)
        stale = self.commit(lanes['codex'], 'not-in-the-writer-branch')
        self.assertIn('current issue writer', self.refused(self.repo, 'review-gate', scope, 'codex', stale))

    def test_the_coordinator_sees_whether_criteria_are_known(self):
        scope, _ = self.issue_lanes()
        self.assertIsNone(json.loads(self.cli(self.repo, 'cursor', scope))['criteria'])
        page = {'from': None, 'afterCursor': 'c1', 'activities': [{'id': '1-0.0-0', 'added': 'At creation'}]}
        subprocess.run([CLI, 'ingest', scope, 'DEMO-60'], cwd=self.repo, env=self.env, check=True,
                       input=json.dumps(page), text=True)
        self.assertEqual(json.loads(self.cli(self.repo, 'cursor', scope))['criteria'], '1-0.0-0')

    def test_scoped_conflict_enqueue_is_durable_idempotent_and_isolated(self):
        scoped = {}
        for issue in ('DEMO-41', 'DEMO-42'):
            scope = self.cli(self.repo, 'brief', f'Goal for {issue}', '--claude', 'Review',
                             '--codex', 'Implement', '--issue', issue)
            worktree = self.repo/'.worktrees'/'issues'/scope/'codex'
            self.git('worktree', 'add', '-qb', f'agent/issues/{scope}/codex', str(worktree))
            scoped[issue] = (scope, worktree)

        scope, first = scoped['DEMO-41']
        other_scope, second = scoped['DEMO-42']
        ready, main = 'a' * 40, 'b' * 40
        def enqueue(target, ready_sha=ready, sequence=3, main_sha=main):
            return self.cli(self.repo, 'conflict', target, ready_sha, str(sequence), main_sha)

        original = enqueue(scope)
        self.assertEqual(enqueue(scope), original)
        self.assertNotEqual(enqueue(scope, sequence=4), original)
        latest = enqueue(scope, main_sha='c' * 40)
        self.assertNotEqual(latest, original)
        reset = enqueue(scope)
        self.assertNotEqual(reset, original)
        self.assertEqual(enqueue(scope), reset)
        self.assertNotEqual(enqueue(other_scope), original)

        first_pending = json.loads(self.cli(first, 'pending', scope))
        second_pending = json.loads(self.cli(second, 'pending', other_scope))
        self.assertEqual([event['id'] for event in first_pending
                          if event['text'].startswith('Diakonos could not integrate scoped READY')],
                         [int(reset)])
        self.assertEqual(sum(event['text'].startswith('Diakonos could not integrate scoped READY')
                             for event in second_pending), 1)
        self.cli(self.repo, 'message', scope, 'codex', 'Independent update')
        filtered = json.loads(self.cli(first, 'pending', scope, '--exclude-conflict-ready', ready))
        self.assertIn('Independent update', [event['text'] for event in filtered])
        self.assertNotIn(int(reset), [event['id'] for event in filtered])
        self.cli(self.repo, 'retire-conflict', scope, ready)
        next_ready = 'd' * 40
        next_event = enqueue(scope, ready_sha=next_ready, sequence=5)
        self.cli(self.repo, 'retire-conflict', scope, ready)
        self.cli(self.repo, 'message', scope, 'codex', 'Unrelated note')
        first_pending = json.loads(self.cli(first, 'pending', scope))
        self.assertEqual([event['id'] for event in first_pending if 'conflicts with main' in event['text']],
                         [int(next_event)])
        self.assertIn('Unrelated note', [event['text'] for event in first_pending])
        with self.assertRaises(subprocess.CalledProcessError):
            self.cli(first, 'pending', other_scope)
        with self.assertRaises(subprocess.CalledProcessError):
            self.cli(second, 'pending', scope)
        self.cli(self.repo, 'bind', self.scope, 'DEMO-43')
        with self.assertRaises(subprocess.CalledProcessError):
            enqueue(self.scope)

        key = hashlib.sha256(os.fsencode(self.repo)).hexdigest()
        database = self.home/'state/diakonos/collaboration'/key/'scopes.sqlite'
        with closing(sqlite3.connect(database)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM conflict_notices WHERE scope=?',
                                        (scope,)).fetchone()[0], 4)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM conflict_notices WHERE scope=?',
                                        (other_scope,)).fetchone()[0], 1)
            rows = db.execute("SELECT recipient,kind,sha FROM events WHERE scope=? AND kind='message'",
                              (scope,)).fetchall()
            self.assertEqual([sha for _, _, sha in rows if sha is not None], [ready] * 4 + [next_ready])

    def test_join_keeps_the_selected_conversation_across_processes(self):
        self.cli(self.repo, 'bind', self.scope, 'DEMO-1')
        for role, folder, variable in (
                ('codex', self.home/'.codex/sessions', 'CODEX_THREAD_ID'),
                ('claude', self.home/'.claude/projects', 'CLAUDE_CODE_SESSION_ID')):
            folder.mkdir(parents=True)
            worktree = self.repo/'.worktrees'/role
            for attempt in range(2):
                session = str(uuid.uuid4())
                self.env[variable] = session
                if role == 'claude':
                    path = folder/(session + '.jsonl')
                    meta = dict(sessionId=session, cwd=str(worktree))
                else:
                    path = folder/f'rollout-test-{session}.jsonl'
                    meta = dict(type='session_meta', payload=dict(id=session, cwd=str(worktree)))
                path.write_text(json.dumps(meta)+'\n')
                if attempt == 0:
                    selected = session
                    for _ in range(2):
                        self.cli(worktree, 'join', 'DEMO-1')
                else:
                    with self.assertRaises(subprocess.CalledProcessError):
                        self.cli(worktree, 'join', 'DEMO-1')
                state = json.loads(self.cli(self.repo, 'cursor', self.scope))
                self.assertEqual(state['participants'][role], selected)
            with self.assertRaises(subprocess.CalledProcessError):
                self.cli(worktree,'pending',self.scope)
            self.cli(self.repo,'unlink','DEMO-1',role)
            with self.assertRaises(subprocess.CalledProcessError):
                self.cli(worktree,'pending',self.scope)
            self.cli(worktree,'join','DEMO-1')
            state = json.loads(self.cli(self.repo,'cursor',self.scope))
            self.assertEqual(state['participants'][role],session)

    def test_scoped_review_does_not_follow_the_legacy_branch(self):
        scope = self.cli(self.repo,'brief','Goal','--claude','Review','--codex','Implement','--issue','DEMO-9')
        for role, home, variable in [('claude','.claude/projects','CLAUDE_CODE_SESSION_ID'),
                                     ('codex','.codex/sessions','CODEX_THREAD_ID')]:
            worktree = self.repo/'.worktrees'/'issues'/scope/role
            self.git('worktree','add','-qb',f'agent/issues/{scope}/{role}',str(worktree))
            folder = self.home/home
            folder.mkdir(parents=True)
            session = str(uuid.uuid4())
            self.env[variable] = session
            if role == 'codex':
                path = folder/f'rollout-test-{session}.jsonl'
                meta = {'type':'session_meta','payload':{'id':session,'cwd':str(worktree)}}
                self.git('-C',str(worktree),'-c','user.name=Test','-c','user.email=test@localhost',
                         'commit','--allow-empty','-qm','Scoped work')
                sha = self.git('-C',str(worktree),'rev-parse','HEAD')
            else:
                reviewer = worktree
                path = folder/f'{session}.jsonl'
                meta = {'sessionId':session,'cwd':str(worktree)}
            path.write_text(json.dumps(meta)+'\n')
            self.cli(worktree,'join','DEMO-9')
        def ingest(before, after):
            subprocess.run([CLI,'ingest',scope,'DEMO-9'],cwd=self.repo,env=self.env,text=True,check=True,
                           input=json.dumps({'from':before,'afterCursor':after,
                                             'activities':[{'id':after,'added':f'Criteria {after}'}]}))
        ingest(None,'revision-1')
        with self.assertRaises(subprocess.CalledProcessError):
            self.cli(self.repo,'review-gate',scope,'codex',self.git('rev-parse','agent/codex'))
        self.assertEqual(self.cli(self.repo,'review-gate',scope,'codex',sha),'pending')
        pending = json.loads(self.cli(reviewer,'pending',scope))
        for event in pending:
            self.cli(reviewer,'ack',scope,str(event['id']))
        request, = [event for event in pending if event['text'].startswith(f'Review {sha}')]
        self.cli(reviewer,'verdict',scope,str(request['id']),'approve','checked')
        self.assertEqual(self.cli(self.repo,'review-gate',scope,'codex',sha),'approve')
        ingest('revision-1','revision-2')
        self.assertEqual(self.cli(self.repo,'review-gate',scope,'codex',sha),'pending')
        with self.assertRaises(subprocess.CalledProcessError):
            self.cli(reviewer,'verdict',scope,str(request['id']),'approve','stale')

    def test_review_must_match_the_current_commit_criteria_and_reviewer(self):
        self.cli(self.repo,'bind',self.scope,'DEMO-1')
        for role, home, variable in [('claude','.claude/projects','CLAUDE_CODE_SESSION_ID'),
                                     ('codex','.codex/sessions','CODEX_THREAD_ID')]:
            folder = self.home/home
            folder.mkdir(parents=True)
            session = str(uuid.uuid4())
            worktree = self.repo/'.worktrees'/role
            self.env[variable] = session
            if role == 'codex':
                record = dict(type='session_meta', payload=dict(id=session,cwd=str(worktree)))
                path = folder/f'rollout-test-{session}.jsonl'
            else:
                record = dict(sessionId=session,cwd=str(worktree))
                path = folder/(session+'.jsonl')
            path.write_text(json.dumps(record)+'\n')
            self.cli(worktree,'join','DEMO-1')
        def ingest(before, after):
            page = {'from':before, 'afterCursor':after,'activities':[{'id':after,'added':'criteria '+after}]}
            subprocess.run([CLI,'ingest',self.scope,'DEMO-1'], cwd=self.repo, env=self.env,
                           input=json.dumps(page),text=True,check=True)
        def gate(sha):
            return self.cli(self.repo,'review-gate',self.scope,'codex',sha)
        def requested():
            return [r for r in json.loads(self.cli(self.claude,'read',self.scope)) if r['kind']=='review-request']
        def verdict(request):
            return self.cli(self.claude,'verdict',self.scope,str(request),'approve','checked')
        ingest(None,'first')
        sha = self.git('rev-parse','HEAD')
        self.assertEqual(gate(sha),'pending')
        self.assertEqual(gate(sha),'pending')
        first, = requested()
        with self.assertRaises(subprocess.CalledProcessError):
            self.cli(self.codex,'verdict',self.scope,str(first['id']),'approve','self')
        with self.assertRaises(subprocess.CalledProcessError):
            verdict(first['id'])
        def acknowledge_criteria():
            for event in json.loads(self.cli(self.claude,'pending',self.scope)):
                if ' revision ' in event['text'] and event['text'].startswith('DEMO-1 '):
                    self.cli(self.claude,'ack',self.scope,str(event['id']))
        acknowledge_criteria()
        verdict(first['id'])
        self.assertEqual(gate(sha),'approve')
        ingest('first','second')
        self.assertEqual(gate(sha),'pending')
        with self.assertRaises(subprocess.CalledProcessError):
            verdict(first['id'])
        second = requested()[-1]
        acknowledge_criteria()
        verdict(second['id'])
        self.assertEqual(gate(sha),'approve')
        self.git('-C',str(self.codex),'-c','user.name=Test','-c','user.email=test@localhost',
                 'commit','--allow-empty','-qm','Revised change')
        with self.assertRaises(subprocess.CalledProcessError):
            gate(sha)
        new = self.git('-C',str(self.codex),'rev-parse','HEAD')
        self.assertEqual(gate(new),'pending')
        self.assertEqual(len(requested()),3)
        final = requested()[-1]
        self.cli(self.claude,'verdict',self.scope,str(final['id']),'reject','fix required')
        self.assertEqual(gate(new),'reject')
        with self.assertRaises(subprocess.CalledProcessError):
            verdict(final['id'])
        notices = json.loads(self.cli(self.codex,'pending',self.scope))
        self.assertTrue(any('fix required' in event['text'] for event in notices))

    def test_channel_tracks_clear_resume_and_late_session_end(self):
        import runpy
        matches = runpy.run_path(str(CLI))['channel_matches']
        path = self.home/'channel.sqlite'
        first, second = (str(uuid.uuid4()) for _ in range(2))
        def hook(event, session):
            subprocess.run([CLI,'channel-session',str(path),event],check=True,cwd=self.claude,
                           env=self.env,input=json.dumps({'session_id':session}),text=True)
        self.assertFalse(matches(path,first))
        hook('SessionStart',first)
        self.assertTrue(matches(path,first))
        hook('SessionStart',second)
        hook('SessionEnd',first)
        self.assertFalse(matches(path,first))
        self.assertTrue(matches(path,second))
        hook('SessionStart',first)
        self.assertTrue(matches(path,first))

    def test_scope_isolation_and_review(self):
        self.cli(self.repo,'correct',self.scope,'New criterion')
        self.cli(self.codex,'review',self.scope,'claude','Inspect this')
        result = json.loads(self.cli(self.claude,'read',self.scope))
        self.assertEqual([r['kind'] for r in result],['brief','assignment','correct','review'])
        self.assertEqual(result[-1]['sha'],self.git('rev-parse','HEAD'))
        self.assertEqual(result[-1]['has_transcript'],0)
        self.assertEqual(self.cli(self.codex,'read',self.scope,'--after',str(result[-1]['id'])),'[]')

    def test_correction_ack_is_scoped_durable_and_idempotent(self):
        for criterion in ('first', 'second'):
            self.cli(self.repo, 'correct', self.scope, criterion)
        def pending(agent):
            return json.loads(self.cli(agent, 'pending', self.scope))
        events = pending(self.codex)
        self.assertEqual([event['text'] for event in events], ['first', 'second'])
        for _ in range(2):
            self.cli(self.codex, 'ack', self.scope, str(events[0]['id']))
        self.assertEqual(pending(self.codex), events[1:])
        self.assertEqual(pending(self.claude), events)
        other = self.cli(self.repo, 'brief', 'Other', '--claude', 'Review', '--codex', 'Write')
        with self.assertRaises(subprocess.CalledProcessError):
            self.cli(self.codex, 'ack', other, str(events[0]['id']))

    def test_second_project_cannot_read_or_ack_the_first_issue(self):
        self.cli(self.repo, 'correct', self.scope, 'Private to first project')
        second = self.home/'second'
        subprocess.run(['git','init','-q','-b','main',str(second)], env=self.env, check=True)
        other_scope = self.cli(second,'brief','Independent','--codex','Write','--claude','Review')
        self.assertNotEqual(self.scope, other_scope)
        with self.assertRaises(subprocess.CalledProcessError):
            self.cli(second,'read',self.scope)
        other_agent = second/'.worktrees/codex'
        other_agent.mkdir(parents=True)
        with self.assertRaises(subprocess.CalledProcessError):
            self.cli(other_agent,'ack',self.scope,'1')

    def test_history_page_replay_and_atomic_cursor(self):
        self.cli(self.repo, 'bind', self.scope, 'DEMO-1')
        def ingest(page):
            return subprocess.run([CLI,'ingest',self.scope,'DEMO-1'],cwd=self.repo,env=self.env,
                                  input=json.dumps(page),text=True,capture_output=True)
        first = {'id':'a','added':'Require UTC'}
        page = {'from':None,'afterCursor':'one','activities':[first]}
        self.assertEqual(ingest(page).returncode, 0)
        self.assertNotEqual(ingest(page).returncode, 0)
        page.update({'from':'one','afterCursor':'two','activities':[first,{'id':'b','added':None}]})
        self.assertEqual(ingest(page).returncode, 0)
        page.update({'from':'two','afterCursor':'three','activities':[{'id':'c','added':'third'},
                                                                    {'id':'bad','added':{}}]})
        self.assertNotEqual(ingest(page).returncode, 0)
        self.assertEqual(json.loads(self.cli(self.repo,'cursor',self.scope))['cursor'],'two')
        self.assertEqual(len(json.loads(self.cli(self.claude,'pending',self.scope))),2)

    def test_review_freezes_own_transcript_and_refuses_foreign_session(self):
        session = str(uuid.uuid4())
        folder = self.home/'.codex/sessions'
        folder.mkdir(parents=True)
        source = folder/f'rollout-test-{session}.jsonl'
        def write(cwd):
            meta = dict(type='session_meta',payload=dict(id=session,cwd=str(cwd)))
            message = dict(type='response_item',payload=dict(type='message',role='user',content='original'))
            source.write_text(json.dumps(meta)+'\n'+json.dumps(message)+'\n')
        write(self.repo)
        with self.assertRaises(subprocess.CalledProcessError):
            self.cli(self.codex,'review',self.scope,'claude','Review','--session',session)
        write(self.codex)
        self.cli(self.codex,'review',self.scope,'claude','Review','--session',session)
        source.unlink()
        event=json.loads(self.cli(self.claude,'read',self.scope))[-1]
        self.assertEqual(event['has_transcript'],1)
        read=self.cli(self.claude,'transcript',self.scope,str(event['id']))
        self.assertEqual(json.loads(read)['content'],'original')
