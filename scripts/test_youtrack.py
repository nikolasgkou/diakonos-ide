import uuid
import os
import io
import json
from pathlib import Path
import runpy
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, Mock, patch


RUNTIME = Path(__file__).resolve().parents[1] / 'src/runtime'


class YouTrackDeliveryTest(unittest.TestCase):
    def test_scoped_merge_git_uses_the_guest_controller(self):
        command = runpy.run_path(str(RUNTIME/'diakonos-youtrack.py'))['scoped_guest_git']
        self.assertEqual(command('/project')[3:], [
            'exec', '/project', '--cwd', '/project', '--', '/usr/bin/env',
            'GIT_NO_LAZY_FETCH=1', '/usr/bin/git', '--no-replace-objects',
            '-c', 'log.showSignature=false',
        ])

    def test_scoped_notification_stops_only_for_a_merge_present_on_main(self):
        helper = runpy.run_path(str(RUNTIME/'diakonos-youtrack.py'))['scoped_merge_present']
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            policy = root/'policy.json'
            scope = '3185d23d-81b9-4bb5-b13a-9c75f519a546'
            def git(*args):
                return subprocess.check_output(['git', '-C', work, '-c', 'user.name=Fixture',
                                                '-c', 'user.email=fixture@localhost',
                                                '-c', 'commit.gpgsign=false', *args],
                                               stderr=subprocess.DEVNULL, text=True).strip()
            git('init', '-q', '-b', 'main')
            git('commit', '--allow-empty', '-m', 'base')
            git('switch', '-qc', 'topic')
            git('commit', '--allow-empty', '-m', 'scoped change')
            reviewed = git('rev-parse', 'HEAD')
            git('switch', '-q', 'main')
            git('merge', '--no-ff', '-m', 'fixture integration', 'topic')
            merge = git('rev-parse', 'HEAD')
            policy.with_name('merge.json').write_text(json.dumps({'scope': scope, 'sha': reviewed, 'merge': merge}))
            with patch.dict(helper.__globals__, {
                    'review_policy': Mock(return_value=policy),
                    'scoped_guest_git': Mock(return_value=['git', '-C', work]),
            }):
                self.assertTrue(helper(root, scope))
                self.assertFalse(helper(root, 'another-scope'))
                git('switch', '-q', 'topic')
                self.assertFalse(helper(root, scope))

    def test_tracker_outage_keeps_the_current_local_codex_binding(self):
        binding = runpy.run_path(str(RUNTIME/'diakonos-youtrack.py'))['notification_binding']
        current = {'participants': {'codex': 'current-thread'}}
        with patch.dict(binding.__globals__, {
                'sync': Mock(side_effect=OSError('tracker offline')),
                'local_binding': Mock(return_value=current),
                'print': Mock(),
        }):
            self.assertEqual(binding('project', 'scope', 'credential', True), current)
            binding.__globals__['local_binding'].assert_called_once_with('project', 'scope')
            with self.assertRaisesRegex(OSError, 'tracker offline'):
                binding('project', 'scope', 'credential', False)

    def test_review_policy_uses_the_same_project_through_a_symlink(self):
        policy = runpy.run_path(str(RUNTIME / 'diakonos-youtrack.py'))['review_policy']
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)/'real'
            project.mkdir()
            alias = Path(tmp)/'alias'
            alias.symlink_to(project, target_is_directory=True)
            self.assertEqual(policy(project), policy(alias))

    def test_concurrent_issue_bridges_use_distinct_sockets_in_a_long_host_path(self):
        bridge = runpy.run_path(str(RUNTIME/'diakonos-youtrack.py'))['mcp_bridge']
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            guest = root / ('d'*75)
            guest.mkdir()
            scopes = ('c29efeb4-f365-4f4e-a0d8-c5a508793d67','c29efeb4-f365-4f4e-a0d8-c5a508793d68')
            controller = {'project_key': lambda path: (path,'fixture'), 'config': dict,
                          'status': lambda config, path: {'state':'running'}, 'guest_storage': lambda key: guest}
            with patch.object(Path,'home',return_value=root), patch('runpy.run_path',return_value=controller):
                with bridge(root,'DEMO-7',root/'reader',scopes[0]), bridge(root,'DEMO-8',root/'reader',scopes[1]):
                    sockets = [guest/f'.diakonos-youtrack-{scope}.sock' for scope in scopes]
                    self.assertTrue(all(path.is_socket() for path in sockets))
                self.assertFalse(any(path.exists() for path in sockets))

    def test_scoped_review_refuses_a_different_target_before_tracker_sync(self):
        check = runpy.run_path(str(RUNTIME/'diakonos-youtrack.py'))['check_review']
        scope = '95e50db4-ab4f-4e56-a29f-4010a8c020d8'
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            policy = project/'policy.json'
            policy.write_text(json.dumps({'project':str(project),'scope':scope,'branch':'main','credential':'reader'}))
            sync = Mock()
            with patch.dict(check.__globals__,review_policy=lambda *args: policy,
                            checked_out_branch=lambda project: 'experiment',sync=sync):
                for writer, reviewer in (('codex','claude'),('claude','codex')):
                    with patch.dict(check.__globals__,local_binding=lambda *args: {'writer':writer}):
                        with self.assertRaisesRegex(ValueError,'target branch changed'):
                            check(project,writer,'a'*40,scope)
                        with self.assertRaisesRegex(ValueError,'Only the issue author'):
                            check(project,reviewer,'a'*40,scope)
            sync.assert_not_called()

    def test_lost_ide_keeps_the_hold_while_its_merge_may_still_land(self):
        check = runpy.run_path(str(RUNTIME/'diakonos-youtrack.py'))['check_review']
        scope, sha = '95e50db4-ab4f-4e56-a29f-4010a8c020d8', 'a'*40
        held = 'old-boot:1:1:' + scope
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            policy = project/'policy.json'
            policy.write_text(json.dumps({'project':str(project),'scope':scope,'branch':'main','credential':'reader'}))
            intent = project/('approved-'+sha)
            intent.write_text('b'*40)
            release = Mock()
            with patch.dict(check.__globals__, review_policy=lambda *args: policy, sync=Mock(), release_merge=release,
                            checked_out_branch=lambda project: 'main',
                            local_binding=lambda *args: {'writer':'codex','hold':[sha, held]}), \
                    patch('subprocess.check_output', return_value='approve\n') as gate:
                with self.assertRaisesRegex(ValueError, 'may still land'):
                    check(project, 'codex', 'c'*40, scope, str(uuid.uuid4()), os.getpid())
                release.assert_not_called()
                gate.assert_not_called()
                intent.unlink()
                check(project, 'codex', 'c'*40, scope, str(uuid.uuid4()), os.getpid())
                release.assert_called_once_with(project, uuid.UUID(scope), held)
                self.assertIn('--attempt', gate.call_args.args[0])

    def test_merge_attempt_ends_only_with_its_process_or_its_own_ide(self):
        runtime = runpy.run_path(str(RUNTIME/'diakonos-youtrack.py'))
        name = lambda pid: runtime['merge_attempt'](str(uuid.uuid4()), pid)
        other = subprocess.Popen(['sleep', '60'])
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        mine, again, theirs = name(os.getpid()), name(os.getpid()), name(other.pid)
        ended = runtime['attempt_ended']
        self.assertNotEqual(mine, again)
        self.assertTrue(ended(mine, again))
        self.assertFalse(ended(theirs, mine))
        reused = theirs.split(':')
        reused[2] = '1'
        self.assertTrue(ended(':'.join(reused), mine))
        other.kill()
        other.wait()
        self.assertTrue(ended(theirs, mine))

    def test_conflict_helper_routes_to_the_project_scoped_collaboration_cli(self):
        enqueue = runpy.run_path(str(RUNTIME/'diakonos-youtrack.py'))['enqueue_conflict']
        scope = '95e50db4-ab4f-4e56-a29f-4010a8c020d8'
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            project = home/'project'
            project.mkdir()
            with patch.object(Path, 'home', return_value=home), \
                    patch('subprocess.check_output', return_value='17\n') as invoke:
                self.assertEqual(enqueue(project, scope, 'a'*40, 9, 'b'*40), 17)
            command = invoke.call_args.args[0]
            self.assertEqual(command[-5:], ['conflict', scope, 'a'*40, '9', 'b'*40])
            self.assertEqual(invoke.call_args.kwargs['cwd'], project)
            self.assertIn('--channel', command)
            self.assertIn('--project', command)
            with patch('subprocess.check_output') as invoke:
                with self.assertRaisesRegex(ValueError, 'Invalid READY conflict identity'):
                    enqueue(project, scope, 'bad', 9, 'b'*40)
                invoke.assert_not_called()

    def test_unacknowledged_subset_does_not_start_another_codex_turn(self):
        notify = runpy.run_path(str(RUNTIME / 'diakonos-youtrack.py'))['notify_codex']
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            worktree = project / '.worktrees/codex'
            launch = {'air_session': 'air-app-server:' + str(worktree)}
            (project / 'codex-launch.json').write_text(json.dumps(launch))
            controller = {'identity': lambda *args: (project, 'unit', project), 'active': lambda unit: True}
            with patch('runpy.run_path', return_value=controller), patch.object(Path, 'read_text', autospec=True) as read, \
                 patch('subprocess.check_output', return_value='[{"id": 8}]'), patch('subprocess.Popen') as start:
                read.side_effect = lambda path: json.dumps(launch) if path.name == 'codex-launch.json' else ''
                notified = {7, 8}
                notify(project, 'scope', 'thread', notified)
                start.assert_not_called()
                self.assertEqual(notified, {8})

    def test_failed_channel_confirmation_stops_only_the_starting_unit(self):
        start = runpy.run_path(str(RUNTIME / 'diakonos-agent.py'))['start_locked']
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            launch = directory / 'launch.json'
            launch.write_text('{"guest_stop":true}')
            (directory / 'claude.sock').touch()
            stop = Mock()
            def launched(*args, **kwargs):
                (directory / 'claude.sock').touch()
            with patch.dict(start.__globals__, identity=lambda *args: (directory, 'unit', directory),
                            active=Mock(side_effect=[False, True]), prepare=lambda *args: launch,
                            accept_managed_channel=Mock(side_effect=RuntimeError('unrecognized')), stop=stop), \
                 patch('subprocess.run', side_effect=launched):
                with self.assertRaisesRegex(RuntimeError, 'unrecognized'):
                    start(directory, 'dev', 'claude', directory, {'session': 'test'})
            stop.assert_called_once_with(directory, 'dev', 'claude', None)

    def _sync_with(self, state, responses):
        sync = runpy.run_path(str(RUNTIME/'diakonos-youtrack.py'))['sync']
        ingested, urls = [], []
        def collab(command, *args, **kwargs):
            if command[-2] == 'cursor':
                return json.dumps(state)
            ingested.append(json.loads(kwargs['input']))
            return ''
        def opener(*args):
            result = MagicMock()
            def open_(request, timeout):
                urls.append(request.full_url)
                context = MagicMock()
                context.__enter__.return_value = io.BytesIO(json.dumps(responses.pop(0)).encode())
                return context
            result.open.side_effect = open_
            return result
        with tempfile.TemporaryDirectory() as tmp:
            credential = Path(tmp)/'credential'
            credential.write_text('token\n')
            credential.chmod(0o600)
            with patch('subprocess.check_output', side_effect=lambda command, **kw: collab(command, **kw)), \
                    patch('urllib.request.build_opener', side_effect=opener):
                sync(Path('/project'), '3185d23d-81b9-4bb5-b13a-9c75f519a546', credential)
        return ingested, urls

    def test_the_description_at_creation_becomes_the_first_criteria_revision(self):
        state = {'issue': 'DEMO-1', 'cursor': None, 'criteria': None}
        ingested, urls = self._sync_with(state, [
            {'activities': [{'id': '1-0.0-0'}]}, {'activities': []}, {'description': 'Criteria at creation'},
            {'hasAfter': False, 'afterCursor': 'c1', 'activities': []}])
        self.assertEqual(ingested[0]['activities'], [{'id': '1-0.0-0', 'added': 'Criteria at creation'}])
        self.assertIn('fields=description', urls[2])

    def test_a_later_edit_keeps_the_creation_text_before_it(self):
        state = {'issue': 'DEMO-1', 'cursor': None, 'criteria': None}
        ingested, _ = self._sync_with(state, [
            {'activities': [{'id': '1-0.0-0'}]}, {'activities': [{'removed': 'Old'}]},
            {'hasAfter': False, 'afterCursor': 'c1', 'activities': [{'id': '1-0.5-1', 'added': 'New'}]}])
        self.assertEqual(ingested[0]['activities'],
                         [{'id': '1-0.0-0', 'added': 'Old'}, {'id': '1-0.5-1', 'added': 'New'}])

    def test_known_criteria_skip_the_creation_lookup(self):
        state = {'issue': 'DEMO-1', 'cursor': 'c1', 'criteria': '1-0.5-1'}
        ingested, urls = self._sync_with(state, [{'hasAfter': False, 'afterCursor': 'c1', 'activities': []}])
        self.assertEqual(len(urls), 1)
        self.assertEqual(ingested[0]['activities'], [])

    def test_malformed_tracker_payloads_fail_the_sync_as_value_errors(self):
        sync = runpy.run_path(str(RUNTIME/'diakonos-youtrack.py'))['sync']
        cursor = json.dumps({'issue': 'DEMO-1', 'cursor': None})
        malformed_pages = ({'activities': []}, {'hasAfter': 'yes', 'activities': []},
                           {'hasAfter': True, 'activities': []})
        with tempfile.TemporaryDirectory() as tmp:
            credential = Path(tmp)/'credential'
            credential.write_text('token\n')
            credential.chmod(0o600)
            for page in malformed_pages:
                opener = MagicMock()
                opener.open.return_value.__enter__.return_value = io.BytesIO(json.dumps(page).encode())
                with patch('subprocess.check_output', return_value=cursor), \
                        patch('urllib.request.build_opener', return_value=opener):
                    with self.assertRaisesRegex(ValueError, 'malformed'):
                        sync(Path('/project'), '3185d23d-81b9-4bb5-b13a-9c75f519a546', credential)
