import os
from contextlib import closing
import runpy
import tempfile
import subprocess
import sys
import sqlite3
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

runtime = runpy.run_path(str(Path(__file__).resolve().parents[1]/'src/runtime/diakonos-product-run.py'))


class ProductQueueTest(unittest.TestCase):
    def test_schedule_is_timezone_qualified_durable_and_idempotent(self):
        with tempfile.TemporaryDirectory() as work:
            launches, writebacks = [], []
            def launch(job, save):
                launches.append(job['issue'])
                save('scope-' + job['issue'])
            def merged(job):
                return {'scope': job['scope'], 'sha': 'a' * 40, 'merge': 'b' * 40}
            def writeback(job):
                writebacks.append(job['issue'])
                return {'merge': 'b' * 40}
            queue = runtime['Queue'](Path(work), launch, merged, writeback)
            when = '2030-01-15T09:30:00+02:00'
            row = queue.schedule('demo-23', 'Run the approved issue', when)
            self.assertEqual(row['state'], 'scheduled')
            equivalent = queue.schedule('DEMO-23', 'Run the approved issue', '2030-01-15T07:30:00Z')
            self.assertEqual(equivalent['result'], 'already-scheduled')
            self.assertEqual(row['max_lateness'], runtime['MAX_SCHEDULE_LATENESS'])
            with self.assertRaisesRegex(ValueError, 'timezone'):
                queue.schedule('DEMO-24', 'No local-time ambiguity', '2030-01-15T09:30:00')
            with self.assertRaisesRegex(ValueError, 'different pending schedule'):
                queue.schedule('DEMO-23', 'Different assignment', when)
            with self.assertRaisesRegex(ValueError, 'pending schedule'):
                queue.enqueue('DEMO-23', 'Do not bypass schedule')

            reopened = runtime['Queue'](Path(work), launch, merged, writeback)
            reopened.tick(now=row['due_at'] / 1_000_000 - 1)
            self.assertEqual(launches, [])
            reopened.tick(now=row['due_at'] / 1_000_000)
            self.assertEqual(launches, ['DEMO-23'])
            self.assertEqual(reopened.status()[0]['state'], 'active')
            self.assertEqual(reopened.schedule_check('DEMO-23', 'Run the approved issue', when)['result'],
                             'already-active')
            reopened.tick(now=row['due_at'] / 1_000_000)
            self.assertEqual(reopened.status()[0]['state'], 'merged')
            self.assertEqual(reopened.schedule_check('DEMO-23', 'Run the approved issue', when)['result'],
                             'already-complete')
            self.assertEqual(writebacks, ['DEMO-23'])
            # Replaying the same due tick after restart leaves one durable job.
            reopened = runtime['Queue'](Path(work), launch, merged, writeback)
            reopened.tick(now=row['due_at'] / 1_000_000)
            self.assertEqual(launches, ['DEMO-23'])
            self.assertEqual(writebacks, ['DEMO-23'])
            self.assertEqual(reopened.schedule_status()[0]['state'], 'enqueued')

    def test_only_pending_schedule_can_be_cancelled_and_can_be_replaced(self):
        with tempfile.TemporaryDirectory() as work:
            queue = runtime['Queue'](Path(work), lambda job, save: save('scope'), lambda job: None)
            queue.schedule('DEMO-31', 'Cancel this pending run', '2030-01-15T07:30:00Z')
            cancelled = queue.cancel_schedule('DEMO-31')
            self.assertEqual(cancelled['state'], 'cancelled')
            with self.assertRaisesRegex(ValueError, 'pending schedule'):
                queue.cancel_schedule('DEMO-31')
            queue.schedule('DEMO-31', 'Replacement run', '2030-01-16T07:30:00Z')
            self.assertEqual(queue.schedule_status()[0]['state'], 'scheduled')

    def test_due_read_is_serialized_with_cancellation(self):
        with tempfile.TemporaryDirectory() as work:
            queue = runtime['Queue'](Path(work), lambda job, save: self.fail('Cancelled issue launched'),
                                     lambda job: None)
            schedule = queue.schedule('DEMO-30', 'Cancel before promotion', '2030-01-15T07:30:00Z')
            promote = queue._enqueue_due
            def checked_promotion(db, now):
                self.assertTrue(db.in_transaction)
                with closing(sqlite3.connect(queue.database, timeout=0)) as contender:
                    with self.assertRaisesRegex(sqlite3.OperationalError, 'locked'):
                        contender.execute('BEGIN IMMEDIATE')
                promote(db, now)
            queue._enqueue_due = checked_promotion
            queue.cancel_schedule('DEMO-30')
            queue.tick(now=schedule['due_at']/1_000_000)
            self.assertEqual(queue.status(), [])

    def test_cancelled_schedule_cannot_overwrite_an_ordinary_job(self):
        with tempfile.TemporaryDirectory() as work:
            launched = []
            queue = runtime['Queue'](Path(work), lambda job, save: launched.append(job['issue']), lambda job: None)
            when = '2030-01-15T07:30:00Z'
            due = queue.schedule('DEMO-30', 'Cancel before enqueue', when)['due_at']/1_000_000
            queue.cancel_schedule('DEMO-30')
            queue.enqueue('DEMO-30', 'Ordinary assignment')
            with self.assertRaisesRegex(ValueError, 'queue record'):
                queue.schedule('DEMO-30', 'Do not overwrite', when)
            with closing(queue.connect()) as db, db:
                # A database written by the previous watcher can still hold this collision.
                db.execute("UPDATE schedules SET state='scheduled' WHERE issue='DEMO-30'")
            queue.schedule('DEMO-31', 'Unrelated due assignment', when)
            queue.tick(now=due)
            self.assertEqual(launched, ['DEMO-30', 'DEMO-31'])
            self.assertEqual(queue.schedule_status()[0]['state'], 'missed')
            with self.assertRaisesRegex(ValueError, 'queue record|Only a missed'):
                queue.reschedule('DEMO-30', when)

    def test_queued_schedule_can_be_cancelled_or_expire_before_launch(self):
        with tempfile.TemporaryDirectory() as work:
            launched=[]
            queue = runtime['Queue'](Path(work), lambda job, save: launched.append(job['issue']), lambda job: None)
            queue.enqueue('DEMO-1', 'Take first slot')
            queue.enqueue('DEMO-2', 'Take second slot')
            when = '2030-01-15T07:30:00Z'
            due = queue.schedule('DEMO-32', 'Will be cancelled in queue', when, 1)['due_at']/1_000_000
            queue.schedule('DEMO-33', 'Will be late in queue', when, 1)
            queue.tick(now=due)
            self.assertEqual(launched, ['DEMO-1', 'DEMO-2'])
            self.assertEqual(queue.cancel_schedule('DEMO-32')['state'], 'cancelled')
            queue.tick(now=due+2)
            self.assertEqual({row['issue']:row['state'] for row in queue.schedule_status()},
                             {'DEMO-32':'cancelled', 'DEMO-33':'missed'})
            self.assertEqual([row['issue'] for row in queue.status()], ['DEMO-1', 'DEMO-2'])
            self.assertEqual(launched, ['DEMO-1', 'DEMO-2'])

    def test_schedule_retry_is_idempotent_for_existing_active_and_completed_jobs(self):
        with tempfile.TemporaryDirectory() as work:
            receipt = {'merge': 'b' * 40}
            queue = runtime['Queue'](Path(work), lambda job, save: save('scope'),
                                     lambda job: receipt)
            queue.enqueue('DEMO-36', 'Already dispatched')
            queue.tick()
            result = queue.schedule('DEMO-36', 'Duplicate active request', '2030-01-15T07:30:00Z')
            self.assertEqual(result['result'], 'already-active')
            self.assertEqual(queue.schedule_status(), [])
            queue.tick()
            result = queue.schedule('DEMO-36', 'Duplicate completed request', '2030-01-15T07:30:00Z')
            self.assertEqual(result['result'], 'already-complete')
            self.assertEqual(queue.schedule_status(), [])

    def test_missed_schedule_never_replays_until_explicitly_rescheduled(self):
        with tempfile.TemporaryDirectory() as work:
            launches = []
            queue = runtime['Queue'](Path(work), lambda job, save: launches.append(job['issue']), lambda job: None)
            original = queue.schedule('DEMO-32', 'Do not replay after reboot', '2030-01-15T07:30:00Z')
            due = original['due_at'] / 1_000_000
            queue.tick(now=due + runtime['MAX_SCHEDULE_LATENESS'] + 1)
            self.assertEqual(queue.schedule_status()[0]['state'], 'missed')
            self.assertEqual(queue.status(), [])
            queue = runtime['Queue'](Path(work), lambda job, save: launches.append(job['issue']), lambda job: None)
            queue.tick(now=due + 2 * runtime['MAX_SCHEDULE_LATENESS'])
            self.assertEqual(queue.schedule_status()[0]['state'], 'missed')
            with self.assertRaisesRegex(ValueError, 'explicit reschedule'):
                queue.schedule('DEMO-32', 'Do not replay after reboot', '2030-01-16T07:30:00Z')
            with self.assertRaisesRegex(ValueError, 'timezone'):
                runtime['schedule_microseconds']('9999-12-31T23:59:59-23:59')
            with self.assertRaisesRegex(ValueError, 'Maximum schedule lateness'):
                queue.reschedule('DEMO-32', '2030-01-16T07:30:00Z', 0)
            new_schedule = queue.reschedule('DEMO-32', '2030-01-16T07:30:00Z')
            self.assertEqual(new_schedule['state'], 'scheduled')
            queue.tick(now=new_schedule['due_at'] / 1_000_000)
            self.assertEqual(launches, ['DEMO-32'])

    def test_rejected_unscoped_job_can_be_scheduled_again(self):
        with tempfile.TemporaryDirectory() as work:
            attempts = []
            def reject(job, save):
                attempts.append(job['issue'])
                if len(attempts) <= 2:
                    raise runtime['AssignmentRejected']('Not approved during this attempt')
                save('retry-scope')
            queue = runtime['Queue'](Path(work), reject, lambda job: None)
            queue.enqueue('DEMO-33', 'Initial assignment')
            queue.tick()
            self.assertEqual(queue.status()[0]['state'], 'rejected')
            row = queue.schedule('DEMO-33', 'Approved retry', '2030-01-15T07:30:00Z')
            self.assertEqual(row['retry_rejected'], 1)
            queue = runtime['Queue'](Path(work), reject, lambda job: None)
            queue.tick(now=row['due_at'] / 1_000_000 - 1)
            self.assertEqual(queue.status()[0]['state'], 'rejected')
            queue.tick(now=row['due_at'] / 1_000_000)
            self.assertEqual(queue.status()[0]['state'], 'rejected')
            new_schedule = queue.schedule('DEMO-33', 'Approved retry', '2030-01-16T07:30:00Z')
            self.assertEqual(new_schedule['retry_rejected'], 1)
            queue.tick(now=new_schedule['due_at'] / 1_000_000)
            self.assertEqual(queue.status()[0]['state'], 'active')
            self.assertEqual(attempts, ['DEMO-33', 'DEMO-33', 'DEMO-33'])

    def test_enqueued_but_waiting_schedule_is_not_reported_as_successful_replay(self):
        with tempfile.TemporaryDirectory() as work:
            queue = runtime['Queue'](Path(work), lambda job, save: save('occupied'), lambda job: None)
            queue.enqueue('DEMO-1', 'Occupy slot one')
            queue.enqueue('DEMO-2', 'Occupy slot two')
            queue.tick()
            schedule = queue.schedule('DEMO-34', 'Queue behind active jobs', '2030-01-15T07:30:00Z')
            queue.tick(now=schedule['due_at'] / 1_000_000)
            with self.assertRaisesRegex(ValueError, 'not active or complete'):
                queue.schedule_check('DEMO-34', 'Queue behind active jobs', '2030-01-15T07:30:00Z')
            with self.assertRaisesRegex(ValueError, 'enqueued but its job'):
                queue.enqueue('DEMO-34', 'Do not bypass due queue')
            self.assertEqual(queue.cancel_schedule('DEMO-34')['state'], 'cancelled')
            self.assertNotIn('DEMO-34', [job['issue'] for job in queue.status()])

    def test_existing_schedule_schema_migrates_with_pilot_defaults(self):
        with tempfile.TemporaryDirectory() as work:
            database = Path(work)/'dispatch.sqlite'
            with closing(sqlite3.connect(database)) as db, db:
                db.execute('CREATE TABLE jobs (issue TEXT UNIQUE NOT NULL, goal TEXT NOT NULL, scope TEXT, state TEXT NOT NULL DEFAULT \'queued\', error TEXT)')
                db.execute('CREATE TABLE schedules (issue TEXT PRIMARY KEY NOT NULL, goal TEXT NOT NULL, due_at INTEGER NOT NULL, state TEXT NOT NULL DEFAULT \'scheduled\')')
                db.execute('INSERT INTO schedules(issue,goal,due_at) VALUES (?,?,?)',
                           ('DEMO-35', 'Old pending schedule', 1_893_456_000_000_000))
            queue = runtime['Queue'](Path(work), lambda job, save: save('scope'), lambda job: None)
            row, = queue.schedule_status()
            self.assertEqual(row['max_lateness'], runtime['MAX_SCHEDULE_LATENESS'])
            self.assertEqual(row['retry_rejected'], 0)
            queue.tick(now=1_893_456_000)
            self.assertEqual(queue.status()[0]['state'], 'active')

    def test_scheduled_issue_uses_normal_two_slot_admission(self):
        with tempfile.TemporaryDirectory() as work:
            launches = []
            allow_merge = False
            def launch(job, save):
                launches.append(job['issue'])
                save('scope-' + job['issue'])
            def merged(job):
                return ({'merge': 'b' * 40} if allow_merge and job['issue'] in ('DEMO-1', 'DEMO-2') else None)
            queue = runtime['Queue'](Path(work), launch, merged, lambda job: {'merge': 'b' * 40})
            queue.enqueue('DEMO-1', 'First')
            queue.enqueue('DEMO-2', 'Second')
            queue.tick()
            self.assertEqual(launches, ['DEMO-1', 'DEMO-2'])
            schedule = queue.schedule('DEMO-23', 'Scheduled third issue', '2030-01-15T07:30:00Z')
            queue.tick(now=schedule['due_at'] / 1_000_000)
            self.assertEqual(launches, ['DEMO-1', 'DEMO-2'])
            self.assertEqual([job['state'] for job in queue.status()], ['active', 'active', 'queued'])
            allow_merge = True
            queue.tick(now=schedule['due_at'] / 1_000_000)
            self.assertEqual(launches, ['DEMO-1', 'DEMO-2', 'DEMO-23'])
            self.assertEqual(queue.status()[-1]['state'], 'active')

    def test_lost_close_reply_never_recloses_reopened_issue(self):
        issue = 'DEMO-7'
        receipt = {'sha': 'a' * 40, 'merge': 'b' * 40}
        attempted, resolved, writes = [], [], []
        def close(client, issue_id, reviewed, merge, *, verify_only=False):
            if verify_only:
                return {'issue': issue_id, 'status': 'already-applied' if resolved else 'unresolved'}
            self.assertTrue(attempted)
            writes.append(issue_id)
            resolved.append(True)
            raise OSError('Response lost after state update')
        tracker = {'writeback': lambda *args: {
            'issue': issue, 'status': 'already-applied',
            'reviewed_sha': receipt['sha'], 'merge_sha': receipt['merge'],
        }, 'close_verified_issue': close}
        complete = runtime['writeback_and_close']
        with self.assertRaises(OSError):
            complete(tracker, None, issue, receipt, remember_close_attempt=lambda: attempted.append(True))
        self.assertEqual(complete(tracker, None, issue, receipt, close_attempted=True)['status'], 'already-applied')
        resolved.clear()
        with self.assertRaises(runtime['ManualClosureRequired']):
            complete(tracker, None, issue, receipt, close_attempted=True)
        self.assertEqual(writes, [issue])

    def test_manual_closure_releases_slot_without_retrying(self):
        for failure_stage in ('active', 'writeback'):
            with self.subTest(stage=failure_stage), tempfile.TemporaryDirectory() as temporary:
                checks = []
                def manual(record):
                    checks.append(record['issue'])
                    raise runtime['ManualClosureRequired']('Review the recorded merge manually')
                stops = []
                def retire(record):
                    stops.append(record['issue'])
                    if len(stops) == 1:
                        raise OSError('Stop unavailable')
                queue = runtime['Queue'](
                    Path(temporary), lambda job, save: save('scope'),
                    manual if failure_stage == 'active' else lambda job: True,
                    manual if failure_stage == 'writeback' else None, retire=retire,
                    cleanup=lambda job: self.fail('Manual closure must preserve worktrees'))
                queue.enqueue('DEMO-1', 'Review fixture')
                queue.tick()
                queue.tick()
                self.assertEqual(queue.status()[0]['state'], 'retiring-manual')
                queue.tick()
                self.assertEqual(stops, ['DEMO-1', 'DEMO-1'])
                self.assertEqual(checks, ['DEMO-1'])
                self.assertEqual(queue.status()[0]['state'], 'manual-close')
                self.assertEqual(queue.status()[0]['error'], 'Review the recorded merge manually')

    def test_writeback_does_not_close_if_merge_disappears_during_tracker_request(self):
        receipt = {'scope': 'fixture', 'sha': 'a' * 40, 'merge': 'b' * 40}
        writes = []
        def writeback(client, issue, reviewed, merge):
            writes.append(issue)
            return {'issue': issue, 'status': 'applied', 'reviewed_sha': reviewed, 'merge_sha': merge}
        def close(*args):
            self.fail('Issue closed after the receipt disappeared')
        with self.assertRaisesRegex(ValueError, 'receipt changed'):
            runtime['writeback_and_close']({'writeback': writeback, 'close_verified_issue': close},
                                          object(), 'DEMO-9', receipt, lambda: None)
        self.assertEqual(writes, ['DEMO-9'])

    def test_rejected_preflight_releases_slot_and_can_be_reassigned(self):
        with tempfile.TemporaryDirectory() as work:
            def launch(job, save):
                if job['goal'] == 'no signer':
                    raise runtime['AssignmentRejected']('Project signer is not enrolled')
                save('fixture-scope')
            queue = runtime['Queue'](Path(work), launch, lambda job: False)
            queue.enqueue('DEMO-9', 'no signer')
            queue.tick()
            self.assertEqual(queue.status()[0]['state'], 'rejected')
            self.assertIsNone(queue.status()[0]['scope'])
            queue.enqueue('DEMO-9', 'now enrolled')
            queue.tick()
            self.assertEqual(queue.status()[0]['state'], 'active')

    def test_active_job_recovers_its_watcher_without_relaunching_agents(self):
        with tempfile.TemporaryDirectory() as work:
            launched, recovered = [], []
            def launch(job, save):
                launched.append(job['issue'])
                save('existing-scope')
            def recover(job):
                recovered.append(job['scope'])
            queue = runtime['Queue'](Path(work), launch, lambda job: None, recover=recover)
            queue.enqueue('DEMO-9', 'fix watcher recovery')
            queue.tick()
            queue = runtime['Queue'](Path(work), launch, lambda job: None, recover=recover)
            queue.tick()
            self.assertEqual(launched, ['DEMO-9'])
            self.assertEqual(recovered, ['existing-scope'])
            self.assertEqual(queue.status()[0]['state'], 'active')

    def test_scoped_dispatch_limit_and_crash_recovery(self):
        started = []
        merged = set()
        fail = {'DEMO-1'}

        def launch(job, save_scope):
            issue = job['issue']
            scope = job['scope'] or f'scope:{issue}'
            save_scope(scope)
            if issue in fail:
                raise RuntimeError('interrupted launch')
            started.append((issue,scope))

        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            queue = runtime['Queue'](directory,launch,lambda job: job['issue'] in merged)
            for number in range(1,4):
                queue.enqueue(f'DEMO-{number}',f'Assignment {number}')
            queue.enqueue('DEMO-2','Duplicate request')
            queue.tick()
            self.assertEqual([job['state'] for job in queue.status()], ['starting','active','queued'])
            self.assertEqual(started,[('DEMO-2','scope:DEMO-2')])
            queue = runtime['Queue'](directory,launch,lambda job: job['issue'] in merged)
            fail.clear()
            merged.add('DEMO-2')
            queue.tick()
            queue.tick()
            self.assertEqual([job['state'] for job in queue.status()], ['active','merged','active'])
            self.assertEqual(started,[('DEMO-2','scope:DEMO-2'),('DEMO-1','scope:DEMO-1'),('DEMO-3','scope:DEMO-3')])

    def test_turn_mirror_runs_for_active_jobs_and_never_blocks_a_merge(self):
        published = []
        merged = set()

        def publish(job):
            published.append(job['issue'])
            raise OSError('tracker unavailable')

        with tempfile.TemporaryDirectory() as temporary:
            queue = runtime['Queue'](Path(temporary), lambda job, save: save('scope'),
                                     lambda job: job['issue'] in merged, publish_turn=publish)
            queue.enqueue('DEMO-9', 'Assignment')
            queue.tick()
            queue.tick()
            self.assertEqual(published, ['DEMO-9'])
            self.assertEqual(queue.status()[0]['error'], 'turn: OSError')
            merged.add('DEMO-9')
            queue.tick()
            self.assertEqual(queue.status()[0]['state'], 'merged')
            queue.tick()
            self.assertEqual(published, ['DEMO-9', 'DEMO-9'])

    def test_writeback_is_pending_across_tracker_outage(self):
        fail = True
        confirmed = []

        def writeback(job):
            if fail:
                raise OSError('tracker unavailable')
            confirmed.append(job['issue'])

        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            queue = runtime['Queue'](directory,lambda job, save: save('scope'),lambda job: True,writeback)
            queue.enqueue('DEMO-7','Assignment')
            queue.tick()
            queue.tick()
            self.assertEqual(queue.status()[0]['state'],'writeback')
            with self.assertRaises(ValueError):
                queue.enqueue('OTHER-7','Unrelated')
            fail = False
            queue = runtime['Queue'](directory,lambda job, save: save('scope'),lambda job: True,writeback)
            queue.tick()
            queue.tick()
            self.assertEqual(queue.status()[0]['state'],'merged')
            self.assertEqual(confirmed,['DEMO-7'])

    def test_confirmed_closure_is_not_replayed_when_retirement_fails(self):
        receipt = {'scope': '37d6bcd5-90b4-45de-9f38-cfa9ce78c08b',
                   'sha': 'a' * 40, 'merge': 'b' * 40}
        calls = []
        fail_retirement = True

        def writeback(job):
            calls.append('close')
            return receipt

        def retire(job):
            nonlocal fail_retirement
            calls.append('retire')
            if fail_retirement:
                fail_retirement = False
                raise OSError('agent did not stop')

        def cleanup(job):
            calls.append('cleanup')
            return {'status': 'removed', 'detail': 'worktrees removed'}

        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            def new_queue():
                return runtime['Queue'](directory, lambda job, save: save(receipt['scope']),
                                         lambda job: receipt, writeback, retire=retire, cleanup=cleanup)

            queue = new_queue()
            queue.enqueue('DEMO-18', 'Finish exact scoped work')
            queue.tick()
            queue.tick()
            self.assertEqual(queue.status()[0]['state'], 'retiring')
            self.assertEqual(queue.status()[0]['cleanup_status'], 'pending')
            queue = new_queue()
            queue.tick()
            row = queue.status()[0]
            self.assertEqual(row['state'], 'merged')
            self.assertEqual(row['cleanup_status'], 'removed')
        self.assertEqual(calls, ['close', 'retire', 'retire', 'cleanup'])

    def test_cleanup_waits_for_confirmed_writeback_and_closure(self):
        calls = []

        def writeback(job):
            calls.append('writeback')
            if calls.count('writeback') == 1:
                raise OSError('tracker unavailable')
            return {'scope': 'scope', 'sha': 'a'*40, 'merge': 'b'*40}

        def cleanup(job):
            calls.append('cleanup')
            return {'status': 'removed', 'detail': 'removed'}

        with tempfile.TemporaryDirectory() as temporary:
            queue = runtime['Queue'](Path(temporary), lambda job, save: save('scope'),
                                     lambda job: {'scope': 'scope', 'sha': 'a'*40, 'merge': 'b'*40},
                                     writeback, cleanup=cleanup)
            queue.enqueue('DEMO-21', 'Wait for exact closure')
            queue.tick()
            queue.tick()
            self.assertEqual(queue.status()[0]['state'], 'writeback')
            self.assertEqual(queue.status()[0]['cleanup_status'], 'pending')
            self.assertNotIn('cleanup', calls)
            queue.tick()
            self.assertEqual(queue.status()[0]['cleanup_status'], 'removed')
        self.assertEqual(calls, ['writeback', 'writeback', 'cleanup'])

    def test_retained_cleanup_is_visible_and_can_be_retried(self):
        calls = []

        def cleanup(job):
            calls.append(job['issue'])
            return {'status': 'retained' if len(calls) == 1 else 'removed',
                    'detail': 'IDE-open state cannot be proved' if len(calls) == 1 else 'removed'}

        with tempfile.TemporaryDirectory() as temporary:
            queue = runtime['Queue'](Path(temporary), lambda job, save: save('scope'),
                                     lambda job: {'scope': 'scope', 'sha': 'a'*40, 'merge': 'b'*40},
                                     lambda job: None, cleanup=cleanup)
            queue.enqueue('DEMO-19', 'Complete issue')
            queue.tick()
            queue.tick()
            row, = queue.status()
            self.assertEqual((row['state'], row['cleanup_status']), ('merged', 'retained'))
            self.assertIn('IDE-open state cannot be proved', row['cleanup_detail'])
            row, = queue.retry_cleanup('DEMO-19')
            self.assertEqual(row['cleanup_status'], 'removed')
            self.assertEqual(len(calls), 2)

    def test_cleanup_failure_is_recorded_and_retried_without_reclosing(self):
        calls = []

        def cleanup(job):
            calls.append('cleanup')
            if calls.count('cleanup') == 1:
                raise OSError('git removal failed')
            return {'status': 'removed', 'detail': 'removed'}

        def writeback(job):
            calls.append('closed')
            return {'scope': 'scope', 'sha': 'a'*40, 'merge': 'b'*40}

        with tempfile.TemporaryDirectory() as temporary:
            queue = runtime['Queue'](Path(temporary), lambda job, save: save('scope'),
                                     lambda job: {'scope': 'scope', 'sha': 'a'*40, 'merge': 'b'*40},
                                     writeback, cleanup=cleanup)
            queue.enqueue('DEMO-20', 'Finish and retire')
            queue.tick()
            queue.tick()
            row, = queue.status()
            self.assertEqual(row['cleanup_status'], 'failed')
            self.assertIn('OSError', row['cleanup_detail'])
            row, = queue.retry_cleanup('DEMO-20')
            self.assertEqual(row['cleanup_status'], 'removed')
        self.assertEqual(calls, ['closed', 'cleanup', 'cleanup'])


class QueueWatcherIdentityTest(unittest.TestCase):
    def test_schedule_gate_requires_exact_active_watcher_build_and_command(self):
        with tempfile.TemporaryDirectory() as temporary:
            process = Path(temporary)/'proc'/'4321'
            process.mkdir(parents=True)
            expected = runtime['watcher_argv']('/repo', '/reader', '/writer')
            (process/'cmdline').write_bytes(b'\0'.join(os.fsencode(value) for value in expected) + b'\0')
            (process/'exe').symlink_to(sys.executable)
            active = subprocess.CompletedProcess([], 0,
                'LoadState=loaded\nActiveState=active\nMainPID=4321\n', '')
            with patch.object(runtime['subprocess'], 'run', return_value=active):
                self.assertTrue(runtime['watcher_process_matches']('4321', expected, Path(temporary)/'proc'))
                self.assertTrue(runtime['verify_queue_watcher']('queue.service', '/repo', '/reader', '/writer',
                                                                 Path(temporary)/'proc'))

            stale = list(expected)
            stale[stale.index('--build-id') + 1] = 'old-build'
            (process/'cmdline').write_bytes(b'\0'.join(os.fsencode(value) for value in stale) + b'\0')
            with patch.object(runtime['subprocess'], 'run', return_value=active):
                with self.assertRaisesRegex(ValueError, 'another build'):
                    runtime['verify_queue_watcher']('queue.service', '/repo', '/reader', '/writer',
                                                     Path(temporary)/'proc')

            with patch.object(runtime['subprocess'], 'run', return_value=subprocess.CompletedProcess([], 0,
                    'LoadState=not-found\nActiveState=inactive\nMainPID=0\n', '')):
                self.assertFalse(runtime['verify_queue_watcher']('queue.service', '/repo', '/reader', '/writer'))
            with patch.object(runtime['subprocess'], 'run', return_value=subprocess.CompletedProcess([], 0,
                    'LoadState=loaded\nActiveState=unknown\nMainPID=0\n', '')):
                with self.assertRaisesRegex(ValueError, 'ambiguous'):
                    runtime['verify_queue_watcher']('queue.service', '/repo', '/reader', '/writer')
            with patch.object(runtime['subprocess'], 'run', return_value=subprocess.CompletedProcess([], 1, '', '')):
                with self.assertRaisesRegex(ValueError, 'Could not prove'):
                    runtime['verify_queue_watcher']('queue.service', '/repo', '/reader', '/writer')


class ProductWorktreeCleanupTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)/'project'
        self.root.mkdir()
        self.git(self.root, 'init', '-qb', 'main')
        self.git(self.root, 'config', 'user.name', 'Test')
        self.git(self.root, 'config', 'user.email', 'test@localhost')
        self.git(self.root, 'config', 'commit.gpgsign', 'false')
        (self.root/'README').write_text('base\n')
        self.git(self.root, 'add', 'README')
        self.git(self.root, 'commit', '-qm', 'Base')
        self.scope = '37d6bcd5-90b4-45de-9f38-cfa9ce78c08b'
        self.paths = {}
        for provider in ('codex', 'claude'):
            path = self.root/'.worktrees'/'issues'/self.scope/provider
            branch = f'agent/issues/{self.scope}/{provider}'
            runtime['prepare_worktree'](self.root, path, branch, self.git)
            self.paths[provider] = path
        self.merge = self.git(self.root, 'rev-parse', 'HEAD')

    def git(self, cwd, *args):
        return subprocess.check_output(['git', '-C', str(cwd), *map(str, args)],
                                       text=True, stderr=subprocess.PIPE, timeout=20).strip()

    def ancestor(self, older, newer):
        result = subprocess.run(['git', '-C', str(self.root), 'merge-base', '--is-ancestor', older, newer],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        if result.returncode == 0:
            return True
        if result.returncode == 1:
            return False
        raise subprocess.CalledProcessError(result.returncode, result.args)

    def cleanup(self, merge=None, active=None, attached=None, ide_open=None, git=None):
        return runtime['cleanup_scope_worktrees'](
            self.root, self.scope, merge or self.merge, git or self.git, self.ancestor,
            active or (lambda provider: False), attached or (lambda provider: False),
            ide_open or (lambda provider: False))

    def test_removes_only_verified_worktrees_and_keeps_branches_and_transcripts(self):
        codex = self.paths['codex']
        (codex/'change').write_text('reviewed\n')
        self.git(codex, 'add', 'change')
        self.git(codex, 'commit', '-qm', 'Reviewed work')
        tip = self.git(codex, 'rev-parse', 'HEAD')
        self.git(self.root, 'merge', '--no-ff', '-m', 'Verified merge', tip)
        self.merge = self.git(self.root, 'rev-parse', 'HEAD')
        transcript = Path(self.temp.name)/'transcripts'/self.scope/'codex.jsonl'
        transcript.parent.mkdir(parents=True)
        transcript.write_text('saved conversation\n')
        commands = []

        def traced_git(cwd, *args):
            commands.append(tuple(map(str, args)))
            return self.git(cwd, *args)

        result = self.cleanup(git=traced_git)
        self.assertEqual(result['status'], 'removed', result['detail'])
        for provider, path in self.paths.items():
            self.assertFalse(path.exists())
            branch = f'agent/issues/{self.scope}/{provider}'
            self.assertEqual(self.git(self.root, 'show-ref', '--verify', '--quiet', f'refs/heads/{branch}'), '')
        remove_commands = [args for args in commands if args[:2] == ('worktree', 'remove')]
        self.assertEqual(len(remove_commands), 2)
        self.assertTrue(all('--force' not in args for args in remove_commands))
        self.assertEqual(transcript.read_text(), 'saved conversation\n')

    def test_dirty_unmerged_or_unproven_open_worktrees_are_retained(self):
        dirty = self.paths['codex']/'draft.md'
        dirty.write_text('keep draft\n')
        result = self.cleanup(ide_open=lambda provider: None)
        self.assertEqual(result['status'], 'retained')
        self.assertIn('drafts', result['detail'])
        self.assertIn('IDE-open state cannot be proved', result['detail'])
        self.assertEqual(dirty.read_text(), 'keep draft\n')
        self.assertTrue(self.paths['codex'].exists())
        self.assertTrue(self.paths['claude'].exists())

        dirty.unlink()
        (self.paths['codex']/'unmerged').write_text('not on main\n')
        self.git(self.paths['codex'], 'add', 'unmerged')
        self.git(self.paths['codex'], 'commit', '-qm', 'Unmerged commit')
        result = self.cleanup()
        self.assertEqual(result['status'], 'retained')
        self.assertIn('committed tip is not included', result['detail'])
        self.assertTrue(self.paths['codex'].exists())
        self.assertFalse(self.paths['claude'].exists())

    def test_active_or_attached_worktrees_are_retained(self):
        result = self.cleanup(active=lambda provider: provider == 'codex')
        self.assertEqual(result['status'], 'retained')
        self.assertIn('agent service is active', result['detail'])
        self.assertTrue(self.paths['codex'].exists())

        result = self.cleanup(attached=lambda provider: provider == 'codex')
        self.assertEqual(result['status'], 'retained')
        self.assertIn('agent is attached', result['detail'])
        self.assertTrue(self.paths['codex'].exists())

    def test_process_probes_report_open_or_unprovable_ide_state(self):
        proc = Path(self.temp.name)/'proc'
        proc.mkdir()
        target = self.paths['codex']
        ide_state = runtime['ide_open_state']
        attach_state = runtime['attached_state']
        self.assertFalse(ide_state(target, proc))
        self.assertFalse(attach_state(Path(self.temp.name)/'codex.sock', proc))

        foreign = proc/'1'
        foreign.mkdir()
        other = proc/'222'
        other.mkdir()
        (other/'cmdline').write_bytes(b'/usr/bin/unrelated\0')
        real_stat, real_read = Path.stat, Path.read_bytes
        def stat_process(path, *args, **kwargs):
            if path == foreign:
                return SimpleNamespace(st_uid=os.getuid() + 1)
            return real_stat(path, *args, **kwargs)
        def read_process(path):
            if path.parent == foreign or path == other/'environ':
                raise PermissionError('Process is not an owned IDE')
            return real_read(path)
        with patch.object(Path, 'stat', stat_process), patch.object(Path, 'read_bytes', read_process):
            self.assertFalse(ide_state(target, proc))
        foreign.rmdir()

        process = proc/'123'
        process.mkdir()
        native = Path.home()/'.local/lib/diakonos/builds/test/bin/diakonos'
        (process/'cmdline').write_bytes(os.fsencode(native) + b'\0' + os.fsencode(target) + b'\0')
        (process/'exe').symlink_to(str(native) + ' (deleted)')
        self.assertTrue(ide_state(target, proc))
        # A known IDE may have opened this lane in a second window.
        (process/'cmdline').write_bytes(os.fsencode(native) + b'\0' + os.fsencode(self.root) + b'\0')
        self.assertIsNone(ide_state(target, proc))
        real_readlink = os.readlink
        def unreadable_executable(path, *args, **kwargs):
            if path == process/'exe':
                raise PermissionError()
            return real_readlink(path, *args, **kwargs)
        with patch('os.readlink', side_effect=unreadable_executable):
            self.assertIsNone(ide_state(target, proc))

        (process/'cmdline').write_bytes(f'/usr/bin/dtach\0-a\0{Path(self.temp.name)/"codex.sock"}\0'.encode())
        self.assertTrue(attach_state(Path(self.temp.name)/'codex.sock', proc))

    def test_writeback_and_closure_are_ordered_and_retryable(self):
        receipt = {'scope': '37d6bcd5-90b4-45de-9f38-cfa9ce78c08b',
                   'sha': 'a' * 40, 'merge': 'b' * 40}
        events = []
        closure_fail = True

        def writeback(client, issue, reviewed, merge):
            events.append(('writeback', reviewed, merge))
            return {'issue': issue, 'status': 'already-applied',
                    'reviewed_sha': reviewed, 'merge_sha': merge}

        def close(client, issue, reviewed, merge):
            nonlocal closure_fail
            events.append(('close', reviewed, merge))
            if closure_fail:
                closure_fail = False
                raise OSError('tracker unavailable after writeback')
            return {'issue': issue, 'status': 'already-applied'}

        callback = lambda job: runtime['writeback_and_close'](
            {'writeback': writeback, 'close_verified_issue': close}, object(), job['issue'], receipt)
        with tempfile.TemporaryDirectory() as temporary:
            queue = runtime['Queue'](Path(temporary), lambda job, save: save(receipt['scope']),
                                     lambda job: receipt, callback)
            queue.enqueue('DEMO-8', 'Complete assigned work')
            queue.tick()
            queue.tick()
            self.assertEqual(queue.status()[0]['state'], 'writeback')
            queue.tick()
            self.assertEqual(queue.status()[0]['state'], 'merged')
        self.assertEqual([event[0] for event in events], ['writeback', 'close', 'writeback', 'close'])

    def test_merge_receipt_requires_scope_parents_and_pinned_signature(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / 'repo'
            repo.mkdir()
            private = Path(temporary) / 'signing-key'
            other_private = Path(temporary) / 'other-key'
            subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', private], check=True)
            subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', other_private], check=True)
            public = ' '.join(Path(str(private) + '.pub').read_text().split()[:2])
            other_public = ' '.join(Path(str(other_private) + '.pub').read_text().split()[:2])

            def git(*args):
                return subprocess.check_output(['git', '-C', str(repo), *map(str, args)],
                                               text=True, stderr=subprocess.DEVNULL).strip()

            git('init', '-qb', 'main')
            for key, value in (('user.name', 'Fixture'), ('user.email', 'fixture@example.invalid'),
                               ('gpg.format', 'ssh'), ('user.signingkey', str(private)),
                               ('commit.gpgsign', 'true')):
                git('config', key, value)
            (repo / 'base').write_text('base\n')
            git('add', 'base')
            git('commit', '-qm', 'Initialize receipt fixture')
            git('switch', '-qc', 'agent')
            (repo / 'work').write_text('reviewed\n')
            git('add', 'work')
            git('commit', '-qm', 'Reviewed work')
            reviewed = git('rev-parse', 'HEAD')
            git('switch', '-q', 'main')
            scope = '37d6bcd5-90b4-45de-9f38-cfa9ce78c08b'
            message = f'Merge agent work\n\nDiakonos-Scope: {scope}\nDiakonos-Ready: {reviewed}'
            git('merge', '--no-ff', '-m', message, 'agent')
            merge = git('rev-parse', 'HEAD')
            receipt = {'scope': scope, 'sha': reviewed, 'merge': merge}

            raw = subprocess.check_output(['git', '-C', str(repo), 'cat-file', 'commit', merge])
            with self.assertRaisesRegex(ValueError, 'object does not match'):
                runtime['verify_merge_receipt'](receipt, public, raw + b'altered')
            git('config', 'gpg.ssh.program', '/nonexistent/fixture-verifier')
            self.assertEqual(runtime['verify_merge_receipt'](receipt, public, raw), receipt)
            parents = git('show', '-s', '--format=%P', merge).split()
            self.assertEqual(runtime['verify_merge_receipt'](receipt, public, raw, parents[0]), receipt)
            with self.assertRaisesRegex(ValueError, 'does not match Git history'):
                runtime['verify_merge_receipt'](receipt, public, raw, '0' * 40)

            with self.assertRaisesRegex(ValueError, 'does not match Git history'):
                runtime['verify_merge_receipt'](dict(receipt, sha=parents[0]), public, raw)
            with self.assertRaises(subprocess.CalledProcessError):
                runtime['verify_merge_receipt'](receipt, other_public, raw)
            with self.assertRaisesRegex(ValueError, 'pinned project signer'):
                runtime['verify_merge_receipt'](receipt, None, raw)
            wrong_scope = dict(receipt, scope='9c5089d8-8525-4e84-9d8d-4c7aad3d5543')
            with self.assertRaisesRegex(ValueError, 'scoped READY'):
                runtime['verify_merge_receipt'](wrong_scope, public, raw)


    def test_prepares_clean_issue_worktrees_before_start(self):
        def git(cwd, *args):
            return subprocess.check_output(['git', '-C',str(cwd), *map(str,args)],
                                           text=True,stderr=subprocess.DEVNULL).strip()
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary).resolve()
            git(repo,'init','-qb','main')
            git(repo,'-c','user.name=Test','-c','user.email=test@localhost','-c','commit.gpgsign=false',
                'commit','--allow-empty','-qm','Initial')
            for provider in ('codex','claude'):
                path = repo/'.worktrees/issues/issue-key'/provider
                branch = f'agent/issues/issue-key/{provider}'
                runtime['prepare_worktree'](repo,path,branch,git)
                runtime['prepare_worktree'](repo,path,branch,git)
                self.assertEqual(git(path,'branch','--show-current'),branch)
                with self.assertRaises(ValueError):
                    runtime['prepare_worktree'](repo,path,'agent/foreign',git)

    def test_worktree_directories_are_created_only_by_the_guest_git(self):
        def git(cwd, *args):
            return subprocess.check_output(['git', '-C',str(cwd), *map(str,args)],
                                           text=True,stderr=subprocess.DEVNULL).strip()
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary).resolve()
            git(repo,'init','-qb','main')
            git(repo,'-c','user.name=Test','-c','user.email=test@localhost','-c','commit.gpgsign=false',
                'commit','--allow-empty','-qm','Initial')
            path = repo/'.worktrees/issues/issue-key/codex'
            parent_existed = []
            def guest_git(cwd, *args):
                if args[:2] == ('worktree','add'):
                    parent_existed.append(path.parent.exists())
                return git(cwd,*args)
            runtime['prepare_worktree'](repo,path,'agent/issues/issue-key/codex',guest_git)
            self.assertEqual(parent_existed,[False])
            self.assertEqual(git(path,'branch','--show-current'),'agent/issues/issue-key/codex')

    def test_failing_job_does_not_starve_later_jobs(self):
        with tempfile.TemporaryDirectory() as work:
            launched = []
            def launch(job, save):
                if job['issue'] == 'DEMO-1':
                    raise ValueError('Malformed tracker payload')
                launched.append(job['issue'])
                save('scope-' + job['issue'])
            queue = runtime['Queue'](Path(work), launch, lambda job: None)
            queue.enqueue('DEMO-1', 'Malformed payload')
            queue.enqueue('DEMO-2', 'Healthy payload')
            queue.tick()
            queue.tick()
            self.assertEqual(launched, ['DEMO-2'])
            states = {job['issue']: (job['state'], job['error']) for job in queue.status()}
            self.assertEqual(states['DEMO-2'][0], 'active')
            self.assertEqual(states['DEMO-1'], ('starting', 'ValueError'))
