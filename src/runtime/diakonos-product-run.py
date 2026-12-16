#!/usr/bin/env python3
"""Durable queue for explicitly assigned issues and opt-in scheduled dispatch.

Schedule times require a timezone. The transient queue watcher is not restored
automatically after reboot; explicitly run `resume` to continue pending schedules.
The 15-minute default max lateness is pilot behavior. Later schedules become
`missed` and require explicit rescheduling.
"""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import urllib.parse

TOOLS = Path(__file__).resolve().parent
LIMIT = 2
MAX_SCHEDULE_LATENESS = 15 * 60
ACTIVE_JOB_STATES = ('active', 'writeback', 'retiring')
COMPLETED_JOB_STATES = ('merged', 'manual-close')


class ManualClosureRequired(ValueError):
    pass


class AssignmentRejected(ValueError):
    """Fixed preconditions failed before any issue resources were created."""


def schedule_microseconds(when):
    try:
        if not isinstance(when, str) or 'T' not in when:
            raise ValueError('Schedule time must be an ISO 8601 date/time with a timezone')
        due = datetime.fromisoformat(when.replace('Z', '+00:00'))
        if due.tzinfo is None or due.utcoffset() is None:
            raise ValueError('Schedule time must include a timezone')
        delta = due.astimezone(timezone.utc) - datetime(1970, 1, 1, tzinfo=timezone.utc)
        return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds
    except (AttributeError, TypeError, ValueError, OverflowError) as error:
        raise ValueError('Schedule time must be an ISO 8601 date/time with a timezone') from error


def validate_max_lateness(seconds):
    if type(seconds) is not int or not 1 <= seconds <= 7 * 24 * 60 * 60:
        raise ValueError('Maximum schedule lateness must be between 1 second and 7 days')
    return seconds


def build_id():
    return hashlib.sha256(Path(__file__).resolve().read_bytes()).hexdigest()


def github_project_from_remote(remote):
    if not isinstance(remote, str) or not remote:
        raise ValueError('This repository has no usable GitHub origin')
    match = re.fullmatch(r'(?:[^@/:]+@)?github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?', remote)
    if match:
        owner, repository = match.groups()
    else:
        parsed = urllib.parse.urlparse(remote)
        path = parsed.path.removeprefix('/').removesuffix('.git')
        pieces = path.split('/')
        if parsed.scheme not in ('https', 'ssh', 'git') or parsed.hostname != 'github.com' or len(pieces) != 2:
            raise ValueError('Repository origin must identify one github.com owner/repository')
        owner, repository = pieces
    inbox_module = runpy.run_path(str(TOOLS/'diakonos-event-inbox.py'))
    return inbox_module['canonical_project']('github', owner + '/' + repository)


def github_project_for_repo(project):
    result = subprocess.run(['git', '-C', str(project), 'remote', 'get-url', 'origin'],
                            capture_output=True, text=True, timeout=10, check=False)
    if result.returncode:
        raise ValueError('Could not verify the local repository GitHub origin')
    return github_project_from_remote(result.stdout.strip())


def read_event_payload(path, limit):
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, 'O_NOFOLLOW', 0))
    with os.fdopen(descriptor, 'rb') as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError('Trusted event payload must be a regular file')
        payload = stream.read(limit + 1)
    if not payload or len(payload) > limit:
        raise ValueError(f'Trusted event payload must contain 1 to {limit} bytes')
    return payload


def dispatch_approved_event(queue, inbox, *, source, source_project, expected_source_project,
                            delivery_id, payload, target_project, issue, goal,
                            issue_reader, eligible):
    """Admit only an explicit issue assignment after source, project and YouTrack checks."""
    if Path(queue.database).resolve() != Path(inbox.database).resolve():
        raise ValueError('Event inbox and dispatch queue must use the same private database')
    source, canonical_source, _ = inbox._identity(source, source_project, delivery_id)
    _, expected_source, _ = inbox._identity(source, expected_source_project, delivery_id)
    _, target, _ = inbox._identity('youtrack', target_project, delivery_id)
    if canonical_source != expected_source:
        raise AssignmentRejected('Event source project does not match the trusted repository identity')
    if source == 'youtrack' and canonical_source != target:
        raise AssignmentRejected('YouTrack event project does not match the authorized issue scope')
    if not isinstance(issue, str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*-[0-9]+', issue):
        raise AssignmentRejected('Dispatch requires one explicit YouTrack issue ID')
    if issue.rsplit('-', 1)[0].upper() != target:
        raise AssignmentRejected('Explicit issue does not match the authorized YouTrack project')
    replay = inbox.replay(source, canonical_source, delivery_id, payload, issue, goal)
    if replay is not None:
        return replay
    record = issue_reader(target, issue)
    if (not isinstance(record, dict) or not isinstance(record.get('id'), str)
            or record['id'].upper() != issue.upper()
            or record.get('resolved') or not eligible(record)):
        raise AssignmentRejected('Issue is not an unresolved approved runtime issue in the bound YouTrack project')
    return inbox.dispatch(source, canonical_source, expected_source, delivery_id, payload,
                          target, issue, goal, LIMIT)


def intake_needs_watcher(queue, result):
    receipt = result.get('result', result)
    if receipt.get('status') not in ('queued', 'already-queued'):
        return False
    return any(job['issue'] == receipt['issue'] and job['state'] == 'queued'
               for job in queue.status())


class Queue:
    def __init__(self, directory, launch, merged, writeback=None, recover=None,
                 retire=None, cleanup=None, publish_turn=None):
        self.directory = directory
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.database = directory / 'dispatch.sqlite'
        self.launch = launch
        self.merged = merged
        self.writeback = writeback
        self.recover = recover
        self.retire = retire
        self.cleanup = cleanup
        self.publish_turn = publish_turn

    def connect(self):
        db = sqlite3.connect(self.database)
        db.row_factory = sqlite3.Row
        db.execute("""CREATE TABLE IF NOT EXISTS jobs (
            issue TEXT UNIQUE NOT NULL, goal TEXT NOT NULL, scope TEXT,
            state TEXT NOT NULL DEFAULT 'queued', error TEXT)""")
        db.execute("""CREATE TABLE IF NOT EXISTS schedules (
            issue TEXT PRIMARY KEY NOT NULL, goal TEXT NOT NULL,
            due_at INTEGER NOT NULL, max_lateness INTEGER NOT NULL DEFAULT 900,
            retry_rejected INTEGER NOT NULL DEFAULT 0,
            state TEXT NOT NULL DEFAULT 'scheduled')""")
        schedule_columns = {row[1] for row in db.execute('PRAGMA table_info(schedules)')}
        for name, declaration in (('max_lateness', 'INTEGER NOT NULL DEFAULT 900'),
                                  ('retry_rejected', 'INTEGER NOT NULL DEFAULT 0')):
            if name not in schedule_columns:
                db.execute(f'ALTER TABLE schedules ADD COLUMN {name} {declaration}')
        columns = {row[1] for row in db.execute('PRAGMA table_info(jobs)')}
        for name, declaration in (
                ('merge_sha', 'TEXT'),
                ('cleanup_status', "TEXT NOT NULL DEFAULT 'not-requested'"),
                ('cleanup_detail', 'TEXT'),
                ('close_attempted', 'INTEGER NOT NULL DEFAULT 0')):
            if name not in columns:
                try:
                    db.execute(f'ALTER TABLE jobs ADD COLUMN {name} {declaration}')
                except sqlite3.OperationalError:
                    columns = {row[1] for row in db.execute('PRAGMA table_info(jobs)')}
                    if name not in columns:
                        raise
        return db

    def enqueue(self, issue, goal):
        if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*-[0-9]+', issue) or not goal.strip():
            raise ValueError('Expected a YouTrack issue ID and a nonempty assignment')
        tracker_project = issue.rsplit('-',1)[0].upper()
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE IF NOT EXISTS target (id INTEGER PRIMARY KEY CHECK(id=1), project TEXT NOT NULL)')
            db.execute('INSERT OR IGNORE INTO target VALUES (1,?)',(tracker_project,))
            registered, = db.execute('SELECT project FROM target WHERE id=1').fetchone()
            if registered != tracker_project:
                raise ValueError('This repository is bound to another YouTrack project')
            schedule = db.execute("SELECT state FROM schedules WHERE issue=?", (issue.upper(),)).fetchone()
            if schedule and schedule['state'] == 'scheduled':
                raise ValueError('Issue already has a pending schedule')
            if schedule and schedule['state'] == 'missed':
                raise ValueError('Schedule was missed; use the explicit reschedule action')
            if schedule and schedule['state'] == 'enqueued':
                job = db.execute('SELECT state FROM jobs WHERE issue=?', (issue.upper(),)).fetchone()
                if not job or job['state'] not in (*ACTIVE_JOB_STATES, *COMPLETED_JOB_STATES):
                    raise ValueError('Schedule is enqueued but its job is not active or complete; use status and resume')
            db.execute('''INSERT INTO jobs(issue,goal) VALUES (?,?)
                ON CONFLICT(issue) DO UPDATE SET goal=excluded.goal, state='queued', error=NULL
                WHERE jobs.state='rejected' AND jobs.scope IS NULL''', (issue.upper(), goal))

    @staticmethod
    def _schedule_result(db, issue, goal, due_at, max_lateness):
        existing = db.execute('SELECT * FROM schedules WHERE issue=?', (issue,)).fetchone()
        if existing:
            state = existing['state']
            if state == 'scheduled':
                if (existing['goal'], existing['due_at'], existing['max_lateness']) != (goal, due_at, max_lateness):
                    raise ValueError('Issue already has a different pending schedule')
                return dict(existing, result='already-scheduled')
            if state == 'enqueued':
                job = db.execute('SELECT state FROM jobs WHERE issue=?', (issue,)).fetchone()
                if job and job['state'] in ACTIVE_JOB_STATES:
                    return dict(existing, result='already-active', job_state=job['state'])
                if job and job['state'] in COMPLETED_JOB_STATES:
                    return dict(existing, result='already-complete', job_state=job['state'])
                if job and job['state'] == 'rejected':
                    rejected = db.execute('SELECT scope FROM jobs WHERE issue=?', (issue,)).fetchone()
                    if rejected and rejected['scope'] is None:
                        return None
                raise ValueError('Schedule is enqueued but its job is not active or complete; use status and resume')
            if state == 'missed':
                raise ValueError('Schedule was missed; use the explicit reschedule action')
        job = db.execute('SELECT state,scope FROM jobs WHERE issue=?', (issue,)).fetchone()
        if job:
            if job['state'] in ACTIVE_JOB_STATES:
                return {'issue': issue, 'result': 'already-active', 'job_state': job['state']}
            if job['state'] in COMPLETED_JOB_STATES:
                return {'issue': issue, 'result': 'already-complete', 'job_state': job['state']}
            if job['state'] == 'rejected' and job['scope'] is None:
                return None
            raise ValueError('Issue already has a queue record')
        return None

    def schedule_check(self, issue, goal, when, max_lateness=MAX_SCHEDULE_LATENESS):
        if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*-[0-9]+', issue) or not goal.strip():
            raise ValueError('Expected a YouTrack issue ID and a nonempty assignment')
        due_at = schedule_microseconds(when)
        validate_max_lateness(max_lateness)
        with closing(self.connect()) as db:
            return self._schedule_result(db, issue.upper(), goal, due_at, max_lateness)

    def schedule(self, issue, goal, when, max_lateness=MAX_SCHEDULE_LATENESS):
        """Persist one idempotent UTC schedule for an approved issue."""
        if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*-[0-9]+', issue) or not goal.strip():
            raise ValueError('Expected a YouTrack issue ID and a nonempty assignment')
        due_at = schedule_microseconds(when)
        validate_max_lateness(max_lateness)
        normalized_issue = issue.upper()
        tracker_project = normalized_issue.rsplit('-', 1)[0]
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE IF NOT EXISTS target (id INTEGER PRIMARY KEY CHECK(id=1), project TEXT NOT NULL)')
            db.execute('INSERT OR IGNORE INTO target VALUES (1,?)', (tracker_project,))
            registered, = db.execute('SELECT project FROM target WHERE id=1').fetchone()
            if registered != tracker_project:
                raise ValueError('This repository is bound to another YouTrack project')
            result = self._schedule_result(db, normalized_issue, goal, due_at, max_lateness)
            if result is not None:
                return result
            retry_rejected = self._schedule_retry(db, normalized_issue)
            db.execute('''INSERT INTO schedules(issue,goal,due_at,max_lateness,retry_rejected)
                VALUES (?,?,?,?,?) ON CONFLICT(issue) DO UPDATE SET goal=excluded.goal,
                due_at=excluded.due_at,max_lateness=excluded.max_lateness,
                retry_rejected=excluded.retry_rejected,state='scheduled' ''',
                       (normalized_issue, goal, due_at, max_lateness, retry_rejected))
            return dict(db.execute('SELECT * FROM schedules WHERE issue=?', (normalized_issue,)).fetchone())

    @staticmethod
    def _schedule_retry(db, issue):
        job = db.execute('SELECT state,scope FROM jobs WHERE issue=?', (issue,)).fetchone()
        if job is None:
            return 0
        if job['state'] == 'rejected' and job['scope'] is None:
            return 1
        raise ValueError('Issue already has a queue record')

    @staticmethod
    def _withdraw_scheduled_job(db, record, state):
        issue = record['issue']
        if record['retry_rejected']:
            changed = db.execute("UPDATE jobs SET state='rejected',error=? WHERE issue=? AND state='queued' AND scope IS NULL",
                                 ('Scheduled retry '+state, issue)).rowcount
        else:
            changed = db.execute("DELETE FROM jobs WHERE issue=? AND state='queued' AND scope IS NULL",
                                 (issue,)).rowcount
        if changed != 1:
            return False
        db.execute("UPDATE schedules SET state=? WHERE issue=? AND state='enqueued'", (state, issue))
        return True

    def cancel_schedule(self, issue):
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            record = db.execute('SELECT * FROM schedules WHERE issue=?', (issue.upper(),)).fetchone()
            if record is None:
                raise ValueError('No schedule exists for this issue')
            if record['state'] == 'scheduled':
                db.execute("UPDATE schedules SET state='cancelled' WHERE issue=?", (issue.upper(),))
            elif record['state'] != 'enqueued' or not self._withdraw_scheduled_job(db, record, 'cancelled'):
                raise ValueError('Only a pending schedule or a queued scheduled job can be cancelled')
            return dict(db.execute('SELECT * FROM schedules WHERE issue=?', (issue.upper(),)).fetchone())

    def reschedule(self, issue, when, max_lateness=MAX_SCHEDULE_LATENESS):
        due_at = schedule_microseconds(when)
        validate_max_lateness(max_lateness)
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            record = db.execute('SELECT * FROM schedules WHERE issue=?', (issue.upper(),)).fetchone()
            if record is None or record['state'] != 'missed':
                raise ValueError('Only a missed schedule can be explicitly rescheduled')
            retry_rejected = self._schedule_retry(db, issue.upper())
            db.execute("UPDATE schedules SET due_at=?,max_lateness=?,retry_rejected=?,state='scheduled' WHERE issue=? AND state='missed'",
                       (due_at, max_lateness, retry_rejected, issue.upper()))
            return dict(db.execute('SELECT * FROM schedules WHERE issue=?', (issue.upper(),)).fetchone())

    def reschedule_check(self, issue):
        with closing(self.connect()) as db:
            record = db.execute('SELECT * FROM schedules WHERE issue=?', (issue.upper(),)).fetchone()
            if record is None or record['state'] != 'missed':
                raise ValueError('Only a missed schedule can be explicitly rescheduled')
            return dict(record)

    def schedule_status(self):
        with closing(self.connect()) as db:
            return [dict(row) for row in db.execute('SELECT * FROM schedules ORDER BY due_at,issue')]

    def status(self):
        with closing(self.connect()) as db:
            return [dict(row) for row in db.execute('SELECT * FROM jobs ORDER BY rowid')]

    def _cleanup(self, db, record):
        try:
            result = self.cleanup(record)
            if not isinstance(result, dict) or result.get('status') not in ('removed', 'retained', 'failed'):
                raise ValueError('Cleanup returned an invalid status')
            status = result['status']
            detail = str(result.get('detail', ''))[:1000]
        except Exception as error:
            status, detail = 'failed', f'{type(error).__name__}: {str(error)[:900]}'
        with db:
            db.execute('UPDATE jobs SET cleanup_status=?,cleanup_detail=? WHERE issue=?',
                       (status, detail or None, record['issue']))

    def retry_cleanup(self, issue=None):
        if self.cleanup is None:
            raise ValueError('Post-writeback cleanup is not configured')
        with (self.directory/'dispatch.lock').open('a') as lock, closing(self.connect()) as db:
            fcntl.flock(lock, fcntl.LOCK_EX)
            query = "SELECT * FROM jobs WHERE state='merged' AND cleanup_status IN ('retained','failed')"
            parameters = ()
            if issue is not None:
                query += ' AND issue=?'
                parameters = (issue.upper(),)
            records = db.execute(query+' ORDER BY rowid', parameters).fetchall()
            for record in records:
                self._cleanup(db, record)
        return self.status()

    @staticmethod
    def _enqueue_due(db, now):
        due = int(now * 1_000_000)
        records = db.execute("SELECT * FROM schedules WHERE state='scheduled' AND due_at<=? ORDER BY due_at,issue",
                             (due,)).fetchall()
        for record in records:
            if due - record['due_at'] > record['max_lateness'] * 1_000_000:
                db.execute("UPDATE schedules SET state='missed' WHERE issue=? AND state='scheduled'",
                           (record['issue'],))
                continue
            if record['retry_rejected']:
                changed = db.execute("UPDATE jobs SET goal=?,state='queued',error=NULL "
                                     "WHERE issue=? AND state='rejected' AND scope IS NULL",
                                     (record['goal'], record['issue'])).rowcount
                if changed != 1:
                    db.execute("UPDATE schedules SET state='missed' WHERE issue=? AND state='scheduled'",
                               (record['issue'],))
                    continue
            elif db.execute('INSERT OR IGNORE INTO jobs(issue,goal) VALUES (?,?)',
                            (record['issue'], record['goal'])).rowcount != 1:
                db.execute("UPDATE schedules SET state='missed' WHERE issue=?", (record['issue'],))
                continue
            db.execute("UPDATE schedules SET state='enqueued' WHERE issue=? AND state='scheduled'",
                       (record['issue'],))

    def tick(self, now=None):
        with (self.directory/'dispatch.lock').open('a') as lock, closing(self.connect()) as db:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with db:
                db.execute('BEGIN IMMEDIATE')
                self._enqueue_due(db, time.time() if now is None else now)
            for record in db.execute("SELECT * FROM jobs WHERE state='active'").fetchall():
                if self.publish_turn:
                    try:
                        self.publish_turn(record)
                    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                        # The tracker mirror never holds back a merge; the next tick tries again.
                        with db:
                            db.execute("UPDATE jobs SET error=? WHERE issue=?",
                                       ('turn: ' + type(error).__name__, record['issue']))
                try:
                    receipt = self.merged(record)
                    if not receipt and self.recover:
                        self.recover(record)
                except ManualClosureRequired as error:
                    with db:
                        db.execute("UPDATE jobs SET state='retiring-manual',error=? WHERE issue=?",
                                   (str(error), record['issue']))
                    continue
                except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                    with db:
                        db.execute("UPDATE jobs SET error=? WHERE issue=?", (type(error).__name__,record['issue']))
                    continue
                if receipt:
                    with db:
                        state = 'writeback' if self.writeback else 'merged'
                        merge_sha = receipt.get('merge') if isinstance(receipt, dict) else None
                        cleanup_status = 'not-requested' if not self.writeback else 'pending'
                        db.execute("UPDATE jobs SET state=?,merge_sha=?,cleanup_status=?,cleanup_detail=NULL,error=NULL WHERE issue=?",
                                   (state, merge_sha, cleanup_status, record['issue']))
            if self.writeback:
                for record in db.execute("SELECT * FROM jobs WHERE state='writeback'").fetchall():
                    try:
                        receipt = self.writeback(record)
                    except ManualClosureRequired as error:
                        with db:
                            db.execute("UPDATE jobs SET state='retiring-manual',error=? WHERE issue=?",
                                       (str(error), record['issue']))
                        continue
                    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                        with db:
                            db.execute("UPDATE jobs SET error=? WHERE issue=?", (type(error).__name__,record['issue']))
                        continue
                    with db:
                        # Persist tracker closure before stopping units or removing worktrees. A
                        # retirement retry must never close an issue that was reopened meanwhile.
                        merge_sha = receipt.get('merge') if isinstance(receipt, dict) else record['merge_sha']
                        db.execute("UPDATE jobs SET state='retiring',merge_sha=?,error=NULL WHERE issue=?",
                                   (merge_sha, record['issue']))
            for record in db.execute("SELECT * FROM jobs WHERE state IN ('retiring','retiring-manual')").fetchall():
                try:
                    if self.retire:
                        self.retire(record)
                except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                    with db:
                        detail = type(error).__name__
                        if record['state'] == 'retiring-manual':
                            reason = record['error'].split(' | Stop retry:', 1)[0]
                            detail = f"{reason} | Stop retry: {detail}"
                        db.execute("UPDATE jobs SET error=? WHERE issue=?", (detail,record['issue']))
                    continue
                with db:
                    if record['state'] == 'retiring-manual':
                        reason = record['error'].split(' | Stop retry:', 1)[0]
                        db.execute("UPDATE jobs SET state='manual-close',error=?,cleanup_status='not-requested' WHERE issue=?",
                                   (reason, record['issue']))
                        continue
                    cleanup_status = 'pending' if self.cleanup else 'not-requested'
                    db.execute("UPDATE jobs SET state='merged',cleanup_status=?,cleanup_detail=NULL,error=NULL WHERE issue=?",
                               (cleanup_status, record['issue']))
            if self.cleanup:
                for record in db.execute("SELECT * FROM jobs WHERE state='merged' AND cleanup_status='pending'").fetchall():
                    self._cleanup(db, record)
            with db:
                db.execute('BEGIN IMMEDIATE')
                current = int((time.time() if now is None else now) * 1_000_000)
                late = db.execute('''SELECT s.* FROM schedules s JOIN jobs j ON s.issue=j.issue
                    WHERE s.state='enqueued' AND j.state='queued' AND j.scope IS NULL
                    AND ? - s.due_at > s.max_lateness * 1000000''', (current,)).fetchall()
                for record in late:
                    self._withdraw_scheduled_job(db, record, 'missed')
                active = db.execute("SELECT count(*) FROM jobs WHERE state IN ('starting','active','writeback','retiring','retiring-manual')").fetchone()[0]
                for record in db.execute("SELECT issue FROM jobs WHERE state='queued' ORDER BY rowid LIMIT ?",
                                         (max(0,LIMIT-active),)).fetchall():
                    db.execute("UPDATE jobs SET state='starting' WHERE issue=?", (record['issue'],))
            for record in db.execute("SELECT * FROM jobs WHERE state='starting' ORDER BY rowid").fetchall():
                def save_scope(scope):
                    with db:
                        db.execute("UPDATE jobs SET scope=? WHERE issue=?", (scope,record['issue']))
                try:
                    self.launch(record, save_scope)
                except AssignmentRejected as error:
                    with db:
                        db.execute("UPDATE jobs SET state='rejected',error=? WHERE issue=?",
                                   (str(error), record['issue']))
                    continue
                except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                    with db:
                        # Keep the slot reserved if a restart must recover a partial dispatch.
                        db.execute("UPDATE jobs SET error=? WHERE issue=?",
                                   (type(error).__name__, record['issue']))
                    continue
                with db:
                    db.execute("UPDATE jobs SET state='active',error=NULL WHERE issue=?", (record['issue'],))


def prepare_worktree(project, path, branch, git):
    paths = (path, *path.parents)
    for candidate in paths[:paths.index(project)]:
        if candidate.is_symlink():
            raise ValueError('Managed worktree path contains a symlink')
        if candidate.exists() and not candidate.is_dir():
            raise ValueError('Managed worktree path is not a directory')
    if not path.exists():
        # `git worktree add` creates missing leading directories inside the guest.
        git(project, 'worktree', 'add', '-b', branch, path, 'HEAD')
    head = git(path, 'symbolic-ref', '--quiet', '--short', 'HEAD')
    top = Path(git(path, 'rev-parse', '--show-toplevel')).resolve()
    common = git(path, 'rev-parse', '--path-format=absolute', '--git-common-dir')
    expected = git(project, 'rev-parse', '--path-format=absolute', '--git-common-dir')
    if top != path or head != branch or common != expected:
        raise ValueError('Existing worktree does not match the issue lane')


def cleanup_scope_worktrees(project, scope, merge_sha, git, ancestor, active, attached, ide_open):
    """Remove only stopped, unattached, unopened, clean worktrees proven merged by receipt."""
    helper = runpy.run_path(str(TOOLS/'diakonos-scope.py'))
    project = Path(project).resolve(strict=True)
    scope = helper['canonical_scope'](scope)
    if not re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', str(merge_sha)):
        raise ValueError('Cleanup requires a verified merge commit')
    main_head = git(project, 'rev-parse', '--verify', 'HEAD')
    if not ancestor(merge_sha, main_head):
        return {'status': 'retained', 'detail': 'Verified merge is no longer in the project HEAD history'}

    outcomes = []
    retained = False
    failed = False
    expected_common = Path(git(project, 'rev-parse', '--path-format=absolute', '--git-common-dir')).resolve(strict=True)
    for provider in helper['PROVIDERS']:
        worktree = helper['agent_worktree'](project, provider, scope)
        branch = helper['agent_branch'](provider, scope)
        label = f'{provider}: '
        if worktree.is_symlink():
            outcomes.append(label + 'worktree path is a symlink')
            retained = True
            continue
        if not worktree.exists():
            try:
                tip = git(project, 'rev-parse', '--verify', f'refs/heads/{branch}')
            except subprocess.SubprocessError:
                outcomes.append(label + 'worktree is absent and its preserved branch cannot be verified')
                retained = True
                continue
            if ancestor(tip, merge_sha):
                outcomes.append(label + 'worktree already removed; branch remains merged')
            else:
                outcomes.append(label + 'worktree is absent but branch tip is not in the verified merge')
                retained = True
            continue
        candidate = worktree
        has_symlink = False
        while candidate != project:
            if candidate.is_symlink():
                has_symlink = True
                break
            candidate = candidate.parent
        if has_symlink:
            outcomes.append(label + 'worktree path contains a symlink')
            retained = True
            continue

        try:
            top = Path(git(worktree, 'rev-parse', '--show-toplevel')).resolve(strict=True)
            common = Path(git(worktree, 'rev-parse', '--path-format=absolute', '--git-common-dir')).resolve(strict=True)
            current_branch = git(worktree, 'symbolic-ref', '--quiet', '--short', 'HEAD')
            tip = git(worktree, 'rev-parse', '--verify', 'HEAD')
            branch_tip = git(project, 'rev-parse', '--verify', f'refs/heads/{branch}')
            dirty = git(worktree, 'status', '--porcelain=v1', '--untracked-files=all', '--ignored=matching')
        except (OSError, subprocess.SubprocessError, ValueError):
            outcomes.append(label + 'Git ownership or cleanliness could not be verified')
            retained = True
            continue
        if top != worktree.resolve(strict=True) or common != expected_common or current_branch != branch or branch_tip != tip:
            outcomes.append(label + 'Git worktree ownership or branch identity changed')
            retained = True
            continue
        if dirty:
            outcomes.append(label + 'worktree contains changes, untracked files, or ignored drafts')
            retained = True
            continue
        if not ancestor(tip, merge_sha):
            outcomes.append(label + 'committed tip is not included in the verified merge')
            retained = True
            continue
        if active(provider) is not False:
            outcomes.append(label + 'agent service is active or its state is unknown')
            retained = True
            continue
        if attached(provider) is not False:
            outcomes.append(label + 'agent is attached or attachment state is unknown')
            retained = True
            continue
        opened = ide_open(provider)
        if opened is True:
            outcomes.append(label + 'worktree is open in Diakonos')
            retained = True
            continue
        if opened is not False:
            outcomes.append(label + 'IDE-open state cannot be proved; close the IDE and retry-cleanup')
            retained = True
            continue
        try:
            git(project, 'worktree', 'remove', '--', str(worktree))
            if worktree.exists():
                raise RuntimeError('Git left the worktree directory in place')
            if git(project, 'rev-parse', '--verify', f'refs/heads/{branch}') != tip:
                raise RuntimeError('Git branch changed during worktree removal')
            outcomes.append(label + 'worktree removed; branch preserved')
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            outcomes.append(label + f'Git worktree removal failed ({type(error).__name__})')
            failed = True

    status = 'failed' if failed else 'retained' if retained else 'removed'
    return {'status': status, 'detail': '; '.join(outcomes)[:1000]}


def attached_state(socket, proc_root=Path('/proc')):
    """Return False only when /proc proves no dtach client owns this agent socket."""
    try:
        processes = list(proc_root.iterdir())
    except OSError:
        return None
    target = str(socket)
    for process in processes:
        if not process.name.isdecimal():
            continue
        try:
            arguments = [value.decode(errors='replace') for value in (process/'cmdline').read_bytes().split(b'\0') if value]
        except FileNotFoundError:
            continue
        except OSError:
            return None
        if arguments and Path(arguments[0]).name == 'dtach' and '-a' in arguments and target in arguments:
            return True
    return False


def ide_open_state(worktree, proc_root=Path('/proc')):
    """An IDE can open another worktree after launch, so its presence is enough to retain it."""
    builds = (Path.home()/'.local/lib/diakonos/builds').resolve()
    worktree = str(Path(worktree).resolve())
    found_ide = False

    def native_launcher(value):
        executable = Path(value.removesuffix(' (deleted)'))
        return executable.is_absolute() and executable.name == 'diakonos' and executable.parent.name == 'bin' and executable.parent.parent.parent == builds

    try:
        processes = list(proc_root.iterdir())
    except OSError:
        return None
    for process in processes:
        if not process.name.isdecimal():
            continue
        try:
            if process.stat().st_uid != os.getuid():
                continue
            try:
                executable = os.readlink(process/'exe')
            except (FileNotFoundError, PermissionError):
                executable = None
            if executable is not None and not native_launcher(executable):
                continue
            arguments = [os.fsdecode(value) for value in (process/'cmdline').read_bytes().split(b'\0') if value]
        except (FileNotFoundError, ProcessLookupError):
            continue
        except OSError:
            return None
        if executable is None and not (arguments and native_launcher(arguments[0])):
            continue
        if worktree in arguments:
            return True
        found_ide = True
    return None if found_ide else False


def managed_queue(project, credential, writer=None):
    helper = runpy.run_path(str(TOOLS/'diakonos-scope.py'))
    agents = runpy.run_path(str(TOOLS/'diakonos-agent.py'))
    signer = runpy.run_path(str(TOOLS/'diakonos-signer.py'))
    reader = runpy.run_path(str(TOOLS/'diakonos-youtrack.py'))
    tracker = runpy.run_path(str(TOOLS/'diakonos-product.py'))
    key = hashlib.sha256(os.fsencode(project)).hexdigest()[:16]
    state = Path(os.environ.get('XDG_STATE_HOME') or Path.home()/'.local/state')
    directory = state/'diakonos/product-runs'/key

    def command(*args, capture=False):
        result = subprocess.run([*map(str,args)], check=True, timeout=100, text=True,
                                stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                                stderr=subprocess.PIPE if capture else subprocess.DEVNULL)
        return result.stdout.strip() if capture else None

    def guest_git(cwd, *args):
        return command(sys.executable,'-I',TOOLS/'diakonos-env.py','exec',project,
                       '--cwd',cwd,'--','git',*args,capture=True)

    def guest_ancestor(older, newer):
        result = subprocess.run([sys.executable,'-I',TOOLS/'diakonos-env.py','exec',project,
                                 '--cwd',project,'--','git','merge-base','--is-ancestor',older,newer],
                                timeout=100,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        if result.returncode == 0:
            return True
        if result.returncode == 1:
            return False
        raise subprocess.CalledProcessError(result.returncode, result.args)

    def ensure_watcher(record):
        scope = helper['canonical_scope'](record['scope'])
        service = f'diakonos-product-issue-{key}-{scope}.service'
        active = command('systemctl','--user','show','-p','ActiveState','--value',service,capture=True)
        if active not in ('active', 'activating'):
            command('systemd-run','--user','--quiet','--collect','--unit',service,
                    '--property=Restart=on-failure','--property=RestartSec=5s',
                    sys.executable,'-I',TOOLS/'diakonos-youtrack.py',project,scope,
                    '--credential',credential,'--watch','--require-review')

    def launch(record, save_scope):
        issue = record['issue']
        scope = record['scope']
        collab = (Path.home()/'.local/bin/diakonos-collab','--channel','dev','--project',project)
        native = tracker['YouTrack'](issue.rsplit('-',1)[0],credential).issue(issue)
        if scope is None:
            if native.get('resolved'):
                raise AssignmentRejected('Issue is already resolved')
            if not tracker['can_close_automatically'](native):
                raise AssignmentRejected('Issue is not eligible for automatic closure')
            if signer['selected'](project) is None:
                raise AssignmentRejected('Project signer is not enrolled')
            try:
                first = tracker['initial_writer'](native)
            except tracker['BrokerError'] as error:
                raise AssignmentRejected(str(error)) from error
        command(sys.executable,'-I',TOOLS/'diakonos-env.py','ensure',project)
        if scope is None:
            writes = 'Implement the issue criteria. Commit and publish READY.'
            reviews = 'Review the exact READY commit against current issue criteria.'
            roles = {'codex': writes, 'claude': reviews} if first in (None, 'codex') else \
                {'claude': writes, 'codex': reviews}
            scope = command(*collab,'brief',record['goal'],'--issue',issue,
                            '--codex',roles['codex'],'--claude',roles['claude'],
                            *(('--writer',first) if first else ()),
                            capture=True)
            scope = helper['canonical_scope'](scope)
            save_scope(scope)
        # A tracker outage leaves this assignment reserved without launching agents.
        reader['sync'](project, scope, credential)
        reader['enable_review'](project, scope, credential, True)
        ensure_watcher({'scope': scope})
        command(sys.executable, '-I', TOOLS/'diakonos-env.py', 'exec', project,
                '--cwd', project, '--', '/usr/bin/python3', '-I', '-c', r"""
from pathlib import Path
from subprocess import check_output
gitdir = Path(check_output(['git', 'rev-parse', '--path-format=absolute', '--git-common-dir'],
                           text=True).strip())
exclude = gitdir/'info/exclude'
exclude.parent.mkdir(exist_ok=True, parents=True)
if not exclude.exists() or '/.worktrees/' not in exclude.read_text().splitlines():
    with exclude.open('a') as out:
        out.write('\n/.worktrees/\n')
""")
        for provider in ('codex','claude'):
            worktree = helper['agent_worktree'](project,provider,scope)
            prepare_worktree(project,worktree,helper['agent_branch'](provider,scope),guest_git)
            command(sys.executable,'-I',TOOLS/'diakonos-agent.py','start',project,provider,
                    '--channel','dev','--scope',scope,'--worktree',worktree,'--issue',issue)
        subprocess.Popen([str(Path.home()/'.local/bin/diakonos-dev'),str(project)],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)

    def merge_receipt(record):
        report = reader['review_policy'](project,record['scope']).with_name('merge.json')
        try:
            fd = os.open(report, os.O_RDONLY | os.O_NONBLOCK | getattr(os, 'O_NOFOLLOW', 0))
        except FileNotFoundError:
            return None
        with os.fdopen(fd, 'r') as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError('Scoped merge receipt is not a regular file')
            result = json.load(stream)
        if not isinstance(result, dict):
            raise ValueError('Invalid scoped merge receipt')
        if result.get('scope') != record['scope']:
            raise ValueError('Merge receipt belongs to a different issue scope')
        if set(result) != {'scope', 'sha', 'merge'} or not all(
                re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})',result.get(field,''))
                for field in ('sha','merge')):
            raise ValueError('Incomplete scoped merge receipt')
        enrollment = signer['selected'](project)
        if enrollment is None:
            raise ValueError('No pinned project signer enrollment; refusing automatic merge writeback')
        policy = json.loads(report.with_name('policy.json').read_text())
        branch = policy.get('branch')
        if (policy.get('project') != str(project) or policy.get('scope') != record['scope']
                or not isinstance(branch, str) or not branch):
            raise ValueError('Missing branch in the scoped review policy')
        intent = report.with_name('approved-' + result['sha'])
        try:
            expected_parent = intent.read_text().strip()
        except FileNotFoundError as error:
            raise ManualClosureRequired('Merge recorded without host approval; review before closing manually') from error
        ref = 'refs/heads/' + branch
        containing = guest_git(project, '--no-replace-objects', 'for-each-ref',
                               '--contains=' + result['merge'], '--format=%(refname)', ref)
        if ref not in containing.splitlines():
            raise ManualClosureRequired(
                'Recorded merge is no longer on the review branch; review before closing manually')
        raw = subprocess.check_output([
            sys.executable, '-I', str(TOOLS/'diakonos-env.py'), 'exec', str(project),
            '--cwd', str(project), '--', '/usr/bin/env', 'GIT_NO_LAZY_FETCH=1',
            '/usr/bin/git', '--no-replace-objects', 'cat-file', 'commit', result['merge'],
        ], stderr=subprocess.PIPE, timeout=30)
        return verify_merge_receipt(result, enrollment[0], raw, expected_parent)

    def writeback(record):
        result = merge_receipt(record)
        if result is None:
            raise ValueError('No verified merge receipt')
        issue = record['issue']
        client = tracker['YouTrack'](issue.rsplit('-',1)[0],writer)
        def remember_close_attempt():
            with closing(queue.connect()) as db, db:
                db.execute("UPDATE jobs SET close_attempted=1 WHERE issue=? AND state='writeback'", (issue,))
        writeback_and_close(tracker, client, issue, result, lambda: merge_receipt(record),
                            remember_close_attempt, bool(record['close_attempted']))
        return result

    def retire(record):
        for provider in ('codex','claude'):
            command(sys.executable,'-I',TOOLS/'diakonos-agent.py','stop',project,provider,
                    '--channel','dev','--scope',record['scope'])
        for provider in ('codex','claude'):
            _, unit, _ = agents['identity'](project,'dev',provider,record['scope'])
            if agents['active'](unit):
                raise RuntimeError(f'{provider} agent service remains active')
        service = f'diakonos-product-issue-{key}-{record["scope"]}.service'
        loaded = command('systemctl','--user','show','-p','LoadState','--value',service,capture=True)
        if loaded != 'not-found':
            command('systemctl','--user','stop',service)

    def cleanup(record):
        def active(provider):
            _, unit, _ = agents['identity'](project,'dev',provider,record['scope'])
            return agents['active'](unit)

        def attached(provider):
            _, _, directory = agents['identity'](project,'dev',provider,record['scope'])
            return attached_state(directory/f'{provider}.sock')

        def ide_open(provider):
            worktree = helper['agent_worktree'](project,provider,record['scope'])
            return ide_open_state(worktree)

        return cleanup_scope_worktrees(project,record['scope'],record['merge_sha'],
                                       guest_git,guest_ancestor,active,attached,ide_open)

    def publish_turn(record):
        if record['scope'] is None:
            return
        state = json.loads(command(Path.home()/'.local/bin/diakonos-collab','--channel','dev','--project',project,
                                   'cursor',helper['canonical_scope'](record['scope']),capture=True))
        client = tracker['YouTrack'](record['issue'].rsplit('-',1)[0],writer)
        published = directory/'turns'/(helper['canonical_scope'](record['scope']) + '.json')
        current = {'writer': state.get('writer'), 'turn': state.get('turn')}
        try:
            if json.loads(published.read_text()) == current:
                return
        except (FileNotFoundError, ValueError):
            pass
        tracker['publish_turn'](client, record['issue'], record['scope'], current['writer'], current['turn'])
        published.parent.mkdir(mode=0o700, exist_ok=True)
        temporary = published.with_suffix('.tmp')
        temporary.write_text(json.dumps(current))
        os.replace(temporary, published)

    queue = Queue(directory,launch,merge_receipt,writeback if writer else None,ensure_watcher,
                  retire,cleanup,publish_turn if writer else None)
    return queue


def verify_merge_receipt(receipt, trusted_key, raw, expected_parent=None):
    """Verify exact commit bytes using host Git with only a trusted temporary config."""
    scope = receipt.get('scope')
    reviewed = receipt.get('sha')
    merge = receipt.get('merge')
    if not isinstance(scope, str) or not re.fullmatch(
            r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}', scope):
        raise ValueError('Merge receipt has an invalid issue scope')
    if not all(isinstance(value, str) and re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', value)
               for value in (reviewed, merge)):
        raise ValueError('Incomplete scoped merge receipt')
    if not isinstance(trusted_key, str) or not re.fullmatch(r'(?:ssh-|ecdsa-|sk-)[A-Za-z0-9@._+-]+ [A-Za-z0-9+/=]+', trusted_key):
        raise ValueError('No pinned project signer key; refusing automatic merge writeback')
    if not isinstance(raw, bytes) or len(raw) > 1024 * 1024:
        raise ValueError('Invalid merge commit object')
    algorithm = 'sha1' if len(merge) == 40 else 'sha256'
    with tempfile.TemporaryDirectory(prefix='diakonos-signers-') as temporary:
        env = {'PATH': '/usr/bin:/bin', 'HOME': temporary, 'XDG_CONFIG_HOME': temporary,
               'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': '/dev/null', 'LC_ALL': 'C'}
        def git(*args, data=None):
            return subprocess.check_output(['/usr/bin/git', *args], input=data, cwd=temporary,
                                           env=env, stderr=subprocess.PIPE, timeout=10).decode().strip()
        git('init', '-q', '--bare', '--template=', f'--object-format={algorithm}')
        if git('hash-object', '-t', 'commit', '-w', '--stdin', data=raw) != merge:
            raise ValueError('Merge object does not match the receipt SHA')
        header_bytes, separator, message = raw.partition(b'\n\n')
        if not separator:
            raise ValueError('Malformed merge commit object')
        header = header_bytes.split(b'\n')
        parents = [line.removeprefix(b'parent ').decode() for line in header if line.startswith(b'parent ')]
        if len(parents) != 2 or parents[1] != reviewed or (expected_parent is not None and parents[0] != expected_parent):
            raise ValueError('Merge receipt does not match Git history')
        trailers = set(git('interpret-trailers', '--parse', data=message).splitlines())
        if f'Diakonos-Scope: {scope}' not in trailers or f'Diakonos-Ready: {reviewed}' not in trailers:
            raise ValueError('Merge commit does not match the scoped READY receipt')
        committer = next((line for line in header if line.startswith(b'committer ')), b'')
        match = re.fullmatch(rb'committer .* <([A-Za-z0-9._+@-]+)> [0-9]+ [+-][0-9]{4}', committer)
        principal = match[1].decode() if match else ''
        if not re.fullmatch(r'[A-Za-z0-9._+@-]+', principal):
            raise ValueError('Merge commit has no usable signing principal')
        allowed = Path(temporary) / 'allowed-signers'
        fd = os.open(allowed, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, 'w') as stream:
            stream.write(principal + ' ' + trusted_key + '\n')
        git('-c', f'gpg.ssh.allowedSignersFile={allowed}',
            '-c', 'gpg.ssh.program=/usr/bin/ssh-keygen', 'verify-commit', merge)
    return {'scope': scope, 'sha': reviewed, 'merge': merge}


def writeback_and_close(tracker, client, issue, receipt, current_receipt=None,
                        remember_close_attempt=None, close_attempted=False):
    """Close only after the tracker confirms idempotent writeback for this exact merge."""
    result = tracker['writeback'](client, issue, receipt['sha'], receipt['merge'])
    if (not isinstance(result, dict) or result.get('issue') != issue or
            result.get('status') not in ('applied', 'already-applied') or
            result.get('reviewed_sha') != receipt['sha'] or result.get('merge_sha') != receipt['merge']):
        raise ValueError('YouTrack did not confirm the exact merge writeback')
    if current_receipt is not None and current_receipt() != receipt:
        raise ValueError('Scoped merge receipt changed before issue closure')
    if close_attempted:
        closed = tracker['close_verified_issue'](client, issue, receipt['sha'], receipt['merge'], verify_only=True)
        if isinstance(closed, dict) and closed.get('issue') == issue and closed.get('status') == 'unresolved':
            raise ManualClosureRequired('Previous YouTrack close outcome is uncertain; review before closing manually')
    else:
        if remember_close_attempt is not None:
            remember_close_attempt()
        closed = tracker['close_verified_issue'](client, issue, receipt['sha'], receipt['merge'])
    if (not isinstance(closed, dict) or closed.get('issue') != issue or
            closed.get('status') not in ('applied', 'already-applied')):
        raise ValueError('YouTrack did not confirm issue closure')
    return closed


def service_state(unit):
    result = subprocess.run(['systemctl', '--user', 'show', '-p', 'ActiveState', '--value', unit],
                            capture_output=True, text=True, timeout=5)
    return result.stdout.strip() if result.returncode == 0 else 'unknown'


def service_details(unit):
    result = subprocess.run(['systemctl', '--user', 'show', unit, '-p', 'LoadState',
                             '-p', 'ActiveState', '-p', 'MainPID'],
                            capture_output=True, text=True, timeout=5, check=False)
    if result.returncode:
        return None
    return dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)


def watcher_argv(project, reader, writer):
    return [sys.executable, '-I', str(Path(__file__).resolve()), '--build-id', build_id(),
            '--repo', str(project), '--reader', str(reader), '--writer', str(writer), 'watch']


def watcher_process_matches(pid, expected_argv, process_root=Path('/proc')):
    """Prove an active queue unit is the watcher command for this exact build/project."""
    if not str(pid).isdecimal() or str(pid) == '0':
        return False
    process = process_root / str(pid)
    try:
        if process.stat().st_uid != os.getuid():
            return False
        argv = [os.fsdecode(value) for value in (process/'cmdline').read_bytes().split(b'\0') if value]
        executable = os.path.realpath(os.readlink(process/'exe'))
        return argv == expected_argv and executable == os.path.realpath(sys.executable)
    except (FileNotFoundError, ProcessLookupError, PermissionError, OSError):
        return False


def verify_queue_watcher(unit, project, reader, writer, process_root=Path('/proc')):
    details = service_details(unit)
    if details is None or not {'LoadState', 'ActiveState', 'MainPID'} <= details.keys():
        raise ValueError('Could not prove queue watcher state; schedule was not recorded')
    state = details.get('ActiveState')
    pid = details.get('MainPID', '0')
    if details['LoadState'] == 'not-found' and state == 'inactive' and pid == '0':
        return False
    if details['LoadState'] != 'loaded':
        raise ValueError('Could not prove queue watcher state; schedule was not recorded')
    if state in ('inactive', 'failed'):
        if pid != '0':
            raise ValueError('Queue watcher process state is ambiguous; schedule was not recorded')
        return False
    if state not in ('active', 'activating'):
        raise ValueError('Queue watcher process state is ambiguous; schedule was not recorded')
    expected = watcher_argv(project, reader, writer)
    if not watcher_process_matches(pid, expected, process_root):
        raise ValueError('An active queue watcher is from another build or cannot be verified; schedule was not recorded')
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', required=True, type=Path)
    parser.add_argument('--reader', required=True, type=Path)
    parser.add_argument('--writer', type=Path)
    parser.add_argument('--build-id', help=argparse.SUPPRESS)
    actions = parser.add_subparsers(dest='action', required=True)
    enqueue = actions.add_parser('enqueue')
    enqueue.add_argument('issue')
    enqueue.add_argument('goal')
    schedule = actions.add_parser('schedule', help='Queue an approved issue at a timezone-qualified date/time')
    schedule.add_argument('issue')
    schedule.add_argument('goal')
    schedule.add_argument('--at', required=True, help='ISO 8601 date/time with timezone, for example 2027-01-15T09:30:00+02:00')
    schedule.add_argument('--max-lateness', type=int, default=MAX_SCHEDULE_LATENESS,
                          help='Maximum dispatch delay in seconds (default: 900; cap: 604800)')
    cancel = actions.add_parser('cancel', help='Cancel a scheduled issue before it starts')
    cancel.add_argument('issue')
    reschedule = actions.add_parser('reschedule', help='Explicitly reschedule an issue marked missed')
    reschedule.add_argument('issue')
    reschedule.add_argument('--at', required=True, help='ISO 8601 date/time with timezone')
    reschedule.add_argument('--max-lateness', type=int, default=MAX_SCHEDULE_LATENESS,
                             help='Maximum dispatch delay in seconds (default: 900; cap: 604800)')
    intake = actions.add_parser('intake', help='Admit one explicit assignment from a trusted local provider event')
    intake.add_argument('--source', choices=('youtrack', 'github'), required=True)
    intake.add_argument('--source-project', required=True)
    intake.add_argument('--delivery-id', required=True)
    intake.add_argument('--payload-file', required=True, type=Path,
                        help='Exact bytes supplied by the already-authenticated local transport')
    intake.add_argument('--issue', required=True)
    intake.add_argument('--goal', required=True, help='Explicit authorized assignment; event text is never executed')
    actions.add_parser('inbox-status', help='Show inbox usage and conflict counts')
    compact = actions.add_parser('inbox-compact', help='Prune a bounded batch of handled event payloads')
    compact.add_argument('--limit', type=int, default=100)
    status = actions.add_parser('status')
    status.add_argument('--liveness', action='store_true')
    actions.add_parser('schedules', help='List durable scheduled issue runs')
    retry = actions.add_parser('retry-cleanup', help='Retry retained or failed post-writeback worktree cleanup')
    retry.add_argument('issue', nargs='?')
    actions.add_parser('tick')
    actions.add_parser('watch')
    actions.add_parser('resume', help='Resume the queue watcher, including schedules, after reboot')
    args = parser.parse_args()
    os.umask(0o077)
    project = args.repo.resolve(strict=True)
    if args.action not in ('status','schedules','retry-cleanup','cancel','inbox-status','inbox-compact') and args.writer is None:
        parser.error('Dispatch requires the project writer credential for merge writeback')
    reader = args.reader.absolute()
    writer = args.writer.absolute() if args.writer else None
    queue = managed_queue(project,reader,writer)
    if args.action in ('inbox-status', 'inbox-compact'):
        runtime = runpy.run_path(str(TOOLS/'diakonos-event-inbox.py'))
        inbox = runtime['EventInbox'](queue.database)
        result = inbox.usage() if args.action == 'inbox-status' else inbox.compact_handled(args.limit)
        print(json.dumps(result))
        return 0
    key = hashlib.sha256(os.fsencode(project)).hexdigest()[:16]
    service = f'diakonos-product-queue-{key}.service'
    scheduled = None
    if args.action == 'enqueue':
        queue.enqueue(args.issue,args.goal)
    intake_result = None
    if args.action == 'intake':
        event_runtime = runpy.run_path(str(TOOLS/'diakonos-event-inbox.py'))
        inbox = event_runtime['EventInbox'](queue.database)
        with closing(queue.connect()) as db:
            db.commit()
        payload = read_event_payload(args.payload_file, event_runtime['LEGACY_INPUT_LIMIT'])
        if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*-[0-9]+', args.issue):
            raise ValueError('Expected one explicit YouTrack issue ID')
        target_project = args.source_project if args.source == 'youtrack' else args.issue.rsplit('-', 1)[0]
        expected_source_project = (args.source_project if args.source == 'youtrack'
                                   else github_project_for_repo(project))
        tracker = runpy.run_path(str(TOOLS/'diakonos-product.py'))
        def issue_reader(target, issue_id):
            return tracker['YouTrack'](target, reader).issue(issue_id)
        dispatched = dispatch_approved_event(
            queue, inbox, source=args.source, source_project=args.source_project,
            expected_source_project=expected_source_project, delivery_id=args.delivery_id,
            payload=payload, target_project=target_project, issue=args.issue, goal=args.goal,
            issue_reader=issue_reader, eligible=tracker['can_close_automatically'])
        if dispatched['status'] == 'duplicate':
            intake_result = {'status': 'duplicate', 'result': json.loads(dispatched['result'])}
        elif dispatched['status'] == 'dispatched':
            intake_result = dispatched['result']
        else:
            intake_result = dispatched
    if args.action == 'intake':
        warning = intake_result.get('capacity_warning') if isinstance(intake_result, dict) else None
        if warning:
            print(f'Capacity warning: {warning}', file=sys.stderr)
    if args.action == 'schedule':
        if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*-[0-9]+', args.issue):
            raise ValueError('Expected a YouTrack issue ID')
        existing = queue.schedule_check(args.issue, args.goal, args.at, args.max_lateness)
        if existing is not None:
            scheduled = existing
        else:
            schedule_microseconds(args.at)
            verify_queue_watcher(service, project, reader, writer)
            tracker = runpy.run_path(str(TOOLS/'diakonos-product.py'))
            issue = tracker['YouTrack'](args.issue.rsplit('-', 1)[0], reader).issue(args.issue)
            if (issue.get('id', '').upper() != args.issue.upper() or issue.get('resolved')
                    or not tracker['can_close_automatically'](issue)):
                raise ValueError('Schedule requires an unresolved, approved Diakonos runtime issue')
            scheduled = queue.schedule(args.issue, args.goal, args.at, args.max_lateness)
    if args.action == 'cancel':
        scheduled = queue.cancel_schedule(args.issue)
    if args.action == 'reschedule':
        if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*-[0-9]+', args.issue):
            raise ValueError('Expected a YouTrack issue ID')
        queue.reschedule_check(args.issue)
        schedule_microseconds(args.at)
        validate_max_lateness(args.max_lateness)
        verify_queue_watcher(service, project, reader, writer)
        tracker = runpy.run_path(str(TOOLS/'diakonos-product.py'))
        issue = tracker['YouTrack'](args.issue.rsplit('-', 1)[0], reader).issue(args.issue)
        if (issue.get('id', '').upper() != args.issue.upper() or issue.get('resolved')
                or not tracker['can_close_automatically'](issue)):
            raise ValueError('Reschedule requires an unresolved, approved Diakonos runtime issue')
        scheduled = queue.reschedule(args.issue, args.at, args.max_lateness)
    if args.action == 'retry-cleanup':
        queue.retry_cleanup(args.issue)
    if args.action == 'watch' and args.build_id != build_id():
        raise ValueError('Queue watcher build ID is missing or stale')
    intake_job_queued = args.action == 'intake' and intake_needs_watcher(queue, intake_result)
    start_queue = (args.action in ('enqueue', 'resume', 'reschedule') or intake_job_queued or
                   args.action == 'schedule' and scheduled is not None and 'result' not in scheduled)
    if start_queue:
        if args.action in ('schedule', 'reschedule', 'resume'):
            queue_is_current = verify_queue_watcher(service, project, reader, writer)
        else:
            queue_is_current = service_state(service) in ('active', 'activating')
        if not queue_is_current:
            try:
                subprocess.run(['systemd-run','--user','--quiet','--collect','--unit',service,
                    '--property=Restart=on-failure','--property=RestartSec=5s',
                    sys.executable,'-I',str(Path(__file__).resolve()),'--build-id',build_id(), '--repo',str(project),
                    '--reader',str(reader),'--writer',str(writer),'watch'],check=True)
            except subprocess.CalledProcessError:
                if args.action in ('schedule', 'reschedule', 'resume'):
                    queue_is_current = verify_queue_watcher(service, project, reader, writer)
                else:
                    queue_is_current = service_state(service) in ('active', 'activating')
                if not queue_is_current:
                    raise
    if args.action == 'watch':
        while True:
            queue.tick()
            time.sleep(10)
    if args.action == 'tick':
        queue.tick()
    jobs = queue.status()
    if args.action == 'intake':
        print(json.dumps(intake_result))
        receipt = intake_result.get('result', intake_result)
        return {'conflict': 3, 'rejected': 4}.get(receipt['status'], 0)
    elif args.action == 'status' and args.liveness:
        for job in jobs:
            scope = job['scope']
            job['watcher'] = service_state(f'diakonos-product-issue-{key}-{scope}.service') if scope else None
        print(json.dumps({'queue': service_state(service), 'jobs': jobs}))
    elif args.action == 'schedule':
        print(json.dumps(scheduled))
    elif args.action in ('cancel', 'reschedule'):
        print(json.dumps(scheduled))
    elif args.action == 'schedules':
        rows = queue.schedule_status()
        for row in rows:
            row['at'] = datetime.fromtimestamp(row.pop('due_at') / 1_000_000, timezone.utc).isoformat()
        print(json.dumps(rows))
    else:
        print(json.dumps(jobs))

if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as error:
        sys.exit(f'Diakonos dispatch: {error}')
