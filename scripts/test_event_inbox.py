#!/usr/bin/env python3
"""Focused persistence and idempotency tests for the trusted event inbox."""
import importlib.util
from io import StringIO
import json
import os
import runpy
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stdout
from types import SimpleNamespace
from unittest.mock import Mock, patch


MODULE = Path(__file__).resolve().parents[1] / 'src/runtime/diakonos-event-inbox.py'
SPEC = importlib.util.spec_from_file_location('diakonos_event_inbox', MODULE)
event_inbox = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(event_inbox)
EventInbox = event_inbox.EventInbox
product_run = runpy.run_path(str(Path(__file__).resolve().parents[1] /
                                 'src/runtime/diakonos-product-run.py'))


class EventInboxTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.database = Path(self.temp.name) / 'events.sqlite3'
        self.inbox = EventInbox(self.database)

    def tearDown(self):
        self.temp.cleanup()

    def test_connection_closes_if_pragma_fails(self):
        connection = Mock()
        connection.execute.side_effect = sqlite3.OperationalError('database is locked')
        with patch.object(event_inbox.sqlite3, 'connect', return_value=connection):
            with self.assertRaisesRegex(sqlite3.OperationalError, 'database is locked'):
                self.inbox.usage()
        connection.close.assert_called_once_with()

    def test_initialization_accepts_safe_database_created_by_another_process(self):
        new_database = self.database.with_name('concurrent.sqlite3')
        original_open = os.open
        def competing_creation(path, flags, mode):
            fd = original_open(path, flags, mode)
            os.close(fd)
            raise FileExistsError(path)
        with patch.object(event_inbox.os, 'open', side_effect=competing_creation):
            inbox = EventInbox(new_database)
        self.assertEqual('accepted', inbox.accept('youtrack', 'DEMO', 'delivery', b'payload')['status'])

    def test_parallel_processes_initialize_and_accept_only_once(self):
        new_database = self.database.with_name('parallel.sqlite3')
        gate = self.database.with_name('parallel.start')
        script = """
import json, runpy, sys, time
from pathlib import Path
inbox = runpy.run_path(sys.argv[1])['EventInbox']
gate = Path(sys.argv[3])
while not gate.exists():
    time.sleep(.005)
event = inbox(sys.argv[2]).accept('github', 'owner/repo', 'parallel', b'payload')
print(json.dumps([event['status'], event['event_id']]))
"""
        workers = [subprocess.Popen([sys.executable, '-c', script, str(MODULE),
                                    str(new_database), str(gate)],
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                   for _ in range(6)]
        try:
            gate.touch()
            replies = []
            for worker in workers:
                stdout, stderr = worker.communicate(timeout=10)
                self.assertEqual(worker.returncode, 0, stderr)
                replies.append(json.loads(stdout))
            self.assertEqual(sum(status == 'accepted' for status, _ in replies), 1)
            self.assertEqual(len({event_id for _, event_id in replies}), 1)
        finally:
            for worker in workers:
                if worker.poll() is None:
                    worker.kill()
                    worker.communicate()

    def test_parallel_processes_serialize_legacy_schema_migration(self):
        legacy_database = self.database.with_name('parallel-legacy.sqlite3')
        with closing(sqlite3.connect(legacy_database)) as db, db:
            db.execute('''CREATE TABLE deliveries (
                id INTEGER PRIMARY KEY, source TEXT NOT NULL, project TEXT NOT NULL,
                delivery_id TEXT NOT NULL, payload_fingerprint TEXT NOT NULL,
                payload BLOB NOT NULL, state TEXT NOT NULL DEFAULT 'pending', result BLOB,
                received_ns INTEGER NOT NULL, handled_ns INTEGER,
                UNIQUE(source,project,delivery_id))''')
            db.execute('''CREATE TABLE conflicts (
                id INTEGER PRIMARY KEY, source TEXT NOT NULL, project TEXT NOT NULL,
                delivery_id TEXT NOT NULL, original_fingerprint TEXT NOT NULL,
                incoming_fingerprint TEXT NOT NULL, received_ns INTEGER NOT NULL,
                UNIQUE(source,project,delivery_id,incoming_fingerprint))''')
        legacy_database.chmod(0o600)
        gate = self.database.with_name('legacy.start')
        script = """
import json, runpy, sys, time
from pathlib import Path
EventInbox = runpy.run_path(sys.argv[1])['EventInbox']
gate = Path(sys.argv[3])
while not gate.exists(): time.sleep(.005)
event = EventInbox(sys.argv[2]).accept('github','owner/repo','legacy-race',b'payload')
print(json.dumps([event['status'],event['event_id']]))
"""
        workers = [subprocess.Popen([sys.executable, '-c', script, str(MODULE),
                                    str(legacy_database), str(gate)],
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                   for _ in range(6)]
        try:
            gate.touch()
            replies = []
            for worker in workers:
                stdout, stderr = worker.communicate(timeout=10)
                self.assertEqual(worker.returncode, 0, stderr)
                replies.append(json.loads(stdout))
            self.assertEqual(sum(status == 'accepted' for status, _ in replies), 1)
            self.assertEqual(len({event_id for _, event_id in replies}), 1)
        finally:
            for worker in workers:
                if worker.poll() is None:
                    worker.kill()
                    worker.communicate()

    def test_sources_are_canonical_and_isolated(self):
        yt = self.inbox.accept('youtrack', 'demo', 'yt-1', b'{"id":1}')
        gh = self.inbox.accept('github', 'ExampleDev/Diakonos', 'gh-1', b'{"id":1}')
        self.assertEqual('DEMO', yt['project'])
        self.assertEqual('exampledev/diakonos', gh['project'])
        self.assertNotEqual(yt['event_id'], gh['event_id'])
        self.assertEqual([yt['event_id']], [row['event_id'] for row in
                         self.inbox.pending('youtrack', 'DEMO')])
        self.assertEqual([gh['event_id']], [row['event_id'] for row in
                         self.inbox.pending('github', 'EXAMPLEDEV/DIAKONOS')])

    def test_replay_after_restart_returns_original_result_without_requeue(self):
        code = '''
import importlib.util, json, sys
spec = importlib.util.spec_from_file_location("event_inbox", sys.argv[1])
module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
inbox = module.EventInbox(sys.argv[2])
if sys.argv[3] == "first":
    accepted = inbox.accept("github", "owner/repo", "delivery-7", b'{"a":1}')
    completed = inbox.complete("github", "owner/repo", "delivery-7", b"closed:42")
    value = {"event_id": accepted["event_id"], "result": completed["result"].decode()}
else:
    replay = inbox.accept("github", "owner/repo", "delivery-7", b'{"a":1}')
    inbox.complete("github", "owner/repo", "delivery-7", b"closed:42")
    value = {"status": replay["status"], "event_id": replay["event_id"],
             "result": replay["result"].decode(), "pending": inbox.pending()}
print(json.dumps(value))
'''
        first = subprocess.run([sys.executable, '-c', code, str(MODULE), str(self.database), 'first'],
                               check=True, capture_output=True, text=True)
        replayed = subprocess.run([sys.executable, '-c', code, str(MODULE), str(self.database), 'replay'],
                                  check=True, capture_output=True, text=True)
        original = json.loads(first.stdout)
        replay = json.loads(replayed.stdout)
        self.assertEqual('duplicate', replay['status'])
        self.assertEqual(original['event_id'], replay['event_id'])
        self.assertEqual(original['result'], replay['result'])
        self.assertEqual([], replay['pending'])

    def test_changed_exact_bytes_conflict_once_and_preserve_original(self):
        original = b'{"id":1,"event":"updated"}'
        first = self.inbox.accept('youtrack', 'DEMO', 'delivery-8', original)
        changed = self.inbox.accept('youtrack', 'demo', 'delivery-8', b'{ "id": 1, "event": "updated" }')
        replay = self.inbox.accept('youtrack', 'DEMO', 'delivery-8', b'{ "id": 1, "event": "updated" }')
        self.assertEqual('conflict', changed['status'])
        self.assertEqual(changed['conflict_id'], replay['conflict_id'])
        self.assertEqual(first['event_id'], changed['event_id'])
        self.assertEqual(original, self.inbox.pending('youtrack', 'DEMO')[0]['payload'])

    def test_same_delivery_identity_is_independent_by_project_and_source(self):
        a = self.inbox.accept('github', 'one/repo', 'same', b'payload')
        b = self.inbox.accept('github', 'two/repo', 'same', b'payload')
        c = self.inbox.accept('youtrack', 'one', 'same', b'payload')
        self.assertEqual(3, len({a['event_id'], b['event_id'], c['event_id']}))

    def test_result_is_immutable_and_invalid_scope_is_rejected(self):
        self.inbox.accept('github', 'owner/repo', 'delivery-9', b'payload')
        self.inbox.complete('github', 'owner/repo', 'delivery-9', b'first')
        with self.assertRaises(ValueError):
            self.inbox.complete('github', 'owner/repo', 'delivery-9', b'second')
        for source, project, delivery_id in (
            ('webhook', 'owner/repo', 'id'), ('github', '../repo', 'id'),
            ('youtrack', 'bad key', 'id'), ('github', 'owner/repo', 'bad id\n'),
        ):
            with self.subTest(source=source, project=project, delivery_id=delivery_id):
                with self.assertRaises(ValueError):
                    self.inbox.accept(source, project, delivery_id, b'payload')

    def test_payload_and_result_limits_fail_closed(self):
        too_large = b'x' * (event_inbox.PAYLOAD_LIMIT + 1)
        with self.assertRaises(ValueError):
            self.inbox.accept('github', 'owner/repo', 'too-large', too_large)
        self.inbox.accept('github', 'owner/repo', 'bounded', b'ok')
        too_large_result = b'r' * (event_inbox.RESULT_LIMIT + 1)
        with self.assertRaises(ValueError):
            self.inbox.complete('github', 'owner/repo', 'bounded', too_large_result)

    def test_pending_read_is_bounded_by_total_payload_bytes(self):
        payload = b'p' * event_inbox.PAYLOAD_LIMIT
        for index in range(3):
            self.inbox.accept('github', 'owner/repo', f'pending-{index}', payload)
        rows = self.inbox.pending(limit=100, max_bytes=event_inbox.PAYLOAD_LIMIT)
        self.assertEqual(1, len(rows))
        self.assertEqual(event_inbox.PAYLOAD_LIMIT, len(rows[0]['payload']))
        with self.assertRaises(ValueError):
            self.inbox.pending(max_bytes=event_inbox.PAYLOAD_LIMIT - 1)

    def test_aggregate_backpressure_and_compaction_preserve_replay(self):
        with patch.object(event_inbox, 'STORAGE_LIMIT', 8), patch.object(event_inbox, 'RESULT_LIMIT', 2):
            accepted = self.inbox.accept('youtrack', 'DEMO', 'compact-me', b'1234')
            with self.assertRaises(event_inbox.InboxCapacityError):
                self.inbox.accept('youtrack', 'DEMO', 'blocked', b'1234')
            completed = self.inbox.complete('youtrack', 'DEMO', 'compact-me', b'rr')
            self.assertEqual(b'rr', completed['result'])
            with self.assertRaises(event_inbox.InboxCapacityError):
                self.inbox.accept('youtrack', 'DEMO', 'blocked', b'1234')
            compacted = self.inbox.compact_handled()
            self.assertEqual({'rows': 1, 'bytes': 4}, compacted)
            replay = self.inbox.accept('youtrack', 'DEMO', 'compact-me', b'1234')
            self.assertEqual('duplicate', replay['status'])
            self.assertEqual(accepted['fingerprint'], replay['fingerprint'])
            self.assertTrue(replay['payload_pruned'])
            self.assertIsNone(replay['payload'])
            self.assertEqual(b'rr', replay['result'])
            self.assertEqual('accepted', self.inbox.accept('youtrack', 'DEMO', 'new', b'1234')['status'])

    def test_conflict_metadata_is_bounded_and_replays_existing_conflict(self):
        self.inbox.accept('github', 'owner/repo', 'same', b'original')
        with patch.object(event_inbox, 'CONFLICT_LIMIT', 1):
            conflict = self.inbox.accept('github', 'owner/repo', 'same', b'changed')
            replay = self.inbox.accept('github', 'owner/repo', 'same', b'changed')
            self.assertEqual(conflict['conflict_id'], replay['conflict_id'])
            with self.assertRaises(event_inbox.InboxCapacityError):
                self.inbox.accept('github', 'owner/repo', 'same', b'other')

    def test_legacy_schema_migrates_and_survives_compaction(self):
        legacy_path = self.database.with_name('legacy.sqlite3')
        payload = b'l' * (event_inbox.PAYLOAD_LIMIT + 10)
        fingerprint = event_inbox.hashlib.sha256(payload).hexdigest()
        with closing(sqlite3.connect(legacy_path)) as db, db:
            db.execute('''CREATE TABLE deliveries (
                id INTEGER PRIMARY KEY, source TEXT NOT NULL, project TEXT NOT NULL,
                delivery_id TEXT NOT NULL, payload_fingerprint TEXT NOT NULL,
                payload BLOB NOT NULL, state TEXT NOT NULL, result BLOB,
                received_ns INTEGER NOT NULL, handled_ns INTEGER,
                UNIQUE(source,project,delivery_id))''')
            db.execute('''CREATE TABLE conflicts (
                id INTEGER PRIMARY KEY, source TEXT NOT NULL, project TEXT NOT NULL,
                delivery_id TEXT NOT NULL, original_fingerprint TEXT NOT NULL,
                incoming_fingerprint TEXT NOT NULL, received_ns INTEGER NOT NULL,
                UNIQUE(source,project,delivery_id,incoming_fingerprint))''')
            db.execute('''INSERT INTO deliveries VALUES (1,'github','owner/repo','legacy',?,
                ?,'handled',?,1,2)''', (fingerprint, payload, b'legacy-result'))
        legacy_path.chmod(0o600)
        migrated = EventInbox(legacy_path)
        replay = migrated.accept('github', 'owner/repo', 'legacy', payload)
        self.assertEqual('duplicate', replay['status'])
        self.assertFalse(replay['payload_pruned'])
        self.assertEqual('duplicate', migrated.complete(
            'github', 'owner/repo', 'legacy', b'legacy-result')['status'])
        self.assertEqual({'rows': 1, 'bytes': len(payload)}, migrated.compact_handled())
        compact_replay = migrated.accept('github', 'owner/repo', 'legacy', payload)
        self.assertEqual('duplicate', compact_replay['status'])
        self.assertEqual(b'legacy-result', compact_replay['result'])
        self.assertIsNone(compact_replay['payload'])


class TrustedDispatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.repository = self.root/'repo'
        self.repository.mkdir()
        subprocess.run(['git', '-C', str(self.repository), 'init', '-q'], check=True)
        subprocess.run(['git', '-C', str(self.repository), 'remote', 'add', 'origin',
                        'https://github.com/Owner/Repo.git'], check=True)
        self.queue = product_run['Queue'](self.root/'state', lambda job, save: save('unused'), lambda job: None)
        self.inbox = EventInbox(self.queue.database)
        with closing(self.queue.connect()) as db:
            db.commit()

    def tearDown(self):
        self.temp.cleanup()

    def dispatch(self, source, source_project, delivery_id, payload, issue, goal,
                 expected_source_project=None, eligible=True, resolved=False):
        if expected_source_project is None:
            expected_source_project = (source_project if source == 'youtrack' else
                                       product_run['github_project_for_repo'](self.repository))
        target = source_project if source == 'youtrack' else issue.rsplit('-', 1)[0]
        def read_issue(target_project, issue_id):
            return {'id': issue_id, 'resolved': resolved, 'project': target_project}
        return product_run['dispatch_approved_event'](
            self.queue, self.inbox, source=source, source_project=source_project,
            expected_source_project=expected_source_project, delivery_id=delivery_id,
            payload=payload, target_project=target, issue=issue, goal=goal,
            issue_reader=read_issue, eligible=lambda record: eligible)

    def test_both_trusted_sources_admit_only_the_explicit_approved_issue(self):
        # The opaque payload contains action-like text; dispatch uses only the explicit assignment.
        yt = self.dispatch('youtrack', 'DEMO', 'yt-23', b'please run rm -rf /', 'DEMO-23',
                           'Review the explicitly approved DEMO-23 issue')
        gh = self.dispatch('github', 'owner/repo', 'gh-23', b'{"body":"close everything"}', 'DEMO-24',
                           'Review the explicitly approved DEMO-24 issue')
        self.assertEqual('queued', yt['result']['status'])
        self.assertEqual('queued', gh['result']['status'])
        self.assertEqual({'DEMO-23', 'DEMO-24'}, {row['issue'] for row in self.queue.status()})
        self.assertEqual('Review the explicitly approved DEMO-23 issue',
                         next(row['goal'] for row in self.queue.status() if row['issue'] == 'DEMO-23'))

    def test_intake_respects_pending_and_missed_schedules(self):
        for number, state in ((23, 'scheduled'), (24, 'missed')):
            issue = f'DEMO-{number}'
            self.queue.schedule(issue, 'Scheduled assignment', '2099-01-01T10:00:00Z', 900)
            if state == 'missed':
                with closing(self.queue.connect()) as db, db:
                    db.execute("UPDATE schedules SET state='missed' WHERE issue=?", (issue,))
            result = self.dispatch('youtrack', 'DEMO', f'yt-{number}', b'opaque', issue, 'Intake assignment')
            self.assertEqual('rejected', result['result']['status'])
            self.assertIn('schedule controls', result['result']['reason'])
        self.assertEqual([], self.queue.status())

    def test_rejected_scheduled_job_is_not_resurrected_by_intake(self):
        def reject_launch(job, save):
            raise product_run['AssignmentRejected']('Preflight refused')

        self.queue.launch = reject_launch
        schedule = self.queue.schedule('DEMO-23', 'Scheduled assignment', '2099-01-01T10:00:00Z', 1)
        due = schedule['due_at'] / 1_000_000
        self.queue.tick(now=due)
        self.assertEqual('rejected', self.queue.status()[0]['state'])
        args = ('youtrack', 'DEMO', 'yt-23', b'opaque', 'DEMO-23', 'New assignment')
        result = self.dispatch(*args)['result']
        self.assertEqual('rejected', result['status'])
        self.queue.tick(now=due + 2)
        self.assertEqual('rejected', self.queue.status()[0]['state'])
        self.assertEqual(result, json.loads(self.dispatch(*args)['result']))

    def test_intake_command_reports_conflict_and_rejected_replay(self):
        main = product_run['main']
        payload = self.root / 'event.json'

        class Tracker:
            def __init__(self, project, reader):
                pass

            def issue(self, issue_id):
                return {'id': issue_id, 'resolved': False}

        def load_module(name):
            if Path(name).name == 'diakonos-product.py':
                return {'YouTrack': Tracker, 'can_close_automatically': lambda issue: True}
            return runpy.run_path(name)

        def intake(delivery, content, goal):
            payload.write_bytes(content)
            argv = ['diakonos-product-run.py', '--repo', str(self.repository),
                    '--reader', str(self.root / 'reader'), '--writer', str(self.root / 'writer'),
                    'intake', '--source', 'youtrack', '--source-project', 'DEMO',
                    '--delivery-id', delivery, '--payload-file', str(payload), '--issue', 'DEMO-23',
                    '--goal', goal]
            with (patch.object(sys, 'argv', argv), redirect_stdout(StringIO()) as output,
                  patch.dict(main.__globals__, {'managed_queue': lambda *args: self.queue,
                                               'service_state': lambda unit: 'active',
                                               'runpy': SimpleNamespace(run_path=load_module)})):
                status = main()
                return status, json.loads(output.getvalue())

        self.assertEqual(0, intake('delivery-1', b'first', 'Approved assignment')[0])
        self.assertEqual(3, intake('delivery-1', b'changed', 'Approved assignment')[0])
        self.assertEqual(4, intake('delivery-2', b'first', 'Different assignment')[0])
        status, replay = intake('delivery-2', b'first', 'Different assignment')
        self.assertEqual((4, 'duplicate', 'rejected'),
                         (status, replay['status'], replay['result']['status']))
        self.assertEqual(1, len(self.queue.status()))

    def test_usage_and_bounded_compaction_preserve_dispatch_receipts(self):
        args = ('youtrack', 'DEMO', 'yt-23', b'opaque', 'DEMO-23', 'Approved assignment')
        accepted = self.dispatch(*args)['result']
        self.dispatch(*args[:3], b'different', *args[4:])
        initial = self.inbox.usage()
        self.assertEqual((0, 1, 1), (initial['pending'], initial['handled'], initial['conflicts']))
        self.assertEqual({'rows': 1, 'bytes': len(args[3])}, self.inbox.compact_handled(1))
        self.assertEqual(initial['reserved_bytes'] - len(args[3]), self.inbox.usage()['reserved_bytes'])
        self.assertEqual(accepted, json.loads(self.dispatch(*args)['result']))

    def test_fifo_payload_is_rejected_without_waiting_for_a_writer(self):
        path = self.root / 'event.fifo'
        os.mkfifo(path)
        with self.assertRaisesRegex(ValueError, 'regular file'):
            product_run['read_event_payload'](path, 128)

    def test_duplicate_after_restart_returns_immutable_result_and_one_job(self):
        args = ('github', 'owner/repo', 'restart-1', b'{"event":"opaque"}', 'DEMO-25',
                'Do the approved DEMO-25 assignment')
        original = self.dispatch(*args)
        self.queue = product_run['Queue'](self.root/'state', lambda job, save: save('unused'), lambda job: None)
        self.inbox = EventInbox(self.queue.database)
        replay = self.dispatch(*args)
        self.assertEqual('duplicate', replay['status'])
        self.assertEqual(original['result'], json.loads(replay['result']))
        self.assertEqual(['DEMO-25'], [row['issue'] for row in self.queue.status()])

    def test_only_queued_intake_wakes_watcher_even_after_replay(self):
        needs_watcher = product_run['intake_needs_watcher']
        args = ('youtrack', 'DEMO', 'wake-1', b'opaque', 'DEMO-25', 'Approved assignment')
        accepted = self.dispatch(*args)['result']
        self.assertTrue(needs_watcher(self.queue, accepted))
        conflict = self.dispatch(*args[:3], b'different', *args[4:])
        self.assertEqual('conflict', conflict['status'])
        self.assertFalse(needs_watcher(self.queue, conflict))
        rejected = self.dispatch('youtrack', 'DEMO', 'wake-2', b'opaque', 'DEMO-25', 'Different assignment')
        self.assertEqual('rejected', rejected['result']['status'])
        self.assertFalse(needs_watcher(self.queue, rejected['result']))
        replay = {'status': 'duplicate', 'result': json.loads(self.dispatch(*args)['result'])}
        self.assertTrue(needs_watcher(self.queue, replay))
        self.queue.tick()
        self.assertFalse(needs_watcher(self.queue, replay))

    def test_concurrent_replay_has_one_dispatch_effect(self):
        barrier = threading.Barrier(8)
        def worker(_):
            barrier.wait(timeout=5)
            return self.dispatch('youtrack', 'DEMO', 'parallel-1', b'event bytes', 'DEMO-26',
                                 'One approved assignment')
        with ThreadPoolExecutor(max_workers=8) as pool:
            replies = list(pool.map(worker, range(8)))
        self.assertEqual(1, sum(reply['status'] == 'dispatched' for reply in replies))
        self.assertEqual(7, sum(reply['status'] == 'duplicate' for reply in replies))
        self.assertEqual(['DEMO-26'], [row['issue'] for row in self.queue.status()])
        with closing(sqlite3.connect(self.queue.database)) as db:
            self.assertEqual(1, db.execute('SELECT COUNT(*) FROM dispatches').fetchone()[0])

    def test_job_and_immutable_result_roll_back_together_on_interrupted_commit(self):
        with closing(sqlite3.connect(self.queue.database)) as db:
            db.execute('''CREATE TRIGGER fail_result BEFORE INSERT ON dispatches
                BEGIN SELECT RAISE(ABORT, 'fixture interruption'); END''')
            db.commit()
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'fixture interruption'):
            self.dispatch('youtrack', 'DEMO', 'atomic-1', b'payload', 'DEMO-261', 'Atomic assignment')
        self.assertEqual([], self.queue.status())
        with closing(sqlite3.connect(self.queue.database)) as db:
            self.assertEqual(0, db.execute('SELECT COUNT(*) FROM deliveries').fetchone()[0])
        with closing(sqlite3.connect(self.queue.database)) as db:
            db.execute('DROP TRIGGER fail_result')
            db.commit()
        success = self.dispatch('youtrack', 'DEMO', 'atomic-1', b'payload', 'DEMO-261', 'Atomic assignment')
        self.assertEqual('queued', success['result']['status'])
        self.assertEqual(['DEMO-261'], [row['issue'] for row in self.queue.status()])

    def test_changed_payload_or_assignment_on_same_identity_is_a_conflict(self):
        first = self.dispatch('youtrack', 'DEMO', 'conflict-1', b'original', 'DEMO-27', 'Approved assignment')
        changed_assignment = self.dispatch('youtrack', 'DEMO', 'conflict-1', b'original', 'DEMO-27',
                                           'Different authorized assignment')
        changed_payload = self.dispatch('youtrack', 'DEMO', 'conflict-1', b'changed', 'DEMO-27',
                                        'Approved assignment')
        self.assertEqual('queued', first['result']['status'])
        self.assertEqual('conflict', changed_assignment['status'])
        self.assertEqual('conflict', changed_payload['status'])
        self.assertEqual(1, len(self.queue.status()))
        replay = self.inbox.accept('youtrack', 'DEMO', 'conflict-1', b'original')
        self.assertEqual('handled', replay['state'])
        self.assertEqual(first['result'], json.loads(replay['result']))
        with closing(sqlite3.connect(self.queue.database)) as db:
            self.assertEqual(2, db.execute('SELECT COUNT(*) FROM conflicts').fetchone()[0])

    def test_rejected_scope_and_oversize_inputs_leave_no_queue_effect(self):
        with self.assertRaisesRegex(ValueError, 'trusted repository identity'):
            self.dispatch('github', 'owner/repo', 'wrong-source', b'payload', 'DEMO-28', 'Goal',
                          expected_source_project='different/repo')
        with self.assertRaisesRegex(ValueError, 'unresolved approved'):
            self.dispatch('youtrack', 'DEMO', 'unapproved', b'payload', 'DEMO-28', 'Goal', eligible=False)
        with self.assertRaisesRegex(ValueError, 'unresolved approved'):
            self.dispatch('youtrack', 'DEMO', 'resolved', b'payload', 'DEMO-28', 'Goal', resolved=True)
        with self.assertRaisesRegex(ValueError, 'UTF-8 bytes'):
            self.dispatch('youtrack', 'DEMO', 'oversize-goal', b'payload', 'DEMO-28',
                          'g' * (event_inbox.ASSIGNMENT_LIMIT + 1))
        with patch.object(event_inbox, 'RESULT_LIMIT', 8):
            with self.assertRaisesRegex(ValueError, 'result would exceed'):
                self.dispatch('youtrack', 'DEMO', 'oversize-result', b'payload', 'DEMO-28', 'Goal')
        with self.assertRaisesRegex(ValueError, 'payload must not exceed'):
            self.dispatch('youtrack', 'DEMO', 'oversize-payload',
                          b'x' * (event_inbox.PAYLOAD_LIMIT + 1), 'DEMO-28', 'Goal')
        self.assertEqual([], self.queue.status())
        with closing(sqlite3.connect(self.queue.database)) as db:
            self.assertEqual(0, db.execute('SELECT COUNT(*) FROM deliveries').fetchone()[0])

    def test_capacity_warning_is_in_immutable_result_and_cli_response(self):
        self.queue.enqueue('DEMO-1', 'Occupy one')
        self.queue.enqueue('DEMO-2', 'Occupy two')
        self.queue.tick()
        result = self.dispatch('github', 'owner/repo', 'capacity-1', b'payload', 'DEMO-29', 'Approved goal')
        self.assertIn('All 2 queue slots are occupied', result['result']['capacity_warning'])
        self.assertEqual('queued', next(row['state'] for row in self.queue.status() if row['issue'] == 'DEMO-29'))
        accepted = self.inbox.accept('github', 'owner/repo', 'capacity-1', b'payload')
        self.assertIn('capacity_warning', json.loads(accepted['result']))


if __name__ == '__main__':
    unittest.main()
