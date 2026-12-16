#!/usr/bin/env python3
"""Synchronize one enrolled pilot issue from the local YouTrack server into the guest log."""
import argparse
import contextlib
import fcntl
import hashlib
import os
import re
import json
from pathlib import Path
import runpy
import socket
import socketserver
import subprocess
import threading
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid


class LocalOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise ValueError('Unexpected redirect from local YouTrack')


def local_binding(project, scope):
    return json.loads(subprocess.check_output([str(Path.home()/'.local/bin/diakonos-collab'),
        '--channel', 'dev', '--project', str(project), 'cursor', str(scope)], text=True, timeout=45))


def sync(project, scope, credential):
    command = [str(Path.home()/'.local/bin/diakonos-collab'), '--channel', 'dev',
               '--project', str(project)]
    def collab(action, *args, data=None):
        return subprocess.check_output([*command, action, str(scope), *args], text=True,
                                       input=json.dumps(data) if data is not None else None, timeout=45)
    state = json.loads(collab('cursor'))
    if not isinstance(state, dict) or not isinstance(state.get('issue'), str) or 'cursor' not in state:
        raise ValueError('Local YouTrack cursor is malformed')
    issue = state['issue']
    cursor = state['cursor']
    def activities(params):
        url = ('http://127.0.0.1:18181/api/issues/' + urllib.parse.quote(issue, safe='') +
               '/activitiesPage?' + urllib.parse.urlencode(params))
        if credential.is_symlink() or credential.stat().st_mode & 0o077:
            raise ValueError('YouTrack reader credential must be a private file')
        request = urllib.request.Request(url, headers={'Accept':'application/json',
            'Authorization':'Bearer ' + credential.read_text().strip()})
        with urllib.request.build_opener(urllib.request.ProxyHandler({}), LocalOnly()).open(request,timeout=10) as response:
            return json.load(response)
    # The description an issue was created with has no DescriptionCategory activity. Until some
    # revision is known, record it under the creation activity, read as it was before the first edit.
    initial = None
    if 'criteria' in state and state['criteria'] is None:
        created = activities({'categories':'IssueCreatedCategory', 'fields':'activities(id)', 'reverse':'false'})
        edits = activities({'categories':'DescriptionCategory', 'fields':'activities(removed)', 'reverse':'false'})
        if not isinstance(created, dict) or not isinstance(edits, dict) or \
                not isinstance(created.get('activities'), list) or not isinstance(edits.get('activities'), list) or \
                len(created['activities']) != 1 or not isinstance(created['activities'][0], dict):
            raise ValueError('YouTrack creation activity is malformed')
        if edits['activities']:
            text = edits['activities'][0].get('removed') if isinstance(edits['activities'][0], dict) else 0
        else:
            url = 'http://127.0.0.1:18181/api/issues/' + urllib.parse.quote(issue, safe='') + '?fields=description'
            request = urllib.request.Request(url, headers={'Accept':'application/json',
                'Authorization':'Bearer ' + credential.read_text().strip()})
            with urllib.request.build_opener(urllib.request.ProxyHandler({}), LocalOnly()).open(request,timeout=10) as response:
                issue_fields = json.load(response)
            text = issue_fields.get('description') if isinstance(issue_fields, dict) else 0
        if not isinstance(text, (str, type(None))):
            raise ValueError('YouTrack creation description is malformed')
        initial = {'id': created['activities'][0].get('id'), 'added': text}
    while True:
        params = {'categories':'DescriptionCategory', 'fields':'afterCursor,hasAfter,activities(id,added)',
                  'reverse':'false'}
        if cursor is not None:
            params['cursor'] = cursor
        page = activities(params)
        if (not isinstance(page, dict) or not isinstance(page.get('hasAfter'), bool) or
                (page['hasAfter'] and not isinstance(page.get('afterCursor'), str))):
            raise ValueError('YouTrack activity page is malformed')
        if page['hasAfter'] and page['afterCursor'] == cursor:
            raise ValueError('YouTrack returned a stalled cursor')
        page['from'] = cursor
        if initial is not None:
            if not isinstance(page.get('activities'), list):
                raise ValueError('YouTrack activity page is malformed')
            page['activities'] = [initial, *page['activities']]
            initial = None
        collab('ingest', issue, data=page)
        if not page['hasAfter']:
            return state.get('participants', {}).get('codex')
        cursor = page['afterCursor']


def notification_binding(project, scope, credential, watch):
    try:
        sync(project, scope, credential)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        if not watch:
            raise
        print(f'YouTrack sync deferred: {exc}', flush=True)
    return local_binding(project, scope)


def enqueue_conflict(project, scope, ready_sha, sequence, main_sha):
    project = Path(project).resolve(strict=True)
    scope = str(uuid.UUID(str(scope)))
    if not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', ready_sha) or \
            not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', main_sha) or \
            type(sequence) is not int or sequence < 1:
        raise ValueError('Invalid READY conflict identity')
    output = subprocess.check_output([
        str(Path.home()/'.local/bin/diakonos-collab'), '--channel', 'dev', '--project', str(project),
        'conflict', scope, ready_sha, str(sequence), main_sha,
    ], cwd=project, text=True, timeout=60).strip()
    if not output.isdecimal() or int(output) < 1:
        raise ValueError('Conflict event was not persisted')
    return int(output)


@contextlib.contextmanager
def mcp_bridge(project, issue, credential, scope=None):
    tools = Path.home()/'.local/lib/diakonos/dev/bin'
    ctl = runpy.run_path(str(tools/'diakonos-env.py'))
    path,key = ctl['project_key'](project)
    if ctl['status'](ctl['config'](),path)['state'] not in ('running','stopped'):
        raise ValueError('YouTrack requires an enrolled project')
    home = ctl['guest_storage'](key)
    socket_name = '.diakonos-youtrack.sock' if scope is None else f'.diakonos-youtrack-{uuid.UUID(str(scope))}.sock'
    endpoint = home/socket_name
    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            self.connection.settimeout(15)
            msg = {}
            try:
                data = self.rfile.readline(65537)
                if len(data)>65536:
                    raise ValueError()
                msg = json.loads(data)
                method = msg.get('method')
                if method == 'tools/call':
                    params = msg['params']
                    if params['name']!='get_issue' or params['arguments']['issueId']!=issue:
                        raise ValueError()
                elif method not in ('initialize','ping','tools/list'):
                    raise ValueError()
                request = urllib.request.Request('http://127.0.0.1:18181/mcp?tools=get_issue',
                    data=data,headers={'Accept':'application/json, text/event-stream','Content-Type':'application/json',
                    'Authorization':'Bearer '+credential.read_text().strip()})
                with urllib.request.build_opener(urllib.request.ProxyHandler({}),LocalOnly()).open(request,timeout=12) as r:
                    reply = json.load(r)
            except (ValueError,KeyError,TypeError,AttributeError,OSError):
                reply = {'jsonrpc':'2.0','id':msg.get('id') if isinstance(msg,dict) else None,
                         'error':{'code':-32000,'message':'Issue unavailable for this project'}}
            self.wfile.write(json.dumps(reply).encode()+b'\n')
    # One host broker owns this project socket. Keep the lock outside the guest home.
    lock = Path.home()/'.cache/Diakonos/agents/dev'/key/(socket_name + '.lock')
    lock.parent.mkdir(parents=True,exist_ok=True)
    with lock.open('a') as held:
        fcntl.flock(held,fcntl.LOCK_EX|fcntl.LOCK_NB)
        if endpoint.is_socket() and not endpoint.is_symlink():
            endpoint.unlink()
        directory_fd = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        old_mask = os.umask(0o177)
        try:
            # sockaddr_un cannot hold the full host home plus a scope UUID.
            address = f'/proc/self/fd/{directory_fd}/{socket_name}'
            server = socketserver.UnixStreamServer(address, Handler)
        finally:
            os.umask(old_mask)
            os.close(directory_fd)
        with server:
            thread = threading.Thread(target=server.serve_forever,daemon=True)
            thread.start()
            try:
                yield
            finally:
                server.shutdown()
                thread.join()
                endpoint.unlink(missing_ok=True)


def scoped_guest_git(project):
    controller = Path(__file__).with_name('diakonos-env.py')
    return [sys.executable, '-I', str(controller), 'exec', str(project),
            '--cwd', str(project), '--', '/usr/bin/env', 'GIT_NO_LAZY_FETCH=1',
            '/usr/bin/git', '--no-replace-objects', '-c', 'log.showSignature=false']


def scoped_merge_present(project, scope):
    try:
        receipt = json.loads(review_policy(project, scope).with_name('merge.json').read_text())
        reviewed, merge = receipt.get('sha'), receipt.get('merge')
        if receipt.get('scope') != str(scope) or not all(
                isinstance(value, str) and re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', value)
                for value in (reviewed, merge)):
            return False
        git = scoped_guest_git(project)
        parents = subprocess.check_output([*git, 'show', '-s', '--format=%P', merge],
                                          text=True, stderr=subprocess.DEVNULL, timeout=5).split()
        if len(parents) != 2 or parents[1] != reviewed:
            return False
        present = subprocess.run([*git, 'merge-base', '--is-ancestor', merge, 'HEAD'],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5).returncode == 0
        return reviewed if present else None
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
        return False


def notify_codex(project, scope, thread, delivered, scoped=False, bootstrap_issue=None):
    from websockets.sync.client import unix_connect
    tools = Path.home()/'.local/lib/diakonos/dev/bin'
    ctl = runpy.run_path(str(tools/'diakonos-agent.py'))
    identity_args = (scope,) if scoped else ()
    root, unit, directory = ctl['identity'](project, 'dev', 'codex', *identity_args)
    worktree = root/'.worktrees'/'issues'/str(scope)/'codex' if scoped else root/'.worktrees/codex'
    if not ctl['active'](unit):
        return
    launch = json.loads((directory/'codex-launch.json').read_text())
    if launch.get('explicit_stop') or launch.get('air_session') != 'air-app-server:'+str(worktree):
        return
    route = [sys.executable,'-I',str(tools/'diakonos-env.py'),'exec',str(root),'--cwd',str(worktree),'--',
             '/usr/bin/python3','-I','-c']
    ids_pending = set()
    pending_args = []
    if bootstrap_issue is None:
        reviewed = scoped_merge_present(root, scope) if scoped else None
        if reviewed:
            try:
                subprocess.run([str(Path.home()/'.local/bin/diakonos-collab'), '--channel', 'dev',
                                '--project', str(root), 'retire-conflict', str(scope), reviewed],
                               cwd=root, check=True, timeout=30)
            except (OSError, subprocess.SubprocessError) as error:
                print(f'Conflict retirement deferred: {type(error).__name__}', flush=True)
                pending_args = ['--exclude-conflict-ready', reviewed]
        read_pending = [*route[:-3], '/usr/bin/env', 'CODEX_THREAD_ID='+str(thread), *route[-3:]]
        pending = json.loads(subprocess.check_output([*read_pending,(tools/'diakonos-collab.py').read_text(),
                                                      'pending',str(scope),*pending_args],timeout=30))
        ids_pending = {e['id'] for e in pending}
        delivered.intersection_update(ids_pending)
        if ids_pending.issubset(delivered):
            return
    elif 'join' in delivered:
        return
    adapter = runpy.run_path(str(tools/'air/codex'))
    endpoint = '/tmp/diakonos-air-'+directory.name+'-dev.sock'
    local, child = socket.socketpair()
    with local, child, subprocess.Popen([*route,adapter['GUEST_RELAY'],endpoint],stdin=child,stdout=child) as proc:
        child.close()
        try:
            with unix_connect(sock=local,open_timeout=10) as ws:
                def rpc(i,method,params):
                    ws.send(json.dumps({'id':i,'method':method,'params':params}))
                    while True:
                        response = json.loads(ws.recv(timeout=20))
                        if response.get('id') == i:
                            if 'error' in response:
                                raise ValueError(f'Codex refused {method}: {response["error"]["code"]}')
                            return response['result']
                rpc(1,'initialize',{'clientInfo':{'name':'diakonos','version':'1','title':'Diakonos'}})
                ws.send('{"method":"initialized"}')
                if bootstrap_issue is not None:
                    listed = rpc(5,'thread/list',{'cwd':str(worktree),'limit':2})
                    matches = [item for item in listed['data'] if Path(item['cwd']).resolve() == worktree]
                    if len(matches) > 1 or listed.get('nextCursor'):
                        raise ValueError('More than one conversation could own the issue')
                    if matches:
                        candidate = matches[0]
                        if candidate['status']['type'] not in ('idle','notLoaded'):
                            return
                        selected = rpc(6,'thread/resume',{'threadId':candidate['id'],'cwd':str(worktree),
                            'approvalPolicy':'never','sandbox':'danger-full-access'})['thread']
                    else:
                        selected = rpc(7,'thread/start',{'cwd':str(worktree),'ephemeral':False,
                            'approvalPolicy':'never','sandbox':'danger-full-access'})['thread']
                    if Path(selected['cwd']).resolve() != worktree or selected['status']['type'] != 'idle':
                        return
                    notice = (f'Join the assigned issue by running diakonos-collab join {bootstrap_issue}. '
                              f'Then read diakonos-collab pending {scope} and acknowledge each event after reading.')
                    turn = rpc(8,'turn/start',{'threadId':selected['id'],'approvalPolicy':'never',
                        'sandboxPolicy':{'type':'dangerFullAccess'},'input':[{'type':'text','text':notice}]})
                    delivered.add('join')
                    return turn['turn']['id']
                def ready(result):
                    t = result['thread']
                    if t['id']!=str(thread) or Path(t['cwd']).resolve()!=worktree:
                        raise ValueError('Codex thread belongs to another worktree')
                    return t['status']['type']
                state = ready(rpc(2,'thread/read',{'threadId':str(thread),'includeTurns':False}))
                if state not in ('idle','notLoaded'):
                    return
                if ready(rpc(3,'thread/resume',{'threadId':str(thread),'cwd':str(worktree),
                        'approvalPolicy':'never','sandbox':'danger-full-access'}))!='idle':
                    return
                ids = ', '.join(str(e['id']) for e in pending)
                pending_command = ' '.join(['diakonos-collab', 'pending', str(scope), *pending_args])
                notice = (f'Diakonos issue update for events {ids}. Run {pending_command}, '
                          f'follow each event’s instructions in order, then run diakonos-collab ack {scope} EVENT_ID '
                          'for each.')
                turn = rpc(4,'turn/start',{'threadId':str(thread),'approvalPolicy':'never',
                    'sandboxPolicy':{'type':'dangerFullAccess'},'input':[{'type':'text','text':notice}]})
                delivered.update(ids_pending)
                return turn['turn']['id']
        finally:
            proc.terminate()


def review_policy(project, scope=None):
    key = hashlib.sha256(os.fsencode(project.resolve())).hexdigest()[:16]
    directory = Path.home()/'.local/state/diakonos/review/dev'/key
    return directory/'policy.json' if scope is None else directory/'issues'/str(uuid.UUID(str(scope)))/'policy.json'


def checked_out_branch(project):
    return subprocess.check_output(['git','-C',str(project),'symbolic-ref','--quiet','--short','HEAD'],
                                   text=True, timeout=10).strip()


def enable_review(project, scope, credential, scoped=False):
    policy = review_policy(project, scope) if scoped else review_policy(project)
    policy.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    record = {'project':str(project.resolve()), 'scope':str(scope), 'credential':str(credential.resolve())}
    if scoped:
        record['branch'] = checked_out_branch(project)
    if policy.exists():
        if json.loads(policy.read_text()) != record:
            raise ValueError('Project review is bound to a different scope or reader')
        return
    import tempfile
    with tempfile.NamedTemporaryFile(dir=policy.parent, mode='w', delete=False) as out:
        json.dump(record,out)
        out.flush()
        os.fsync(out.fileno())
    temp = Path(out.name)
    try:
        os.link(temp,policy)
    finally:
        temp.unlink()


def process_start(pid):
    try:
        return Path(f'/proc/{int(pid)}/stat').read_text().rsplit(')', 1)[1].split()[19]
    except FileNotFoundError:
        return None


def merge_attempt(attempt, pid):
    """Name one merge attempt together with the exact IDE process that owns it."""
    boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    return f'{boot}:{int(pid)}:{process_start(pid)}:{uuid.UUID(attempt)}'


def attempt_ended(held, token):
    """One IDE serializes its own attempts; another IDE's attempt ends only with its process."""
    owner, mine = held.split(':')[:3], token.split(':')[:3]
    return owner == mine or owner[0] != mine[0] or process_start(owner[1]) != owner[2]


def release_merge(project, scope, token):
    subprocess.run([str(Path.home()/'.local/bin/diakonos-collab'), '--channel', 'dev', '--project', str(project),
                    'release', str(scope), 'merge', '--attempt', token], cwd=project, check=True, timeout=30)


def check_review(project, author, sha, scope=None, attempt=None, pid=None):
    policy = review_policy(project, scope) if scope is not None else review_policy(project)
    record = json.loads(policy.read_text())
    if record['project'] != str(project.resolve()):
        raise ValueError('Review project mismatch')
    recorded_scope = uuid.UUID(record['scope'])
    if scope is not None:
        binding = local_binding(project, recorded_scope)
        if author != binding.get('writer', 'codex'):
            raise ValueError('Only the issue author can submit scoped work')
        if recorded_scope != uuid.UUID(str(scope)):
            raise ValueError('Review scope mismatch')
        if not record.get('branch') or checked_out_branch(project) != record['branch']:
            raise ValueError('Review target branch changed')
    hold = []
    if scope is not None and attempt is not None:
        token = merge_attempt(attempt, pid)
        if binding.get('hold'):
            held_sha, held = binding['hold']
            # Order matters: only a live owner can create an intent, so look for one after proving it ended.
            if attempt_ended(held, token):
                if policy.with_name('approved-' + held_sha).exists():
                    # Its Git merge was submitted to the guest and can outlive the IDE that asked for it.
                    raise ValueError(f'An interrupted merge may still land. Once no Git runs, use diakonos-collab '
                                     f'release {recorded_scope} merge --attempt {held}')
                release_merge(project, recorded_scope, held)
        hold = ['--attempt', token]
    scope = recorded_scope
    # Refresh at the merge decision as well as during background delivery.
    sync(project,scope,Path(record['credential']))
    result = subprocess.check_output([str(Path.home()/'.local/bin/diakonos-collab'),
        '--channel','dev','--project',str(project),'review-gate',str(scope),author,sha,*hold],
        timeout=45,text=True).strip()
    if result != 'approve':
        raise ValueError('Review rejected' if result == 'reject' else 'Awaiting cross-review')


if __name__ == '__main__':
    if sys.argv[1:2] == ['check-review'] and len(sys.argv) in (5,6,8):
        try:
            check_review(Path(sys.argv[2]), *sys.argv[3:])
        except (ValueError,OSError,KeyError,subprocess.SubprocessError) as error:
            sys.exit(str(error) if isinstance(error,ValueError) else 'Review service unavailable')
        sys.exit(0)
    if sys.argv[1:2] == ['release-merge'] and len(sys.argv) == 6:
        release_merge(Path(sys.argv[2]), sys.argv[3], merge_attempt(*sys.argv[4:]))
        sys.exit(0)
    if sys.argv[1:2] == ['enqueue-conflict']:
        parser = argparse.ArgumentParser(description='Persist a scoped READY conflict for its Codex watcher')
        parser.add_argument('project', type=Path)
        parser.add_argument('scope', type=uuid.UUID)
        parser.add_argument('ready_sha')
        parser.add_argument('sequence', type=int)
        parser.add_argument('main_sha')
        options = parser.parse_args(sys.argv[2:])
        try:
            print(enqueue_conflict(options.project, options.scope, options.ready_sha,
                                   options.sequence, options.main_sha))
        except (ValueError,OSError,subprocess.SubprocessError) as error:
            sys.exit(str(error) if isinstance(error,ValueError) else 'Conflict notification unavailable')
        sys.exit(0)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('project',type=Path)
    parser.add_argument('scope',type=uuid.UUID)
    parser.add_argument('--credential',type=Path,required=True)
    parser.add_argument('--codex-thread',type=uuid.UUID)
    parser.add_argument('--watch',action='store_true')
    parser.add_argument('--require-review',action='store_true',help='Require current cross-review before merging READY')
    args = parser.parse_args()
    if args.credential.is_symlink() or args.credential.stat().st_mode & 0o077:
        parser.error('YouTrack reader credential must be private')
    binding = local_binding(args.project, args.scope)
    scoped = binding.get('scoped', False)
    socket_scope = args.scope if scoped else None
    if scoped and args.codex_thread is not None:
        parser.error('Scoped issues use only the bound conversation')
    bridge = mcp_bridge(args.project,binding['issue'],args.credential,socket_scope) if args.watch else contextlib.nullcontext()
    if args.require_review:
        enable_review(args.project,args.scope,args.credential,scoped)
    from websockets.exceptions import WebSocketException

    delivered = set()
    previous_thread = None
    with bridge:
        while True:
            try:
                current_binding = notification_binding(args.project, args.scope, args.credential, args.watch)
                bound = current_binding.get('participants', {}).get('codex')
                thread = args.codex_thread if bound is None else bound
                if thread != previous_thread:
                    delivered.clear()
                    previous_thread = thread
                if thread:
                    notify_codex(args.project,args.scope,thread,delivered,scoped)
                elif scoped and bound is None and re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*-[0-9]+', binding['issue']):
                    notify_codex(args.project,args.scope,None,delivered,True,binding['issue'])
            except (OSError, ValueError, KeyError, subprocess.SubprocessError, WebSocketException) as exc:
                if not args.watch:
                    raise SystemExit(str(exc)) from None
                print(f'Codex notification deferred: {exc}', flush=True)
            if not args.watch:
                break
            time.sleep(5)
