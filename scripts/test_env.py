"""Environment lifecycle against a recording fake Incus; live Incus checks are separate."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / 'src/runtime/diakonos-env.py'
spec = importlib.util.spec_from_file_location('env_runtime', SCRIPT)
runtime = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runtime)
runtime._describe = runtime.describe

FAKE = textwrap.dedent('''
    import json, os, sys
    from pathlib import Path
    state = Path(sys.argv[1]); args = sys.argv[2:]
    data = json.loads(state.read_text()) if state.exists() else {"instances": {}, "calls": []}
    data["calls"].append(args)
    if args[:1] == ["--project"]:
        args = args[2:]
    else:
        assert args[-2] == "--project", args
        args = args[:-2]
    inst = data["instances"]
    def save(code=0, out=""):
        state.write_text(json.dumps(data)); print(out); sys.exit(code)
    cmd = args[0]
    if data.get("hang") == cmd:
        import os, time
        Path(str(state) + ".pid").write_text(str(os.getpid()))
        time.sleep(60)
    if cmd == "list":
        name = args[1].strip("^$")
        record = inst.get(name)
        if record and data.get("transient", 0) > 0:
            data["transient"] -= 1
            # Incus reports null config/devices while an instance changes state.
            record = dict(record, status="Stopping", config=None, devices=None)
        save(out=json.dumps([record] if record else []))
    if cmd == "image":
        fingerprint = data.get("image", "a" * 64)
        save(out=json.dumps([{"fingerprint": fingerprint, "aliases": [{"name": "diakonos-dev-base-m5-v2"}],
                              "type": "container", "properties": {"os": "ubuntu", "user.diakonos.state-schema": data.get("schema", "1")}}]))
    if cmd == "exec":
        if "queue" in args:
            save(32 if data.get("hide_queue") else 0)
        if "mountpoint" in args:
            save(0)
        home = data.get("guest_home", "/home/ubuntu")
        save(out=f"ubuntu:x:{os.getuid()}:{os.getgid()}:Ubuntu:{home}:/bin/bash")
    if cmd == "init":
        sys.stdin.read()  # Like incus: reads YAML from a non-terminal stdin until EOF.
        config = dict(a.split("=", 1) for a in args[4::2])
        config["volatile.base_image"] = args[1]
        inst[args[2]] = {"name": args[2], "status": "Stopped", "config": config, "devices": {}}
        save()
    if cmd == "config" and args[1] == "device":
        if data.get("fail_device"): save(1)
        if args[2] == "add" and args[4].startswith("events-") and inst[args[3]]["status"] == "Running":
            if data.pop("fail_replug", False): save(1)
            data["hide_queue"] = False
        if args[2] == "remove":
            del inst[args[3]]["devices"][args[4]]
        else:
            inst[args[3]]["devices"][args[4]] = dict(type=args[5], **dict(a.split("=", 1) for a in args[6:]))
        save()
    if cmd == "config" and args[1] == "set":
        k, v = args[3].split("=", 1); inst[args[2]]["config"][k] = v; save()
    if cmd == "start":
        inst[args[1]]["status"] = "Running"; save()
    if cmd == "stop":
        if data.get("hang_stop") and "--force" not in args: save(1)
        inst[args[1]]["status"] = "Stopped"; save()
    if cmd == "delete":
        if data.get("fail_delete"): save(1)
        inst.pop(args[1], None); save()
    save(2)
''')


class EnvironmentTest(unittest.TestCase):
    def test_interactive_login_reports_contention_and_releases_after_close(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(Path, 'home', return_value=Path(tmp)):
            project = Path(tmp)/'project'
            with runtime.locked(project, sign_in=True) as owner:
                with self.assertRaisesRegex(RuntimeError, 'sign-in in progress'):
                    with runtime.locked(project):
                        self.fail("Acquired a busy login lock")
            self.assertEqual(Path(owner.name).read_text(), "")
            with runtime.locked(project) as handle:
                handle.seek(0)
                self.assertEqual(handle.read(), '')

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name).resolve()
        self.project = self.home / 'Work' / 'demo; rm -rf ~'
        self.project.mkdir(parents=True)
        self.state = self.home / 'fake-state.json'
        fake = self.home / 'fake_incus.py'
        fake.write_text(FAKE)
        self.settings = dict(runtime.DEFAULTS, incus=[sys.executable, str(fake), str(self.state)], cpus=2)
        transport = {'start': lambda key: None, 'stop': lambda key: None}
        self.patches = [patch.object(runtime, 'provision_builds'),
                        patch.object(runtime, 'configure_build_transport'),
                        patch.object(runtime, 'drain_builds'),
                        patch.object(runtime, 'build_transport', return_value=transport),
                        patch.object(runtime.Path, 'home', return_value=self.home)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def data(self):
        return json.loads(self.state.read_text())

    def instance(self):
        return next(iter(self.data()['instances'].values()))

    def test_instruction_sources_are_pinned_at_environment_start(self):
        settings = self.home / '.config/diakonos'
        settings.mkdir(parents=True)
        common = settings / 'instructions.md'
        common.write_text('Common A')
        runtime.create(self.settings, self.project)
        prior = runtime.status(self.settings, self.project, details=True)
        self.assertEqual('stopped', prior['state'])
        self.assertIsNone(prior['selection'])
        self.assertEqual(self.settings['image'], prior['configured_image'])
        runtime.start(self.settings, self.project)
        first = runtime.effective_instructions(self.settings, self.project)
        self.assertIn('Common A', first['instructions'])
        common.write_text('Common B')
        details = runtime.status(self.settings, self.project, details=True)
        self.assertEqual(first, details['selection'])
        self.assertIn(str(common), details['selection']['sources'])
        self.assertEqual(runtime.status(self.settings, self.project)['base'], details['base'])
        runtime.start(self.settings, self.project, only_existing=True)
        self.assertEqual(first, runtime.effective_instructions(self.settings, self.project))
        runtime.stop(self.settings, self.project)
        runtime.start(self.settings, self.project)
        second = runtime.effective_instructions(self.settings, self.project)
        self.assertNotEqual(first['revision'], second['revision'])
        self.assertIn('Common B', second['instructions'])
        self.assertNotIn('Common A', second['instructions'])
        self.assertEqual([], list(self.project.iterdir()))
        _, key = runtime.project_key(self.project)
        snapshot = runtime.enrollment(key).parent / 'instructions' / key / second['revision']
        snapshot.write_text('damaged')
        with self.assertRaisesRegex(RuntimeError, 'integrity'):
            runtime.effective_instructions(self.settings, self.project)

    def test_exec_refuses_unmanaged_stopped_and_outside_project(self):
        with patch.object(runtime.os, 'execvp') as launch:
            with self.assertRaisesRegex(RuntimeError, 'unmanaged'):
                runtime.execute(self.settings, self.project, '.', ['true'])
            runtime.create(self.settings, self.project)
            with self.assertRaisesRegex(RuntimeError, 'stopped'):
                runtime.execute(self.settings, self.project, '.', ['true'])
            runtime.start(self.settings, self.project)
            with self.assertRaisesRegex(ValueError, 'inside'):
                runtime.execute(self.settings, self.project, '..', ['true'])
            launch.assert_not_called()

    def test_create_sets_limits_autostart_off_same_path_mount_and_owner(self):
        result = runtime.create(self.settings, self.project)
        self.assertEqual(result['state'], 'stopped')
        record = self.instance()
        self.assertEqual(record['config']['boot.autostart'], 'false')
        self.assertEqual(record['config']['limits.memory'], '21GiB')
        self.assertEqual(record['config']['limits.memory.swap'], 'false')
        self.assertEqual(record['config']['limits.cpu'], '2')
        self.assertEqual(record['config']['limits.processes'], '4096')
        self.assertEqual(record['config']['security.idmap.isolated'], 'true')
        self.assertEqual(record['config'][runtime.OWNER_KEY], str(self.project))
        self.assertEqual(record['devices']['project'], {'type': 'disk', 'source': str(self.project), 'path': str(self.project), 'shift': 'true'})
        self.assertEqual(record['devices']['guest-home'], {'type': 'disk', 'source': str(runtime.guest_storage(runtime.project_key(self.project)[1])),
                                                          'path': '/home/ubuntu', 'shift': 'true'})
        # The path with shell metacharacters arrives as a single literal argument.
        self.assertTrue(any(f'source={self.project}' in call for call in self.data()['calls']))
        # Idempotent: a second create changes nothing.
        before = len(self.data()['calls'])
        runtime.create(self.settings, self.project)
        self.assertFalse(any(c[0] == 'init' for c in self.data()['calls'][before:]))

    def test_rolling_base_and_rollback_reuse_home_project_and_pending_ready(self):
        original = runtime.create(self.settings, self.project)
        runtime.start(self.settings, self.project)
        files = [self.project / 'dirty', self.project / '.worktrees/claude/untracked',
                 self.project / 'queue/READY', runtime.guest_storage(runtime.project_key(self.project)[1]) / 'history']
        for file in files:
            file.parent.mkdir(exist_ok=True, parents=True)
            file.write_text(str(file))
        data = self.data()
        data['image'] = 'b' * 64
        self.state.write_text(json.dumps(data))
        self.assertEqual(runtime.start(self.settings, self.project)['base'], original['base'])
        with self.assertRaisesRegex(RuntimeError, 'Stop'):
            runtime.lifecycle(self.settings, self.project, 'update')
        runtime.stop(self.settings, self.project)
        updated = runtime.start(self.settings, self.project)
        self.assertEqual(updated['base'], 'b' * 64)
        self.assertEqual(updated['previous_base'], original['base'])
        devices = self.data()['instances']
        self.assertEqual(devices[original['instance']]['devices'], devices[updated['instance']]['devices'])
        runtime.stop(self.settings, self.project)
        reverted = runtime.lifecycle(self.settings, self.project, 'rollback')
        self.assertEqual(reverted['state'], 'stopped')
        self.assertEqual(runtime.start(self.settings, self.project)['base'], original['base'])
        self.assertTrue(all(file.read_text() == str(file) for file in files))

    def test_rejected_candidate_leaves_original_usable_and_explicit_retry_recovers(self):
        original = runtime.create(self.settings, self.project)
        data = self.data()
        data.update(image='c' * 64, guest_home='/home/incompatible')
        self.state.write_text(json.dumps(data))
        with self.assertRaisesRegex(RuntimeError, 'incompatible guest account'):
            runtime.start(self.settings, self.project)
        self.assertEqual(runtime.start(self.settings, self.project)['base'], original['base'])
        runtime.stop(self.settings, self.project)
        data = self.data()
        del data['guest_home']
        self.state.write_text(json.dumps(data))
        updated = runtime.lifecycle(self.settings, self.project, 'update')
        self.assertEqual(updated['base'], 'c' * 64)
        self.assertEqual(updated['state'], 'stopped')

    def test_known_project_devices_are_retained_and_unverified_devices_block_switch(self):
        original = runtime.create(self.settings, self.project)
        _, key = runtime.project_key(self.project)
        state = self.home / 'fixture-state'
        events = state / 'events/dev' / key / 'pending'
        events.mkdir(parents=True)
        (events / 'READY').write_text('exact revision')
        queue = dict(type='disk', source=str(events), path=f'/run/diakonos-events/dev/{key}/pending', shift='true')
        bridge_path = self.home / '.local/state/diakonos/environments/git-bridge' / original['instance']
        bridge_path.mkdir(parents=True)
        bridge = dict(type='disk', source=str(bridge_path), path='/mnt/diakonos-git', shift='true', readonly='true')
        data = self.data()
        devices = data['instances'][original['instance']]['devices']
        devices.update({'events-dev': queue, 'git-bridge': dict(bridge, readonly='false')})
        data['image'] = 'b' * 64
        self.state.write_text(json.dumps(data))
        with patch.dict(os.environ, DIAKONOS_STATE_HOME=str(state)):
            with self.assertRaisesRegex(RuntimeError, 'git-bridge'):
                runtime.lifecycle(self.settings, self.project, 'update')
            devices['git-bridge'] = bridge
            self.state.write_text(json.dumps(data))
            updated = runtime.lifecycle(self.settings, self.project, 'update')
            active = self.data()['instances'][updated['instance']]['devices']
            self.assertEqual(active, devices)
            runtime.lifecycle(self.settings, self.project, 'rollback')
            data = self.data()
            data.update(hide_queue=True, fail_replug=True)
            self.state.write_text(json.dumps(data))
            with self.assertRaisesRegex(RuntimeError, 'config failed'):
                runtime.start(self.settings, self.project)
            before = len(self.data()['calls'])
            self.assertEqual(runtime.start(self.settings, self.project, only_existing=True)['state'], 'running')
            self.assertFalse(any(call[0] in ('start', 'stop') for call in self.data()['calls'][before:]))
            self.assertEqual(self.data()['instances'][original['instance']]['devices']['events-dev'], queue)
            self.assertEqual((events / 'READY').read_text(), 'exact revision')

    def test_legacy_base_update_is_held_and_first_open_starts_old_base(self):
        original = runtime.create(self.settings, self.project)
        key = runtime.project_key(self.project)[1]
        record = runtime.enrolled(self.settings, self.project)
        del record['guest_home']
        runtime.save_enrollment(key, record)
        data = self.data()
        data['image'] = 'b' * 64
        del data['instances'][original['instance']]['devices']['guest-home']
        self.state.write_text(json.dumps(data))
        with self.assertRaisesRegex(RuntimeError, 'safe migration'):
            runtime.lifecycle(self.settings, self.project, 'update')
        record = runtime.enrolled(self.settings, self.project)
        record.pop('hold')
        runtime.save_enrollment(key, record)
        opened = runtime.start(self.settings, self.project)
        self.assertEqual(opened['instance'], original['instance'])
        self.assertEqual(opened['base_update_held'], 'b' * 64)
        self.assertEqual(len(self.data()['instances']), 1)

    def test_unsupported_state_schema_rejected_before_mounting_or_mutating_project(self):
        original = runtime.create(self.settings, self.project)
        data = self.data()
        data.update(image='d' * 64, schema='2')
        self.state.write_text(json.dumps(data))
        with self.assertRaisesRegex(RuntimeError, 'persistent-state schema'):
            runtime.start(self.settings, self.project)
        self.assertEqual(runtime.start(self.settings, self.project)['base'], original['base'])
        self.assertEqual(len(self.data()['instances']), 1)

    def test_failed_mount_removes_the_half_created_instance(self):
        self.state.write_text(json.dumps({'instances': {}, 'calls': [], 'fail_device': True}))
        with self.assertRaises(RuntimeError):
            runtime.create(self.settings, self.project)
        self.assertEqual(self.data()['instances'], {})

    def test_open_ensure_starts_only_existing_environment_and_never_agents(self):
        self.assertEqual(runtime.start(self.settings, self.project, only_existing=True)['state'], 'unmanaged')
        self.assertFalse(self.state.exists())  # Incus was never invoked for an unmanaged project.
        runtime.create(self.settings, self.project)
        self.assertEqual(runtime.start(self.settings, self.project, only_existing=True)['state'], 'running')
        # Agents are never started by the environment controller.
        self.assertFalse(any(c in ('claude', 'codex') for call in self.data()['calls'] for c in call))
        # Reopen repairs the build listener without restarting the environment.
        before = len(self.data()['calls'])
        runtime.configure_build_transport.reset_mock()
        runtime.start(self.settings, self.project, only_existing=True)
        runtime.configure_build_transport.assert_called_once()
        self.assertEqual([c[0] for c in self.data()['calls'][before:]], ['list', 'list'])

    def test_unmanaged_projects_never_invoke_incus_even_when_unavailable_or_outside_home(self):
        broken = dict(self.settings, incus=['/nonexistent/incus'])
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        for project in (self.project, Path(outside.name)):
            self.assertEqual(runtime.start(broken, project, only_existing=True)['state'], 'unmanaged')
            self.assertEqual(runtime.status(broken, project)['state'], 'unmanaged')
            with self.assertRaisesRegex(RuntimeError, 'no managed environment'):
                runtime.stop(broken, project)
        self.assertFalse(self.state.exists())

    def test_enrollment_is_written_on_create_and_removed_on_delete(self):
        runtime.create(self.settings, self.project)
        _, key = runtime.project_key(self.project)
        record = runtime.enrollment(key)
        self.assertEqual(json.loads(record.read_text())['project'], str(self.project))
        self.assertNotIn(str(self.project), [str(p) for p in record.parents])  # outside the repository
        runtime.delete(self.settings, self.project)
        self.assertFalse(record.exists())

    def test_interrupted_create_is_refused_until_deleted(self):
        self.state.write_text(json.dumps({'instances': {}, 'calls': [], 'fail_device': True, 'fail_delete': True}))
        with self.assertRaises(RuntimeError):
            runtime.create(self.settings, self.project)
        self.assertEqual(runtime.status(self.settings, self.project)['state'], 'unmanaged')
        with self.assertRaisesRegex(RuntimeError, 'interrupted create'):
            runtime.create(self.settings, self.project)
        data = self.data(); data['fail_delete'] = False; data['fail_device'] = False
        self.state.write_text(json.dumps(data))
        runtime.delete(self.settings, self.project)
        self.assertEqual(runtime.create(self.settings, self.project)['state'], 'stopped')

    def test_timeout_kills_the_owned_incus_process_and_reports_cleanly(self):
        runtime.create(self.settings, self.project)
        data = self.data(); data['hang'] = 'list'; self.state.write_text(json.dumps(data))
        import time
        started = time.monotonic()
        with patch.object(runtime, 'CALL_TIMEOUT', 0.5), self.assertRaisesRegex(RuntimeError, 'timed out'):
            runtime.status(self.settings, self.project)
        self.assertLess(time.monotonic() - started, 8)
        pid = int(Path(str(self.state) + '.pid').read_text())
        time.sleep(0.2)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_missing_instance_delete_clears_stale_enrollment(self):
        runtime.create(self.settings, self.project)
        data = self.data(); data['instances'] = {}; self.state.write_text(json.dumps(data))
        self.assertEqual(runtime.delete(self.settings, self.project)['state'], 'unmanaged')
        self.assertFalse(runtime.enrollment(runtime.project_key(self.project)[1]).exists())

    def test_changed_incus_project_setting_is_refused_not_retargeted(self):
        runtime.create(self.settings, self.project)
        moved = dict(self.settings, project='other')
        before = len(self.data()['calls'])
        record = runtime.enrollment(runtime.project_key(self.project)[1])
        original = record.read_text()
        for action in (runtime.status, runtime.start, runtime.stop, runtime.create, runtime.delete):
            with self.assertRaisesRegex(RuntimeError, 'left untouched'):
                action(moved, self.project)
        self.assertEqual(len(self.data()['calls']), before)
        self.assertEqual(record.read_text(), original)

    def test_status_during_a_state_transition_reports_instead_of_crashing(self):
        runtime.create(self.settings, self.project)
        data = self.data(); data['transient'] = 3; self.state.write_text(json.dumps(data))
        self.assertEqual(runtime.status(self.settings, self.project)['state'], 'stopped')
        data = self.data(); data['transient'] = 1000; self.state.write_text(json.dumps(data))
        import time
        started = time.monotonic()
        with patch.object(runtime, 'describe', lambda s, n: runtime.__dict__['_describe'](s, n, settle=1.0)), \
             self.assertRaisesRegex(RuntimeError, 'did not settle'):
            runtime.status(self.settings, self.project)
        self.assertLess(time.monotonic() - started, 5)
        # Devices alone being null is also unsettled.
        data = self.data(); data['transient'] = 0; name = next(iter(data['instances']))
        data['instances'][name]['devices'] = None; self.state.write_text(json.dumps(data))
        with patch.object(runtime, 'describe', lambda s, n: runtime.__dict__['_describe'](s, n, settle=0.5)), \
             self.assertRaisesRegex(RuntimeError, 'did not settle'):
            runtime.status(self.settings, self.project)

    def test_explicit_start_requires_created_environment(self):
        with self.assertRaisesRegex(RuntimeError, 'create it first'):
            runtime.start(self.settings, self.project)

    def test_changed_limits_apply_on_next_start_only(self):
        runtime.create(self.settings, self.project)
        runtime.start(self.settings, self.project)
        changed = dict(self.settings, memory='2GiB')
        runtime.start(changed, self.project)
        self.assertEqual(self.instance()['config']['limits.memory'], '21GiB')
        runtime.stop(changed, self.project)
        runtime.start(changed, self.project)
        self.assertEqual(self.instance()['config']['limits.memory'], '2GiB')

    def test_stop_falls_back_to_force_and_keeps_project_files(self):
        (self.project / 'dirty.txt').write_text('unsaved work')
        runtime.create(self.settings, self.project)
        runtime.start(self.settings, self.project)
        data = self.data(); data['hang_stop'] = True; self.state.write_text(json.dumps(data))
        self.assertEqual(runtime.stop(self.settings, self.project)['state'], 'stopped')
        stops = [c for c in self.data()['calls'] if c[0] == 'stop' and len(c) > 4]
        self.assertEqual(len(stops), 2)
        self.assertIn('--force', stops[-1])
        self.assertEqual((self.project / 'dirty.txt').read_text(), 'unsaved work')

    def test_foreign_instance_is_left_untouched(self):
        runtime.create(self.settings, self.project)
        data = self.data()
        self.instance()  # sanity
        name = next(iter(data['instances']))
        data['instances'][name]['config'][runtime.OWNER_KEY] = '/elsewhere'
        self.state.write_text(json.dumps(data))
        for action in (runtime.start, runtime.stop, runtime.delete, runtime.status):
            with self.assertRaisesRegex(RuntimeError, 'left untouched'):
                action(self.settings, self.project)

    def test_delete_requires_stopped_and_keeps_files(self):
        (self.project / 'kept.txt').write_text('x')
        runtime.create(self.settings, self.project)
        runtime.start(self.settings, self.project)
        with self.assertRaisesRegex(RuntimeError, 'Stop the environment'):
            runtime.delete(self.settings, self.project)
        runtime.stop(self.settings, self.project)
        self.assertEqual(runtime.delete(self.settings, self.project)['state'], 'unmanaged')
        self.assertTrue((self.project / 'kept.txt').exists())

    def test_catalog_and_snapshot_cannot_be_mounted_as_a_project(self):
        catalog = self.home/'.local/share/diakonos'
        container = catalog/'projects'/('a'*32)
        container.mkdir(parents=True)
        snapshot = catalog/'snapshots'/'private-copy'
        snapshot.mkdir(parents=True)
        for directory in (catalog/'projects', container, snapshot):
            with self.subTest(directory=directory), self.assertRaisesRegex(RuntimeError, 'one imported project'):
                runtime.create(self.settings, directory)
        self.assertFalse(self.state.exists())

    def test_refuses_home_outside_home_private_directories_ancestors_and_symlinked_roots(self):
        real = self.home / 'elsewhere-claude'
        real.mkdir()
        (self.home / '.claude').symlink_to(real)
        for bad in (self.home, real / 'x', self.home / '.codex', self.home / '.ssh' / 'k',
                    self.home / '.config' / 'app', self.home / '.local', self.home / '.local' / 'share'):
            bad.mkdir(parents=True, exist_ok=True)
            with self.assertRaises(RuntimeError, msg=str(bad)):
                runtime.identity(bad)
        with self.assertRaises(RuntimeError):
            runtime.identity('/tmp')

    def test_settings_reject_unknown_keys_and_shell_strings(self):
        path = self.home / 'env.json'
        with patch.dict(os.environ, DIAKONOS_ENV_CONFIG=str(path)):
            path.write_text(json.dumps({'incus': 'sudo incus'}))
            with self.assertRaises(RuntimeError):
                runtime.config()
            path.write_text(json.dumps({'mounts': ['/home']}))
            with self.assertRaises(RuntimeError):
                runtime.config()
            path.write_text(json.dumps({'memory': '3GiB', 'cpus': 3}))
            self.assertEqual((runtime.config()['memory'], runtime.config()['cpus']), ('3GiB', 3))

    def test_cli_reports_json_and_clean_errors(self):
        env = dict(os.environ, HOME=str(self.home), DIAKONOS_ENV_CONFIG=str(self.home / 'env.json'))
        (self.home / 'env.json').write_text(json.dumps({'incus': self.settings['incus']}))
        run = lambda *a: subprocess.run([sys.executable, str(SCRIPT), *a], env=env, capture_output=True, text=True)
        out = run('status', str(self.project))
        self.assertEqual(json.loads(out.stdout)['state'], 'unmanaged')
        bad = run('start', str(self.project))
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn('Diakonos environment: This project has no managed environment', bad.stderr)
        self.assertNotIn('Traceback', bad.stderr)
        self.assertNotEqual(run('delete', str(self.project)).returncode, 0)

    def test_create_does_not_block_when_caller_keeps_stdin_open(self):
        # The IDE starts the controller with an open stdin pipe that it never writes or closes.
        env = dict(os.environ, HOME=str(self.home), DIAKONOS_ENV_CONFIG=str(self.home / 'env.json'),
                   DIAKONOS_ENV_CALL_TIMEOUT='5')
        (self.home / 'env.json').write_text(json.dumps({'incus': self.settings['incus']}))
        process = subprocess.Popen([sys.executable, str(SCRIPT), 'create', str(self.project)], env=env,
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            process.wait(timeout=20)  # stdin stays open: communicate() would close it
            out, err = process.stdout.read(), process.stderr.read()
        finally:
            process.kill()
            process.wait()
            for stream in (process.stdin, process.stdout, process.stderr):
                stream.close()
        self.assertEqual(process.returncode, 0, err)
        self.assertEqual(json.loads(out)['state'], 'stopped')


if __name__ == '__main__':
    unittest.main()
