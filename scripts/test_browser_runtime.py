"""Check seeds, render device choice, compositor fallback and the Cloak command with stubbed processes."""
from pathlib import Path
import contextlib
import fcntl
import io
import json
import os
import re
import runpy
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

BROWSER = Path(__file__).resolve().parents[1] / 'src/runtime/diakonos-browser.py'
browser = runpy.run_path(str(BROWSER))
SEED = re.compile(r'[1-9][0-9]{0,9}')
EMPTY = 'empty-' + 'a' * 16


class FakeProcess:
    def __init__(self, returncode=None):
        self.returncode = returncode
        self.killed = False

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        self.killed = True
        self.returncode = -9

    def terminate(self):
        self.returncode = -15


class Stubs:
    """Stand-ins for sway, swaymsg and Cloak. `states` maps WLR_RENDERER to up, exit or stuck."""

    def __init__(self, runtime, states):
        self.runtime = runtime
        self.states = states
        self.commands = []
        self.envs = []
        self.processes = []
        self.sockets = []
        self.helpers = []
        self.helper_processes = []
        self.page_processes = []

    def popen(self, command, env=None, **_):
        if str(browser['PAGE_HELPER']) in command:
            # The page helper: it listens on its socket until it is stopped, like the real one.
            Path(command[-1]).unlink(missing_ok=True)
            server = socket.socket(socket.AF_UNIX)
            server.bind(command[-1])
            server.listen()
            self.sockets.append(server)
            process = FakeProcess(None)
            self.page_processes.append(process)
            self.processes.append(process)
            return process
        if command[1:3] == ['-I', str(browser['INPUT_HELPER'])]:
            # The input helper: it listens on its socket until it is stopped, like the real one.
            self.helpers.append(list(command))
            server = socket.socket(socket.AF_UNIX)
            server.bind(command[4])
            server.listen()
            self.sockets.append(server)
            process = FakeProcess(None)
            self.helper_processes.append(process)
            self.processes.append(process)
            return process
        self.commands.append(list(command))
        self.envs.append(dict(env or {}))
        if command[0] == '/usr/bin/sway':
            state = self.states[env['WLR_RENDERER']]
            process = FakeProcess(1 if state == 'exit' else None)
            if state == 'up':
                (self.runtime / 'sway-ipc.1.sock').touch()
                server = socket.socket(socket.AF_UNIX)
                server.bind(str(self.runtime / 'wayland-1'))
                self.sockets.append(server)
        else:
            process = FakeProcess(0)  # Cloak exits at once, so the capture loop does not run
        self.processes.append(process)
        return process

    def run(self, command, **_):
        if command[0] == '/usr/bin/swaymsg':
            display = Path(command[-1].split('> ', 1)[1].strip("'"))
            display.write_text(':7\n')
        return None

    def close(self):
        for server in self.sockets:
            server.close()


class RuntimeTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = self.root / 'state'
        self.runtime_dir = self.root / 'runtime'
        self.runtime_dir.mkdir()
        self.binary = self.root / 'cloak'
        self.binary.write_text('#!/bin/sh\n')
        self.binary.chmod(0o755)
        self.environment(DIAKONOS_BROWSER_RENDER_NODE='/nonexistent/render')
        download = patch.dict(browser['run'].__globals__, {'download_folder': lambda: self.root / 'downloads'})
        download.start()
        self.addCleanup(download.stop)

    def environment(self, **overrides):
        values = {'XDG_STATE_HOME': str(self.state), 'XDG_RUNTIME_DIR': str(self.runtime_dir),
                  'DIAKONOS_CLOAK_BINARY': str(self.binary)} | overrides
        patcher = patch.dict(os.environ, values)
        patcher.start()
        self.addCleanup(patcher.stop)

    def seed_path(self, profile):
        return self.state / 'diakonos' / 'browser' / (profile + '.seed')

    def launch(self, profile, states):
        directory = self.runtime_dir / ('diakonos-browser-' + profile)
        directory.mkdir(exist_ok=True)
        stubs = Stubs(directory, states)
        self.addCleanup(stubs.close)
        sleep = patch.object(time, 'sleep')
        self.sleep = sleep.start()
        self.addCleanup(sleep.stop)
        with patch.object(subprocess, 'Popen', side_effect=stubs.popen), \
                patch.object(subprocess, 'run', side_effect=stubs.run), \
                patch.object(signal, 'signal'):
            browser['run'](profile)
        return stubs


class SeedTest(RuntimeTest):
    def test_persistent_seed_is_created_once_and_reused(self):
        first = browser['fingerprint']('personal')
        self.assertRegex(first, SEED)
        self.assertEqual(browser['fingerprint']('personal'), first)
        path = self.seed_path('personal')
        self.assertEqual(path.parent, self.state / 'diakonos' / 'browser')
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertFalse((path.parent / 'personal').exists())
        self.assertEqual(sorted(p.name for p in path.parent.iterdir()), ['personal.seed'])

    def test_personal_and_work_seeds_differ(self):
        self.assertNotEqual(browser['fingerprint']('personal'), browser['fingerprint']('work'))

    def test_damaged_seed_is_an_error_and_is_not_replaced(self):
        path = self.seed_path('work')
        path.parent.mkdir(parents=True)
        for content in (b'', b'abc\n', b'0\n', b'12\n34\n', b'99999999999\n'):
            with self.subTest(content=content):
                path.write_bytes(content)
                with self.assertRaisesRegex(ValueError, 'damaged'):
                    browser['fingerprint']('work')
                self.assertEqual(path.read_bytes(), content)
        path.write_bytes(b'4242\n')
        path.chmod(0o644)
        with self.assertRaisesRegex(ValueError, 'damaged'):
            browser['fingerprint']('work')
        path.chmod(0o600)
        target = self.root / 'target'
        target.write_bytes(b'4242\n')
        path.unlink()
        path.symlink_to(target)
        with self.assertRaisesRegex(ValueError, 'damaged'):
            browser['fingerprint']('work')
        self.assertTrue(path.is_symlink())

    def test_empty_profile_gets_fresh_seed_and_stores_nothing(self):
        self.assertNotEqual(browser['fingerprint'](EMPTY), browser['fingerprint'](EMPTY))
        self.assertFalse((self.state / 'diakonos').exists())

    def test_empty_run_leaves_no_seed_and_restarts_fresh(self):
        def fingerprint_argument(stubs):
            return next(arg for arg in stubs.commands[1] if arg.startswith('--fingerprint='))

        first = fingerprint_argument(self.launch(EMPTY, {'pixman': 'up'}))
        second = fingerprint_argument(self.launch(EMPTY, {'pixman': 'up'}))
        self.assertNotEqual(first, second)
        self.assertFalse((self.state / 'diakonos').exists())

    def test_persistent_run_reuses_its_seed(self):
        stubs = self.launch('personal', {'pixman': 'up'})
        seed = self.seed_path('personal').read_text().strip()
        self.assertIn('--fingerprint=' + seed, stubs.commands[1])
        stubs = self.launch('personal', {'pixman': 'up'})
        self.assertIn('--fingerprint=' + seed, stubs.commands[1])

    def test_damaged_seed_stops_run_before_any_process_starts(self):
        self.seed_path('personal').parent.mkdir(parents=True)
        self.seed_path('personal').write_text('bad\n')
        with patch.object(subprocess, 'Popen') as popen, self.assertRaisesRegex(ValueError, 'damaged'):
            browser['run']('personal')
        popen.assert_not_called()


class DownloadPreferencesTest(RuntimeTest):
    def setUp(self):
        super().setUp()
        self.profile = self.root / 'profile'
        self.preferences = self.profile / 'Default/Preferences'
        self.preferences.parent.mkdir(parents=True)
        self.destination = self.root / 'Downloads/Diakonos'

    def seed(self):
        browser['seed_download_preferences'](self.profile, self.destination)

    def test_download_location_uses_xdg_config_as_data(self):
        configured = self.root / 'Custom Downloads'
        config = self.root / 'xdg'
        config.mkdir()
        (config / 'user-dirs.dirs').write_text(f'XDG_DOWNLOAD_DIR="{configured}"\n')
        self.environment(XDG_CONFIG_HOME=str(config))
        self.assertEqual(configured / 'Diakonos', browser['download_folder']())
        (config / 'user-dirs.dirs').write_text('XDG_DOWNLOAD_DIR="$HOME/"\n')
        self.assertEqual(Path.home() / 'Downloads/Diakonos', browser['download_folder']())

    def test_seed_fresh_profile_with_private_modes(self):
        self.seed()
        self.assertEqual({'download': {'default_directory': str(self.destination), 'prompt_for_download': False},
                          'savefile': {'default_directory': str(self.destination)}},
                         json.loads(self.preferences.read_text()))
        self.assertEqual(0o600, stat.S_IMODE(self.preferences.stat().st_mode))
        self.assertEqual(0o700, stat.S_IMODE(self.destination.stat().st_mode))

    def test_merge_keeps_user_choice_and_other_settings(self):
        self.preferences.write_text('{"download":{"default_directory":"/old","prompt_for_download":true},"other":42}')
        self.seed()
        prefs = json.loads(self.preferences.read_text())
        self.assertEqual({'default_directory': '/old', 'prompt_for_download': True}, prefs['download'])
        self.assertEqual(42, prefs['other'])
        self.assertEqual({'default_directory': str(self.destination)}, prefs['savefile'])

    def test_invalid_preferences_are_untouched(self):
        for text in ('not JSON', '[]'):
            self.preferences.write_text(text)
            self.seed()
            self.assertEqual(text, self.preferences.read_text())

    def test_symlink_is_not_followed(self):
        target = self.root / 'unrelated'
        target.write_text('{}')
        self.preferences.symlink_to(target)
        with self.assertRaises(OSError):
            self.seed()
        self.assertTrue(self.preferences.is_symlink())
        self.assertEqual('{}', target.read_text())


class LaunchTest(RuntimeTest):
    def test_gpu_compositor_and_cloak_command(self):
        self.environment(DIAKONOS_BROWSER_RENDER_NODE='/dev/null')
        stubs = self.launch('personal', {'gles2': 'up'})
        seed = self.seed_path('personal').read_text().strip()
        directory = self.runtime_dir / 'diakonos-browser-personal'
        browser_command = stubs.commands[1]
        self.assertEqual(stubs.commands[0], ['/usr/bin/sway', '--unsupported-gpu', '-c', str(directory / 'sway.conf')])
        # The browser starts through a shell that places its CDP pipes on fd 3 and fd 4.
        self.assertRegex(browser_command[2], r'exec "\$@" 3<&[0-9]+ 4>&[0-9]+')
        self.assertEqual(browser_command[:4], ['/bin/sh', '-c', browser_command[2], 'sh'])
        self.assertEqual(browser_command[4:], [str(self.binary), '--ozone-platform=x11', '--fingerprint=' + seed,
                         '--fingerprint-screen-width=3840', '--fingerprint-screen-height=2160',
                         '--user-data-dir=' + str(self.state / 'diakonos' / 'browser' / 'personal'),
                         '--no-first-run', '--no-default-browser-check', '--remote-debugging-pipe', 'about:blank'])
        self.assertEqual(stubs.envs[0]['WLR_RENDERER'], 'gles2')
        self.assertEqual(stubs.envs[0]['WLR_RENDER_DRM_DEVICE'], '/dev/null')
        self.assertEqual(stubs.envs[0]['WLR_BACKENDS'], 'headless')
        self.assertEqual(stubs.envs[1]['DISPLAY'], ':7')
        self.assertEqual((directory / 'renderer').read_text(), 'gpu')

    def test_reported_screen_matches_both_capture_limits_for_every_profile(self):
        root = BROWSER.parents[2]
        native = (BROWSER.parent / 'browser/diakonos-frame.h').read_text()
        java = (root / 'src/modules/agents/src/org/diakonos/agents/browser/BrowserCapture.java').read_text()
        for axis in ('WIDTH', 'HEIGHT'):
            limit = re.search(r'#define DKF_MAX_' + axis + r' (\d+)u', native).group(1)
            self.assertEqual(limit, re.search(r'MAX_' + axis + r' = (\d+);', java).group(1))
            for profile in ('personal', 'work', EMPTY):
                with self.subTest(axis=axis, profile=profile):
                    self.assertIn(f'--fingerprint-screen-{axis.lower()}={limit}',
                                  browser['browser_args'](profile, self.binary, '123'))

    def test_failed_gpu_compositor_falls_back_to_software(self):
        self.environment(DIAKONOS_BROWSER_RENDER_NODE='/dev/null')
        stubs = self.launch('personal', {'gles2': 'exit', 'pixman': 'up'})
        directory = self.runtime_dir / 'diakonos-browser-personal'
        self.assertEqual(len(stubs.commands), 3)
        self.assertEqual(stubs.commands[1], ['/usr/bin/sway', '-c', str(directory / 'sway.conf')])
        self.assertEqual(stubs.envs[1]['WLR_RENDERER'], 'pixman')
        self.assertNotIn('WLR_RENDER_DRM_DEVICE', stubs.envs[1])
        self.assertEqual((directory / 'renderer').read_text(), 'software')

    def test_stuck_gpu_compositor_is_bounded_and_killed(self):
        self.environment(DIAKONOS_BROWSER_RENDER_NODE='/dev/null')
        stubs = self.launch('personal', {'gles2': 'stuck', 'pixman': 'up'})
        self.assertTrue(stubs.processes[0].killed)
        self.assertEqual(stubs.commands[1], ['/usr/bin/sway', '-c',
                                             str(self.runtime_dir / 'diakonos-browser-personal' / 'sway.conf')])
        self.assertGreaterEqual(self.sleep.call_count, browser['GPU_ATTEMPTS'])
        self.assertLessEqual(self.sleep.call_count, browser['GPU_ATTEMPTS'] + browser['SOFTWARE_ATTEMPTS'])

    def test_unusable_render_node_uses_software_without_gpu_attempt(self):
        stubs = self.launch('personal', {'pixman': 'up'})
        self.assertEqual(len(stubs.commands), 2)
        self.assertEqual(stubs.commands[0][:2], ['/usr/bin/sway', '-c'])

    def test_start_passes_browser_and_xdg_overrides_to_the_service(self):
        self.environment(DIAKONOS_BROWSER_RENDER_NODE='/dev/null', XDG_CONFIG_HOME=str(self.root))
        calls = []
        with patch.dict(browser['start'].__globals__,
                        {'properties': lambda profile: {'ActiveState': 'inactive'}}), \
                patch.object(subprocess, 'run', side_effect=lambda command, **_: calls.append(command)):
            browser['start']('personal')
        self.assertIn('--setenv=DIAKONOS_CLOAK_BINARY=' + str(self.binary), calls[0])
        self.assertIn('--setenv=DIAKONOS_BROWSER_RENDER_NODE=/dev/null', calls[0])
        self.assertIn('--setenv=XDG_CONFIG_HOME=' + str(self.root), calls[0])


class CloakBinaryTest(RuntimeTest):
    def test_default_path_is_today_s_path(self):
        self.assertEqual(browser['CHROME'], Path.home() / '.local/lib/diakonos-browser/current/chrome')
        with patch.dict(os.environ), patch.dict(browser['cloak_binary'].__globals__, CHROME=self.binary):
            os.environ.pop('DIAKONOS_CLOAK_BINARY')
            self.assertEqual(browser['cloak_binary'](), self.binary)

    def test_override_must_be_an_absolute_executable_file(self):
        plain = self.root / 'plain'
        plain.write_text('x')
        plain.chmod(0o644)
        for value in (str(plain), str(self.root), 'relative/cloak', str(self.root / 'missing')):
            with self.subTest(value=value), patch.dict(os.environ, {'DIAKONOS_CLOAK_BINARY': value}):
                with self.assertRaisesRegex(ValueError, 'executable file'):
                    browser['cloak_binary']()
        with patch.dict(os.environ, {'DIAKONOS_CLOAK_BINARY': str(self.binary)}):
            self.assertEqual(browser['cloak_binary'](), self.binary)


class RenderDeviceTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.sysfs = self.root / 'sys'
        self.nodes = self.root / 'dev'
        self.nodes.mkdir()
        drivers = self.root / 'drivers'
        for name in ('nvidia', 'i915'):
            (drivers / name).mkdir(parents=True)
        for number, driver in (('128', 'nvidia'), ('129', 'i915')):
            (self.sysfs / ('renderD' + number) / 'device').mkdir(parents=True)
            (self.sysfs / ('renderD' + number) / 'device' / 'driver').symlink_to(drivers / driver,
                                                                              target_is_directory=True)
            (self.nodes / ('renderD' + number)).symlink_to('/dev/null')

    def device(self, env=None):
        return browser['render_device'](env={} if env is None else env, sysfs=self.sysfs, device_dir=self.nodes)

    def test_first_supported_driver_in_sorted_order_is_chosen(self):
        self.assertEqual(self.device(), str(self.nodes / 'renderD129'))

    def test_no_supported_driver_means_software(self):
        (self.sysfs / 'renderD129' / 'device' / 'driver').unlink()
        (self.sysfs / 'renderD129' / 'device' / 'driver').symlink_to(self.root / 'drivers' / 'nvidia')
        self.assertIsNone(self.device())

    def test_override_is_used_as_given_and_must_be_usable(self):
        self.assertEqual(self.device({'DIAKONOS_BROWSER_RENDER_NODE': '/dev/null'}), '/dev/null')
        self.assertIsNone(self.device({'DIAKONOS_BROWSER_RENDER_NODE': str(self.root / 'missing')}))


class StatusTest(RuntimeTest):
    def test_status_reports_renderer_and_never_the_seed(self):
        seed = browser['fingerprint']('personal')
        directory = self.runtime_dir / 'diakonos-browser-personal'
        directory.mkdir()
        (directory / 'renderer').write_text('gpu\n')
        with patch.dict(browser['project_status'].__globals__, {
                'project_profile': lambda project, requested: 'personal',
                'project_key': lambda project: 'a' * 16,
                'properties': lambda profile: {'ActiveState': 'active', 'Result': 'success', 'InvocationID': ''},
        }):
            status = browser['project_status'](Path('/test'), 'personal')
        self.assertEqual(status, {'state': 'active', 'result': 'success', 'renderer': 'gpu'})
        self.assertNotIn(seed, json.dumps(status))

    def test_renderer_is_unknown_when_the_browser_is_not_running(self):
        self.assertIsNone(browser['renderer_status']('personal'))


class InputHelperTest(RuntimeTest):
    def test_helper_starts_on_the_private_display_and_stops_with_the_session(self):
        stubs = self.launch('personal', {'pixman': 'up'})
        directory = self.runtime_dir / 'diakonos-browser-personal'
        self.assertEqual(len(stubs.helpers), 1)
        self.assertEqual(stubs.helpers[0][3:], [':7', str(directory / 'input.sock')])
        self.assertEqual(stubs.helpers[0][0], sys.executable)
        self.assertEqual(stubs.helper_processes[0].returncode, -15)  # terminated when the run ends
        self.assertEqual(stubs.commands[-1][4], str(self.binary))  # Cloak still starts after the helper

    def test_helper_that_never_listens_is_killed_and_reported(self):
        directory = self.runtime_dir / 'diakonos-browser-personal'
        directory.mkdir()
        process = FakeProcess(None)
        with patch.object(subprocess, 'Popen', return_value=process), \
                contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, 'did not become ready'):
                browser['start_input'](directory, ':7', {}, attempts=3)
        self.assertEqual(process.returncode, -15)

    def test_helper_that_exits_at_once_is_reported(self):
        directory = self.runtime_dir / 'diakonos-browser-personal'
        directory.mkdir()
        with patch.object(subprocess, 'Popen', return_value=FakeProcess(1)):
            with self.assertRaisesRegex(RuntimeError, 'exited'):
                browser['start_input'](directory, ':7', {})

    def test_dead_helper_is_restarted_then_left_stopped(self):
        directory = self.runtime_dir / 'diakonos-browser-personal'
        directory.mkdir()
        starts = []

        def dying(*_args):
            starts.append(1)
            return FakeProcess(1)

        helper, count = None, 0
        with patch.dict(browser['supervise_input'].__globals__, {'start_input': dying}), \
                contextlib.redirect_stderr(io.StringIO()) as log:
            for _ in range(20):
                helper, count = browser['supervise_input'](helper, count, directory, ':7', {})
        self.assertEqual(len(starts), browser['INPUT_STARTS'])
        self.assertEqual(count, browser['INPUT_STARTS'])
        self.assertIsNone(helper)
        self.assertIn('input helper exited', log.getvalue())

    def test_failed_start_is_reported_and_does_not_stop_the_browser(self):
        directory = self.runtime_dir / 'diakonos-browser-personal'
        directory.mkdir()
        def failing(*_args):
            raise RuntimeError('Input helper did not become ready')

        with patch.dict(browser['supervise_input'].__globals__, {'start_input': failing}), \
                contextlib.redirect_stderr(io.StringIO()) as log:
            self.assertEqual(browser['supervise_input'](None, 0, directory, ':7', {}), (None, 1))
        self.assertIn('input helper unavailable: Input helper did not become ready', log.getvalue())

    def test_stop_input_terminates_a_running_helper_once(self):
        process = FakeProcess(None)
        browser['stop_input'](process)
        self.assertEqual(process.returncode, -15)
        browser['stop_input'](process)  # already exited: nothing else happens
        browser['stop_input'](None)


class FakeHelper:
    """Answers agent batches on a socket with the reply the real helper sends: one line per request."""

    def __init__(self, path, answer):
        self.answer = answer
        self.requests = []  # batches
        self.idles = []  # idle checks, answered by idle_answer
        self.idle_answer = lambda message: {'ok': True, 'epoch': 0}
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.settimeout(0.05)
        self.server.bind(str(path))
        self.server.listen(4)
        self.running = True
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self):
        while self.running:
            try:
                conn, _ = self.server.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            with conn:
                conn.settimeout(5)
                for line in conn.makefile('rb'):
                    message = json.loads(line)
                    if message.get('op') == 'idle':
                        self.idles.append(message)
                        reply = self.idle_answer(message)
                    else:
                        self.requests.append(message)
                        reply = self.answer(message)
                    conn.sendall(json.dumps(reply).encode() + b'\n')

    def steps(self):
        return [step for message in self.requests for step in message['steps']]

    def close(self):
        self.running = False
        self.thread.join(2)
        self.server.close()


OK = {'ok': True}


def sway_tree(output=(1600, 1000), window=(2, 27, 1596, 971), windows=1):
    """sway's tree: one output, and browser windows whose content sits at window_rect inside their container."""
    width, height = output
    x, y, w, h = window
    leaves = [{'type': 'con', 'window': 100 + index, 'window_properties': {'class': 'Chromium'}, 'visible': True,
               'rect': {'x': 0, 'y': 0, 'width': width, 'height': height},
               'window_rect': {'x': x, 'y': y, 'width': w, 'height': h}, 'nodes': []}
              for index in range(windows)]
    return {'type': 'root', 'nodes': [
        {'type': 'output', 'name': 'HEADLESS-1', 'rect': {'x': 0, 'y': 0, 'width': width, 'height': height},
         'nodes': [{'type': 'workspace', 'nodes': leaves}]},
        {'type': 'output', 'name': '__i3', 'rect': {'x': 0, 'y': 0, 'width': 1, 'height': 1}, 'nodes': []}]}


class FakePage:
    """Answers page helper requests on a socket: one JSON line in, the answer out (bytes are sent as they are)."""

    def __init__(self, path, answer):
        self.answer = answer
        self.requests = []
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.settimeout(0.05)
        self.server.bind(str(path))
        self.server.listen(4)
        self.running = True
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self):
        while self.running:
            try:
                conn, _ = self.server.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            with conn:
                conn.settimeout(5)
                request = json.loads(conn.makefile('rb').readline(70000))
                self.requests.append(request)
                reply = self.answer(request)
                conn.sendall(reply if type(reply) is bytes else json.dumps(reply).encode() + b'\n')

    def ops(self):
        return [request['op'] for request in self.requests]

    def close(self):
        self.running = False
        self.thread.join(2)
        self.server.close()


class Completed:
    def __init__(self, stdout):
        self.stdout = stdout


class AgentPageTests(RuntimeTest):
    def setUp(self):
        super().setUp()
        self.directory = self.runtime_dir / 'diakonos-browser-personal'
        self.directory.mkdir()
        (self.directory / 'display').write_text(':7\n')
        (self.directory / 'owner').write_text('a' * 16)
        self.tree = sway_tree()
        self.xdotool = []
        self.page = None
        self.helper = None
        self.answer()
        self.input_answer = lambda message: OK
        self.idle_reply = lambda message: {'ok': True, 'epoch': 0}

        def profile(project, requested):
            if requested not in (None, 'personal'):
                raise ValueError('Browser profile is outside the managed project identity')
            return 'personal'

        patches = [
            patch.dict(browser['project_request'].__globals__, {
                'project_profile': profile,
                'project_key': lambda project: 'a' * 16,
                'properties': lambda profile: {'ActiveState': 'active', 'Result': 'success', 'InvocationID': ''},
                'sway_tree': lambda directory: self.tree,
            }),
            patch.object(subprocess, 'run', side_effect=lambda command, **_: self.xdotool.append(command)),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        self.serve_input()

    def answer(self, **results):
        """Successful results by operation. A (error text) tuple is a refusal. Other operations get {}."""
        def reply(request):
            value = results.get(request['op'], {})
            if type(value) is tuple:
                return {'id': request['id'], 'ok': False, 'error': value[1]}
            return {'id': request['id'], 'ok': True, 'result': value}
        self.page_answer = reply

    def serve_pages(self):
        self.page = FakePage(self.directory / 'cdp.sock', lambda request: self.page_answer(request))
        self.addCleanup(self.page.close)

    def serve_input(self):
        if self.helper is None:
            self.helper = FakeHelper(self.directory / 'input.sock', lambda message: self.input_answer(message))
            self.helper.idle_answer = lambda message: self.idle_reply(message)
            self.addCleanup(self.helper.close)

    def request(self, action, arguments, requested=None):
        return browser['project_request'](Path('/test'), requested or 'personal', action, arguments)

    def rect(self, visible=True, click=(40, 30), viewport=(1596, 850)):
        result = {'ref': 'e1', 'x': 10, 'y': 10, 'width': 60, 'height': 40, 'visible': visible,
                  'viewport': {'width': viewport[0], 'height': viewport[1]}}
        if visible:
            result['click'] = {'x': click[0], 'y': click[1]}
        return result

    def click_steps(self, x, y):
        return [{'op': 'button', 'n': 1, 'down': True, 'x': x, 'y': y},
                {'op': 'button', 'n': 1, 'down': False, 'x': x, 'y': y}]

    def test_pages_are_refused_for_other_profiles_and_other_owners(self):
        self.serve_pages()
        self.serve_input()
        with self.assertRaisesRegex(ValueError, 'outside the managed project identity'):
            self.request('tabs', {}, requested='work')
        (self.directory / 'owner').write_text('b' * 16)
        with self.assertRaisesRegex(ValueError, 'not attached to the selected project'):
            self.request('tabs', {})
        self.assertEqual(self.page.requests, [])
        self.assertEqual(self.helper.requests, [])

    def test_argument_forms_are_exact(self):
        self.serve_pages()
        refused = [
            ('tabs', {'x': 1}), ('tabs', None), ('select_tab', {}), ('select_tab', {'tab': 'T1', 'x': 1}),
            ('navigate', {'url': 'https://example.test/', 'timeout': 3}), ('click', {'x': 1, 'tab': 'T1'}),
            ('click', {'tab': 'T1'}), ('wait', {'tab': 'T1'}), ('observe', {'tab': 'T1', 'what': 'network'}),
            ('dialog', {'tab': 'T1', 'action': 'accept', 'extra': 1}), ('screenshot', {'x': 1}),
            ('new_tab', {'tab': 'T1'}), ('scroll', {'tab': 'T1', 'x': 1, 'direction': 'up', 'amount': 1}),
            ('frobnicate', {}),
        ]
        for action, arguments in refused:
            with self.subTest(action=action, arguments=arguments), self.assertRaisesRegex(ValueError, 'Invalid'):
                self.request(action, arguments)
        self.assertEqual(self.page.requests, [])

    def test_tab_operations_pass_through_to_the_page_helper(self):
        self.serve_pages()
        self.answer(snapshot={'nodes': [], 'truncated': False}, new_tab={'tab': 'T1', 'url': 'about:blank'})
        self.assertEqual(self.request('new_tab', {}), {'tab': 'T1', 'url': 'about:blank'})
        self.assertEqual(self.request('snapshot', {'tab': 'T1'}), {'nodes': [], 'truncated': False})
        self.assertEqual(self.page.requests[-1], {'id': '1', 'op': 'snapshot', 'args': {'tab': 'T1'}})

    def test_navigate_with_a_tab_goes_through_the_page_helper_not_the_address_bar(self):
        self.serve_pages()
        self.serve_input()
        self.answer(navigate={'loaded': True, 'url': 'https://example.test/'})
        self.assertEqual(self.request('navigate', {'url': 'https://example.test/', 'tab': 'T1'}),
                         {'loaded': True, 'url': 'https://example.test/'})
        self.assertEqual(self.helper.requests, [])
        self.assertEqual(self.xdotool, [])

    def test_refused_tab_is_an_error_and_no_input_is_sent(self):
        self.serve_pages()
        self.serve_input()
        self.answer(select_tab=('error', 'Unknown tab'))
        with self.assertRaisesRegex(ValueError, 'Unknown tab'):
            self.request('type', {'text': 'x', 'tab': 'USER1'})
        self.assertEqual(self.page.ops(), ['select_tab'])
        self.assertEqual(self.helper.requests, [])
        self.assertEqual(self.xdotool, [])

    def test_stale_ref_is_refused_before_any_input(self):
        self.serve_pages()
        self.serve_input()
        self.answer(rect=('error', 'Unknown or stale ref'))
        with self.assertRaisesRegex(ValueError, 'stale ref'):
            self.request('click', {'tab': 'T1', 'ref': 'e1'})
        self.assertEqual(self.helper.requests, [])

    def test_ref_click_maps_the_viewport_point_to_the_screen(self):
        self.serve_pages()
        self.serve_input()
        self.answer(rect=self.rect())
        self.assertEqual(self.request('click', {'tab': 'T1', 'ref': 'e1'}), OK)
        # window content at (2, 27) with a 971 px height and a 850 px page: the page starts at 27 + 971 - 850
        self.assertEqual(self.helper.requests[0]['op'], 'batch')
        self.assertEqual(self.helper.steps(), self.click_steps(2 + 40, 27 + 971 - 850 + 30))

    def test_toolbar_height_change_moves_the_click(self):
        self.serve_pages()
        self.serve_input()
        self.answer(rect=self.rect(viewport=(1596, 811)))  # a bookmarks bar makes the page 39 px shorter
        self.request('click', {'tab': 'T1', 'ref': 'e1'})
        self.assertEqual(self.helper.steps(), self.click_steps(42, 27 + 971 - 811 + 30))

    def test_page_with_a_scrollbar_uses_the_reported_viewport(self):
        self.serve_pages()
        self.serve_input()
        self.answer(rect=self.rect(viewport=(1596, 865), click=(40, 30)))  # 850 page + 15 scrollbar
        self.request('click', {'tab': 'T1', 'ref': 'e1'})
        self.assertEqual(self.helper.steps(), self.click_steps(42, 27 + 971 - 865 + 30))

    def test_click_point_outside_the_viewport_is_refused(self):
        self.serve_pages()
        self.serve_input()
        self.answer(rect=self.rect(click=(40, 900)))
        with self.assertRaisesRegex(ValueError, 'outside the page'):
            self.request('click', {'tab': 'T1', 'ref': 'e1'})
        self.assertEqual(self.helper.requests, [])

    def test_element_not_in_view_is_refused(self):
        self.serve_pages()
        self.serve_input()
        self.answer(rect=self.rect(visible=False))
        with self.assertRaisesRegex(ValueError, 'not in view'):
            self.request('click', {'tab': 'T1', 'ref': 'e1'})
        self.assertEqual(self.helper.requests, [])

    def test_resized_output_is_used_for_coordinates_and_mapping(self):
        self.serve_pages()
        self.serve_input()
        self.tree = sway_tree(output=(2560, 1600), window=(2, 27, 2556, 1571))
        self.answer(rect=self.rect(click=(100, 50), viewport=(2556, 850)))
        self.request('click', {'tab': 'T1', 'ref': 'e1'})
        self.assertEqual(self.helper.steps(), self.click_steps(102, 27 + 1571 - 850 + 50))
        self.helper.requests.clear()
        self.assertEqual(self.request('click', {'x': 2000, 'y': 1500}), OK)
        self.assertEqual(self.helper.steps(), self.click_steps(2000, 1500))
        for x, y in ((2560, 10), (10, 1600), (-1, 10)):
            with self.subTest(x=x, y=y), self.assertRaisesRegex(ValueError, 'outside the browser frame'):
                self.request('click', {'x': x, 'y': y})
        self.assertEqual(len(self.helper.requests), 1)

    def test_window_that_is_not_the_only_one_in_front_is_refused(self):
        self.serve_pages()
        self.serve_input()
        self.answer(rect=self.rect())
        for windows in (0, 2):
            self.tree = sway_tree(windows=windows)
            with self.subTest(windows=windows), self.assertRaisesRegex(ValueError, 'exactly one browser window'):
                self.request('click', {'tab': 'T1', 'ref': 'e1'})
        self.assertEqual(self.helper.requests, [])

    def test_page_or_window_that_does_not_fit_is_refused(self):
        self.serve_pages()
        self.serve_input()
        self.answer(rect=self.rect(viewport=(1596, 1000)))  # taller than the window
        with self.assertRaisesRegex(ValueError, 'do not match'):
            self.request('click', {'tab': 'T1', 'ref': 'e1'})
        self.tree = sway_tree(window=(2, 27, 1700, 971))  # wider than the output
        self.answer(rect=self.rect())
        with self.assertRaisesRegex(ValueError, 'do not match'):
            self.request('click', {'tab': 'T1', 'ref': 'e1'})
        self.assertEqual(self.helper.requests, [])

    def test_user_control_stops_the_click_and_is_reported(self):
        self.serve_pages()
        self.serve_input()
        self.input_answer = lambda message: {'ok': False, 'error': 'User has control'}
        self.answer(rect=self.rect())
        with self.assertRaisesRegex(ValueError, 'User has control of the browser'):
            self.request('click', {'tab': 'T1', 'ref': 'e1'})
        self.assertEqual(len(self.helper.requests), 1)

    def test_scroll_of_a_tab_uses_the_centre_of_its_viewport(self):
        self.serve_pages()
        self.serve_input()
        self.answer(viewport={'width': 1596, 'height': 850})
        self.assertEqual(self.request('scroll', {'tab': 'T1', 'direction': 'down', 'amount': 2}), OK)
        self.assertEqual(self.page.ops(), ['select_tab', 'viewport'])
        self.assertEqual(self.helper.steps(), [{'op': 'move', 'x': 2 + 798, 'y': 27 + 971 - 850 + 425},
                                               {'op': 'wheel', 'n': 5, 'count': 2}])

    def test_type_into_a_tab_brings_it_to_the_front_first(self):
        self.serve_pages()
        self.serve_input()
        self.answer(select_tab={})
        self.assertEqual(self.request('type', {'text': 'ab', 'tab': 'T1'}), OK)
        self.assertEqual(self.page.ops(), ['select_tab'])
        self.assertEqual([step['sym'] for step in self.helper.steps()[::2]], ['a', 'b'])

    def test_press_accepts_only_the_fixed_keys(self):
        self.serve_pages()
        self.serve_input()
        for key, keysym in browser['PRESS_KEYS'].items():
            with self.subTest(key=key):
                self.helper.requests.clear()
                self.assertEqual(self.request('press', {'key': key}), OK)
                self.assertEqual(self.helper.steps()[0]['sym'], keysym)
        with self.assertRaisesRegex(ValueError, 'Expected one of'):
            self.request('press', {'key': 'F1'})

    def test_screenshot_of_a_tab_is_taken_by_the_page_helper(self):
        self.serve_pages()
        self.answer(screenshot={'png': 'iVBORw0KGgo='})
        self.assertEqual(self.request('screenshot', {'tab': 'T1'}), {'png': 'iVBORw0KGgo='})
        self.assertEqual(self.page.ops(), ['screenshot'])

    def test_wait_observe_and_dialog_pass_through(self):
        self.serve_pages()
        self.answer(wait={'found': True}, observe={'what': 'console', 'entries': []}, dialog={'ok': True})
        self.assertEqual(self.request('wait', {'tab': 'T1', 'for': 'text', 'text': 'Done'}), {'found': True})
        self.assertEqual(self.request('observe', {'tab': 'T1', 'what': 'console', 'seconds': 2}),
                         {'what': 'console', 'entries': []})
        self.assertEqual(self.request('dialog', {'tab': 'T1', 'action': 'accept', 'prompt_text': 'x'}), {'ok': True})
        self.assertEqual(self.page.requests[-1]['args'], {'tab': 'T1', 'action': 'accept', 'prompt_text': 'x'})

    def test_dead_page_helper_is_a_clear_error_and_input_still_works(self):
        self.serve_input()
        self.assertEqual(self.request('press', {'key': 'Tab'}), OK)  # the browser's input does not need the helper
        path = self.directory / 'cdp.sock'
        for state in ('missing', 'plain file'):
            with self.subTest(state=state):
                path.unlink(missing_ok=True)
                if state == 'plain file':
                    path.write_text('')
                with self.assertRaisesRegex(ValueError, 'Browser page tools are unavailable'):
                    self.request('tabs', {})
                path.unlink(missing_ok=True)

    def test_malformed_page_replies_are_refused(self):
        self.serve_pages()
        replies = [b'not json\n', b'[]\n', {'id': '2', 'ok': True, 'result': {}},
                   {'id': '1', 'ok': 'yes', 'result': {}}, {'id': '1', 'ok': True, 'result': []},
                   {'id': '1', 'ok': False, 'error': 5}]
        for reply in replies:
            with self.subTest(reply=reply):
                self.page_answer = lambda request, reply=reply: reply
                with self.assertRaisesRegex(ValueError, 'malformed'):
                    self.request('tabs', {})

    def test_long_page_error_text_is_clipped(self):
        self.serve_pages()
        self.answer(tabs=('error', 'x' * 500))
        with self.assertRaises(ValueError) as failure:
            self.request('tabs', {})
        self.assertEqual(len(str(failure.exception)), 300)

    def test_page_reply_size_is_limited(self):
        self.serve_pages()
        self.answer(tabs={'text': 'x' * 400})
        with patch.dict(browser['page_call'].__globals__, {'PAGE_REPLY': 200}), \
                self.assertRaisesRegex(ValueError, 'too large'):
            self.request('tabs', {})

    def test_text_and_coordinate_limits_are_unchanged(self):
        self.serve_input()
        refused = [('type', {'text': 'a' * 4097}), ('type', {'text': 'a\nb'}), ('click', {'x': 1, 'y': 1000}),
                   ('scroll', {'x': 1, 'y': 1, 'direction': 'up', 'amount': 11})]
        for action, arguments in refused:
            with self.subTest(action=action), self.assertRaises(ValueError):
                self.request(action, arguments)
        self.assertEqual(self.helper.requests, [])

    def test_sway_tree_must_be_bounded_and_readable(self):
        (self.directory / 'sway-ipc.1.sock').touch()
        real = browser['sway_tree']
        for stdout, pattern in ((b'not json', 'unreadable'), (b'x' * (browser['TREE_BYTES'] + 1), 'too large')):
            with self.subTest(pattern=pattern), patch.object(subprocess, 'run', return_value=Completed(stdout)), \
                    self.assertRaisesRegex(ValueError, pattern):
                real(self.directory)
        with patch.object(subprocess, 'run', side_effect=OSError('no swaymsg')), \
                self.assertRaisesRegex(ValueError, 'Browser display is unavailable'):
            real(self.directory)

    def test_user_activity_stops_every_front_action_before_any_page_call(self):
        self.serve_pages()
        self.idle_reply = lambda message: {'ok': False, 'error': 'User has control'}
        cases = [
            ('select_tab', {'tab': 'T1'}), ('close_tab', {'tab': 'T1'}),
            ('dialog', {'tab': 'T1', 'action': 'accept'}), ('screenshot', {'tab': 'T1'}),
            ('click', {'tab': 'T1', 'ref': 'e1'}), ('click', {'x': 10, 'y': 10}),
            ('type', {'text': 'a'}), ('type', {'text': 'a', 'tab': 'T1'}),
            ('press', {'key': 'Enter'}), ('press', {'key': 'Enter', 'tab': 'T1'}),
            ('scroll', {'x': 1, 'y': 1, 'direction': 'up', 'amount': 1}),
            ('scroll', {'tab': 'T1', 'direction': 'up', 'amount': 1}),
            ('navigate', {'url': 'https://example.test/'}),
        ]
        for action, arguments in cases:
            with self.subTest(action=action, arguments=arguments), \
                    self.assertRaisesRegex(ValueError, 'User has control of the browser'):
                self.request(action, arguments)
        self.assertEqual(self.page.requests, [])
        self.assertEqual(self.helper.requests, [])
        self.assertEqual(self.xdotool, [])

    def test_idle_check_comes_before_the_first_page_call_and_its_epoch_goes_on_every_batch(self):
        self.serve_pages()
        log = []
        self.idle_reply = lambda message: log.append('idle') or {'ok': True, 'epoch': 5}
        self.page_answer = lambda request: log.append('page ' + request['op']) or {
            'id': request['id'], 'ok': True, 'result': self.rect() if request['op'] == 'rect' else {}}
        self.assertEqual(self.request('click', {'tab': 'T1', 'ref': 'e1'}), OK)
        self.assertEqual(log, ['idle', 'page select_tab', 'page rect'])
        self.assertEqual([batch['epoch'] for batch in self.helper.requests], [5])
        log.clear()
        self.assertEqual(self.request('type', {'text': 'x' * 3000}), OK)  # two batches, one epoch
        self.assertEqual([batch['epoch'] for batch in self.helper.requests[1:]], [5, 5])
        self.assertEqual(log, ['idle'])

    def test_xdotool_fallback_needs_the_same_epoch_as_the_action(self):
        self.serve_pages()
        epochs = iter([5, 6])
        self.idle_reply = lambda message: {'ok': True, 'epoch': next(epochs)}
        with self.assertRaisesRegex(ValueError, 'User has control of the browser'):
            self.request('type', {'text': 'déjà'})
        self.assertEqual(self.xdotool, [])
        self.assertEqual(self.helper.requests, [])
        self.idle_reply = lambda message: {'ok': True, 'epoch': 5}
        self.assertEqual(self.request('type', {'text': 'déjà'}), OK)
        self.assertEqual(self.xdotool, [['/usr/bin/xdotool', 'type', '--', 'déjà']])

    def test_read_only_and_background_operations_make_no_idle_check(self):
        self.serve_pages()
        self.idle_reply = lambda message: {'ok': False, 'error': 'User has control'}
        self.answer(tabs={'tabs': []}, snapshot={'nodes': []}, wait={'found': True}, new_tab={'tab': 'T2'},
                    navigate={'loaded': True}, back={'loaded': True}, observe={'what': 'network', 'entries': []})
        for action, arguments in (('tabs', {}), ('snapshot', {'tab': 'T1'}), ('wait', {'tab': 'T1', 'for': 'load'}),
                                  ('new_tab', {}), ('navigate', {'url': 'https://e.test/', 'tab': 'T1'}),
                                  ('back', {'tab': 'T1'}), ('observe', {'tab': 'T1', 'what': 'network', 'seconds': 1})):
            with self.subTest(action=action):
                self.request(action, arguments)
        self.assertEqual(self.helper.idles, [])
        self.assertEqual(len(self.page.requests), 7)

    def test_a_held_action_lock_is_a_clear_refusal_before_any_check(self):
        self.serve_pages()
        with (self.directory / 'input.lock').open('a') as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(ValueError, 'Another browser action is running'):
                self.request('type', {'text': 'a'})
        self.assertEqual(self.helper.idles, [])
        self.assertEqual(self.page.requests, [])
        self.assertEqual(self.helper.requests, [])

    def test_page_helper_that_exits_at_once_leaves_the_browser_running_without_pages(self):
        with patch.object(subprocess, 'Popen', return_value=FakeProcess(1)), patch.object(time, 'sleep'), \
                contextlib.redirect_stderr(io.StringIO()) as log:
            helper, pipes, kept = browser['start_page'](self.directory, {})
        self.assertIsNone(helper)
        self.assertEqual((pipes, kept), ((), ()))
        self.assertIn('agent page tools unavailable', log.getvalue())

    def test_dead_page_helper_is_reported_and_not_restarted(self):
        with contextlib.redirect_stderr(io.StringIO()) as log:
            self.assertIsNone(browser['supervise_page'](FakeProcess(1)))
            self.assertIsNone(browser['supervise_page'](None))
        self.assertIn('agent page helper exited', log.getvalue())

    def test_dead_page_helper_leaves_the_browser_pipe_open_and_drained(self):
        read, write = os.pipe()
        self.addCleanup(os.close, read)
        self.addCleanup(os.close, write)
        capacity = fcntl.fcntl(write, fcntl.F_GETPIPE_SZ)
        os.set_blocking(write, False)
        self.assertEqual(os.write(write, b'x' * capacity), capacity)
        browser['drain_page']((None, read))
        browser['drain_page']((None, read))  # nothing to read is not an error and does not block
        self.assertEqual(os.write(write, b'y' * capacity), capacity)

    def test_browser_starts_with_the_pipes_and_the_helper_is_stopped_with_the_session(self):
        self.helper.close()  # the launch stub listens on the same input socket
        (self.directory / 'input.sock').unlink(missing_ok=True)
        stubs = self.launch('personal', {'pixman': 'up'})
        browser_command = stubs.commands[1]
        self.assertRegex(browser_command[2], r'exec "\$@" 3<&[0-9]+ 4>&[0-9]+')
        self.assertIn('--remote-debugging-pipe', browser_command)
        self.assertEqual(len(stubs.page_processes), 1)
        self.assertEqual(stubs.page_processes[0].returncode, -15)  # terminated when the run ends
        self.assertEqual(stubs.helpers[0][3:], [':7', str(self.runtime_dir / 'diakonos-browser-personal' / 'input.sock')])


class ProjectRequestTest(RuntimeTest):
    def setUp(self):
        super().setUp()
        self.directory = self.runtime_dir / 'diakonos-browser-personal'
        self.directory.mkdir()
        (self.directory / 'frame.png').write_bytes(b'png')
        (self.directory / 'display').write_text(':7\n')
        (self.directory / 'owner').write_text('a' * 16)
        self.xdotool = []
        self.helper = None
        self.answer = lambda message: OK
        patches = [
            patch.dict(browser['project_request'].__globals__, {
                'project_profile': lambda project, requested: 'personal',
                'project_key': lambda project: 'a' * 16,
                'properties': lambda profile: {'ActiveState': 'active', 'Result': 'success', 'InvocationID': ''},
            }),
            patch.object(subprocess, 'run', side_effect=lambda command, **_: self.xdotool.append(command)),
            patch.dict(browser['project_request'].__globals__, {'sway_tree': lambda directory: sway_tree()}),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def serve(self):
        self.helper = FakeHelper(self.directory / 'input.sock', lambda message: self.answer(message))
        self.addCleanup(self.helper.close)

    def request(self, action, arguments):
        return browser['project_request'](Path('/test'), 'personal', action, arguments)

    def downs(self, steps):
        return [step['sym'] for step in steps if step.get('down') is True]

    def test_navigate_is_ctrl_l_then_the_url_then_return_as_agent_batches(self):
        self.serve()
        url = 'https://example.com/a?b=1'
        self.assertEqual(self.request('navigate', {'url': url}), OK)
        for message in self.helper.requests:
            self.assertEqual(set(message), {'src', 'op', 'steps', 'epoch'})
            self.assertEqual(message['epoch'], 0)  # the epoch the idle check returned
            self.assertEqual((message['src'], message['op']), ('agent', 'batch'))
            self.assertLessEqual(len(message['steps']), browser['MAX_BATCH_STEPS'])
        self.assertEqual(self.downs(self.helper.steps()), ['Control_L', 'l'] + list(url) + ['Return'])
        self.assertEqual(self.xdotool, [])
        first = self.helper.steps()[:4]
        self.assertEqual(first, [{'op': 'key', 'sym': 'Control_L', 'down': True},
                                 {'op': 'key', 'sym': 'l', 'down': True},
                                 {'op': 'key', 'sym': 'l', 'down': False},
                                 {'op': 'key', 'sym': 'Control_L', 'down': False}])

    def test_long_ascii_text_is_split_into_whole_key_units(self):
        self.serve()
        text = ('abc XYZ 123 !?' * 300)[:4096]
        self.assertEqual(self.request('type', {'text': text}), OK)
        self.assertGreater(len(self.helper.requests), 1)
        for message in self.helper.requests:
            self.assertLessEqual(len(message['steps']), browser['MAX_BATCH_STEPS'])
            # Every batch leaves nothing down: a key is never split from its release.
            self.assertEqual(len(message['steps']) % 2, 0)
        self.assertEqual(self.downs(self.helper.steps()), list(text))
        self.assertEqual(self.xdotool, [])

    def test_press_click_and_scroll_send_their_steps(self):
        self.serve()
        self.assertEqual(self.request('press', {'key': 'Enter'}), OK)
        self.assertEqual(self.request('press', {'key': 'Tab'}), OK)
        self.assertEqual(self.request('click', {'x': 10, 'y': 20}), OK)
        self.assertEqual(self.request('scroll', {'x': 30, 'y': 40, 'direction': 'up', 'amount': 2}), OK)
        steps = [message['steps'] for message in self.helper.requests]
        self.assertEqual(steps[0], [{'op': 'key', 'sym': 'Return', 'down': True},
                                    {'op': 'key', 'sym': 'Return', 'down': False}])
        self.assertEqual(steps[1][0]['sym'], 'Tab')
        self.assertEqual(steps[2], [{'op': 'button', 'n': 1, 'down': True, 'x': 10, 'y': 20},
                                    {'op': 'button', 'n': 1, 'down': False, 'x': 10, 'y': 20}])
        self.assertEqual(steps[3], [{'op': 'move', 'x': 30, 'y': 40}, {'op': 'wheel', 'n': 4, 'count': 2}])

    def test_refused_batch_stops_the_action(self):
        self.serve()
        self.answer = lambda message: {'ok': False, 'error': 'Batch stopped at step 2: No key for x'}
        with self.assertRaisesRegex(ValueError, 'refused the action: Batch stopped at step 2'):
            self.request('type', {'text': 'x' * 2000})
        self.assertEqual(len(self.helper.requests), 1)

    def test_user_control_is_a_clear_error_and_nothing_else_is_sent(self):
        self.serve()
        self.answer = lambda message: {'ok': False, 'error': 'User has control'}
        with self.assertRaisesRegex(ValueError, 'User has control of the browser'):
            self.request('navigate', {'url': 'https://example.com/'})
        self.assertEqual(len(self.helper.requests), 1)
        self.assertEqual(self.xdotool, [])

    def test_greek_uses_the_helper_and_other_text_xdotool(self):
        self.serve()
        self.assertEqual(self.request('type', {'text': 'Καλημέρα'}), OK)
        self.assertEqual([step['sym'] for step in self.helper.requests[0]['steps'][::2]], list('Καλημέρα'))
        self.helper.requests.clear()
        self.xdotool.clear()
        text = 'déjà vu'
        self.assertEqual(self.request('type', {'text': text}), OK)
        self.assertEqual(self.helper.requests, [])
        self.assertEqual(self.xdotool, [['/usr/bin/xdotool', 'type', '--', text]])

    def test_missing_helper_is_reported_plainly(self):
        with self.assertRaisesRegex(ValueError, 'Browser input is unavailable'):
            self.request('press', {'key': 'Enter'})

    def test_validation_is_unchanged(self):
        self.serve()
        refused = [
            ('type', {'text': ''}), ('type', {'text': 'a\nb'}), ('type', {'text': 'a' * 4097}),
            ('type', {'text': 'αβ' * 2049}), ('press', {'key': 'F1'}),
            ('click', {'x': 1600, 'y': 1}), ('scroll', {'x': 1, 'y': 1, 'direction': 'left', 'amount': 1}),
            ('scroll', {'x': 1, 'y': 1, 'direction': 'up', 'amount': 11}),
            ('navigate', {'url': 'file:///etc/passwd'}), ('navigate', {'url': 'https://u:p@example.test/'}),
            ('navigate', {'url': 'https://example.com/a b'}), ('click', {'x': 1, 'y': 1, 'z': 1}),
        ]
        for action, arguments in refused:
            with self.subTest(action=action, arguments=arguments), self.assertRaises(ValueError):
                self.request(action, arguments)
        self.assertEqual(self.helper.requests, [])
        self.assertEqual(self.xdotool, [])


class FrameTicking(FakeProcess):
    """A browser process that runs for a fixed number of polls, then exits cleanly."""

    def __init__(self, polls):
        super().__init__(None)
        self.polls = polls

    def poll(self):
        if self.returncode is None:
            self.polls -= 1
            if self.polls <= 0:
                self.returncode = 0
        return self.returncode


class FrameStubs(Stubs):
    """Stubs for the frame helper too: 'up' serves its control socket, 'exit' dies at once."""

    def __init__(self, runtime, states, frame_binary, frame_state, polls):
        super().__init__(runtime, states)
        self.binary = Path(os.environ['DIAKONOS_CLOAK_BINARY'])
        self.frame_binary = frame_binary
        self.frame_state = frame_state
        self.polls = polls
        self.frame_commands = []
        self.frame_envs = []
        self.frame_processes = []
        self.grim = []

    def popen(self, command, env=None, **kwargs):
        if command[0] == str(self.frame_binary):
            self.frame_commands.append(list(command))
            self.frame_envs.append(dict(env or {}))
            if self.frame_state == 'exit':
                process = FakeProcess(1)
            else:
                frames = Path(command[command.index('--dir') + 1])
                server = socket.socket(socket.AF_UNIX)
                server.bind(str(frames / 'ctl.sock'))
                server.listen()
                self.sockets.append(server)
                process = FakeProcess(None)
            self.frame_processes.append(process)
            self.processes.append(process)
            return process
        if str(self.binary) in command:  # the browser, possibly behind its pipe-keeping shell wrapper
            process = self.browser = FrameTicking(self.polls)
            self.processes.append(process)
            return process
        return super().popen(command, env=env, **kwargs)

    def run(self, command, **kwargs):
        if command[0] == '/usr/bin/grim':
            self.grim.append(Path(command[-1]).name)
            Path(command[-1]).write_bytes(b'\x89PNG')
            return None
        return super().run(command, **kwargs)


class FrameHelperTest(RuntimeTest):
    def session(self, frame_binary, frame_state='up', polls=6):
        """Run one browser session with the frame helper at frame_binary (which may not exist)."""
        directory = self.runtime_dir / 'diakonos-browser-personal'
        directory.mkdir(exist_ok=True)
        stubs = FrameStubs(directory, {'pixman': 'up'}, frame_binary, frame_state, polls)
        self.addCleanup(stubs.close)
        sleep = patch.object(time, 'sleep')
        sleep.start()
        self.addCleanup(sleep.stop)
        errors = io.StringIO()
        with patch.object(subprocess, 'Popen', side_effect=stubs.popen), \
                patch.object(subprocess, 'run', side_effect=stubs.run), \
                patch.object(signal, 'signal'), \
                patch.dict(browser['run'].__globals__, {'FRAME_HELPER': frame_binary}), \
                contextlib.redirect_stderr(errors):
            browser['run']('personal')
        stubs.errors = errors.getvalue()
        return stubs, directory

    def frame_binary(self):
        binary = self.root / 'diakonos-frame'
        binary.write_text('')
        binary.chmod(0o755)
        return binary

    def test_frame_helper_runs_under_the_session_and_grim_stays_off(self):
        stubs, directory = self.session(self.frame_binary())
        frames = directory / 'frame'
        self.assertEqual(stubs.frame_commands, [[str(self.frame_binary()), '--dir', str(frames)]])
        self.assertEqual(stubs.frame_envs[0]['SWAYSOCK'], str(directory / 'sway-ipc.1.sock'))
        self.assertEqual(stubs.frame_envs[0]['WAYLAND_DISPLAY'], 'wayland-1')
        self.assertEqual(stubs.frame_envs[0]['XDG_RUNTIME_DIR'], str(directory))
        self.assertEqual(stubs.grim, [])
        self.assertFalse((directory / 'frame.png').exists())
        self.assertEqual(stat.S_IMODE(frames.stat().st_mode), 0o700)
        self.assertEqual(stubs.browser.polls, 0)  # the capture loop ran until the browser exited
        self.assertEqual(stubs.frame_processes[0].returncode, -15)  # stopped with the session

    def test_grim_frames_are_used_when_the_frame_helper_is_missing(self):
        stubs, directory = self.session(self.root / 'missing')
        self.assertEqual(stubs.frame_commands, [])
        self.assertGreaterEqual(len(stubs.grim), 1)
        self.assertTrue((directory / 'frame.png').exists())

    def test_frame_helper_that_fails_is_restarted_then_grim_takes_over(self):
        stubs, directory = self.session(self.frame_binary(), frame_state='exit', polls=20)
        self.assertEqual(len(stubs.frame_commands), browser['FRAME_STARTS'])
        self.assertIn('frame helper unavailable', stubs.errors)
        self.assertGreaterEqual(len(stubs.grim), 1)
        self.assertTrue((directory / 'frame.png').exists())

    def test_screenshot_is_taken_on_demand_with_the_session_display(self):
        directory = self.runtime_dir / 'diakonos-browser-personal'
        directory.mkdir()
        server = socket.socket(socket.AF_UNIX)
        server.bind(str(directory / 'wayland-1'))
        self.addCleanup(server.close)
        calls = []

        def grim(command, env=None, **_):
            calls.append((list(command), dict(env)))
            Path(command[-1]).write_bytes(b'\x89PNG')

        with patch.object(subprocess, 'run', side_effect=grim):
            self.assertEqual(browser['screenshot'](directory), b'\x89PNG')
        command, env = calls[0]
        self.assertEqual(command, ['/usr/bin/grim', '-l', '1', str(directory / 'screenshot.png')])
        self.assertEqual(env['WAYLAND_DISPLAY'], 'wayland-1')
        self.assertEqual(env['XDG_RUNTIME_DIR'], str(directory))
        self.assertFalse((directory / 'screenshot.png').exists())

    def test_screenshot_without_a_compositor_is_a_plain_error(self):
        directory = self.runtime_dir / 'diakonos-browser-personal'
        directory.mkdir()
        with self.assertRaisesRegex(ValueError, 'Browser is unavailable'):
            browser['screenshot'](directory)


if __name__ == '__main__':
    unittest.main()
