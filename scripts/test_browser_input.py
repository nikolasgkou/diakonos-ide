#!/usr/bin/env python3
"""Tests for src/runtime/diakonos-browser-input.py on a private Xvfb with real XTEST events.

Every test starts its own Xvfb on a free display number from 90 to 189, its own python-xlib
window that records what it receives, and its own helper process. DISPLAY and WAYLAND_DISPLAY are removed
from every child environment, so the user's display is never used.
"""
import contextlib
import json
import os
from pathlib import Path
import random
import runpy
import select
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import unittest

from Xlib import X, XK
from Xlib import display as xdisplay
from Xlib import error as xerror

HELPER = Path(__file__).resolve().parents[1] / 'src/runtime/diakonos-browser-input.py'
SHIFT_KEYSYMS = {XK.XK_Shift_L, XK.XK_Shift_R}
BUTTON_MASK = X.Button1Mask | X.Button2Mask | X.Button3Mask | X.Button4Mask | X.Button5Mask


def clean_env():
    return {key: value for key, value in os.environ.items() if key not in ('DISPLAY', 'WAYLAND_DISPLAY')}


def wait_until(predicate, timeout=15.0):
    deadline = time.monotonic() + timeout
    while True:
        result = predicate()
        if result or time.monotonic() > deadline:
            return result
        time.sleep(0.02)


def open_display(name, timeout=10.0):
    """Connect to the test server, retrying while Xvfb is still settling after a connection ends."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            return xdisplay.Display(name)
        except (xerror.DisplayError, xerror.ConnectionClosedError, OSError):
            if time.monotonic() > deadline:
                raise
            time.sleep(0.05)


def quietly(action):
    with contextlib.suppress(Exception):
        action()


class Xserver:
    """A private Xvfb that this test started and will stop.

    The number is chosen here in 90-189 and checked against lock and socket files, not left to
    -displayfd: another X server (a Wayland session's Xwayland) can take the same number at the same
    time. The server is used only after its lock file names the process this test started.
    """

    def __init__(self):
        self.process = None
        self.number = None
        self.name = None
        self.log = None
        self.owned = False  # True once the lock named this process and it accepted a connection
        errors = []
        for number in random.sample(range(90, 190), 8):
            if os.path.exists(f'/tmp/.X{number}-lock') or os.path.exists(f'/tmp/.X11-unix/X{number}'):
                continue
            try:
                self.start(number)
                return
            except RuntimeError as failure:
                errors.append(str(failure))
                self.stop()
        raise RuntimeError('\n'.join(errors) or 'No free display number in 90-189')

    def start(self, number):
        self.number = number
        self.name = f':{number}'
        self.log = tempfile.TemporaryFile()
        self.process = subprocess.Popen(
            ['Xvfb', self.name, '-nolisten', 'tcp', '-noreset', '-screen', '0', '800x600x24'],
            env=clean_env(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=self.log)
        deadline = time.monotonic() + 10
        while not self.owns_lock():
            if self.process.poll() is not None:
                raise RuntimeError(f'Xvfb {self.name} exited without its lock' + self.diagnostics())
            if time.monotonic() > deadline:
                raise RuntimeError(f'Xvfb {self.name} did not take its lock' + self.diagnostics())
            time.sleep(0.02)
        # Xvfb can report readiness a moment before it accepts connections.
        try:
            open_display(self.name).close()
        except (xerror.DisplayError, xerror.ConnectionClosedError, OSError) as failure:
            raise RuntimeError(f'Xvfb {self.name} did not accept connections: {failure}'
                               + self.diagnostics()) from failure
        if not self.owns_lock():
            raise RuntimeError(f'Xvfb {self.name} lost its lock while starting' + self.diagnostics())
        self.owned = True

    def owns_lock(self):
        try:
            with open(f'/tmp/.X{self.number}-lock') as lock:
                return lock.read().strip() == str(self.process.pid)
        except FileNotFoundError:
            return False

    def diagnostics(self):
        state = 'running' if self.process.poll() is None else f'exited {self.process.returncode}'
        self.log.seek(0)
        return f'\nXvfb is {state}; its log:\n' + self.log.read().decode(errors='replace')

    def stop(self):
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        # Xvfb removes its own lock and socket on a normal exit. After a kill they stay, so remove
        # them only for a server this test started, and only while they still name it.
        if self.owned and self.owns_lock():
            for path in (f'/tmp/.X{self.number}-lock', f'/tmp/.X11-unix/X{self.number}'):
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(path)
        if self.log is not None:
            self.log.close()
        self.owned = False


class Recorder:
    """A window without a window manager that records the input it receives, in server order."""

    def __init__(self, name):
        self.display = open_display(name)
        screen = self.display.screen()
        self.window = screen.root.create_window(
            0, 0, 400, 300, 0, screen.root_depth, X.InputOutput, X.CopyFromParent,
            event_mask=X.KeyPressMask | X.KeyReleaseMask | X.ButtonPressMask
            | X.ButtonReleaseMask | X.PointerMotionMask)
        self.window.map()
        self.display.sync()
        if not wait_until(lambda: self.window.get_attributes().map_state == X.IsViewable):
            raise RuntimeError('Test window did not map')
        self.display.set_input_focus(self.window, X.RevertToParent, X.CurrentTime)
        self.display.sync()
        self.events = []
        self.lock = threading.Lock()
        self.running = True
        self.failure = None
        self.thread = threading.Thread(target=self.pump, daemon=True)
        self.thread.start()

    def pump(self):
        try:
            while self.running:
                # Drain on every cycle: python-xlib can hold events from an earlier read, and then the
                # socket is not readable even though events are waiting.
                select.select([self.display.fileno()], [], [], 0.005)
                while self.display.pending_events():
                    self.record(self.display.next_event())
        except Exception:
            # The X server is gone (expected in the Xvfb-death test) or the recorder broke. Keep the
            # traceback so that a test reading events reports it instead of waiting for events forever.
            self.failure = traceback.format_exc()
            self.running = False

    def record(self, event):
        if event.type in (X.KeyPress, X.KeyRelease):
            kind = 'press' if event.type == X.KeyPress else 'release'
            item = ('key', kind, self.display.keycode_to_keysym(event.detail, 0),
                    bool(event.state & X.ShiftMask), bool(event.state & X.ControlMask))
        elif event.type in (X.ButtonPress, X.ButtonRelease):
            kind = 'press' if event.type == X.ButtonPress else 'release'
            item = ('button', kind, event.detail, event.root_x, event.root_y)
        elif event.type == X.MotionNotify:
            item = ('motion', event.root_x, event.root_y)
        else:
            return
        with self.lock:
            self.events.append(item)

    def snapshot(self):
        if self.failure is not None:
            raise RuntimeError('The test window stopped recording:\n' + self.failure)
        with self.lock:
            return list(self.events)

    def stop(self):
        self.running = False
        self.thread.join(2)
        quietly(self.display.close)


class Client:
    """One JSON-lines connection to the helper."""

    def __init__(self, sock):
        self.sock = sock
        self.buffer = b''

    def send(self, *messages):
        self.send_raw(b''.join(json.dumps(message).encode('utf-8') + b'\n' for message in messages))

    def send_raw(self, data):
        self.sock.sendall(data)

    def read(self):
        while b'\n' not in self.buffer:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise EOFError('The helper closed the connection')
            self.buffer += chunk
        line, self.buffer = self.buffer.split(b'\n', 1)
        return json.loads(line)

    def call(self, message):
        self.send(message)
        return self.read()

    def close(self):
        self.sock.close()


OK = {'ok': True}
QUIET = 2.0  # the helper's USER_QUIET default; test_quiet_time_default checks the two agree


def key(sym, down, src='user'):
    return {'src': src, 'op': 'key', 'sym': sym, 'down': down}


def move(x, y, src='user'):
    return {'src': src, 'op': 'move', 'x': x, 'y': y}


def button(n, down, x, y, src='user'):
    return {'src': src, 'op': 'button', 'n': n, 'down': down, 'x': x, 'y': y}


def tap(sym):
    return [key(sym, True), key(sym, False)]


class BrowserInputTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.mkdtemp(prefix='browser-input-test-')
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.path = os.path.join(self.directory, 'input.sock')
        self.xserver = Xserver()
        self.addCleanup(self.xserver.stop)
        self.recorder = Recorder(self.xserver.name)
        self.addCleanup(self.recorder.stop)
        self.probe = open_display(self.xserver.name)
        self.addCleanup(quietly, self.probe.close)
        # Runs before the probe closes, after every helper started by a test has stopped.
        self.addCleanup(self.assert_nothing_held)

    def assert_nothing_held(self):
        if self.xserver.process.poll() is not None:
            return
        self.assertEqual(self.held_keycodes(), set())
        self.assertEqual(self.probe.screen().root.query_pointer().mask & BUTTON_MASK, 0)

    def wait_quiet(self):
        """Wait out the real quiet time after a user message: the only test sleep on the default."""
        time.sleep(QUIET + 0.1)

    # Helper processes and connections

    def start_helper(self, path=None):
        process = subprocess.Popen([sys.executable, '-I', str(HELPER), self.xserver.name, path or self.path],
                                   env=clean_env(), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.addCleanup(self.finish_helper, process)
        return process

    def finish_helper(self, process):
        if process.poll() is None:
            process.send_signal(signal.SIGTERM)
            try:
                process.wait(5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        process.stderr.close()

    def connect(self, path=None):
        deadline = time.monotonic() + 5
        while True:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(5)
            try:
                sock.connect(path or self.path)
            except OSError:
                sock.close()
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.02)
                continue
            client = Client(sock)
            self.addCleanup(client.close)
            return client

    # Observations, from the test's own connection to the X server

    def keycode(self, sym):
        return self.probe.keysym_to_keycode(XK.string_to_keysym(sym))

    def held_keycodes(self):
        bits = self.probe.query_keymap()
        return {code for code in range(8, 256) if bits[code >> 3] >> (code & 7) & 1}

    def pointer(self):
        info = self.probe.screen().root.query_pointer()
        return info.root_x, info.root_y

    def button_mask(self):
        return self.probe.screen().root.query_pointer().mask & BUTTON_MASK

    def key_events(self):
        """Key events without Shift itself: (kind, keysym without Shift, shifted, ctrl)."""
        return [(e[1], e[2], e[3], e[4]) for e in self.recorder.snapshot()
                if e[0] == 'key' and e[2] not in SHIFT_KEYSYMS]

    def shift_events(self):
        return [e[1] for e in self.recorder.snapshot() if e[0] == 'key' and e[2] in SHIFT_KEYSYMS]

    def presses(self, sym):
        return sum(1 for e in self.key_events() if e[0] == 'press' and e[1] == ord(sym))

    def motions(self):
        return [e for e in self.recorder.snapshot() if e[0] == 'motion']

    # Tests

    def test_socket_is_private_to_this_user(self):
        self.start_helper()
        self.connect()
        info = os.lstat(self.path)
        self.assertTrue(stat.S_ISSOCK(info.st_mode))
        self.assertEqual(stat.S_IMODE(info.st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.lstat(self.directory).st_mode), 0o700)

    def test_second_helper_is_refused_while_first_listens(self):
        first = self.start_helper()
        self.connect()
        second = self.start_helper()
        self.assertEqual(second.wait(5), 1)
        self.assertIn('already listening', second.stderr.read().decode())
        self.assertEqual(self.connect().call({'src': 'agent', 'op': 'release_all'}), OK)
        self.assertIsNone(first.poll())

    def test_unsafe_existing_paths_are_refused(self):
        with open(self.path, 'w') as regular:
            regular.write('keep me')
        process = self.start_helper()
        self.assertEqual(process.wait(5), 1)
        self.assertIn('Refusing', process.stderr.read().decode())
        with open(self.path) as regular:
            self.assertEqual(regular.read(), 'keep me')
        os.unlink(self.path)

        shared = os.path.join(self.directory, 'shared')
        os.mkdir(shared)
        os.chmod(shared, 0o770)
        process = self.start_helper(os.path.join(shared, 'input.sock'))
        self.assertEqual(process.wait(5), 1)
        self.assertIn('Socket directory', process.stderr.read().decode())

    def test_stale_socket_is_replaced(self):
        stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stale.bind(self.path)
        stale.close()
        self.start_helper()
        self.assertEqual(self.connect().call({'src': 'agent', 'op': 'release_all'}), OK)

    def test_key_events_keep_order_and_every_message_is_answered(self):
        self.start_helper()
        client = self.connect()
        text = 'hello world 42' * 30
        messages = []
        for char in text:
            messages += [key(char, True), key(char, False)]
        client.send(*messages)
        self.assertEqual([client.read() for _ in messages], [OK] * len(messages))
        expected = []
        for char in text:
            expected += [('press', ord(char), False, False), ('release', ord(char), False, False)]
        self.assertTrue(wait_until(lambda: len(self.key_events()) >= len(expected)),
                        msg=f'{len(self.key_events())} of {len(expected)} key events recorded')
        self.assertEqual(self.key_events(), expected)

    def test_move_burst_is_coalesced_to_the_last_position(self):
        self.start_helper()
        client = self.connect()
        moves = [move(10 + i, 20 + i % 100) for i in range(200)]
        client.send(*moves)
        self.assertEqual([client.read() for _ in moves], [OK] * len(moves))
        last = (moves[-1]['x'], moves[-1]['y'])
        self.assertTrue(wait_until(lambda: ('motion',) + last in self.recorder.snapshot()))
        self.assertEqual(self.pointer(), last)
        self.assertLessEqual(len(self.motions()), 5)

    def test_buttons_and_wheel(self):
        self.start_helper()
        client = self.connect()
        self.assertEqual(client.call(move(120, 130)), OK)
        expected = []
        for n in (1, 2, 3, 8, 9):
            client.send(button(n, True, 120, 130), button(n, False, 120, 130))
            self.assertEqual([client.read(), client.read()], [OK, OK])
            expected += [('button', 'press', n, 120, 130), ('button', 'release', n, 120, 130)]
        client.send({'src': 'user', 'op': 'wheel', 'n': 5, 'count': 3},
                    {'src': 'user', 'op': 'wheel', 'n': 4, 'count': 2})
        self.assertEqual([client.read(), client.read()], [OK, OK])
        for n, count in ((5, 3), (4, 2)):
            expected += [('button', kind, n, 120, 130) for _ in range(count)
                         for kind in ('press', 'release')]
        self.assertTrue(wait_until(lambda: len([e for e in self.recorder.snapshot() if e[0] == 'button'])
                                   >= len(expected)))
        self.assertEqual([e for e in self.recorder.snapshot() if e[0] == 'button'], expected)

    def test_shifted_characters_do_not_leave_shift_held(self):
        self.start_helper()
        client = self.connect()
        messages = []
        for char in 'A!a':
            messages += [key(char, True), key(char, False)]
        client.send(*messages)
        self.assertEqual([client.read() for _ in messages], [OK] * len(messages))
        expected = [
            ('press', ord('a'), True, False), ('release', ord('a'), True, False),
            ('press', ord('1'), True, False), ('release', ord('1'), True, False),
            ('press', ord('a'), False, False), ('release', ord('a'), False, False),
        ]
        self.assertTrue(wait_until(lambda: len(self.key_events()) >= len(expected)))
        self.assertEqual(self.key_events(), expected)
        # The helper pressed and released Shift once for each shifted character.
        self.assertTrue(wait_until(lambda: len(self.shift_events()) >= 4))
        self.assertEqual(self.shift_events(), ['press', 'release', 'press', 'release'])
        self.assertTrue(wait_until(lambda: not self.held_keycodes()))

    def test_ctrl_c_uses_the_held_modifier(self):
        self.start_helper()
        client = self.connect()
        messages = [key('Control_L', True), key('c', True), key('c', False), key('Control_L', False)]
        client.send(*messages)
        self.assertEqual([client.read() for _ in messages], [OK] * len(messages))
        self.assertTrue(wait_until(lambda: ('release', ord('c'), False, True) in self.key_events()),
                        msg=f'recorded: {self.recorder.snapshot()}')
        self.assertIn(('press', ord('c'), False, True), self.key_events())

    def test_disconnect_releases_held_keys_and_buttons(self):
        self.start_helper()
        client = self.connect()
        client.send(button(1, True, 50, 50), key('x', True))
        self.assertEqual([client.read(), client.read()], [OK, OK])
        self.assertTrue(wait_until(lambda: self.keycode('x') in self.held_keycodes()
                                   and self.button_mask() & X.Button1Mask))
        client.close()
        self.assertTrue(wait_until(lambda: not self.held_keycodes() and not self.button_mask()))
        self.assertTrue(wait_until(lambda: ('button', 'release', 1, 50, 50) in self.recorder.snapshot()
                                   and ('key', 'release', ord('x'), False, False) in self.recorder.snapshot()))

    def test_sigterm_releases_everything_and_removes_socket(self):
        helper = self.start_helper()
        client = self.connect()
        client.send(button(3, True, 50, 50), key('x', True))
        self.assertEqual([client.read(), client.read()], [OK, OK])
        self.assertTrue(wait_until(lambda: self.keycode('x') in self.held_keycodes()
                                   and self.button_mask() & X.Button3Mask))
        helper.send_signal(signal.SIGTERM)
        self.assertEqual(helper.wait(5), 0)
        self.assertFalse(os.path.exists(self.path))
        self.assertTrue(wait_until(lambda: not self.held_keycodes() and not self.button_mask()))

    def test_user_interrupts_an_agent_batch(self):
        self.start_helper()
        agent = self.connect()
        user = self.connect()
        steps = [key('x', down) for _ in range(2000) for down in (True, False)]
        agent.send({'src': 'agent', 'op': 'batch', 'steps': steps})
        self.assertTrue(wait_until(lambda: self.presses('x') >= 10))
        self.assertEqual(user.call({'src': 'user', 'op': 'release_all'}), OK)
        self.assertEqual(agent.read(), {'ok': False, 'error': 'User has control'})
        self.assertLess(self.presses('x'), 2000)
        self.assertTrue(wait_until(lambda: self.keycode('x') not in self.held_keycodes()))

    def test_batch_does_not_start_while_user_holds_a_key(self):
        self.start_helper()
        agent = self.connect()
        user = self.connect()
        self.assertEqual(user.call(key('x', True, 'user')), OK)
        batch = {'src': 'agent', 'op': 'batch', 'steps': tap('x')}
        self.assertEqual(agent.call(batch), {'ok': False, 'error': 'User has control'})
        self.assertEqual(user.call(key('x', False, 'user')), OK)
        self.wait_quiet()
        self.assertEqual(agent.call(batch), OK)
        self.assertTrue(wait_until(lambda: self.presses('x') == 2))

    def test_batch_does_not_start_while_user_holds_a_button(self):
        self.start_helper()
        agent = self.connect()
        user = self.connect()
        self.assertEqual(user.call(button(1, True, 60, 60, 'user')), OK)
        batch = {'src': 'agent', 'op': 'batch', 'steps': [button(2, True, 60, 60), button(2, False, 60, 60)]}
        self.assertEqual(agent.call(batch), {'ok': False, 'error': 'User has control'})
        self.assertEqual(user.call(button(1, False, 60, 60, 'user')), OK)
        self.wait_quiet()
        self.assertEqual(agent.call(batch), OK)
        self.assertTrue(wait_until(lambda: ('button', 'release', 2, 60, 60) in self.recorder.snapshot()))
        presses = [e for e in self.recorder.snapshot() if e == ('button', 'press', 2, 60, 60)]
        self.assertEqual(len(presses), 1)  # the refused batch sent nothing

    def test_quiet_time_default(self):
        spec = runpy.run_path(str(HELPER))
        self.assertEqual(spec['USER_QUIET'], QUIET)

    def test_user_key_refuses_batches_and_idle_until_the_quiet_time_then_epoch_is_checked(self):
        self.start_helper()
        agent = self.connect()
        user = self.connect()
        batch = {'src': 'agent', 'op': 'batch', 'steps': tap('x')}
        idle = {'src': 'agent', 'op': 'idle'}
        self.assertEqual(user.call(key('x', True, 'user')), OK)
        self.assertEqual(user.call(key('x', False, 'user')), OK)
        # Nothing is held any more, but the user has just typed: both are refused right away.
        self.assertEqual(agent.call(batch), {'ok': False, 'error': 'User has control'})
        self.assertEqual(agent.call(idle), {'ok': False, 'error': 'User has control'})
        self.wait_quiet()
        self.assertEqual(agent.call(idle), {'ok': True, 'epoch': 2})  # the two user messages
        stale = dict(batch, epoch=1)
        self.assertEqual(agent.call(stale), {'ok': False, 'error': 'User has control'})
        self.assertTrue(wait_until(lambda: self.presses('x') >= 1))  # the recorder reads X on its own thread
        self.assertEqual(self.presses('x'), 1)  # only the user's own press reached X
        current = dict(batch, epoch=2)
        self.assertEqual(agent.call(current), OK)
        self.assertEqual(agent.call(current), OK)  # agent batches do not count as user activity
        self.assertEqual(agent.call(idle), {'ok': True, 'epoch': 2})
        self.assertTrue(wait_until(lambda: self.presses('x') == 3))

    def test_user_motion_and_wheel_count_but_release_all_does_not(self):
        self.start_helper()
        agent = self.connect()
        user = self.connect()
        batch = {'src': 'agent', 'op': 'batch', 'steps': [move(5, 5, 'agent')]}
        self.assertEqual(user.call(move(30, 30, 'user')), OK)
        self.assertEqual(agent.call(batch), {'ok': False, 'error': 'User has control'})
        self.assertEqual(user.call({'src': 'user', 'op': 'release_all'}), OK)  # not user activity
        self.assertEqual(agent.call({'src': 'agent', 'op': 'idle'}), {'ok': False, 'error': 'User has control'})
        self.wait_quiet()
        self.assertEqual(agent.call({'src': 'agent', 'op': 'idle'}), {'ok': True, 'epoch': 2})
        self.assertEqual(user.call({'src': 'user', 'op': 'release_all'}), OK)
        self.assertEqual(agent.call(batch), OK)  # release_all alone leaves the quiet time as it was

    def test_idle_is_agent_only_and_takes_no_fields(self):
        self.start_helper()
        agent = self.connect()
        user = self.connect()
        self.assertEqual(user.call({'src': 'user', 'op': 'idle'}), {'ok': False, 'error': 'Idle is for agents'})
        self.assertEqual(agent.call({'src': 'agent', 'op': 'idle', 'x': 1}),
                         {'ok': False, 'error': 'Idle takes no fields'})
        self.assertEqual(agent.call({'src': 'agent', 'op': 'idle'}), {'ok': True, 'epoch': 0})

    def test_epoch_must_be_a_plain_non_negative_integer(self):
        self.start_helper()
        agent = self.connect()
        for epoch in (True, False, -1, 1.0, '0', None):
            with self.subTest(epoch=epoch):
                self.assertEqual(agent.call({'src': 'agent', 'op': 'batch', 'steps': tap('x'), 'epoch': epoch}),
                                 {'ok': False, 'error': 'epoch must be a non-negative integer'})
        self.assertEqual(agent.call({'src': 'agent', 'op': 'batch', 'steps': tap('x'), 'epoch': 0}), OK)
        self.assertTrue(wait_until(lambda: self.presses('x') >= 1))
        self.assertEqual(self.presses('x'), 1)

    def test_invalid_messages_change_nothing(self):
        self.start_helper()
        client = self.connect()
        invalid = [
            (b'not json', 'not valid JSON'),
            (b'[]', 'must be a JSON object'),
            (b'{"src":"robot","op":"release_all"}', 'src must be'),
            (b'{"src":"agent","op":"fly"}', 'Unknown operation'),
            (b'{"src":"agent","op":["move"]}', 'Unknown operation'),
            (b'{"src":"user","op":"move","x":true,"y":1}', 'x must be an integer'),
            (b'{"src":"user","op":"move","x":1.5,"y":1}', 'x must be an integer'),
            (b'{"src":"user","op":"move","x":NaN,"y":1}', 'Non-finite'),
            (b'{"src":"user","op":"move","x":800,"y":1}', 'x must be an integer from 0 to 799'),
            (b'{"src":"user","op":"move","x":1,"y":1,"z":2}', 'Fields for move'),
            (b'{"src":"user","op":"key","sym":"Nope","down":true}', 'Unknown key name'),
            (b'{"src":"user","op":"key","sym":"\\u20ac","down":true}', 'No key for'),
            (b'{"src":"user","op":"key","sym":"","down":true}', 'sym must be'),
            (b'{"src":"user","op":"key","sym":"a","down":"yes"}', 'down must be true or false'),
            (b'{"src":"user","op":"button","n":4,"down":true,"x":1,"y":1}', 'Button must be one of'),
            (b'{"src":"user","op":"wheel","n":5,"count":13}', 'count must be'),
            (b'{"src":"user","op":"wheel","n":1,"count":1}', 'n must be an integer from 4 to 5'),
            (b'{"src":"user","op":"batch","steps":[{"op":"key","sym":"a","down":true}]}', 'Batches are for agents'),
            (b'{"src":"agent","op":"batch","steps":[]}', 'steps must be'),
            (b'{"src":"agent","op":"batch","steps":[{"op":"release_all"}]}', 'Batch steps must be'),
            (b'{"src":"agent","op":"batch","steps":[{"op":"key","sym":"a","down":true},'
             b'{"op":"key","sym":"\\u20ac","down":true}]}', 'No key for'),
            (b'{"src":"user","op":"key","sym":"b","down":false}', 'Key is not held by this client'),
        ]
        client.send_raw(b''.join(line + b'\n' for line, _ in invalid))
        for line, text in invalid:
            reply = client.read()
            self.assertEqual(reply['ok'], False, line)
            self.assertIn(text, reply['error'], line)
        self.assertEqual(client.call(key('a', True)), OK)
        self.assertEqual(client.call(key('a', False)), OK)
        self.assertTrue(wait_until(lambda: len(self.key_events()) >= 2))
        self.assertEqual(self.key_events(), [('press', ord('a'), False, False), ('release', ord('a'), False, False)])

    def test_oversized_line_closes_only_that_client(self):
        helper = self.start_helper()
        bad = self.connect()
        try:
            bad.send_raw(b'{"src":"agent","op":"release_all","pad":"' + b'x' * (600 * 1024))
        except OSError:
            pass  # the helper closes the connection once the line is too long
        bad.close()
        self.assertIsNone(helper.poll())
        self.assertEqual(self.connect().call({'src': 'agent', 'op': 'release_all'}), OK)

    def test_user_shift_is_honoured_and_agent_refused_while_shift_held(self):
        self.start_helper()
        agent = self.connect()
        user = self.connect()
        self.assertEqual(user.call(key('Shift_L', True, 'user')), OK)
        self.assertEqual(user.call(key('a', True, 'user')), OK)
        self.assertEqual(user.call(key('a', False, 'user')), OK)
        batch = {'src': 'agent', 'op': 'batch', 'steps': tap('b')}
        self.assertEqual(agent.call(batch), {'ok': False, 'error': 'User has control'})
        self.assertEqual(user.call(key('Shift_L', False, 'user')), OK)
        self.wait_quiet()
        self.assertEqual(agent.call(batch), OK)
        self.assertTrue(wait_until(lambda: len(self.key_events()) >= 4))
        self.assertEqual(self.key_events(), [
            ('press', ord('a'), True, False), ('release', ord('a'), True, False),
            ('press', ord('b'), False, False), ('release', ord('b'), False, False)])
        # Only the user's own Shift press and release reached the X server.
        self.assertTrue(wait_until(lambda: len(self.shift_events()) >= 2))
        self.assertEqual(self.shift_events(), ['press', 'release'])

    def test_agent_input_needs_a_batch_and_never_stays_held(self):
        self.start_helper()
        agent = self.connect()
        user = self.connect()
        for step in (key('x', True, 'agent'), move(5, 5, 'agent'), button(1, True, 60, 60, 'agent'),
                     {'src': 'agent', 'op': 'wheel', 'n': 5, 'count': 1}):
            self.assertEqual(agent.call(step), {'ok': False, 'error': 'Agents must send input in a batch'})
        held = {'src': 'agent', 'op': 'batch', 'steps': [key('x', True), button(1, True, 60, 60)]}
        self.assertEqual(agent.call(held), OK)
        self.assertTrue(wait_until(lambda: not self.held_keycodes() and not self.button_mask()))
        self.assertEqual(user.call(key('x', True, 'user')), OK)
        self.assertEqual(user.call(key('x', False, 'user')), OK)

    def test_greek_is_typed_and_survives_a_restart(self):
        helper = self.start_helper()
        for attempt in range(2):
            client = self.connect()
            for letter in 'αβγδεζηθικλμνξοπρστυφχψωάέήίόύώϊϋςΐΰΑΩΆΏΫ':
                self.assertEqual(client.call(key(letter, True)), OK, letter)
                self.assertEqual(client.call(key(letter, False)), OK, letter)
            if attempt == 0:
                client.close()
                helper.terminate()
                helper.wait(10)
                helper = self.start_helper()

    def test_greek_keyboard_map(self):
        self.start_helper()
        client = self.connect()
        self.assertEqual(client.call(key('ά', True)), OK)
        self.assertEqual(client.call(key('ά', False)), OK)
        probe = open_display(self.xserver.name)
        try:
            code = probe.keysym_to_keycode(ord('1'))
            self.assertEqual(probe.keycode_to_keysym(code, 0), ord('1'))
            self.assertEqual(probe.keycode_to_keysym(code, 2), 0x1000000 + ord('ά'))
            self.assertEqual(probe.keycode_to_keysym(code, 3), 0x1000000 + ord('Ά'))
        finally:
            probe.close()

    def test_holder_rules_and_release_all(self):
        self.start_helper()
        agent = self.connect()
        user = self.connect()
        self.assertEqual(agent.call(key('x', True)), OK)
        self.assertIn('held by another client', user.call(key('x', True, 'user'))['error'])
        self.assertIn('not held by this client', user.call(key('x', False, 'user'))['error'])
        self.assertEqual(agent.call(button(1, True, 60, 60)), OK)
        self.assertIn('not held by this client', user.call(button(1, False, 60, 60, 'user'))['error'])
        self.assertEqual(agent.call({'src': 'agent', 'op': 'release_all'}), OK)
        self.assertTrue(wait_until(lambda: not self.held_keycodes() and not self.button_mask()))

    def test_xvfb_death_exits_nonzero_and_removes_socket(self):
        helper = self.start_helper()
        client = self.connect()
        self.assertEqual(client.call({'src': 'agent', 'op': 'release_all'}), OK)
        self.xserver.process.kill()
        self.xserver.process.wait(5)
        self.assertEqual(helper.wait(10), 1)
        self.assertIn('X connection lost', helper.stderr.read().decode())
        self.assertFalse(os.path.exists(self.path))


if __name__ == '__main__':
    unittest.main()
