#!/usr/bin/env python3
"""Share a project brief, parallel assignments, corrections and review requests."""
import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import subprocess
import sys
import time
import threading
import uuid


def project_context():
    def git(*args):
        return subprocess.check_output(['git', *args], text=True).rstrip('\n')

    root = Path(git('rev-parse', '--show-toplevel')).resolve()
    common = Path(git('rev-parse', '--path-format=absolute', '--git-common-dir')).resolve()
    if root.name in ('claude', 'codex'):
        scope = None
        if root.parent.name == '.worktrees':
            project = root.parent.parent
        elif root.parent.parent.name == 'issues' and root.parent.parent.parent.name == '.worktrees':
            scope = str(uuid.UUID(root.parent.name))
            if scope != root.parent.name:
                raise ValueError('Noncanonical issue worktree scope')
            project = root.parent.parent.parent.parent
        else:
            return root, 'coordinator', None
        expected = subprocess.check_output(['git', '-C', project, 'rev-parse', '--path-format=absolute',
                                            '--git-common-dir'], text=True).strip()
        if common != Path(expected).resolve():
            raise ValueError('Worktree belongs to another repository')
        return project, root.name, scope
    return root, 'coordinator', None


def migrate_bindings(db):
    db.execute("""CREATE TABLE IF NOT EXISTS binding (
        scope TEXT PRIMARY KEY, issue TEXT NOT NULL UNIQUE, cursor TEXT,
        scoped INTEGER NOT NULL CHECK(scoped IN (0,1)))""")
    if 'singleton' in {row[1] for row in db.execute('PRAGMA table_info(binding)')}:
        db.execute('ALTER TABLE binding RENAME TO legacy_binding')
        db.execute("""CREATE TABLE binding (
            scope TEXT PRIMARY KEY, issue TEXT NOT NULL UNIQUE, cursor TEXT,
            scoped INTEGER NOT NULL CHECK(scoped IN (0,1)))""")
        db.execute('INSERT INTO binding SELECT scope, issue, cursor, 0 FROM legacy_binding')
        db.execute('DROP TABLE legacy_binding')
    db.execute('CREATE UNIQUE INDEX IF NOT EXISTS legacy_binding_slot ON binding(scoped) WHERE scoped=0')



NOTE_LIMIT = 900


def issue_writer(db, scope):
    """The one agent whose branch may be published for this issue."""
    row = db.execute('SELECT role FROM writers WHERE scope=?', (scope,)).fetchone()
    return row[0] if row else 'codex'


def other(role):
    return 'claude' if role == 'codex' else 'codex'


def latest_turn(db, scope):
    return db.execute('SELECT turn,role,sha,note FROM turns WHERE scope=? ORDER BY turn DESC LIMIT 1',
                      (scope,)).fetchone()


def move_pointer(db, scope, role, turn):
    db.execute('INSERT INTO pointers VALUES (?,?,?) ON CONFLICT(scope,role) DO UPDATE SET turn=excluded.turn',
               (scope, role, turn))


def catch_up(db, scope, role):
    """A bounded snapshot of where the issue is now, or nothing when this agent is current."""
    latest = latest_turn(db, scope)
    row = db.execute('SELECT turn FROM pointers WHERE scope=? AND role=?', (scope, role)).fetchone()
    seen = row[0] if row else 0
    if latest is None or seen >= latest[0]:
        return None
    turn, author, sha, note = latest
    move_pointer(db, scope, role, turn)
    issue, = db.execute('SELECT issue FROM binding WHERE scope=?', (scope,)).fetchone()
    writer = issue_writer(db, scope)
    return (f'Issue {issue}: you last saw turn {seen}; it is now at turn {turn}. Writer: {writer}.\n'
            f'Note from {author} at commit {sha[:12]}: {note}\n'
            + ('' if writer == role else
               'To continue the work yourself, run diakonos-collab take. To only answer a question, do not.\n')
            + f'Read the code only where you need it, for example git diff --stat HEAD {sha[:12]}.')


def merge_hold(db, scope, project):
    """Release only when the reviewed commit reaches the original target branch."""
    row = db.execute('SELECT sha,attempt,target_ref FROM merge_holds WHERE scope=?', (scope,)).fetchone()
    if not row:
        return None
    sha, attempt, target = row
    # Older holds lack a target. Leave those to explicit release or interrupted-attempt recovery.
    if target and subprocess.run(['git', '-C', str(project), 'merge-base', '--is-ancestor', sha, target],
                                 capture_output=True).returncode == 0:
        db.execute('DELETE FROM merge_holds WHERE scope=? AND attempt=?', (scope, attempt))
        return None
    return sha, attempt


def take(db, scope, role, project):
    """Move the single writer to this agent and bring its branch to the previous writer's commit."""
    previous = issue_writer(db, scope)
    if previous == role:
        return f'{role} already writes this issue'
    if db.execute('SELECT 1 FROM working WHERE scope=? AND role=?', (scope, previous)).fetchone():
        raise ValueError(f'{previous} is still working; stop it or let it finish, then switch. '
                         f'If it was closed mid-turn, run from the project root: diakonos-collab release {scope} {previous}')
    if merge_hold(db, scope, project):
        raise ValueError('Approved work of this issue is being merged; switch after it finishes')
    base = project/'.worktrees'/'issues'/scope

    def git(agent, *args):
        result = subprocess.run(['git', '-C', str(base/agent), *args], text=True, capture_output=True)
        if result.returncode:
            raise ValueError(f'Git refused {args[0]} in the {agent} worktree')
        return result.stdout.strip()

    for agent in (previous, role):
        if git(agent, 'symbolic-ref', '--quiet', '--short', 'HEAD') != f'agent/issues/{scope}/{agent}':
            raise ValueError(f'The {agent} worktree is not on its issue branch')
        if git(agent, 'status', '--porcelain', '--untracked-files=normal'):
            raise ValueError(f'{agent} has uncommitted work; it must finish and commit before the switch')
    tip = git(previous, 'rev-parse', '--verify', 'HEAD^{commit}')
    start = git(role, 'rev-parse', '--verify', 'HEAD^{commit}')
    # Ignored files are not in status; refuse rather than overwrite one.
    git(role, 'merge', '--ff-only', '--no-overwrite-ignore', '--quiet', tip)
    db.execute('INSERT INTO writers VALUES (?,?) ON CONFLICT(scope) DO UPDATE SET role=excluded.role', (scope, role))
    # A switch is a turn too, so the previous writer learns about it on its next prompt.
    latest = latest_turn(db, scope)
    turn, note = (latest[0] + 1, latest[3].removeprefix(f'{previous} took over. ')) if latest else (1, 'No note yet.')
    db.execute('INSERT INTO turns VALUES (?,?,?,?,?)', (scope, turn, role, tip, f'{role} took over. {note}'))
    move_pointer(db, scope, role, turn)
    result = f'{role} now writes this issue from {tip}; {previous} reviews'
    if start != tip:
        db.execute('INSERT INTO handoffs VALUES (?,?,?,?,?,NULL)', (scope, turn, previous, start, tip))
        result += (f'. Before this can merge, check what {previous} wrote in {start[:12]}..{tip[:12]}, '
                   f'then run diakonos-collab accept {turn}')
    return result


def criteria(db, scope):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='revisions'").fetchone():
        return None
    row = db.execute("""SELECT r.activity FROM revisions r JOIN events e ON e.id=r.event
        WHERE e.scope=? ORDER BY e.id DESC LIMIT 1""", (scope,)).fetchone()
    return row and row[0]


def check_handoffs(db, scope, writer, sha, activity, project):
    """The final reviewer wrote these parts, so the writer must have accepted each of them unchanged."""
    for turn, tip, accepted in db.execute('SELECT turn,tip,accepted FROM handoffs WHERE scope=? AND author=?',
                                          (scope, other(writer))).fetchall():
        if accepted != activity:
            raise ValueError(f'{writer} must check the work inherited at turn {turn} first')
        if subprocess.run(['git', '-C', str(project), 'merge-base', '--is-ancestor', tip, sha],
                          capture_output=True).returncode:
            raise ValueError(f'The work inherited at turn {turn} was rewritten and needs a new check')


def native_transcript(role, session, project, scope=None):
    """Resolve an explicit native session and verify its recorded worktree."""
    expected = project/'.worktrees'/role if scope is None else project/'.worktrees'/'issues'/scope/role
    name = str(uuid.UUID(session))
    if role == 'codex':
        root = Path(os.environ.get('CODEX_HOME') or Path.home()/'.codex')/'sessions'
        pattern = 'rollout-*-'+name+'.jsonl'
    elif role == 'claude':
        root = Path(os.environ.get('CLAUDE_CONFIG_DIR') or Path.home()/'.claude')/'projects'
        pattern = name+'.jsonl'
    else:
        raise ValueError('Only the agent can attach its own native transcript')
    matches = list(root.rglob(pattern))
    if len(matches) != 1:
        raise ValueError('Native transcript missing or ambiguous')
    path = matches[0].resolve(strict=True)
    path.relative_to(root.resolve(strict=True))
    with path.open() as stream:
        for line in stream:
            row = json.loads(line)
            if role == 'codex' and row.get('type') == 'session_meta':
                meta = row['payload']
                if meta.get('id') == name and meta.get('cwd') == str(expected):
                    return path
                break
            if role == 'claude' and row.get('cwd'):
                if row.get('sessionId') == name and row['cwd'] == str(expected):
                    return path
                break
    raise ValueError('Native session does not belong to this project worktree')


def channel_session(path, event):
    # Persist only the native UUID from the hook; never store the payload.
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('CREATE TABLE IF NOT EXISTS active (singleton INTEGER PRIMARY KEY, session TEXT NOT NULL)')
        try:
            session = str(uuid.UUID(json.load(sys.stdin)['session_id']))
        except (KeyError,TypeError,ValueError):
            db.execute('DELETE FROM active')
            return
        if event == 'SessionEnd':
            db.execute('DELETE FROM active WHERE session=?', (session,))
        elif event in ('SessionStart','UserPromptSubmit'):
            db.execute('INSERT OR REPLACE INTO active VALUES (1,?)', (session,))


def channel_matches(path, session):
    if not path or not path.is_file():
        return False
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True)) as db:
        return db.execute('SELECT 1 FROM active WHERE singleton=1 AND session=?',(session,)).fetchone() is not None


def claude_channel(identity_file=None):
    """A local stdio MCP channel; Claude queues its notifications at turn boundaries."""
    project, role, lane = project_context()
    if role != 'claude':
        raise ValueError('Claude channel requires its managed worktree')
    lock = threading.Lock()
    done = threading.Event()
    def send(**fields):
        with lock:
            print(json.dumps({'jsonrpc': '2.0', **fields}), flush=True)
    def notify():
        seen = set()
        while not done.wait(1):
            key = hashlib.sha256(os.fsencode(project)).hexdigest()
            state = Path(os.environ.get('XDG_STATE_HOME') or Path.home()/'.local/state')
            path = state/'diakonos/collaboration'/key/'scopes.sqlite'
            if not path.is_file():
                continue
            try:
                with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True)) as db:
                    has_participants = db.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='participants'").fetchone()
                    linked = None
                    if has_participants:
                        linked = db.execute("""SELECT p.session FROM participants p JOIN binding b
                            ON b.scope=p.scope WHERE p.role='claude' AND (b.scope=? OR (? IS NULL AND b.scoped=0))""", (lane,lane)).fetchone()
                        if (lane is not None and not linked) or (linked and not channel_matches(identity_file,linked[0])):
                            continue
                    rows = db.execute("""SELECT b.scope,e.id FROM binding b JOIN events e ON e.scope=b.scope
                        WHERE (b.scope=? OR (? IS NULL AND b.scoped=0))
                        AND (e.kind IN ('correct','review-request','review-result')
                        OR (b.scoped=1 AND e.kind IN ('assignment','message'))) AND e.recipient IN ('all','claude')
                        AND NOT EXISTS (SELECT 1 FROM receipts r WHERE r.event=e.id AND r.recipient='claude')
                        ORDER BY e.id""", (lane,lane)).fetchall()
            except sqlite3.OperationalError:
                continue
            for scope,event in rows:
                delivery = (scope,event,linked)
                if delivery in seen:
                    continue
                send(method='notifications/claude/channel', params={'content':
                     f'Diakonos issue update. Run diakonos-collab pending {scope}, read event {event}, '
                     f'follow its review or criteria instructions and acknowledge with diakonos-collab ack {scope} {event}.'})
                seen.add(delivery)
    worker = None
    try:
        for line in sys.stdin:
            msg = json.loads(line)
            method = msg.get('method')
            if method == 'notifications/initialized' and worker is None:
                worker = threading.Thread(target=notify,daemon=True)
                worker.start()
            if 'id' not in msg:
                continue
            if method == 'initialize':
                result = {'protocolVersion': msg['params']['protocolVersion'],
                          'serverInfo': {'name':'diakonos','version':'1'},
                          'capabilities': {'experimental': {'claude/channel': {}}}}
            elif method == 'ping':
                result = {}
            else:
                send(id=msg['id'],error={'code':-32601,'message':'Unknown method'})
                continue
            send(id=msg['id'],result=result)
    finally:
        done.set()
        if worker:
            worker.join()


def youtrack_stdio():
    _, _, scope = project_context()
    name = '.diakonos-youtrack.sock' if scope is None else f'.diakonos-youtrack-{scope}.sock'
    endpoint = Path.home()/name
    for line in sys.stdin.buffer:
        msg = json.loads(line)
        if 'id' not in msg:
            continue
        try:
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(20)
                client.connect(str(endpoint))
                client.sendall(line)
                with client.makefile('rb') as response:
                    data = response.readline()
                    if not data:
                        raise OSError('YouTrack disconnected')
                    sys.stdout.buffer.write(data)
                    sys.stdout.buffer.flush()
        except OSError:
            print(json.dumps({'jsonrpc':'2.0','id':msg['id'],
                              'error':{'code':-32000,'message':'Project YouTrack connection is offline'}}),flush=True)


def main():
    if sys.argv[1:] == ['youtrack-mcp']:
        return youtrack_stdio()
    if sys.argv[1:2] == ['channel'] and len(sys.argv) in (2,3):
        return claude_channel(Path(sys.argv[2]) if len(sys.argv)==3 else None)
    if sys.argv[1:2] == ['channel-session'] and len(sys.argv)==4:
        return channel_session(Path(sys.argv[2]),sys.argv[3])
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    join = commands.add_parser('join', help='Link this native conversation to the project issue')
    join.add_argument('issue')
    unlink = commands.add_parser('unlink', help='Release a conversation binding before an explicit replacement')
    unlink.add_argument('issue')
    unlink.add_argument('role', choices=('claude','codex'))
    gate = commands.add_parser('review-gate', help='Check or request review of an exact READY commit')
    gate.add_argument('scope', type=uuid.UUID)
    gate.add_argument('author', choices=('claude','codex'))
    gate.add_argument('sha')
    gate.add_argument('--attempt', help='Hold the issue for this merge attempt when approved')
    verdict = commands.add_parser('verdict')
    verdict.add_argument('scope', type=uuid.UUID)
    verdict.add_argument('request', type=int)
    verdict.add_argument('decision', choices=('approve','reject'))
    verdict.add_argument('reason')
    start = commands.add_parser('brief')
    start.add_argument('goal')
    start.add_argument('--issue', help='Atomically create or reuse an issue-scoped assignment')
    for role in ('claude', 'codex'):
        start.add_argument('--'+role, required=True, help='Assignment for this agent')
    start.add_argument('--writer', choices=('claude','codex'), help='The agent that writes this issue first')
    commands.add_parser('catch-up', help='Show what changed on this issue since this agent last looked')
    commands.add_parser('take', help='Become the writer of this issue and continue from the other agent')
    accept = commands.add_parser('accept', help='Confirm you checked the work inherited at this turn')
    accept.add_argument('turn', type=int)
    commands.add_parser('check-writer', help='Fail unless this agent is the current writer of this issue')
    idle = commands.add_parser('idle', help='Mark an agent as not working on this issue')
    idle.add_argument('role', choices=('claude','codex'))
    release = commands.add_parser('release', help='Clear a merge hold or an agent that was closed mid-turn')
    release.add_argument('scope', type=uuid.UUID)
    release.add_argument('what', choices=('merge','claude','codex'))
    release.add_argument('--attempt', help='The exact merge attempt to release')
    note = commands.add_parser('note', help='End a turn that moved the issue: what is done and what is left')
    note.add_argument('text')
    for name in ('read', 'wait', 'message', 'correct', 'review', 'transcript', 'pending', 'ack', 'bind', 'cursor', 'ingest', 'conflict', 'retire-conflict'):
        sub = commands.add_parser(name)
        sub.add_argument('scope', type=uuid.UUID)
        if name in ('read', 'wait'):
            sub.add_argument('--after', type=int, default=0)
        if name == 'wait':
            sub.add_argument('--seconds', type=int, default=60, choices=range(1, 301), metavar='1..300')
        if name in ('message', 'review'):
            sub.add_argument('recipient', choices=['claude', 'codex', 'coordinator'])
        if name == 'review':
            sub.add_argument('--session', help='Attach this native session for on-demand reading')
        if name in ('bind','ingest'):
            sub.add_argument('issue')
        if name == 'bind':
            sub.add_argument('--scoped', action='store_true')
        if name in ('conflict', 'retire-conflict'):
            sub.add_argument('ready_sha')
        if name == 'conflict':
            sub.add_argument('sequence', type=int)
            sub.add_argument('main_sha')
        if name == 'pending':
            sub.add_argument('--exclude-conflict-ready')
        if name == 'ack':
            sub.add_argument('event', type=int)
        if name == 'transcript':
            sub.add_argument('event', type=int)
            sub.add_argument('--offset', type=int, default=0)
            sub.add_argument('--limit', type=int, default=50)
        if name in ('message', 'correct', 'review'):
            sub.add_argument('text')
    args = parser.parse_args()
    project, sender, lane = project_context()
    key = hashlib.sha256(os.fsencode(project)).hexdigest()
    os.umask(0o077)
    state = Path(os.environ.get('XDG_STATE_HOME') or Path.home()/'.local/state')
    directory = state/'diakonos/collaboration'/key
    directory.mkdir(mode=0o700, exist_ok=True, parents=True)
    with closing(sqlite3.connect(directory/'scopes.sqlite', timeout=10)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY, scope TEXT NOT NULL, sender TEXT NOT NULL,
            recipient TEXT NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL, sha TEXT)""")
        db.execute('CREATE INDEX IF NOT EXISTS by_scope ON events(scope,id)')
        db.execute("""CREATE TABLE IF NOT EXISTS transcripts (
            event INTEGER NOT NULL, line INTEGER NOT NULL, record TEXT NOT NULL, PRIMARY KEY(event,line))""")
        db.execute("""CREATE TABLE IF NOT EXISTS participants (
            scope TEXT NOT NULL, role TEXT NOT NULL, session TEXT NOT NULL,
            PRIMARY KEY(scope, role))""")
        db.execute("""CREATE TABLE IF NOT EXISTS conflict_notices (
            scope TEXT NOT NULL, ready_sha TEXT NOT NULL, sequence INTEGER NOT NULL,
            main_sha TEXT NOT NULL, event INTEGER NOT NULL UNIQUE,
            PRIMARY KEY(scope, ready_sha, sequence, main_sha))""")
        db.execute("CREATE TABLE IF NOT EXISTS retired_conflicts (event INTEGER PRIMARY KEY)")
        db.execute('CREATE TABLE IF NOT EXISTS writers (scope TEXT PRIMARY KEY, role TEXT NOT NULL)')
        db.execute("""CREATE TABLE IF NOT EXISTS turns (
            scope TEXT NOT NULL, turn INTEGER NOT NULL, role TEXT NOT NULL, sha TEXT NOT NULL,
            note TEXT NOT NULL, PRIMARY KEY(scope, turn))""")
        db.execute("""CREATE TABLE IF NOT EXISTS pointers (
            scope TEXT NOT NULL, role TEXT NOT NULL, turn INTEGER NOT NULL, PRIMARY KEY(scope, role))""")
        db.execute('CREATE TABLE IF NOT EXISTS working (scope TEXT NOT NULL, role TEXT NOT NULL, PRIMARY KEY(scope, role))')
        db.execute('CREATE TABLE IF NOT EXISTS merge_holds (scope TEXT PRIMARY KEY, sha TEXT NOT NULL, attempt TEXT NOT NULL)')
        db.execute("""CREATE TABLE IF NOT EXISTS handoffs (
            scope TEXT NOT NULL, turn INTEGER NOT NULL, author TEXT NOT NULL, start TEXT NOT NULL,
            tip TEXT NOT NULL, accepted TEXT, PRIMARY KEY(scope, turn))""")
        db.execute("BEGIN IMMEDIATE")
        migrate_bindings(db)
        if 'target_ref' not in {row[1] for row in db.execute('PRAGMA table_info(merge_holds)')}:
            db.execute('ALTER TABLE merge_holds ADD COLUMN target_ref TEXT')
        db.commit()
        if args.action in ('catch-up', 'take', 'note', 'accept', 'idle', 'check-writer'):
            if sender not in ('claude', 'codex') or lane is None:
                raise ValueError('Run this from an issue worktree')
            db.execute('BEGIN IMMEDIATE')
            if not db.execute('SELECT 1 FROM binding WHERE scope=? AND scoped=1', (lane,)).fetchone():
                raise ValueError('Unknown issue for this project')
            if args.action == 'take':
                print(take(db, lane, sender, project))
                return
            if args.action == 'check-writer':
                writer = issue_writer(db, lane)
                if writer != sender:
                    raise ValueError(f'{writer} writes this issue now; run diakonos-collab take before publishing')
                return
            if args.action == 'idle':
                if args.role != sender:
                    raise ValueError('An agent can only mark itself idle')
                db.execute('DELETE FROM working WHERE scope=? AND role=?', (lane, args.role))
                return
            if args.action == 'accept':
                activity = criteria(db, lane)
                if issue_writer(db, lane) != sender or activity is None:
                    raise ValueError('Only the current writer accepts inherited work, once the issue criteria are known')
                if not db.execute('UPDATE handoffs SET accepted=? WHERE scope=? AND turn=? AND author!=?',
                                  (activity, lane, args.turn, sender)).rowcount:
                    raise ValueError('No inherited work at that turn')
                print(f'Inherited work at turn {args.turn} accepted')
                return
            if args.action == 'catch-up':
                db.execute('INSERT OR IGNORE INTO working VALUES (?,?)', (lane, sender))
                notice = catch_up(db, lane, sender)
                if notice:
                    print(notice)
                return
            text = ' '.join(args.text.split())
            if not text or len(text.encode()) > NOTE_LIMIT:
                raise ValueError(f'A note is one to {NOTE_LIMIT} bytes; state what is done and what is left')
            if issue_writer(db, lane) != sender:
                raise ValueError('Only the current writer records a turn')
            sha = subprocess.check_output(['git', 'rev-parse', '--verify', 'HEAD^{commit}'], text=True).strip()
            latest = latest_turn(db, lane)
            turn = latest[0] + 1 if latest else 1
            db.execute('INSERT INTO turns VALUES (?,?,?,?,?)', (lane, turn, sender, sha, text))
            move_pointer(db, lane, sender, turn)
            print(f'Turn {turn} recorded')
            return
        if args.action == 'unlink':
            if sender != 'coordinator':
                raise ValueError('Unlink from the project root')
            db.execute('BEGIN IMMEDIATE')
            binding = db.execute('SELECT scope FROM binding WHERE issue=?',(args.issue,)).fetchone()
            if not binding:
                raise ValueError('Issue is not bound to this project')
            # Keep a vacant slot so notification delivery cannot fall back to a legacy route.
            changed = db.execute("UPDATE participants SET session='' WHERE scope=? AND role=? AND session!=''",
                                 (binding[0],args.role)).rowcount
            if changed:
                db.execute('''DELETE FROM receipts WHERE recipient=? AND event IN
                    (SELECT id FROM events WHERE scope=? AND kind='correct')''',(args.role,binding[0]))
            if changed and db.execute("SELECT 1 FROM sqlite_master WHERE name='review_requests'").fetchone():
                db.execute('''INSERT OR IGNORE INTO receipts SELECT r.event,e.recipient FROM review_requests r
                    JOIN events e ON e.id=r.event WHERE r.scope=?''',(binding[0],))
                db.execute('DELETE FROM review_requests WHERE scope=?',(binding[0],))
            return
        if args.action == 'join':
            if sender not in ('claude', 'codex'):
                raise ValueError('Join from the selected managed agent conversation')
            db.execute('BEGIN IMMEDIATE')
            binding = db.execute('SELECT scope,scoped FROM binding WHERE issue=?', (args.issue,)).fetchone()
            if not binding:
                raise ValueError('Issue is not bound to this project')
            if (binding[0] if binding[1] else None) != lane:
                raise ValueError('Issue belongs to another managed worktree')
            variable = 'CODEX_THREAD_ID' if sender == 'codex' else 'CLAUDE_CODE_SESSION_ID'
            session = os.environ.get(variable)
            if not session:
                raise ValueError('Current native conversation identity is unavailable')
            session = str(uuid.UUID(session))
            native_transcript(sender, session, project, lane)
            db.execute('INSERT OR IGNORE INTO participants VALUES (?,?,?)', (binding[0], sender, session))
            db.execute("UPDATE participants SET session=? WHERE scope=? AND role=? AND session=''",
                       (session,binding[0],sender))
            selected, = db.execute('SELECT session FROM participants WHERE scope=? AND role=?',
                                   (binding[0], sender)).fetchone()
            if selected != session:
                raise ValueError('Another conversation is already linked for this agent')
            print(f'{sender} linked to {args.issue}')
            return
        scope = str(uuid.uuid4() if args.action == 'brief' else args.scope)

        def add(recipient, kind, text, sha=None):
            if not text.strip():
                raise ValueError('Message cannot be empty')
            return db.execute('INSERT INTO events(scope,sender,recipient,kind,text,sha) VALUES(?,?,?,?,?,?)',
                       (scope,sender,recipient,kind,text,sha))

        if args.action == 'brief':
            if args.issue:
                db.execute('BEGIN IMMEDIATE')
                prior = db.execute('SELECT scope,scoped FROM binding WHERE issue=?',(args.issue,)).fetchone()
                if prior:
                    if not prior[1]:
                        raise ValueError('Issue already uses a legacy binding')
                    print(prior[0])
                    return
                db.execute('INSERT INTO binding VALUES (?,?,NULL,1)',(scope,args.issue))
                if args.writer:
                    db.execute('INSERT INTO writers VALUES (?,?)', (scope, args.writer))
            add('all','brief',args.goal)
            for role in ('claude','codex'):
                add(role,'assignment',getattr(args,role))
            db.commit()
            print(scope)
            return
        if args.action == 'retire-conflict':
            if sender != 'coordinator' or not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', args.ready_sha):
                raise ValueError('Retire a scoped conflict from the project root using an exact READY SHA')
            db.execute("INSERT OR IGNORE INTO retired_conflicts SELECT event FROM conflict_notices WHERE scope=? AND ready_sha=?",
                       (scope, args.ready_sha))
            return
        if args.action == 'conflict':
            if sender != 'coordinator':
                raise ValueError('Persist conflict notifications from the project root')
            if not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', args.ready_sha) or \
                    not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', args.main_sha) or args.sequence < 1:
                raise ValueError('Invalid READY conflict identity')
            binding = db.execute('SELECT scoped FROM binding WHERE scope=?', (scope,)).fetchone()
            if not binding or not binding[0]:
                raise ValueError('Conflict notifications require a scoped issue binding')
            db.execute('BEGIN IMMEDIATE')
            previous = db.execute('''SELECT event FROM conflict_notices
                WHERE scope=? AND ready_sha=? AND sequence=? AND main_sha=?''',
                (scope, args.ready_sha, args.sequence, args.main_sha)).fetchone()
            latest, = db.execute('SELECT MAX(event) FROM conflict_notices WHERE scope=?', (scope,)).fetchone()
            if previous and previous[0] == latest and not db.execute(
                    'SELECT 1 FROM retired_conflicts WHERE event=?', previous).fetchone():
                print(previous[0])
                return
            if previous:
                db.execute('INSERT OR IGNORE INTO retired_conflicts VALUES (?)', previous)
            text = (f'Diakonos could not integrate scoped READY commit {args.ready_sha} '
                    f'(sequence {args.sequence}) because it conflicts with main commit {args.main_sha}. '
                    f'In your own issue worktree, merge {args.main_sha}, resolve the conflicts, commit the '
                    'resolution, then run diakonos-ready with a one-line summary again. Do not edit the main worktree.')
            event = add(issue_writer(db, scope), 'message', text, args.ready_sha).lastrowid
            db.execute('''INSERT INTO conflict_notices VALUES (?,?,?,?,?)
                ON CONFLICT(scope,ready_sha,sequence,main_sha) DO UPDATE SET event=excluded.event''',
                       (scope, args.ready_sha, args.sequence, args.main_sha, event))
            db.commit()
            print(event)
            return
        if not db.execute('SELECT 1 FROM events WHERE scope=? LIMIT 1',(scope,)).fetchone():
            raise ValueError('Unknown scope for this project')
        bound = db.execute('SELECT scoped FROM binding WHERE scope=?', (scope,)).fetchone()
        if sender != 'coordinator' and lane != (scope if bound and bound[0] else None):
            raise ValueError('Issue belongs to another managed worktree')
        if args.action in ('bind','cursor','ingest'):
            if sender != 'coordinator':
                raise ValueError('Run issue synchronization from the project root')
            db.execute('BEGIN IMMEDIATE')
            db.execute("""CREATE TABLE IF NOT EXISTS revisions (activity TEXT NOT NULL, event INTEGER PRIMARY KEY)""")
            if any(row[1] == 'activity' and row[5] for row in db.execute('PRAGMA table_info(revisions)')):
                db.execute('ALTER TABLE revisions RENAME TO legacy_revisions')
                db.execute('CREATE TABLE revisions (activity TEXT NOT NULL, event INTEGER PRIMARY KEY)')
                db.execute('INSERT INTO revisions SELECT activity, event FROM legacy_revisions')
                db.execute('DROP TABLE legacy_revisions')
            db.execute("""CREATE TABLE IF NOT EXISTS receipts (event INTEGER NOT NULL, recipient TEXT NOT NULL,
                PRIMARY KEY(event,recipient))""")
            if args.action == 'bind':
                db.execute('INSERT OR IGNORE INTO binding VALUES (?,?,NULL,?)',(scope,args.issue,args.scoped))
            row = db.execute('SELECT scope,issue,cursor,scoped FROM binding WHERE scope=?',(scope,)).fetchone()
            if not row or getattr(args,'issue',row[1])!=row[1] or getattr(args,'scoped',row[3])!=row[3]:
                raise ValueError('Project already bound to another issue or scope, or binding missing')
            if args.action == 'cursor':
                participants = dict(db.execute('SELECT role,session FROM participants WHERE scope=?', (scope,)))
                print(json.dumps({'issue':row[1],'cursor':row[2], 'participants':participants, 'scoped':bool(row[3]),
                                  'writer':issue_writer(db, scope), 'criteria':criteria(db, scope),
                                  'turn':dict(zip(('turn','role','sha','note'), latest_turn(db, scope) or ())) or None,
                                  'hold':merge_hold(db, scope, project)}))
            if args.action == 'ingest':
                page=json.load(sys.stdin)
                if page['from'] != row[2] or not isinstance(page['afterCursor'],str):
                    raise ValueError('Issue cursor changed; read cursor again')
                for item in page['activities']:
                    activity=item['id']
                    value=item['added']
                    if not isinstance(activity,str) or not activity or not isinstance(value,(str,type(None))):
                        raise ValueError('Invalid issue description activity')
                    if db.execute('SELECT 1 FROM revisions r JOIN events e ON e.id=r.event WHERE r.activity=? AND e.scope=?',(activity,scope)).fetchone():
                        continue
                    event=add('all','correct',f'{row[1]} revision {activity}: {value or "(description cleared)"}')
                    db.execute('INSERT INTO revisions VALUES (?,?)',(activity,event.lastrowid))
                db.execute('UPDATE binding SET cursor=? WHERE scope=?',(page['afterCursor'],scope))
            return
        if args.action == 'release':
            if sender != 'coordinator':
                raise ValueError('Release from the project root')
            if args.what == 'merge':
                db.execute('DELETE FROM merge_holds WHERE scope=? AND attempt=?', (scope, args.attempt))
            else:
                db.execute('DELETE FROM working WHERE scope=? AND role=?', (scope, args.what))
            return
        if args.action in ('review-gate', 'verdict'):
            db.execute('BEGIN IMMEDIATE')
            enrolled = dict(db.execute('SELECT role,session FROM participants WHERE scope=?', (scope,)))
            if not all(enrolled.get(role) for role in ('codex','claude')):
                raise ValueError('Link both agent conversations to the issue before review')
            revision = db.execute("""SELECT r.activity FROM revisions r JOIN events e ON e.id=r.event
                WHERE e.scope=? ORDER BY e.id DESC LIMIT 1""", (scope,)).fetchone()
            if not revision:
                raise ValueError('Wait for issue criteria to synchronize')
            activity, = revision
            db.execute("""CREATE TABLE IF NOT EXISTS review_requests (
                event INTEGER PRIMARY KEY, scope TEXT NOT NULL, author TEXT NOT NULL, sha TEXT NOT NULL,
                activity TEXT NOT NULL, decision TEXT, UNIQUE(scope,author,sha,activity))""")
            if args.action == 'review-gate':
                if sender != 'coordinator':
                    raise ValueError('Check integration from the project root')
                author, sha = args.author, args.sha
            else:
                req = db.execute('SELECT author,sha,activity,decision FROM review_requests WHERE scope=? AND event=?',
                                 (scope,args.request)).fetchone()
                if not req or req[2] != activity:
                    raise ValueError('Review request missing or criteria changed')
                author, sha = req[:2]
            if bound and bound[0] and author != issue_writer(db, scope):
                raise ValueError('Only the current issue writer can be reviewed and merged')
            reviewer = other(author)
            branch = f'agent/issues/{scope}/{author}' if bound and bound[0] else f'agent/{author}'
            tip = subprocess.check_output(['git','rev-parse','--verify','refs/heads/'+branch+'^{commit}'],
                                          cwd=project,text=True).strip()
            if sha != tip:
                raise ValueError('Agent branch changed; publish READY for its current commit')
            if bound and bound[0]:
                check_handoffs(db, scope, author, sha, activity, project)
            if args.action == 'review-gate':
                row = db.execute('SELECT decision FROM review_requests WHERE scope=? AND author=? AND sha=? AND activity=?',
                                 (scope,author,sha,activity)).fetchone()
                if row is None:
                    parts = db.execute('SELECT tip FROM handoffs WHERE scope=? AND author=? ORDER BY turn',
                                       (scope, reviewer)).fetchall()
                    inherited = ('You wrote part of this. Review everything after it, including any change to your '
                                 'own lines: ' + ', '.join(f'git diff {part[:12]} {sha[:12]}' for part, in parts[-1:]) +
                                 '. ') if parts else ''
                    event = add(reviewer,'review-request',f'Review {sha} against issue revision {activity}. {inherited}'
                                f'Record diakonos-collab verdict {scope} REQUEST_ID approve|reject "reason".',sha)
                    db.execute('INSERT INTO review_requests VALUES (?,?,?,?,?,NULL)',
                               (event.lastrowid, scope, author, sha, activity))
                if row and row[0] == 'approve':
                    # Only a merging IDE names its attempt; a plain check never holds the issue.
                    held = merge_hold(db, scope, project)
                    if held and held[1] != args.attempt:
                        raise ValueError('Another merge attempt holds this issue')
                    if args.attempt and not held:
                        target = subprocess.check_output(['git', 'symbolic-ref', '--quiet', 'HEAD'],
                                                         cwd=project, text=True).strip()
                        if not target.startswith('refs/heads/'):
                            raise ValueError('Check out the integration branch before merging')
                        db.execute('INSERT INTO merge_holds (scope,sha,attempt,target_ref) VALUES (?,?,?,?)',
                                   (scope, sha, args.attempt, target))
                print(row[0] if row and row[0] else 'pending')
                return
            variable = 'CLAUDE_CODE_SESSION_ID' if reviewer == 'claude' else 'CODEX_THREAD_ID'
            if sender != reviewer or os.environ.get(variable) != enrolled[reviewer]:
                raise ValueError('Only the linked reviewer conversation may decide this request')
            unread = db.execute('''SELECT 1 FROM revisions r JOIN events e ON e.id=r.event
                WHERE e.scope=? AND NOT EXISTS(SELECT 1 FROM receipts a WHERE a.event=e.id AND a.recipient=?)
                LIMIT 1''',(scope,reviewer)).fetchone()
            if unread:
                raise ValueError('Read and acknowledge all issue criteria before recording a verdict')
            if req[3] == args.decision:
                return
            if req[3]:
                raise ValueError('A verdict was already recorded for this request')
            add(author,'review-result',f'Review {args.request} {args.decision}: {args.reason}',sha)
            db.execute('UPDATE review_requests SET decision=? WHERE event=?', (args.decision,args.request))
            db.execute('INSERT OR IGNORE INTO receipts VALUES (?,?)', (args.request,reviewer))
            return
        if args.action in ('pending', 'ack'):
            if sender not in ('codex', 'claude'):
                raise ValueError('Open the recipient agent worktree')
            db.execute("""CREATE TABLE IF NOT EXISTS receipts (
                event INTEGER NOT NULL, recipient TEXT NOT NULL,
                PRIMARY KEY(event, recipient))""")
            db.row_factory = sqlite3.Row
            kinds = "'correct','review-request','review-result'"
            if lane is not None:
                kinds += ",'assignment','message'"
            eligible = f"""FROM events e WHERE e.scope=? AND e.recipient IN ('all', ?)
                AND e.kind IN ({kinds})"""
            participant = db.execute('SELECT session FROM participants WHERE scope=? AND role=?',
                                     (scope, sender)).fetchone()
            variable = 'CODEX_THREAD_ID' if sender == 'codex' else 'CLAUDE_CODE_SESSION_ID'
            if participant and participant[0] != os.environ.get(variable):
                raise ValueError('Open the conversation linked to this issue')
            if args.action == 'ack':
                row = db.execute('SELECT id ' + eligible + ' AND e.id=?',
                                 (scope, sender, args.event)).fetchone()
                if row is None:
                    raise ValueError('Unknown correction for this recipient')
                db.execute('INSERT OR IGNORE INTO receipts VALUES (?,?)', (args.event, sender))
                if lane is not None:
                    # A delivered event starts a turn without a user prompt; its end clears this.
                    db.execute('INSERT OR IGNORE INTO working VALUES (?,?)', (lane, sender))
            else:
                rows = db.execute('SELECT id,text ' + eligible + """
                    AND NOT EXISTS (SELECT 1 FROM receipts r WHERE r.event=e.id AND r.recipient=?)
                    AND NOT EXISTS (SELECT 1 FROM retired_conflicts retired WHERE retired.event=e.id)
                    AND NOT EXISTS (
                        SELECT 1 FROM conflict_notices notice JOIN conflict_notices newer
                            ON newer.scope=notice.scope AND newer.event>notice.event
                        WHERE notice.event=e.id AND notice.scope=e.scope)
                    AND NOT EXISTS (SELECT 1 FROM conflict_notices notice
                        WHERE notice.event=e.id AND notice.scope=e.scope AND notice.ready_sha=?)
                    ORDER BY id""", (scope, sender, sender, args.exclude_conflict_ready))
                print(json.dumps([dict(row) for row in rows], ensure_ascii=False))
            return
        if args.action in ('read','wait'):
            until = time.monotonic() + getattr(args,'seconds',0)
            db.row_factory = sqlite3.Row
            while True:
                rows = db.execute("""SELECT id,sender,recipient,kind,text,sha,
                    EXISTS(SELECT 1 FROM transcripts t WHERE t.event=events.id) AS has_transcript FROM events
                    WHERE scope=? AND id>? AND (recipient IN ('all',?) OR sender=? OR ?='coordinator')
                    ORDER BY id""",(scope,args.after,sender,sender,sender)).fetchall()
                if rows or time.monotonic() >= until:
                    print(json.dumps([dict(row) for row in rows],ensure_ascii=False))
                    return
                time.sleep(.25)
        if args.action == 'transcript':
            if args.offset < 0 or args.limit < 1:
                raise ValueError('Use a nonnegative offset and positive page size')
            records = db.execute("""SELECT t.record FROM transcripts t JOIN events e ON e.id=t.event
                WHERE e.scope=? AND e.id=? AND (e.sender=? OR e.recipient=? OR ?='coordinator')
                AND t.line>=? ORDER BY t.line LIMIT ?""",
                (scope,args.event,sender,sender,sender,args.offset,args.limit))
            for row in records:
                print(row[0])
            return
        sha = None
        attachment = None
        if args.action == 'review':
            sha = subprocess.check_output(['git','rev-parse','--verify','HEAD^{commit}'], text=True).strip()
            session = args.session or os.environ.get({'claude':'CLAUDE_CODE_SESSION_ID',
                                                       'codex':'CODEX_THREAD_ID'}.get(sender,''))
            if session:
                attachment = native_transcript(sender, session, project, lane)
        event = add(getattr(args,'recipient','all'),args.action,args.text,sha).lastrowid
        if attachment:
            # Publish a stable conversation snapshot atomically with the review. Later
            # turns, agent-internal state and other sessions never enter this attachment.
            with attachment.open() as stream:
                number = 0
                for raw in stream:
                    if not raw.endswith('\n'):
                        break
                    row = json.loads(raw)
                    if sender == 'codex':
                        payload = row.get('payload', {})
                        if row.get('type') != 'response_item' or payload.get('type') not in (
                                'message','function_call','function_call_output','custom_tool_call','custom_tool_call_output'):
                            continue
                        if payload.get('type') == 'message' and payload.get('role') not in ('user','assistant'):
                            continue
                        record = payload
                    else:
                        if row.get('type') not in ('user','assistant') or row.get('sessionId') != str(session):
                            continue
                        message = row.get('message', {})
                        content = message.get('content')
                        if isinstance(content, list):
                            content = [part for part in content if part.get('type') in ('text','tool_use','tool_result')]
                        record = {'role':row['type'], 'content':content}
                    db.execute('INSERT INTO transcripts VALUES (?,?,?)',
                               (event,number,json.dumps(record,ensure_ascii=False)))
                    number += 1


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
        sys.exit(f'Diakonos collaboration: {exc}')
