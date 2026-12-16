import contextlib
import http.server
import json
from pathlib import Path
import runpy
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch


RUNTIME = Path(__file__).resolve().parents[1] / 'src/runtime' / 'diakonos-product.py'
api = runpy.run_path(str(RUNTIME))


class ProductBrokerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.fixture = Path(self.tmp.name) / 'fixture.json'
        self.fixture.write_text(json.dumps({'issues': {'DEMO-1': {'version': 4, 'backlog': [
            {'id': 'A', 'title': 'Existing', 'history': [{'action': 'created'}]},
            {'id': 'B', 'title': 'Old', 'history': [{'action': 'created', 'note': 'retain'}]}] }}, 'journal': []}))

    def tearDown(self):
        self.tmp.cleanup()

    def test_routine_apply_is_idempotent_and_versioned(self):
        changes = {'item': {'id': 'C', 'title': 'New'}}
        planned = api['plan'](self.fixture, 'DEMO-1', 'append', changes)
        self.assertEqual(planned['authorization'], 'routine')
        with self.assertRaisesRegex(api['BrokerError'], 'requires routine'):
            api['apply'](self.fixture, planned)
        first = api['apply'](self.fixture, planned, 'routine')
        again = api['apply'](self.fixture, planned, 'routine')
        self.assertEqual(first, again)
        state = api['read_fixture'](self.fixture)
        self.assertEqual(state['issues']['DEMO-1']['version'], 5)
        self.assertEqual(len(state['journal']), 1)

    def test_merge_writeback_is_not_a_cli_operation(self):
        changes = {'reviewed_sha': 'a' * 40, 'merge_sha': 'b' * 40}
        with self.assertRaisesRegex(api['BrokerError'], 'internal to the dispatch queue'):
            api['plan'](self.fixture, 'DEMO-1', 'merge-writeback', {'id': 'A', 'commit': 'b' * 40})
        client = Mock(project='DEMO')
        client.issue.return_value = {'id': 'DEMO-1', 'version': 4, 'description': ''}
        with self.assertRaisesRegex(api['BrokerError'], 'internal to the dispatch queue'):
            api['plan'](None, 'DEMO-1', 'merge-writeback', changes, None, client)
        body = {'issue': 'DEMO-1', 'expected_version': 4, 'operation': 'merge-writeback', 'changes': changes}
        forged = {**body, 'plan_id': api['digest'](body), 'authorization': 'routine', 'backend': 'youtrack'}
        with patch.object(Path, 'home', return_value=Path(self.tmp.name)), \
                self.assertRaisesRegex(api['BrokerError'], 'internal to the dispatch queue'):
            api['apply'](None, forged, 'routine', client=client)
        client.add_comment_once.assert_not_called()

    def test_malformed_youtrack_issue_payload_fails_as_a_broker_error(self):
        credential = Path(self.tmp.name) / 'token'
        credential.write_text('token\n')
        credential.chmod(0o600)
        client = api['YouTrack']('DEMO', credential)
        with patch.object(client, 'request', return_value={'id': '0-1', 'project': {'shortName': 'DEMO'}}):
            with self.assertRaisesRegex(api['BrokerError'], 'malformed'):
                client.issue('DEMO-1')

    def test_verified_closure_requires_runtime_issue_and_exact_writeback(self):
        class Client:
            project = 'DEMO'
            def __init__(self, description, comments):
                self.description = description
                self.comment_rows = comments
                self.closed = []
            def issue(self, issue_id):
                return {'id': issue_id, 'description': self.description, 'resolved': False}
            def comments(self, issue):
                return self.comment_rows
            def set_resolved(self, issue):
                self.closed.append(issue['id'])
                return {'issue': issue['id'], 'status': 'applied'}

        issue_id, reviewed, merge = 'DEMO-9', 'a' * 40, 'b' * 40
        marker = api['writeback_marker'](issue_id, reviewed, merge)
        description = 'Runtime assignment\n\nDiakonos kind: issue\ndiakonos-operation:' + 'c' * 64
        with patch.dict(api, project_lock=lambda project: contextlib.nullcontext()):
            client = Client(description, [{'text': marker + '\nMerged'}])
            self.assertEqual(api['close_verified_issue'](client, issue_id, reviewed, merge)['status'], 'applied')
            self.assertEqual(client.closed, [issue_id])

            for record in (
                Client(description.replace('Diakonos kind: issue', 'Diakonos kind: epic'), [{'text': marker}]),
                Client(description.replace('Diakonos kind: issue', 'Diakonos kind: milestone'), [{'text': marker}]),
                Client('Manual issue', [{'text': marker}]),
                Client(description, [{'text': 'quoted ' + marker + ' text'}]),
            ):
                with self.assertRaisesRegex(api['BrokerError'], 'Automatic closure|writeback'):
                    api['close_verified_issue'](record, issue_id, reviewed, merge)
                self.assertEqual(record.closed, [])

    def test_state_closure_uses_only_an_unambiguous_resolved_value_and_reads_back(self):
        client = api['YouTrack'].__new__(api['YouTrack'])
        client.project = 'DEMO'
        client.request = Mock(side_effect=[
            [{'id': 'project-id', 'shortName': 'DEMO'}],
            [{'id': 'state-field', '$type': 'StateProjectCustomField', 'field': {'name': 'State'},
              'bundle': {'values': [
                  {'id': 'open', 'name': 'Open', 'isResolved': False},
                  {'id': 'fixed', 'name': 'Fixed', 'isResolved': True},
                  {'id': 'done', 'name': 'Done', 'isResolved': True}]}}],
            {'id': 'internal-9', 'idReadable': 'DEMO-9', 'updated': 8,
             'project': {'shortName': 'DEMO'},
             'customFields': [{'name': 'State', 'value': {'name': 'Fixed', 'isResolved': True}}]},
        ])
        changed = []
        client.update_issue = lambda issue, fields: changed.append((issue['internal_id'], fields))
        issue = {'id': 'DEMO-9', 'internal_id': 'internal-9', 'resolved': False}
        self.assertEqual(client.set_resolved(issue), {'issue': 'DEMO-9', 'status': 'applied'})
        self.assertEqual(changed, [('internal-9', {'customFields': [{'id': 'state-field',
            '$type': 'StateIssueCustomField', 'value': {'id': 'fixed', '$type': 'StateBundleElement'}}]})])

        ambiguous = api['YouTrack'].__new__(api['YouTrack'])
        ambiguous.project = 'DEMO'
        ambiguous.request = Mock(side_effect=[
            [{'id': 'project-id', 'shortName': 'DEMO'}],
            [{'id': 'state-field', '$type': 'StateProjectCustomField', 'field': {'name': 'State'},
              'bundle': {'values': [{'id': 'done', 'name': 'Done', 'isResolved': True},
                                   {'id': 'wontfix', 'name': "Won't fix", 'isResolved': True}]}}],
        ])
        with self.assertRaisesRegex(api['BrokerError'], 'unambiguous'):
            ambiguous.set_resolved(issue)

    def test_material_confirmation_and_stale_plan(self):
        planned = api['plan'](self.fixture, 'DEMO-1', 'update', {'id': 'A', 'fields': {'title': 'Changed'}})
        self.assertEqual(planned['authorization'], 'material')
        with self.assertRaisesRegex(api['BrokerError'], 'requires --confirm-plan'):
            api['apply'](self.fixture, planned, 'material')
        api['apply'](self.fixture, planned, 'material', planned['plan_id'])
        issue = api['read_fixture'](self.fixture)['issues']['DEMO-1']
        self.assertEqual(issue['backlog'][0]['title'], 'Changed')
        self.assertIn('created', json.dumps(issue['backlog'][0]['history']))
        with self.assertRaisesRegex(api['BrokerError'], 'Requested version is stale'):
            api['plan'](self.fixture, 'DEMO-1', 'append', {'item': {'id': 'D', 'title': 'Later'}}, 4)

    def test_loopback_adapter_reads_and_writes_scoped_issue(self):
        class Handler(http.server.BaseHTTPRequestHandler):
            issues = {'0-1': {'id': '0-1', 'idReadable': 'DEMO-1', 'summary': 'Parent', 'description': 'Goal text',
                'updated': 17, 'project': {'id': '0-9', 'shortName': 'DEMO'},
                'customFields': [{'name': 'Type', 'value': {'name': 'Epic'}}, {'name': 'State', 'value': {'name': 'In Progress'}},
                                 {'name': 'Priority', 'value': {'name': 'Critical'}}],
                'parent': None}}
            links = {'0-1': [{'id': '80-3s', 'direction': 'OUTWARD', 'linkType': {'name': 'Subtask'}, 'issues': []}],
                     '0-2': [{'id': '80-2s', 'direction': 'OUTWARD', 'linkType': {'name': 'Duplicate'}, 'issues': []}]}
            comments = {'0-1': []}
            captured = []
            def do_GET(self):
                self.captured.append((self.command, self.path, self.headers.get('Authorization')))
                path = self.path.split('?', 1)[0]
                if path == '/api/admin/projects':
                    body = [{'id': '0-9', 'shortName': 'DEMO'}]
                elif path == '/api/admin/projects/0-9/customFields':
                    body = [{'id': '50-1', '$type': 'EnumProjectCustomField', 'field': {'name': 'Type'},
                             'bundle': {'values': [{'name': value, 'id': str(i)} for i, value in enumerate(('Epic', 'Milestone', 'Task'))]}}]
                elif path == '/api/issues':
                    body = list(self.issues.values())
                elif path.startswith('/api/issues/') and path.endswith('/links'):
                    iid = path.split('/')[3]
                    body = self.links.get(iid, [])
                elif path.startswith('/api/issues/') and path.endswith('/comments'):
                    iid = path.split('/')[3]
                    body = self.comments.get(iid, [])
                elif path.startswith('/api/issues/'):
                    key = path.split('/')[3]
                    issue = next((item for item in self.issues.values() if key in (item['id'], item['idReadable'])), None)
                    if issue is None:
                        self.send_error(404)
                        return
                    body = issue
                else:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())
            def do_POST(self):
                self.captured.append((self.command, self.path, self.headers.get('Authorization')))
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                path = self.path.split('?', 1)[0]
                if path == '/api/issues':
                    number = len(self.issues) + 1
                    issue_id = f'0-{number}'
                    issue = {'id': issue_id, 'idReadable': f'DEMO-{number}', 'summary': body['summary'],
                        'description': body['description'], 'updated': 20 + number,
                        'project': body['project'] | {'shortName': 'DEMO'}, 'customFields': body['customFields'],
                        'parent': None}
                    self.issues[issue_id] = issue
                    self.links[issue_id] = [{'id': '80-2s', 'direction': 'OUTWARD', 'linkType': {'name': 'Duplicate'}, 'issues': []}]
                    self.comments[issue_id] = []
                    response = issue
                elif '/links/' in path and path.endswith('/issues'):
                    parts = path.split('/')
                    source_id, link_id = parts[3], parts[5]
                    link = next(item for item in self.links[source_id] if item['id'] == link_id)
                    target = self.issues[body['id']]
                    if not any(item['id'] == target['id'] for item in link['issues']):
                        link['issues'].append({'id': target['id'], 'idReadable': target['idReadable']})
                    if link['linkType']['name'] == 'Subtask':
                        target['parent'] = {'issues': [{'id': source_id, 'idReadable': self.issues[source_id]['idReadable'],
                                                       'summary': self.issues[source_id]['summary']}]}
                    response = None
                elif path.endswith('/comments'):
                    iid = path.split('/')[3]
                    comment = {'id': str(len(self.comments[iid]) + 1), 'text': body['text']}
                    self.comments[iid].append(comment)
                    response = comment
                elif path.startswith('/api/issues/'):
                    key = path.split('/')[3]
                    issue = next(item for item in self.issues.values() if key in (item['id'], item['idReadable']))
                    issue.update(body)
                    issue['updated'] += 1
                    response = issue
                else:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(json.dumps(response).encode())
            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        token = Path(self.tmp.name) / 'token'
        token.write_text('fixture-token\n')
        token.chmod(0o600)
        patcher = patch.dict(api, project_lock=lambda project: contextlib.nullcontext())
        patcher.start()
        self.addCleanup(patcher.stop)
        try:
            client = api['YouTrack']('DEMO', token)
            client.base = f'http://127.0.0.1:{server.server_port}/api'
            unavailable = {'field': 'Type', 'values': {'epic': 'Epic', 'milestone': 'Release', 'issue': 'Task'}}
            with self.assertRaisesRegex(api['BrokerError'], 'does not support configured milestone'):
                api['plan'](None, None, 'create', {'type': 'milestone', 'summary': 'Milestone', '_type_map': unavailable}, client=client)
            changes = {'type': 'issue', 'summary': 'New native issue', 'description': 'Work item', 'parent': 'DEMO-1'}
            request = client.request
            def hidden_schema(method, path, body=None):
                if method == 'GET' and '/customFields?' in path:
                    return []
                return request(method, path, body)
            with patch.object(client, 'request', side_effect=hidden_schema) as calls:
                reader_plan = api['plan'](None, None, 'create', changes, client=client)
                self.assertIn('DEMO-1', reader_plan['involved_versions'])
                with self.assertRaisesRegex(api['BrokerError'], 'no unique Type'):
                    api['apply'](None, reader_plan, 'routine', client=client)
                self.assertTrue(all(call.args[0] == 'GET' for call in calls.call_args_list))
            planned = api['plan'](None, None, 'create', changes, client=client)
            self.assertEqual(planned['backend'], 'youtrack')
            self.assertEqual(planned['authorization'], 'routine')
            result = api['apply'](None, planned, 'routine', client=client)
            self.assertEqual(result['status'], 'applied')
            self.assertEqual(api['apply'](None, planned, 'routine', client=client)['status'], 'already-applied')
            self.assertEqual(len(Handler.issues), 2)
            created = Handler.issues['0-2']
            self.assertEqual(created['customFields'][0]['value']['name'], 'Task')
            self.assertEqual(created['customFields'][0]['$type'], 'SingleEnumIssueCustomField')
            self.assertIn('diakonos-operation:' + planned['plan_id'], created['description'])
            self.assertIn('Diakonos kind: issue', created['description'])
            self.assertEqual(Handler.links['0-1'][0]['issues'][0]['id'], '0-2')

            consolidated = api['plan'](None, 'DEMO-1', 'consolidate', {'sources': ['DEMO-2']}, client=client)
            self.assertEqual(consolidated['authorization'], 'routine')
            api['apply'](None, consolidated, 'routine', client=client)
            api['apply'](None, consolidated, 'routine', client=client)
            self.assertTrue(any(link['linkType']['name'] == 'Duplicate' and link['issues'][0]['id'] == '0-1'
                                for link in Handler.links['0-2']))
            self.assertEqual(len(Handler.comments['0-1']), 1)

            stale_update = api['plan'](None, 'DEMO-2', 'update',
                {'summary': 'Revised task', 'description': 'Revised criteria'}, client=client)
            Handler.issues['0-2']['updated'] += 1
            with self.assertRaisesRegex(api['BrokerError'], 'Stale plan'):
                api['apply'](None, stale_update, 'material', stale_update['plan_id'], client=client)
            update = api['plan'](None, 'DEMO-2', 'update',
                {'summary': 'Revised task', 'description': 'Revised criteria'}, client=client)
            self.assertEqual(update['authorization'], 'material')
            with self.assertRaisesRegex(api['BrokerError'], 'requires material'):
                api['apply'](None, update, 'routine', client=client)
            with self.assertRaisesRegex(api['BrokerError'], 'requires --confirm-plan'):
                api['apply'](None, update, 'material', client=client)
            api['apply'](None, update, 'material', update['plan_id'], client=client)
            self.assertEqual(api['apply'](None, update, 'material', update['plan_id'], client=client)['status'], 'already-applied')
            updated = Handler.issues['0-2']
            self.assertEqual(updated['summary'], 'Revised task')
            self.assertIn('Revised criteria', updated['description'])
            self.assertIn('Diakonos kind: issue', updated['description'])
            self.assertIn('diakonos-operation:' + planned['plan_id'], updated['description'])
            self.assertIn('diakonos-operation:' + update['plan_id'], updated['description'])

            reviewed = 'a' * 40
            merged = 'b' * 40
            first = api['writeback'](client, 'DEMO-1', reviewed, merged)
            second = api['writeback'](client, 'DEMO-1', reviewed, merged)
            self.assertEqual(first['status'], 'applied')
            self.assertEqual(second['status'], 'already-applied')
            self.assertEqual(len(Handler.comments['0-1']), 2)
            state = api['status'](None, client, 'DEMO-1')['issues']['DEMO-1']
            self.assertEqual(state['type'], 'Epic')
            self.assertEqual(state['lifecycle'], 'In Progress')
            self.assertEqual(state['priority'], 'Critical')
            child_state = api['status'](None, client, 'DEMO-2')['issues']['DEMO-2']
            self.assertEqual(child_state['kind'], 'issue')
            self.assertEqual(child_state['parent']['idReadable'], 'DEMO-1')
            for _ in range(2):
                api['writeback'](client, 'DEMO-2', reviewed, merged)
            parent_notes = [item['text'] for item in Handler.comments['0-1'] if 'DEMO-2 merged reviewed commit' in item['text']]
            self.assertEqual(len(parent_notes), 1)
            Handler.issues['0-99'] = {'id': '0-99', 'idReadable': 'OTHER-1', 'summary': 'Foreign',
                'description': '', 'updated': 1, 'project': {'id': '0-12', 'shortName': 'OTHER'}, 'customFields': []}
            with self.assertRaisesRegex(api['BrokerError'], 'not in the requested YouTrack project'):
                client.issue('OTHER-1')
            self.assertTrue(all(row[2] == 'Bearer fixture-token' for row in Handler.captured))
            self.assertTrue(all(row[1].startswith('/api/') for row in Handler.captured))
        finally:
            server.shutdown()
            thread.join()
            server.server_close()



class IssueTurnMirrorTest(unittest.TestCase):
    """The writer, reviewer and latest turn go to two fields and one edited comment, never the description."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        token = Path(self.tmp.name) / 'token'
        token.write_text('fixture-token\n')
        token.chmod(0o600)
        patcher = patch.dict(api, project_lock=lambda project: contextlib.nullcontext())
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = api['YouTrack']('DEMO', token)
        self.issue = {'id': '0-5', 'idReadable': 'DEMO-5', 'updated': 1, 'description': 'Criteria',
                      'project': {'id': '0-1', 'shortName': 'DEMO'},
                      'customFields': [{'name': 'Γράφει', 'value': None}, {'name': 'Reviewer', 'value': None},
                                       {'name': 'State', 'value': {'name': 'Open', 'isResolved': False}}]}
        self.comments = [{'id': '9-1', 'text': 'A human comment'}]
        self.writes = []
        values = {'values': [{'id': '172-13', 'name': 'Claude'}, {'id': '172-14', 'name': 'Codex'}]}

        def request(method, path, body=None):
            route = path.split('?', 1)[0]
            if method == 'POST':
                self.writes.append((route, body))
            if route == '/admin/projects':
                return [{'id': '0-1', 'shortName': 'DEMO'}]
            if route == '/admin/projects/0-1/customFields':
                return [{'id': '200-14', 'field': {'name': 'Γράφει'}, 'bundle': values},
                        {'id': '200-15', 'field': {'name': 'Reviewer'}, 'bundle': values}]
            if route == '/issues/DEMO-5':
                return self.issue
            if route == '/issues/0-5' and method == 'POST':
                names = {'200-14': 'Γράφει', '200-15': 'Reviewer'}
                chosen = {item['id']: item['value']['id'] for item in body['customFields']}
                labels = {'172-13': 'Claude', '172-14': 'Codex'}
                for field in self.issue['customFields']:
                    for field_id, value in chosen.items():
                        if names[field_id] == field['name']:
                            field['value'] = {'name': labels[value]}
                return self.issue
            if route == '/issues/0-5/comments' and method == 'GET':
                return self.comments
            if route == '/issues/0-5/comments':
                self.comments.append({'id': '9-' + str(len(self.comments) + 1), 'text': body['text']})
                return self.comments[-1]
            if route.startswith('/issues/0-5/comments/'):
                comment = next(item for item in self.comments if item['id'] == route.rsplit('/', 1)[1])
                comment['text'] = body['text']
                return comment
            raise AssertionError((method, path))
        self.client.request = request

    def test_turns_update_two_fields_and_one_comment(self):
        scope = '7d3c2a10-0000-4000-8000-000000000001'
        first = api['publish_turn'](self.client, 'DEMO-5', scope, 'claude', None)
        self.assertEqual(first, {'issue': 'DEMO-5', 'fields': 'updated', 'comment': 'created'})
        turn = {'turn': 2, 'role': 'claude', 'sha': 'a' * 40, 'note': 'Parser done;\n tests left'}
        self.assertEqual(api['publish_turn'](self.client, 'DEMO-5', scope, 'claude', turn)['fields'], 'unchanged')
        switched = {'turn': 3, 'role': 'codex', 'sha': 'b' * 40, 'note': 'codex took over. Parser done; tests left'}
        self.assertEqual(api['publish_turn'](self.client, 'DEMO-5', scope, 'codex', switched),
                         {'issue': 'DEMO-5', 'fields': 'updated', 'comment': 'updated'})
        self.assertEqual(api['publish_turn'](self.client, 'DEMO-5', scope, 'codex', switched)['comment'], 'unchanged')
        fields = {field['name']: (field['value'] or {}).get('name') for field in self.issue['customFields']}
        self.assertEqual((fields['Γράφει'], fields['Reviewer']), ('Codex', 'Claude'))
        owned = [item for item in self.comments if 'diakonos-turns:' + scope in item['text']]
        self.assertEqual(len(owned), 1)
        self.assertEqual(owned[0]['text'].splitlines()[1:], [
            'Γράφει: Codex. Reviewer: Claude.',
            'Turn 3 by Codex at commit bbbbbbbbbbbb: codex took over. Parser done; tests left'])
        self.assertEqual(self.comments[0]['text'], 'A human comment')
        self.assertEqual(self.issue['description'], 'Criteria')
        self.assertFalse(any('description' in (body or {}) for _, body in self.writes))

    def test_two_marked_comments_are_not_guessed(self):
        scope = '7d3c2a10-0000-4000-8000-000000000002'
        self.comments += [{'id': '9-7', 'text': 'diakonos-turns:' + scope + '\nold'},
                          {'id': '9-8', 'text': 'diakonos-turns:' + scope + '\nolder'}]
        with self.assertRaisesRegex(api['BrokerError'], 'Several comments'):
            api['publish_turn'](self.client, 'DEMO-5', scope, 'claude', None)

    def test_a_missing_field_is_an_error_not_a_partial_success(self):
        self.issue['customFields'] = [field for field in self.issue['customFields'] if field['name'] != 'Reviewer']
        request = self.client.request
        def without_reviewer(method, path, body=None):
            result = request(method, path, body)
            if path.startswith('/admin/projects/0-1/customFields'):
                return [field for field in result if field['field']['name'] != 'Reviewer']
            return result
        self.client.request = without_reviewer
        with self.assertRaisesRegex(api['BrokerError'], 'no Reviewer field'):
            api['publish_turn'](self.client, 'DEMO-5', 's', 'claude', None)
        self.assertEqual(self.writes, [])

    def test_an_unconfirmed_write_is_not_reported_as_done(self):
        request = self.client.request
        def lossy(method, path, body=None):
            if method == 'POST' and path.startswith('/issues/0-5?') or (method == 'POST' and path == '/issues/0-5'):
                self.writes.append((path, body))
                return self.issue
            return request(method, path, body)
        self.client.request = lossy
        with self.assertRaisesRegex(api['BrokerError'], 'did not confirm'):
            api['publish_turn'](self.client, 'DEMO-5', 's', 'claude', None)

    def test_malformed_turn_is_refused_before_any_write(self):
        with self.assertRaisesRegex(api['BrokerError'], 'Malformed'):
            api['publish_turn'](self.client, 'DEMO-5', 's', 'claude', {'turn': 1, 'role': 'x', 'sha': 'a' * 40, 'note': 'n'})
        self.assertEqual(self.writes, [])

    def test_first_writer_comes_from_the_field(self):
        self.assertIsNone(api['initial_writer']({'customFields': [{'name': 'State', 'value': None}]}))
        with self.assertRaisesRegex(api['BrokerError'], 'Choose who writes'):
            api['initial_writer']({'customFields': [{'name': 'Γράφει', 'value': None}]})
        self.assertEqual(api['initial_writer']({'customFields': [{'name': 'Γράφει', 'value': {'name': 'Claude'}}]}),
                         'claude')


if __name__ == '__main__':
    unittest.main()
