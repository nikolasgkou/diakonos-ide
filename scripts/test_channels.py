"""Channel transitions, running-build retention, migration, and launcher isolation."""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from channels import ChannelStore


class ChannelsTest(unittest.TestCase):
    def test_detached_agent_keeps_its_hook_installation_alive(self):
        builds = [self.build(f'agent-retention-{n}') for n in range(5)]
        for name, build in zip(('stable', 'stable.previous', 'dev', 'dev.previous'), builds):
            self.store.link(name, build)
        proc = self.home / 'proc'
        process = proc / '1234'
        process.mkdir(parents=True)
        dtach = self.store.root / 'tools/dtach-0.9/bin/dtach'
        (process / 'exe').symlink_to(dtach)
        controller = builds[4] / 'bin/diakonos-agent.py'
        (process / 'cmdline').write_bytes(b'\0'.join(os.fsencode(x) for x in
          [dtach, '-N', '/owned/socket', '-z', '/usr/bin/python3', controller, '_exec', '/owned/launch.json']))
        self.store.proc = proc
        result = self.store.prune()
        self.assertTrue(builds[4].exists())
        self.assertIn(builds[4].name, result['protected'])
        shutil.rmtree(process)
        self.assertIn(builds[4].name, self.store.prune()['removed'])

    def setUp(self):
        base = Path.home() / '.local/lib/diakonos-dev/tests'
        base.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=base)
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.store = ChannelStore(self.home)
        self.store.builds.mkdir(parents=True)

    def build(self, name, legacy=False):
        path = (self.store.root if legacy else self.store.builds) / name
        (path / 'bin').mkdir(parents=True)
        (path / 'product-info.json').write_text(json.dumps({
            'name': 'Diakonos', 'productCode': 'DK', 'buildNumber': '262.8665.337',
            'dataDirectoryName': 'Diakonos2026.2'}))
        shutil.copy('/bin/sleep', path / 'bin/diakonos')
        return path

    def archive(self):
        source = self.build('archive-source')
        archive = self.home / 'build.tar.gz'
        with tarfile.open(archive, 'w:gz') as tar:
            tar.add(source, arcname='Diakonos-262')
        shutil.rmtree(source)
        return archive

    def process(self, build):
        process = subprocess.Popen([str(build / 'bin/diakonos'), '60'])
        def stop():
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=5)
        self.addCleanup(stop)
        return process

    def test_install_promote_rollback_and_idempotence(self):
        old = self.build('old')
        self.store.link('stable', old)
        data = self.home / '.config/Diakonos/Diakonos2026.2/canary'
        data.parent.mkdir(parents=True)
        data.write_bytes(b'stable data')
        stamp = data.stat().st_mtime_ns
        new = self.store.install(self.archive())
        self.assertEqual(self.store.target('stable'), old)
        self.assertEqual(data.read_bytes(), b'stable data')
        self.assertEqual(data.stat().st_mtime_ns, stamp)
        self.assertEqual(self.store.target('dev'), new)
        self.assertTrue(self.store.promote())
        self.assertEqual(self.store.target('stable'), new)
        self.assertEqual(self.store.target('stable.previous'), old)
        self.assertFalse(self.store.promote())
        self.assertEqual(self.store.target('stable.previous'), old)
        start = time.monotonic()
        self.assertEqual(self.store.rollback('stable'), old)
        self.assertLess(time.monotonic() - start, 5)
        self.assertEqual(self.store.target('stable.previous'), new)
        wrapper = self.home / '.local/bin/diakonos'
        stamp = wrapper.stat().st_mtime_ns
        self.store.integrations()
        self.assertEqual(wrapper.stat().st_mtime_ns, stamp)
        self.assertTrue(os.access(wrapper, os.X_OK))
        desktop = (self.home / '.local/share/applications/diakonos-dev.desktop').read_text()
        self.assertIn('StartupWMClass=jetbrains-diakonos', desktop)
        self.assertIn('diakonos-dev" %F', desktop)

    def test_managed_launcher_uses_project_catalog_and_native_adapters(self):
        build = self.build('managed')
        self.store.link('dev', build)
        self.store.integrations()
        launcher = self.home / '.local/bin/diakonos-dev'
        native = build / 'bin/diakonos'
        native.unlink()
        native.write_text("#!/usr/bin/python3\nimport json, os\nprint(json.dumps(dict(os.environ)))\n")
        native.chmod(0o755)
        (build/'bin/air').mkdir()
        runtime = Path(__file__).resolve().parents[1]/'src/runtime/diakonos-env.py'
        shutil.copy(runtime, build/'bin/diakonos-env.py')
        project = self.home/'managed repo'
        worktree = project/'.worktrees/codex'
        worktree.mkdir(parents=True)
        key = hashlib.sha256(os.fsencode(project)).hexdigest()[:16]
        guest = self.home/'.local/share/diakonos/guest-homes'/key
        guest.mkdir(mode=0o700, parents=True)
        marker = self.home/'.local/state/diakonos/environments'/(key+'.json')
        marker.parent.mkdir(parents=True)
        marker.write_text(json.dumps(dict(project=str(project), guest_home='/home/ubuntu')))
        for target in (project, worktree):
            env = json.loads(subprocess.check_output([launcher, target], env=dict(os.environ, HOME=str(self.home))))
            self.assertEqual(env['DIAKONOS_AIR_PROJECT'], str(project))
            for variable, subtree in (('CODEX_HOME', '.codex/sessions'), ('CLAUDE_CONFIG_DIR', '.claude/projects')):
                self.assertEqual((Path(env[variable])/Path(subtree).name).readlink(), guest/subtree)
            self.assertEqual(env['PATH'].split(os.pathsep)[0], str(self.store.root/'dev/bin/air'))
            properties = Path(env['DIAKONOS_PROPERTIES']).read_text()
            self.assertIn('air.codex.appServer.transport.uds=true', properties)
            self.assertEqual(properties.count('idea.config.path='), 1)

        shutil.copy(runtime.with_name('diakonos-scope.py'), build/'bin/diakonos-scope.py')
        profiles = set()
        for scope in ('7f25f34d-7867-49b6-9a7d-71ad9e3ad103', 'ce057eca-732b-4c7a-b683-cff7c9313e16'):
            target = project/'.worktrees'/'issues'/scope/'codex'
            target.mkdir(parents=True)
            env = json.loads(subprocess.check_output([launcher, target], env=dict(os.environ, HOME=str(self.home))))
            self.assertEqual(env['DIAKONOS_AIR_PROJECT'], str(project))
            self.assertEqual(env['DIAKONOS_AIR_SCOPE'], scope)
            profiles.add(env['DIAKONOS_PROPERTIES'])
        self.assertEqual(len(profiles), 2)

        marker.write_text(json.dumps(dict(project=str(project))))
        legacy = json.loads(subprocess.check_output([launcher, worktree], env=dict(os.environ, HOME=str(self.home))))
        self.assertNotIn('DIAKONOS_AIR_PROJECT', legacy)
        marker.write_text(json.dumps(dict(project='wrong')))
        mismatch = subprocess.run([launcher, worktree], env=dict(os.environ, HOME=str(self.home)), capture_output=True)
        self.assertNotEqual(mismatch.returncode, 0)
        self.assertIn(b'registration does not match', mismatch.stderr)

    def test_only_build_pinned_python_relay_holds_its_installation(self):
        old = self.build('legacy-relay')
        current = self.build('channel-relay')
        self.store.link('dev',current)
        listeners = []
        for build, entry in [(old,old), (current,self.store.root/'dev')]:
            adapter = build/'bin/air/codex'
            adapter.parent.mkdir()
            adapter.write_text('import time\nprint("ready",flush=True)\ntime.sleep(60)\n')
            process = subprocess.Popen(['/usr/bin/python3',entry/'bin/air/codex','app-server'],
                                       stdout=subprocess.PIPE,text=True)
            self.addCleanup(process.stdout.close)
            self.addCleanup(process.wait)
            self.addCleanup(process.terminate)
            self.assertEqual(process.stdout.readline().strip(),'ready')
            listeners.append(process)
        self.assertIn(old.name,self.store.prune()['protected'])
        self.store.switch('dev',self.build('next'))
        self.store.switch('dev',self.build('last'))
        self.assertIn(current.name,self.store.prune()['removed'])
        self.assertTrue(old.exists())
        listeners[0].terminate()
        listeners[0].wait(timeout=5)
        self.assertIn(old.name,self.store.prune()['removed'])

    def test_running_build_survives_retention_beyond_four_targets(self):
        builds = [self.build(str(i)) for i in range(6)]
        for name, build in zip(('stable', 'dev', 'stable.previous', 'dev.previous'), builds):
            self.store.link(name, build)
        process = self.process(builds[4])
        result = self.store.prune()
        self.assertIn(str(process.pid), result['running_pids'])
        self.assertEqual(result['removed'], ['5'])
        self.assertTrue(all(p.exists() for p in builds[:5]))
        process.terminate()
        process.wait(timeout=5)
        self.assertEqual(self.store.prune()['removed'], ['4'])

    def test_channel_readers_never_observe_a_missing_target(self):
        first, second = self.build('first'), self.build('second')
        self.store.link('stable', first)
        stop = threading.Event()
        errors = []
        def read():
            while not stop.is_set():
                try:
                    target = (self.store.root / 'stable').resolve(strict=True)
                    if target not in (first, second):
                        errors.append(str(target))
                except OSError as error:
                    errors.append(str(error))
        reader = threading.Thread(target=read)
        reader.start()
        try:
            for i in range(200):
                self.store.switch('stable', (first, second)[i % 2])
        finally:
            stop.set()
            reader.join(timeout=5)
        self.assertFalse(errors)

    def test_future_dev_selector_does_not_change_stable_properties(self):
        stable, dev = self.build('stable'), self.build('dev')
        info = json.loads((dev / 'product-info.json').read_text())
        info['dataDirectoryName'] = 'Diakonos2027.1'
        (dev / 'product-info.json').write_text(json.dumps(info))
        self.store.link('stable', stable)
        self.store.link('dev', dev)
        self.store.integrations()
        self.assertIn('Diakonos2026.2', (self.store.root / 'stable.properties').read_text())
        self.assertNotIn('2027.1', (self.store.root / 'stable.properties').read_text())
        self.assertIn('Diakonos2027.1-dev', (self.store.root / 'dev.properties').read_text())

    def test_toolchain_follows_each_immutable_artifact(self):
        first, second = self.build('first'), self.build('second')
        for build, version in ((first, 'one'), (second, 'two')):
            (build / 'bin/toolchain.json').write_text(json.dumps({'directory': version}))
            tools = self.store.root / 'agents' / version / 'bin'
            tools.mkdir(parents=True)
            for name in ('claude', 'codex'):
                (tools / name).touch()
        self.store.link('stable', first)
        self.store.link('dev', second)
        self.store.integrations()
        self.assertEqual((self.store.root / 'agents/stable').resolve().name, 'one')
        self.assertEqual((self.store.root / 'agents/dev').resolve().name, 'two')
        self.store.promote()
        self.assertEqual((self.store.root / 'agents/stable').resolve().name, 'two')
        self.store.rollback('stable')
        self.assertEqual((self.store.root / 'agents/stable').resolve().name, 'one')

    def test_migration_refuses_running_then_records_and_removes_only_m1_data(self):
        old = self.build('legacy', legacy=True)
        (self.store.root / 'current').symlink_to(old.name)
        data = self.store.root / 'config'
        data.mkdir()
        (data / 'test').write_bytes(b'12345')
        preserved = self.store.root / 'unrelated'
        preserved.write_text('keep')
        process = self.process(old)
        with self.assertRaisesRegex(RuntimeError, 'waits for Diakonos'):
            self.store.migrate()
        self.assertTrue(data.exists())
        process.terminate()
        process.wait(timeout=5)
        result = self.store.migrate()
        self.assertEqual(result['sizes_bytes'], {'config': 5})
        self.assertTrue(result['complete'])
        self.assertFalse(data.exists())
        self.assertFalse((self.store.root / 'current').is_symlink())
        self.assertTrue(preserved.exists())
        self.assertEqual(self.store.target('stable').name, 'legacy')
        self.assertEqual(self.store.migrate(), {'already_migrated': True})

    def test_wrappers_isolate_vm_options_runtime_and_default_project(self):
        build = self.build('shared')
        for channel in ('stable', 'dev'):
            self.store.link(channel, build)
        self.store.integrations()
        calls = []
        for name in ('diakonos', 'diakonos-dev'):
            wrapper = self.home / '.local/bin' / name
            def execve(native, args, env):
                calls.append((native, args, env))
                raise SystemExit(0)
            with patch.object(Path, 'home', return_value=self.home), \
                 patch('sys.argv', [str(wrapper)]), patch('os.execve', side_effect=execve), \
                 patch.dict(os.environ, {'DIAKONOS_VM_OPTIONS': '/unrelated', 'DIAKONOS_JDK': '/unrelated'}):
                with self.assertRaises(SystemExit):
                    runpy.run_path(str(wrapper), run_name='__main__')
        stable, dev = calls
        self.assertEqual(stable[0], str(build / 'bin/diakonos'))
        self.assertEqual(stable[1], [stable[0]])
        self.assertIn('/diakonos-dev/projects/default', dev[1][1])
        for key in ('DIAKONOS_PROPERTIES', 'DIAKONOS_VM_OPTIONS'):
            self.assertNotEqual(stable[2][key], dev[2][key])
        self.assertEqual(dev[2]['DIAKONOS_JDK'], str(build / 'jbr'))
        self.assertIn('Diakonos2026.2-dev', dev[2]['DIAKONOS_VM_OPTIONS'])
        self.assertIn('ide.config.folder.in.title=true', (self.store.root / 'dev.properties').read_text())


class FrameHelperBuildTest(unittest.TestCase):
    """compile_frame builds diakonos-frame from the shipped sources, and a failure only reports one line."""

    def setUp(self):
        base = Path.home() / '.local/lib/diakonos-dev/tests'
        base.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=base)
        self.addCleanup(self.temp.cleanup)
        self.store = ChannelStore(Path(self.temp.name))
        self.store.builds.mkdir(parents=True)

    def test_missing_sources_fail_with_one_line_and_leave_no_binary(self):
        build = self.store.builds / 'no-sources'
        (build / 'bin').mkdir(parents=True)
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            self.store.compile_frame(build)
        self.assertEqual(len(errors.getvalue().splitlines()), 1)
        self.assertIn('the browser will use screenshots instead', errors.getvalue())
        self.assertEqual(sorted(p.name for p in (build / 'bin').iterdir()), [])

    @unittest.skipUnless(shutil.which('cc') and shutil.which('pkg-config') and shutil.which('wayland-scanner')
                         and subprocess.run(['pkg-config', '--exists', 'wayland-client']).returncode == 0,
                         'the frame helper needs cc, pkg-config, wayland-scanner and wayland-client')
    def test_shipped_sources_compile_into_bin(self):
        source = Path(__file__).resolve().parents[1] / 'src/runtime/browser'
        build = self.store.builds / 'with-sources'
        target = build / 'bin/browser'
        (target / 'protocols').mkdir(parents=True)
        for name in ('build.sh', 'diakonos-frame.c', 'diakonos-frame.h'):
            shutil.copy(source / name, target / name)
        for name in ('ext-image-capture-source-v1.xml', 'ext-image-copy-capture-v1.xml'):
            shutil.copy(source / 'protocols' / name, target / 'protocols' / name)
        self.store.compile_frame(build)
        self.assertTrue((build / 'bin/diakonos-frame').is_file())
        self.assertTrue(os.access(build / 'bin/diakonos-frame', os.X_OK))
        self.assertFalse((build / 'bin/.diakonos-frame.new').exists())


if __name__ == '__main__':
    unittest.main()
