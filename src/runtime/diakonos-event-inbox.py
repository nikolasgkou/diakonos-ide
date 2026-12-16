#!/usr/bin/env python3
"""Private host-only durable idempotency boundary for trusted local provider events.

Guest access is unsupported. Input is already authenticated by trusted local
YouTrack/GitHub transport. No listener, credentials, upstream signature checking,
or dispatch is provided. New payloads are capped at 1 MiB and results at 64 KiB;
pending reads are capped at 8 MiB per call and retained payload/results at 128 MiB.
The inbox retains at most 100,000 delivery identities and 10,000 conflict
fingerprints (8 per identity). Limits fail closed with InboxCapacityError.
Handled payload bytes can be explicitly compacted while identity, fingerprint and
immutable result remain replayable. Exact-byte comparison is possible while bytes
are retained; after compaction replay uses the retained SHA-256 fingerprint.

Before connecting dispatch, operators must monitor pending counts and capacity
errors and have a tested backup/retention procedure. Saturation is a warning that
must be surfaced; callers must retain pending rows and stop intake rather than
drop or forget identities. Recover payload space with bounded compact_handled()
batches. Identity and conflict caps require operator review; dedup identities are
never removed automatically and should not be deleted by default.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
from contextlib import contextmanager

PAYLOAD_LIMIT = 1024 * 1024
LEGACY_INPUT_LIMIT = 8 * 1024 * 1024
RESULT_LIMIT = 64 * 1024
PENDING_READ_LIMIT = 8 * 1024 * 1024
STORAGE_LIMIT = 128 * 1024 * 1024
DELIVERY_LIMIT = 100_000
CONFLICT_LIMIT = 10_000
CONFLICTS_PER_DELIVERY_LIMIT = 8
SOURCES = ('youtrack', 'github')
ASSIGNMENT_LIMIT = 16 * 1024
MAX_SQLITE_ID = 9_223_372_036_854_775_807


class InboxCapacityError(RuntimeError):
    """The inbox reached a configured storage bound and requires recovery."""


def canonical_project(source, value):
    if source not in SOURCES:
        raise ValueError('Expected source youtrack or github')
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError('Expected a canonical source project identity')
    if source == 'youtrack':
        if len(value) > 128 or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*', value):
            raise ValueError('Expected a YouTrack project short name')
        return value.upper()
    owner, separator, repository = value.partition('/')
    if (not separator or len(owner) > 39 or len(repository) > 100 or
            not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', owner) or
            not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', repository)):
        raise ValueError('Expected a GitHub owner/repository identity')
    return value.lower()


def checked_delivery_id(value):
    if not isinstance(value, str) or not value or len(value) > 512 or any(ord(char) < 33 or ord(char) == 127 for char in value):
        raise ValueError('Expected a nonempty immutable delivery identity')
    return value


class EventInbox:
    """Store each source delivery once and refuse changed payloads under the same key."""

    def __init__(self, database, *, busy_timeout_ms=30_000):
        if type(busy_timeout_ms) is not int or not 1 <= busy_timeout_ms <= 30_000:
            raise ValueError('Inbox SQLite busy timeout must be between 1 and 30000 ms')
        self.busy_timeout_ms = busy_timeout_ms
        path = Path(database).absolute()
        if path.is_symlink():
            raise ValueError('Event database must not be a symlink')
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if path.parent.is_symlink():
            raise ValueError('Event database directory must not be a symlink')
        path = path.parent.resolve(strict=True) / path.name
        directory = path.parent.stat()
        if directory.st_uid != os.getuid() or directory.st_mode & 0o077:
            raise ValueError('Event database directory must be owned and private')
        try:
            descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        except FileExistsError:
            pass  # Another coordinator process may have initialized the inbox.
        else:
            os.close(descriptor)
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError('Event database must be a private regular file')
        self.database = path
        with self._connection() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("""CREATE TABLE IF NOT EXISTS deliveries (
                id INTEGER PRIMARY KEY,
                source TEXT NOT NULL CHECK(source IN ('youtrack','github')),
                project TEXT NOT NULL,
                delivery_id TEXT NOT NULL,
                payload_fingerprint TEXT NOT NULL,
                payload BLOB NOT NULL,
                payload_pruned INTEGER NOT NULL DEFAULT 0 CHECK(payload_pruned IN (0,1)),
                state TEXT NOT NULL DEFAULT 'pending' CHECK(state IN ('pending','handled')),
                result BLOB,
                received_ns INTEGER NOT NULL,
                handled_ns INTEGER,
                UNIQUE(source, project, delivery_id),
                CHECK((state='pending' AND result IS NULL AND handled_ns IS NULL) OR
                      (state='handled' AND result IS NOT NULL AND handled_ns IS NOT NULL)))""")
            columns = {row['name'] for row in db.execute('PRAGMA table_info(deliveries)')}
            if 'payload_pruned' not in columns:
                db.execute('ALTER TABLE deliveries ADD COLUMN payload_pruned INTEGER NOT NULL DEFAULT 0 CHECK(payload_pruned IN (0,1))')
            db.execute("""CREATE TABLE IF NOT EXISTS conflicts (
                id INTEGER PRIMARY KEY,
                source TEXT NOT NULL,
                project TEXT NOT NULL,
                delivery_id TEXT NOT NULL,
                original_fingerprint TEXT NOT NULL,
                incoming_fingerprint TEXT NOT NULL,
                received_ns INTEGER NOT NULL,
                UNIQUE(source, project, delivery_id, incoming_fingerprint))""")
            db.execute('''CREATE TABLE IF NOT EXISTS dispatches (
                source TEXT NOT NULL, project TEXT NOT NULL, delivery_id TEXT NOT NULL,
                payload_fingerprint TEXT NOT NULL, assignment_fingerprint TEXT NOT NULL,
                issue TEXT NOT NULL, result BLOB NOT NULL,
                PRIMARY KEY(source,project,delivery_id))''')
            db.execute('CREATE INDEX IF NOT EXISTS pending_delivery_order ON deliveries(state,id)')
            db.commit()

    @staticmethod
    def _reserved_storage_bytes(db):
        return db.execute('''SELECT COALESCE(SUM(length(payload)+COALESCE(length(result),0)+
            CASE WHEN state='pending' THEN ? ELSE 0 END),0) FROM deliveries''',
                          (RESULT_LIMIT,)).fetchone()[0]

    @contextmanager
    def _connection(self):
        db = sqlite3.connect(self.database, timeout=self.busy_timeout_ms / 1000)
        try:
            db.row_factory = sqlite3.Row
            db.execute(f'PRAGMA busy_timeout={self.busy_timeout_ms}')
            db.execute('PRAGMA synchronous=FULL')
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _identity(source, project, delivery_id):
        if source not in SOURCES:
            raise ValueError('Expected source youtrack or github')
        return source, canonical_project(source, project), checked_delivery_id(delivery_id)

    @staticmethod
    def _row(row):
        return {
            'event_id': row['id'], 'source': row['source'], 'project': row['project'],
            'delivery_id': row['delivery_id'], 'fingerprint': row['payload_fingerprint'],
            'payload': None if row['payload_pruned'] else bytes(row['payload']),
            'payload_pruned': bool(row['payload_pruned']), 'state': row['state'],
            'result': None if row['result'] is None else bytes(row['result']),
        }

    def accept(self, source, project, delivery_id, payload, *, admission_budget=None):
        source, project, delivery_id = self._identity(source, project, delivery_id)
        if not isinstance(payload, (bytes, bytearray, memoryview)):
            raise ValueError('Trusted event payload must be supplied as exact bytes')
        payload_size = payload.nbytes if isinstance(payload, memoryview) else len(payload)
        if not payload_size or payload_size > LEGACY_INPUT_LIMIT:
            raise ValueError(f'Event payload must contain 1 to {LEGACY_INPUT_LIMIT} bytes')
        payload = bytes(payload)
        fingerprint = hashlib.sha256(payload).hexdigest()
        with self._connection() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM deliveries WHERE source=? AND project=? AND delivery_id=?',
                             (source, project, delivery_id)).fetchone()
            if row is None:
                if payload_size > PAYLOAD_LIMIT:
                    raise ValueError(f'New event payload must not exceed {PAYLOAD_LIMIT} bytes')
                delivery_count = db.execute('SELECT COUNT(*) FROM deliveries').fetchone()[0]
                if delivery_count >= DELIVERY_LIMIT:
                    raise InboxCapacityError('Delivery identity limit reached; retain records for replay')
                used = self._reserved_storage_bytes(db)
                if used + len(payload) + RESULT_LIMIT > STORAGE_LIMIT:
                    raise InboxCapacityError('Retained payload/result storage is full; compact handled payloads')
                reservation = admission_budget.reserve() if admission_budget is not None else None
                try:
                    cursor = db.execute('''INSERT INTO deliveries
                        (source,project,delivery_id,payload_fingerprint,payload,received_ns)
                        VALUES (?,?,?,?,?,?)''',
                        (source, project, delivery_id, fingerprint, payload, time.time_ns()))
                    result = {'status': 'accepted', 'event_id': cursor.lastrowid, 'source': source,
                              'project': project, 'delivery_id': delivery_id, 'fingerprint': fingerprint,
                              'state': 'pending', 'result': None}
                    db.commit()
                except BaseException:
                    if reservation is not None:
                        reservation.release()
                    raise
                if reservation is not None:
                    reservation.commit()
                return result
            original = self._row(row)
            same_payload = row['payload_fingerprint'] == fingerprint and (
                row['payload_pruned'] or original['payload'] == payload)
            if same_payload:
                db.commit()
                return {'status': 'duplicate', **original}
            prior_conflict = db.execute('''SELECT id FROM conflicts WHERE source=? AND project=? AND delivery_id=?
                AND incoming_fingerprint=?''', (source, project, delivery_id, fingerprint)).fetchone()
            if prior_conflict is not None:
                db.commit()
                return {'status': 'conflict', 'event_id': row['id'], 'conflict_id': prior_conflict['id'],
                        'source': source, 'project': project, 'delivery_id': delivery_id,
                        'fingerprint': row['payload_fingerprint'], 'incoming_fingerprint': fingerprint,
                        'state': row['state'], 'result': None if row['result'] is None else bytes(row['result'])}
            per_delivery = db.execute('''SELECT COUNT(*) FROM conflicts WHERE source=? AND project=? AND delivery_id=?''',
                                      (source, project, delivery_id)).fetchone()[0]
            total_conflicts = db.execute('SELECT COUNT(*) FROM conflicts').fetchone()[0]
            if per_delivery >= CONFLICTS_PER_DELIVERY_LIMIT or total_conflicts >= CONFLICT_LIMIT:
                raise InboxCapacityError('Conflict metadata limit reached; inspect the inbox before retrying')
            reservation = admission_budget.reserve() if admission_budget is not None else None
            try:
                cursor = db.execute('''INSERT OR IGNORE INTO conflicts
                    (source,project,delivery_id,original_fingerprint,incoming_fingerprint,received_ns)
                    VALUES (?,?,?,?,?,?)''',
                    (source, project, delivery_id, row['payload_fingerprint'], fingerprint, time.time_ns()))
                inserted = cursor.rowcount == 1
                conflict = db.execute('''SELECT id FROM conflicts WHERE source=? AND project=? AND delivery_id=?
                    AND incoming_fingerprint=?''', (source, project, delivery_id, fingerprint)).fetchone()
                db.commit()
            except BaseException:
                if reservation is not None:
                    reservation.release()
                raise
            if reservation is not None and inserted:
                reservation.commit()
            elif reservation is not None:
                reservation.release()
            return {'status': 'conflict', 'event_id': row['id'], 'conflict_id': conflict['id'],
                    'source': source, 'project': project, 'delivery_id': delivery_id,
                    'fingerprint': row['payload_fingerprint'], 'incoming_fingerprint': fingerprint,
                    'state': row['state'], 'result': None if row['result'] is None else bytes(row['result'])}

    def complete(self, source, project, delivery_id, result):
        source, project, delivery_id = self._identity(source, project, delivery_id)
        if not isinstance(result, (bytes, bytearray, memoryview)) or not result:
            raise ValueError('Event result must be nonempty exact bytes')
        result_size = result.nbytes if isinstance(result, memoryview) else len(result)
        with self._connection() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM deliveries WHERE source=? AND project=? AND delivery_id=?',
                             (source, project, delivery_id)).fetchone()
            if row is None:
                raise ValueError('Unknown source delivery')
            if row['state'] == 'handled':
                if bytes(row['result']) != result:
                    raise ValueError('Source delivery already has a different result')
                db.commit()
                return {'status': 'duplicate', **self._row(row)}
            if result_size > RESULT_LIMIT:
                raise ValueError(f'New event result must not exceed {RESULT_LIMIT} bytes')
            result = bytes(result)
            db.execute('UPDATE deliveries SET state=?,result=?,handled_ns=? WHERE id=? AND state=?',
                       ('handled', result, time.time_ns(), row['id'], 'pending'))
            handled = db.execute('SELECT * FROM deliveries WHERE id=?', (row['id'],)).fetchone()
            db.commit()
            return {'status': 'handled', **self._row(handled)}

    @staticmethod
    def _record_conflict(db, source, project, delivery_id, original, incoming):
        prior = db.execute('''SELECT id FROM conflicts WHERE source=? AND project=? AND delivery_id=?
            AND incoming_fingerprint=?''', (source, project, delivery_id, incoming)).fetchone()
        if prior is not None:
            return prior['id']
        per_delivery = db.execute('''SELECT COUNT(*) FROM conflicts WHERE source=? AND project=? AND delivery_id=?''',
                                   (source, project, delivery_id)).fetchone()[0]
        total = db.execute('SELECT COUNT(*) FROM conflicts').fetchone()[0]
        if per_delivery >= CONFLICTS_PER_DELIVERY_LIMIT or total >= CONFLICT_LIMIT:
            raise InboxCapacityError('Conflict metadata limit reached; inspect the inbox before retrying')
        db.execute('''INSERT INTO conflicts
            (source,project,delivery_id,original_fingerprint,incoming_fingerprint,received_ns)
            VALUES (?,?,?,?,?,?)''',
            (source, project, delivery_id, original, incoming, time.time_ns()))
        return db.execute('''SELECT id FROM conflicts WHERE source=? AND project=? AND delivery_id=?
            AND incoming_fingerprint=?''', (source, project, delivery_id, incoming)).fetchone()['id']

    @staticmethod
    def _assignment_fingerprint(issue, goal):
        assignment = json.dumps({'issue': issue.upper(), 'goal': goal}, ensure_ascii=True,
                                sort_keys=True, separators=(',', ':')).encode('utf-8')
        return hashlib.sha256(b'diakonos-assignment-v1\0' + assignment).hexdigest()

    def replay(self, source, project, delivery_id, payload, issue, goal):
        """Return a durable dispatch replay or record an identity conflict before authorization lookup."""
        source, project, delivery_id = self._identity(source, project, delivery_id)
        if not isinstance(payload, (bytes, bytearray, memoryview)):
            raise ValueError('Trusted event payload must be supplied as exact bytes')
        payload = bytes(payload)
        if not payload or len(payload) > LEGACY_INPUT_LIMIT:
            raise ValueError(f'Event payload must contain 1 to {LEGACY_INPUT_LIMIT} bytes')
        if (not isinstance(issue, str) or len(issue) > 160 or
                not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*-[0-9]+', issue)):
            raise ValueError('Expected one explicit YouTrack issue ID')
        if not isinstance(goal, str) or not goal.strip() or len(goal.encode('utf-8')) > ASSIGNMENT_LIMIT:
            raise ValueError(f'Explicit assignment must contain 1 to {ASSIGNMENT_LIMIT} UTF-8 bytes')
        payload_fingerprint = hashlib.sha256(payload).hexdigest()
        assignment_fingerprint = self._assignment_fingerprint(issue, goal)
        with self._connection() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM deliveries WHERE source=? AND project=? AND delivery_id=?',
                             (source, project, delivery_id)).fetchone()
            if row is None:
                return None
            same_payload = row['payload_fingerprint'] == payload_fingerprint and (
                row['payload_pruned'] or bytes(row['payload']) == payload)
            if not same_payload:
                conflict_id = self._record_conflict(db, source, project, delivery_id,
                                                    row['payload_fingerprint'], payload_fingerprint)
                return {'status': 'conflict', 'event_id': row['id'], 'conflict_id': conflict_id,
                        'source': source, 'project': project, 'delivery_id': delivery_id,
                        'fingerprint': row['payload_fingerprint'], 'incoming_fingerprint': payload_fingerprint}
            dispatched = db.execute('SELECT * FROM dispatches WHERE source=? AND project=? AND delivery_id=?',
                                    (source, project, delivery_id)).fetchone()
            if dispatched:
                if dispatched['assignment_fingerprint'] == assignment_fingerprint:
                    return {'status': 'duplicate', 'event_id': row['id'], 'result': bytes(dispatched['result'])}
                conflict_id = self._record_conflict(db, source, project, delivery_id,
                                                    row['payload_fingerprint'], assignment_fingerprint)
                return {'status': 'conflict', 'event_id': row['id'], 'conflict_id': conflict_id,
                        'source': source, 'project': project, 'delivery_id': delivery_id,
                        'fingerprint': row['payload_fingerprint'],
                        'incoming_assignment_fingerprint': assignment_fingerprint}
            if row['state'] == 'handled':
                return {'status': 'rejected', 'reason': 'Event was already handled outside queue dispatch',
                        'event_id': row['id']}
            return None

    def dispatch(self, source, project, expected_source_project, delivery_id, payload,
                 target_project, issue, goal, max_active=2):
        """Atomically admit one explicit assignment to jobs and freeze its bounded result."""
        source, project, delivery_id = self._identity(source, project, delivery_id)
        expected = canonical_project(source, expected_source_project)
        target = canonical_project('youtrack', target_project)
        if project != expected:
            raise ValueError('Event source project does not match the trusted local project identity')
        if source == 'youtrack' and project != target:
            raise ValueError('YouTrack event project does not match the issue scope')
        if (not isinstance(issue, str) or len(issue) > 160 or
                not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*-[0-9]+', issue)):
            raise ValueError('Expected one explicit YouTrack issue ID')
        issue = issue.upper()
        issue_project = canonical_project('youtrack', issue.rsplit('-', 1)[0])
        if issue_project != target:
            raise ValueError('Explicit issue does not match the bound YouTrack project')
        if not isinstance(goal, str) or not goal.strip() or len(goal.encode('utf-8')) > ASSIGNMENT_LIMIT:
            raise ValueError(f'Explicit assignment must contain 1 to {ASSIGNMENT_LIMIT} UTF-8 bytes')
        if type(max_active) is not int or not 1 <= max_active <= 64:
            raise ValueError('Queue capacity must be between 1 and 64 active jobs')
        if not isinstance(payload, (bytes, bytearray, memoryview)):
            raise ValueError('Trusted event payload must be supplied as exact bytes')
        payload_size = payload.nbytes if isinstance(payload, memoryview) else len(payload)
        if not payload_size or payload_size > LEGACY_INPUT_LIMIT:
            raise ValueError(f'Event payload must contain 1 to {LEGACY_INPUT_LIMIT} bytes')
        payload = bytes(payload)
        payload_fingerprint = hashlib.sha256(payload).hexdigest()
        assignment_fingerprint = self._assignment_fingerprint(issue, goal)

        # Validate a worst-case response before the transaction can admit a job.
        worst_result = json.dumps({
            'status': 'already-queued', 'event_id': MAX_SQLITE_ID, 'source': source, 'project': project,
            'delivery_id': delivery_id, 'issue': issue, 'job_state': 'retiring-manual',
            'reason': 'Issue already has a different queued assignment',
            'capacity_warning': 'All 64 queue slots are occupied; this assignment was durably queued.'},
            ensure_ascii=True, sort_keys=True, separators=(',', ':')).encode('utf-8')
        if len(worst_result) > RESULT_LIMIT:
            raise ValueError(f'Event result would exceed {RESULT_LIMIT} bytes')
        with self._connection() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM deliveries WHERE source=? AND project=? AND delivery_id=?',
                             (source, project, delivery_id)).fetchone()
            if row is not None:
                same_payload = row['payload_fingerprint'] == payload_fingerprint and (
                    row['payload_pruned'] or bytes(row['payload']) == payload)
                if not same_payload:
                    conflict_id = self._record_conflict(db, source, project, delivery_id,
                                                        row['payload_fingerprint'], payload_fingerprint)
                    return {'status': 'conflict', 'event_id': row['id'], 'conflict_id': conflict_id,
                            'source': source, 'project': project, 'delivery_id': delivery_id,
                            'fingerprint': row['payload_fingerprint'], 'incoming_fingerprint': payload_fingerprint}
                dispatched = db.execute('SELECT * FROM dispatches WHERE source=? AND project=? AND delivery_id=?',
                                        (source, project, delivery_id)).fetchone()
                if dispatched:
                    if dispatched['assignment_fingerprint'] == assignment_fingerprint:
                        return {'status': 'duplicate', 'event_id': row['id'],
                                'result': bytes(dispatched['result'])}
                    incoming = assignment_fingerprint
                    conflict_id = self._record_conflict(db, source, project, delivery_id,
                                                        row['payload_fingerprint'], incoming)
                    return {'status': 'conflict', 'event_id': row['id'], 'conflict_id': conflict_id,
                            'source': source, 'project': project, 'delivery_id': delivery_id,
                            'fingerprint': row['payload_fingerprint'], 'incoming_assignment_fingerprint': incoming}
                if row['state'] != 'pending':
                    return {'status': 'rejected', 'reason': 'Event was already handled outside queue dispatch',
                            'event_id': row['id']}
            else:
                if payload_size > PAYLOAD_LIMIT:
                    raise ValueError(f'New event payload must not exceed {PAYLOAD_LIMIT} bytes')
                if db.execute('SELECT COUNT(*) FROM deliveries').fetchone()[0] >= DELIVERY_LIMIT:
                    raise InboxCapacityError('Delivery identity limit reached; retain records for replay')
                used = self._reserved_storage_bytes(db)
                if used + payload_size + RESULT_LIMIT > STORAGE_LIMIT:
                    raise InboxCapacityError('Retained payload/result storage is full; compact handled payloads')
                cursor = db.execute('''INSERT INTO deliveries
                    (source,project,delivery_id,payload_fingerprint,payload,received_ns)
                    VALUES (?,?,?,?,?,?)''',
                    (source, project, delivery_id, payload_fingerprint, payload, time.time_ns()))
                row = db.execute('SELECT * FROM deliveries WHERE id=?', (cursor.lastrowid,)).fetchone()

            db.execute('''CREATE TABLE IF NOT EXISTS jobs (
                issue TEXT UNIQUE NOT NULL, goal TEXT NOT NULL, scope TEXT,
                state TEXT NOT NULL DEFAULT 'queued', error TEXT)''')
            job_columns = {item['name'] for item in db.execute('PRAGMA table_info(jobs)')}
            if not {'issue', 'goal', 'scope', 'state'} <= job_columns:
                raise ValueError('Dispatch database has an incompatible jobs table')
            db.execute('CREATE TABLE IF NOT EXISTS target (id INTEGER PRIMARY KEY CHECK(id=1), project TEXT NOT NULL)')
            db.execute('INSERT OR IGNORE INTO target VALUES (1,?)', (target,))
            bound, = db.execute('SELECT project FROM target WHERE id=1').fetchone()
            if bound.upper() != target:
                raise ValueError('Queue is bound to another YouTrack project')

            job = db.execute('SELECT * FROM jobs WHERE issue=?', (issue,)).fetchone()
            active_count = db.execute("SELECT COUNT(*) FROM jobs WHERE state IN "
                                      "('starting','active','writeback','retiring','retiring-manual')").fetchone()[0]
            capacity_warning = None
            reason = None
            has_schedules = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schedules'").fetchone()
            schedule = db.execute("SELECT state FROM schedules WHERE issue=?", (issue,)).fetchone() if has_schedules else None
            if schedule and schedule['state'] in ('scheduled', 'missed'):
                job_state = job['state'] if job else 'unknown'
                status = 'rejected'
                reason = 'Issue has a pending or missed schedule; use the schedule controls'
            elif schedule and schedule['state'] == 'enqueued' and (
                    job is None or job['state'] not in ('active', 'writeback', 'retiring', 'merged', 'manual-close')):
                job_state = job['state'] if job else 'unknown'
                status = 'rejected'
                reason = 'Enqueued schedule has no active or completed job; use the schedule controls'
            elif job is None or job['state'] == 'rejected' and job['scope'] is None:
                job_state = 'queued'
                status = 'queued'
                if active_count >= max_active:
                    capacity_warning = f'All {max_active} queue slots are occupied; this assignment was durably queued.'
            elif job['state'] == 'rejected' and job['scope'] is not None:
                job_state = 'rejected'
                status = 'rejected'
            elif job['goal'] == goal:
                job_state = job['state'] if job['state'] in (
                    'queued', 'starting', 'active', 'writeback', 'retiring', 'retiring-manual',
                    'merged', 'manual-close', 'rejected') else 'unknown'
                status = 'already-queued'
            else:
                job_state = job['state'] if job['state'] in (
                    'queued', 'starting', 'active', 'writeback', 'retiring', 'retiring-manual',
                    'merged', 'manual-close', 'rejected') else 'unknown'
                status = 'rejected'

            result_data = {'status': status, 'event_id': row['id'], 'source': source,
                           'project': project, 'delivery_id': delivery_id, 'issue': issue,
                           'job_state': job_state, 'capacity_warning': capacity_warning}
            if status == 'rejected':
                result_data['reason'] = reason or ('Rejected scoped job requires manual review before retrying'
                                         if job is not None and job['state'] == 'rejected' and job['scope'] is not None
                                         else 'Issue already has a different queued assignment')
            result = json.dumps(result_data, ensure_ascii=True, sort_keys=True,
                                separators=(',', ':')).encode('utf-8')
            if len(result) > RESULT_LIMIT:
                raise ValueError(f'Event result would exceed {RESULT_LIMIT} bytes')

            if status == 'queued':
                if job is None:
                    db.execute("INSERT INTO jobs(issue,goal,state) VALUES (?,?, 'queued')", (issue, goal))
                else:
                    db.execute("UPDATE jobs SET goal=?,state='queued',error=NULL WHERE issue=? "
                               "AND state='rejected' AND scope IS NULL", (goal, issue))
            db.execute('INSERT INTO dispatches VALUES (?,?,?,?,?,?,?)',
                       (source, project, delivery_id, payload_fingerprint, assignment_fingerprint, issue, result))
            db.execute("UPDATE deliveries SET state='handled',result=?,handled_ns=? WHERE id=? AND state='pending'",
                       (result, time.time_ns(), row['id']))
            return {'status': 'dispatched', 'result': result_data}

    def pending(self, source=None, project=None, limit=100, max_bytes=PENDING_READ_LIMIT):
        if type(limit) is not int or not (1 <= limit <= 1000):
            raise ValueError('Use a pending-event limit from 1 to 1000')
        if type(max_bytes) is not int or not (PAYLOAD_LIMIT <= max_bytes <= PENDING_READ_LIMIT):
            raise ValueError(f'Use a pending-event byte limit from {PAYLOAD_LIMIT} to {PENDING_READ_LIMIT}')
        filters = ['state=?']
        values = ['pending']
        if source is not None:
            if source not in SOURCES:
                raise ValueError('Expected source youtrack or github')
            filters.append('source=?')
            values.append(source)
        if project is not None:
            if source is None:
                raise ValueError('Specify a source when filtering by project')
            filters.append('project=?')
            values.append(canonical_project(source, project))
        with self._connection() as db:
            db.execute('BEGIN')
            candidates = db.execute('SELECT id,length(payload) AS payload_bytes FROM deliveries WHERE ' +
                                    ' AND '.join(filters) + ' ORDER BY id LIMIT ?', [*values, limit]).fetchall()
            ids = []
            total = 0
            for candidate in candidates:
                if total + candidate['payload_bytes'] > max_bytes:
                    break
                ids.append(candidate['id'])
                total += candidate['payload_bytes']
            rows = [db.execute('SELECT * FROM deliveries WHERE id=?', (event_id,)).fetchone()
                    for event_id in ids]
            return [self._row(row) for row in rows]

    def usage(self):
        with self._connection() as db:
            db.execute('BEGIN')
            counts = dict(db.execute('SELECT state, COUNT(*) FROM deliveries GROUP BY state').fetchall())
            reserved = self._reserved_storage_bytes(db)
            conflicts = db.execute('SELECT COUNT(*) FROM conflicts').fetchone()[0]
        return {'pending': counts.get('pending', 0), 'handled': counts.get('handled', 0),
                'delivery_limit': DELIVERY_LIMIT, 'reserved_bytes': reserved, 'storage_limit': STORAGE_LIMIT,
                'conflicts': conflicts, 'conflict_limit': CONFLICT_LIMIT}

    def compact_handled(self, limit=1000):
        """Drop retained payload bytes for handled records while preserving replay data."""
        if type(limit) is not int or not (1 <= limit <= 1000):
            raise ValueError('Use a compaction limit from 1 to 1000')
        with self._connection() as db:
            db.execute('BEGIN IMMEDIATE')
            rows = db.execute('''SELECT id,length(payload) AS payload_bytes FROM deliveries
                WHERE state='handled' AND payload_pruned=0 ORDER BY id LIMIT ?''', (limit,)).fetchall()
            for row in rows:
                db.execute("UPDATE deliveries SET payload=X'',payload_pruned=1 WHERE id=? AND payload_pruned=0",
                           (row['id'],))
            db.commit()
            return {'rows': len(rows), 'bytes': sum(row['payload_bytes'] for row in rows)}
