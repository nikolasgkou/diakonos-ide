"""Offline, fake subscription records in a disposable root. No host identity or real login is accessed."""
from contextlib import nullcontext
import hashlib
import importlib.util
import json
import os
import shutil
import signal
import sys
import runpy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

spec = importlib.util.spec_from_file_location('guest_login', Path(__file__).resolve().parents[1]/'src/runtime/diakonos-login.py')
login = importlib.util.module_from_spec(spec)
spec.loader.exec_module(login)


class GuestLoginTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root/'fixture-state'
        self.home = self.root/'private-guest'
        self.home.mkdir(mode=0o700)
        self.project = self.root/'project'
        self.project.mkdir()
        self.stores = self.state/'stores'
        for patcher in (patch.object(login, 'state', return_value=self.state),
                        patch.object(login, 'home', return_value=self.home),
                        patch.object(login, 'TARGET', self.stores)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.record = {'name': 'fixture', 'config': {'user.diakonos.project': str(self.project),
                       'volatile.base_image': login.IMAGE}, 'status': 'Stopped', 'devices': {}}

    def provision(self):
        for path in (self.state, self.state/'projects', self.stores, self.stores/'codex',
                     self.stores/'claude', self.stores/'claude/store'):
            path.mkdir(mode=0o700)
        key = hashlib.sha256(os.fsencode(self.project)).hexdigest()[:16]
        self.marker = self.state/'projects'/(key + '.json')
        self.marker.write_text(json.dumps({'layout': 'subscription-files-v1', 'project': str(self.project)}))
        self.marker.chmod(0o600)
        for path in (self.stores/'codex/auth.json', self.stores/'claude/store/.credentials.json'):
            path.write_text('offline fake record')
            path.chmod(0o600)

    def test_default_has_no_effect_and_rejects_leftover_devices(self):
        incus = Mock()
        login.mount_selected(incus, {}, self.project, self.record)
        self.assertFalse(self.state.exists())
        incus.assert_not_called()
        self.record['devices']['subscription-codex'] = {'type': 'disk', 'source': '/fixture'}
        with self.assertRaisesRegex(ValueError, 'Unexpected'):
            login.mount_selected(incus, {}, self.project, self.record)

    def test_exact_devices_revalidate_ownership_selection_and_candidate_base(self):
        self.provision()
        devices = login.planned_devices(self.project, login.IMAGE)
        self.assertEqual(set(devices), set(login.DEVICES.values()))
        incus = Mock()
        login.mount_selected(incus, {}, self.project, self.record)
        self.assertEqual(2, incus.call_count)
        self.record.update(devices=devices, status='Running')
        login.mount_selected(incus, {}, self.project, self.record)
        self.assertEqual(2, incus.call_count)
        with self.assertRaisesRegex(ValueError, 'Unreviewed base'):
            login.planned_devices(self.project, 'another image')
        self.record['config']['user.diakonos.project'] = 'different'
        with self.assertRaisesRegex(ValueError, 'mismatch'):
            login.mount_selected(incus, {}, self.project, self.record)
        self.marker.write_text(json.dumps({'source': str(self.root)}))
        with self.assertRaisesRegex(ValueError, 'selection'):
            login.planned_devices(self.project, login.IMAGE)

    def test_rejects_unreviewed_layout_and_linked_credentials(self):
        self.provision()
        directory = self.stores/'codex'
        (directory/'history').touch()
        with self.assertRaisesRegex(ValueError, 'layout'):
            login.planned_devices(self.project, login.IMAGE)
        (directory/'history').unlink()
        os.link(directory/'auth.json', self.root/'other')
        with self.assertRaisesRegex(ValueError, 'single-link'):
            login.planned_devices(self.project, login.IMAGE)

    def test_shared_rotations_and_locks_leave_private_homes_independent(self):
        self.provision()
        for name in ('codex/auth.json.lock', 'claude/store/.oauth_refresh.lock.owner'):
            (self.stores/name).touch(mode=0o600)
        for name in ('claude/store/.oauth_refresh.lock', 'claude/store.lock'):
            (self.stores/name).mkdir(mode=0o700)
        mounts = {str(self.stores/k) for k in login.DEVICES}
        with patch.object(login, 'mounted_targets', return_value=mounts), patch.object(login, 'guest_container', return_value=True), patch.object(login, 'check_client') as check:
            first = {**login.guest_environment(True, 'codex'), **login.guest_environment(True, 'claude')}
            (Path(first['CODEX_HOME'])/'private-history').touch()
            second_home = self.root/'private-second'
            second_home.mkdir(mode=0o700)
            with patch.object(login, 'home', return_value=second_home):
                second = {**login.guest_environment(True, 'codex'), **login.guest_environment(True, 'claude')}
            self.assertEqual(first['CLAUDE_SECURESTORAGE_CONFIG_DIR'], second['CLAUDE_SECURESTORAGE_CONFIG_DIR'])
            self.assertFalse((Path(second['CODEX_HOME'])/'private-history').exists())
            for file in (Path(first['CODEX_HOME'])/'auth.json', Path(first['CLAUDE_SECURESTORAGE_CONFIG_DIR'])/'.credentials.json'):
                target = file.resolve()
                temp = target.with_suffix('.new')
                temp.write_text('offline rotated')
                temp.chmod(0o600)
                os.replace(temp, target)
            self.assertEqual('offline rotated', (Path(second['CODEX_HOME'])/'auth.json').read_text())
            self.assertEqual('offline rotated', (Path(second['CLAUDE_SECURESTORAGE_CONFIG_DIR'])/'.credentials.json').read_text())
            self.assertEqual(8, check.call_count)
            with self.assertRaisesRegex(ValueError, 'disagree'):
                login.guest_environment(False, 'codex')
        with patch.object(login, 'mounted_targets', return_value=set()):
            with self.assertRaisesRegex(ValueError, 'disagree'):
                login.guest_environment(True, 'codex')

    def test_codex_only_marker_mount_and_caller_settings(self):
        self.provision()
        legacy = json.loads(self.marker.read_text())
        self.marker.write_text(json.dumps(dict(legacy, providers=['codex'])))
        shutil.rmtree(self.stores/'claude')
        self.assertEqual(['codex'], login.selection(self.project))
        wanted = login.planned_devices(self.project, login.IMAGE)
        self.assertEqual(set(wanted), {'subscription-codex'})
        incus = Mock()
        login.mount_selected(incus, {}, self.project, self.record)
        incus.assert_called_once_with({}, 'config', 'device', 'add', 'fixture', 'subscription-codex', 'disk',
                                      'source=' + str(self.stores/'codex'), 'path=' + str(login.TARGET/'codex'),
                                      'shift=true')
        # An unrelated Claude store can coexist on the host. No Claude files are inspected.
        (self.stores/'claude').symlink_to(self.root/'absent-claude-store')
        self.assertEqual(wanted, login.planned_devices(self.project, login.IMAGE))
        self.record['devices'] = dict(wanted, **{'subscription-claude': {
            'type': 'disk', 'source': '/fixture', 'path': str(login.TARGET/'claude')}})
        with self.assertRaisesRegex(ValueError, 'Unexpected'):
            login.mount_selected(incus, {}, self.project, self.record)
        mounts = {str(login.TARGET/'codex')}
        with patch.object(login, 'mounted_targets', return_value=mounts), patch.object(login, 'guest_container', return_value=True), patch.object(login, 'check_client') as check:
            self.assertEqual({}, login.guest_environment(['codex'], 'claude'))
            check.assert_not_called()
            self.assertFalse((self.home/'.codex').exists())
            (self.home/'.codex').mkdir()
            (self.home/'.codex').chmod(0o755)
            self.assertEqual({'CODEX_HOME': str(self.home/'.codex')}, login.guest_environment(['codex'], 'codex'))
            self.assertEqual((self.home/'.codex').stat().st_mode & 0o777, 0o700)
            check.assert_called_once_with(Path('/opt/diakonos/agents/bin/codex'), *login.CLIENTS['codex'], 0)
            self.assertEqual((self.home/'.codex/auth.json').readlink(), self.stores/'codex/auth.json')
            (self.home/'.claude/.credentials.json').touch()
            with self.assertRaisesRegex(ValueError, 'already contains credentials'):
                login.guest_environment(['codex'], 'claude')
            mounts.add(str(login.TARGET/'claude'))
            with self.assertRaisesRegex(ValueError, 'disagree'):
                login.guest_environment(['codex'], 'claude')

    def test_claude_only_does_not_require_a_codex_store(self):
        self.provision()
        (self.stores/'codex/auth.json').unlink()
        (self.stores/'codex').rmdir()
        legacy = json.loads(self.marker.read_text())
        self.marker.write_text(json.dumps(dict(legacy, providers=['claude'])))
        self.assertEqual(set(login.planned_devices(self.project, login.IMAGE)), {'subscription-claude'})
        with patch.object(login, 'mounted_targets', return_value={str(self.stores/'claude')}), \
             patch.object(login, 'guest_container', return_value=True), patch.object(login, 'check_client'):
            self.assertEqual(login.guest_environment(['claude'], 'codex'), {})
            env = login.guest_environment(['claude'], 'claude')
            self.assertEqual(env['CLAUDE_SECURESTORAGE_CONFIG_DIR'], str(self.stores/'claude/store'))

    def test_native_enrollment_marker_in_either_order(self):
        catalog = self.home/'.local/share/diakonos/projects'
        project = catalog/'fixture'/'repo'
        project.mkdir(parents=True)
        key = hashlib.sha256(os.fsencode(project)).hexdigest()[:16]
        marker = self.state/'projects'/(key+'.json')
        instance = self.record['name']
        def native(command):
            if command[0] == 'systemctl':
                return Mock(returncode=3)
            client = command[-1].splitlines()[-1]
            credential = (self.stores/'codex/auth.json' if client == "native_enrollment('codex')"
                          else self.stores/'claude/store/.credentials.json')
            credential.touch(mode=0o600)
            return Mock(returncode=0)
        controller = dict(config=lambda: {'incus': ['incus'], 'project': 'qa'},
                          project_key=lambda _: (project, key), locked=lambda _, **kwargs: nullcontext(),
                          check_project_mount=Mock(), describe=lambda *_: self.record, owned=lambda r, _: r,
                          status=lambda *_: dict(state='running', base=login.IMAGE, instance=instance),
                          incus=Mock())
        for first, second in [('claude', 'codex'), ('codex', 'claude')]:
            with self.subTest(first=first), patch('runpy.run_path', return_value=controller), \
                 patch.object(login.subprocess, 'run', side_effect=native):
                self.record.update(status='Running', devices={})
                self.record['config']['user.diakonos.project'] = str(project)
                login.enroll(project, first)
                self.assertEqual(login.selection(project), [first])
                self.record['devices'] = login.planned_devices(project, login.IMAGE)
                login.enroll(project, second)
                self.assertEqual(json.loads(marker.read_text()), dict(layout='subscription-files-v1', project=str(project)))
                self.assertEqual(set(login.planned_devices(project, login.IMAGE)), set(login.DEVICES.values()))
                shutil.rmtree(self.state)

    def test_interrupted_login_stops_guest_before_detaching_and_checks_rootfs(self):
        key = hashlib.sha256(os.fsencode(self.project)).hexdigest()[:16]
        (self.state/'projects').mkdir(parents=True, mode=0o700)
        self.stores.mkdir(mode=0o700)
        self.record['status'] = 'Running'
        for client, device in login.DEVICES.items():
            with self.subTest(client=client):
                store = self.stores/client
                store.mkdir(mode=0o700)
                journal = self.state/'projects'/f'{key}-{client}.pending'
                journal.touch(mode=0o600)
                journal.write_text(json.dumps(dict(project=str(self.project), instance='fixture', provider=client)))
                self.record['devices'] = {device: dict(type='disk', source=str(store),
                                                        path=str(login.TARGET/client), shift='true')}
                incus = Mock(side_effect=[None, None, RuntimeError('unexpected rootfs data')])
                with self.assertRaisesRegex(RuntimeError, 'rootfs'):
                    login.recover_enrollment(incus, {}, self.project, self.record)
                calls = [call.args for call in incus.call_args_list]
                self.assertEqual(calls[0][-1], login.login_unit(key, client))
                self.assertEqual(calls[1][1:], ('config', 'device', 'remove', 'fixture', device))
                self.assertEqual(calls[2][-1], str(login.TARGET/client))
                self.assertTrue(journal.exists())
                self.assertTrue(store.exists())
                self.record['devices'] = {}
                login.recover_enrollment(Mock(), {}, self.project, self.record)
                self.assertFalse(journal.exists())
                self.assertFalse(store.exists())

    def test_terminal_hangup_during_native_login_recovers(self):
        project = self.home/'.local/share/diakonos/projects/fixture/repo'
        project.mkdir(parents=True)
        key = hashlib.sha256(os.fsencode(project)).hexdigest()[:16]
        instance = self.record['name']
        self.record.update(status='Running', devices={})
        self.record['config']['user.diakonos.project'] = str(project)
        def incus(_, *args):
            if args[:3] == ('config', 'device', 'add'):
                self.record['devices'][args[4]] = dict(type='disk', **dict(arg.split('=', 1) for arg in args[6:]))
            if args[:3] == ('config', 'device', 'remove'):
                del self.record['devices'][args[4]]
        def native(command):
            if command[0] == 'systemctl':
                return Mock(returncode=3)
            self.assertIn('subscription-claude', self.record['devices'])
            signal.raise_signal(signal.SIGHUP)
            self.fail('Native enrollment continued after hangup')
        main = runpy.run_path(str(Path(login.__file__).with_name('diakonos-env.py')))['main']
        controller = dict(config=lambda: {'incus': ['incus'], 'project': 'qa'},
                          project_key=lambda _: (project, key), locked=lambda _, **kw: nullcontext(),
                          check_project_mount=Mock(), describe=lambda *_: self.record, owned=lambda r, _: r,
                          status=lambda *_: dict(state='running', base=login.IMAGE, instance=instance),
                          incus=incus)
        for sig in (signal.SIGHUP, signal.SIGTERM):
            self.addCleanup(signal.signal, sig, signal.getsignal(sig))
        with patch.dict(main.__globals__, subscription=lambda: {'enroll': login.enroll}), \
             patch('runpy.run_path', return_value=controller), patch.object(login.subprocess, 'run', native), \
             patch.object(sys, 'argv', ['diakonos-env', 'login', str(project), 'claude']):
            with self.assertRaisesRegex(SystemExit, 'canceled'):
                main()
        self.assertEqual(self.record['devices'], {})
        self.assertEqual(list((self.state/'projects').iterdir()), [])
        self.assertFalse((self.stores/'claude').exists())

    def test_pending_reservation_recovery_by_phase(self):
        self.provision()
        device = login.DEVICES['codex']
        journal = self.marker.with_suffix('.pending').with_name(self.marker.stem+'-codex.pending')
        def reserve(instance):
            journal.touch(mode=0o600)
            journal.write_text(json.dumps(dict(project=str(self.project), instance=instance, provider='codex')))
        reserve('another-instance')
        incus = Mock()
        with self.assertRaisesRegex(RuntimeError, 'another instance'):
            login.recover_enrollment(incus, {}, self.project, self.record)
        self.assertTrue(journal.exists())
        reserve('fixture')
        login.recover_enrollment(incus, {}, self.project, self.record)
        incus.assert_not_called()
        self.assertFalse(journal.exists())
        self.assertTrue((self.stores/'codex/auth.json').is_file())
        self.record['devices'][device] = login.planned_devices(self.project, login.IMAGE)[device]
        self.marker.unlink()
        reserve('fixture')
        login.recover_enrollment(incus, {}, self.project, self.record)
        incus.assert_called_once_with({}, 'config', 'device', 'remove', 'fixture', device)
        self.assertFalse((self.stores/'codex').exists())
        self.record['devices'] = {}
        reserve('fixture')
        incus.reset_mock()
        login.recover_enrollment(incus, {}, self.project, self.record)
        incus.assert_not_called()
        self.assertFalse(journal.exists())

    def test_unknown_provider_or_caller_fails_closed(self):
        self.provision()
        legacy = json.loads(self.marker.read_text())
        for providers in ([], ['unknown'], ['codex', 'extra'], ['codex', 'codex'], True, 'codex'):
            self.marker.write_text(json.dumps(dict(legacy, providers=providers)))
            with self.assertRaisesRegex(ValueError, 'selection'):
                login.planned_devices(self.project, login.IMAGE)
        with self.assertRaisesRegex(ValueError, 'Unknown'):
            login.guest_environment(['codex'], 'other')

    def test_unreviewed_version_or_binary_is_rejected(self):
        binary = self.root/'fake-cli'
        binary.write_text('#!/bin/sh\nprintf "fixture-cli 1.0\\n"\n')
        binary.chmod(0o700)
        digest = hashlib.sha256(binary.read_bytes()).hexdigest()
        login.check_client(binary, 'fixture-cli 1.0', digest, os.getuid())
        with self.assertRaisesRegex(ValueError, 'version'):
            login.check_client(binary, 'fixture-cli 1.1', digest, os.getuid())
        with self.assertRaisesRegex(ValueError, 'binary'):
            login.check_client(binary, 'fixture-cli 1.0', 'unknown', os.getuid())
