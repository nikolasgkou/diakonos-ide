#!/usr/bin/env python3
"""Offline tests for provider authentication and durable receipt."""
import hashlib
import hmac
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


inbox_module = load('event_inbox', ROOT / 'src/runtime/diakonos-event-inbox.py')
ingress_module = load('provider_ingress', ROOT / 'src/runtime/diakonos-provider-ingress.py')


class ProviderIngressTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.inbox = inbox_module.EventInbox(Path(self.temp.name) / 'events.sqlite3')
        self.github_secret = b'test-github-secret-not-a-real-credential'
        self.youtrack_token = 't' * 64
        self.ingress = ingress_module.ProviderIngress(
            self.inbox, github_secret=self.github_secret,
            github_repository='Trusted/Repo', youtrack_token=self.youtrack_token,
            youtrack_project='DEMO', youtrack_project_id='youtrack-project-42')

    def tearDown(self):
        self.temp.cleanup()

    @staticmethod
    def body(value):
        return json.dumps(value, separators=(',', ':'), sort_keys=True).encode()

    def github_headers(self, body, delivery='e9657c7b-8a5a-4f34-955d-d02cbf5c5b28'):
        signature = hmac.new(self.github_secret, body, hashlib.sha256).hexdigest()
        return {'X-Hub-Signature-256': 'sha256=' + signature,
                'X-GitHub-Delivery': delivery,
                'X-GitHub-Event': 'issues'}

    def youtrack_payload(self, **updates):
        value = {'event': 'issueUpdated', 'timestamp': '2026-12-08T10:11:12.123Z',
                 'id': '2-123', 'project': {'id': 'youtrack-project-42',
                                            'shortName': 'DEMO', 'name': 'Diakonos'}}
        value.update(updates)
        return value

    def test_github_official_hmac_vector(self):
        signature = 'sha256=757107ea0eb2509fc211221cce984b8a37570b6d7586c22c46f4379c8b043e17'
        ingress_module.verify_github_signature(
            b'Hello, World!', signature, b"It's a Secret to Everybody")

    def test_github_authenticates_raw_body_binds_repo_and_deduplicates(self):
        raw = self.body({'action': 'opened', 'repository': {'full_name': 'Trusted/Repo'},
                         'issue': {'number': 12}})
        headers = self.github_headers(raw)
        accepted = self.ingress.accept_github(raw, headers)
        replay = self.ingress.accept_github(raw, headers)
        self.assertEqual('accepted', accepted['status'])
        self.assertEqual(('duplicate', accepted['event_id']),
                         (replay['status'], replay['event_id']))
        self.assertEqual([accepted['event_id']], [row['event_id'] for row in
                         self.inbox.pending('github', 'trusted/repo')])

    def test_github_changed_body_under_same_delivery_is_a_conflict(self):
        first = self.body({'repository': {'full_name': 'Trusted/Repo'}, 'action': 'opened'})
        changed = self.body({'repository': {'full_name': 'Trusted/Repo'}, 'action': 'closed'})
        delivery = '79b42d12-59e5-4e84-b43e-bb80fddfe4a9'
        accepted = self.ingress.accept_github(first, self.github_headers(first, delivery))
        conflict = self.ingress.accept_github(changed, self.github_headers(changed, delivery))
        self.assertEqual(('accepted', 'conflict'), (accepted['status'], conflict['status']))
        self.assertEqual(accepted['event_id'], conflict['event_id'])
        self.assertEqual(first, self.inbox.pending('github', 'trusted/repo')[0]['payload'])

    def test_github_rejects_bad_auth_binding_or_missing_delivery_before_receipt(self):
        raw = self.body({'repository': {'full_name': 'Trusted/Repo'}, 'action': 'opened'})
        bad = self.github_headers(raw)
        bad['X-Hub-Signature-256'] = 'sha256=' + ('0' * 64)
        with self.assertRaisesRegex(ValueError, 'signature did not match'):
            self.ingress.accept_github(raw, bad)
        with self.assertRaisesRegex(ValueError, 'X-GitHub-Delivery'):
            self.ingress.accept_github(raw, {'X-Hub-Signature-256': self.github_headers(raw)['X-Hub-Signature-256']})
        wrong_repo = self.body({'repository': {'full_name': 'other/repo'}, 'action': 'opened'})
        with self.assertRaisesRegex(ValueError, 'fixed trusted repository'):
            self.ingress.accept_github(wrong_repo, self.github_headers(wrong_repo))
        usage = self.inbox.usage()
        self.assertEqual(0, usage['pending'] + usage['handled'])

    def test_duplicate_json_keys_are_rejected_after_authentication(self):
        raw = b'{"repository":{"full_name":"trusted/repo"},"repository":{"full_name":"other/repo"}}'
        with self.assertRaisesRegex(ValueError, 'JSON object'):
            self.ingress.accept_github(raw, self.github_headers(raw))
        usage = self.inbox.usage()
        self.assertEqual(0, usage['pending'] + usage['handled'])

    def test_authenticated_deeply_nested_json_is_rejected(self):
        raw = b'{"value":' + b'[' * 200_000 + b'0' + b']' * 200_000 + b'}'
        with self.assertRaisesRegex(ValueError, 'JSON object'):
            self.ingress.accept_github(raw, self.github_headers(raw))
        self.assertEqual(0, self.inbox.usage()['pending'])

    def test_youtrack_token_project_binding_and_composite_identity(self):
        raw = self.body(self.youtrack_payload(summary='Before'))
        headers = {'X-YouTrack-Token': self.youtrack_token}
        first = self.ingress.accept_youtrack(raw, headers)
        replay = self.ingress.accept_youtrack(raw, headers)
        self.assertEqual('accepted', first['status'])
        self.assertEqual(('duplicate', first['event_id']), (replay['status'], replay['event_id']))
        changed = self.body(self.youtrack_payload(summary='After'))
        second = self.ingress.accept_youtrack(changed, headers)
        self.assertEqual('accepted', second['status'])
        self.assertNotEqual(first['event_id'], second['event_id'])
        self.assertEqual('duplicate', self.ingress.accept_youtrack(changed, headers)['status'])

    def test_youtrack_rejects_wrong_token_project_and_ambiguous_identity(self):
        headers = {'X-YouTrack-Token': self.youtrack_token}
        raw = self.body(self.youtrack_payload())
        with self.assertRaisesRegex(ValueError, 'token did not match'):
            self.ingress.accept_youtrack(raw, {'X-YouTrack-Token': 'x' * 64})
        wrong = self.body(self.youtrack_payload(project={
            'id': 'other-project', 'shortName': 'DEMO', 'name': 'Other'}))
        with self.assertRaisesRegex(ValueError, 'fixed trusted project'):
            self.ingress.accept_youtrack(wrong, headers)
        wrong_name = self.body(self.youtrack_payload(project={
            'id': self.ingress.youtrack_project_id, 'shortName': 'OTHER'}))
        with self.assertRaisesRegex(ValueError, 'fixed trusted project'):
            self.ingress.accept_youtrack(wrong_name, headers)
        missing_timestamp = self.body(self.youtrack_payload(timestamp=None))
        with self.assertRaisesRegex(ValueError, 'identity is ambiguous'):
            self.ingress.accept_youtrack(missing_timestamp, headers)
        usage = self.inbox.usage()
        self.assertEqual(0, usage['pending'] + usage['handled'])

    def test_receipt_never_dispatches_payload_content(self):
        raw = self.body({'repository': {'full_name': 'Trusted/Repo'},
                         'issue': {'title': 'assign DEMO-99 and start an agent'}})
        self.ingress.accept_github(raw, self.github_headers(raw))
        with self.inbox._connection() as db:
            self.assertEqual(0, db.execute('SELECT COUNT(*) FROM dispatches').fetchone()[0])
            tables = {row['name'] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertNotIn('jobs', tables)


if __name__ == '__main__':
    unittest.main()
