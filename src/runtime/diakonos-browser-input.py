#!/usr/bin/env python3
"""Send keyboard and pointer input to one private X display through XTEST.

Usage: diakonos-browser-input.py :DISPLAY SOCKET

Clients connect to SOCKET and send one JSON object per line. Each line gets
exactly one reply line, in order: {"ok": true} or {"ok": false, "error": "..."}.
A refused message changes nothing. Messages:

  {"src": "user"|"agent", "op": "key", "sym": "a" | "Return", "down": true}
  {"src": ..., "op": "move", "x": 10, "y": 20}
  {"src": ..., "op": "button", "n": 1, "down": true, "x": 10, "y": 20}
  {"src": ..., "op": "wheel", "n": 5, "count": 3}          (n 4 up, 5 down)
  {"src": ..., "op": "release_all"}
  {"src": "agent", "op": "batch", "steps": [<key|move|button|wheel>, ...], "epoch": 3}  (epoch optional)
  {"src": "agent", "op": "idle"}   -> {"ok": true, "epoch": 3} when the user is idle

Every message runs on one thread and one X connection, in arrival order. Only a
pending move is superseded by a newer move. A user message stops a running agent
batch before its next step, and a batch does not start while the user holds input
or less than USER_QUIET seconds have passed since the user's last key, pointer or wheel message.
An agent that is about to change what the user sees or types into asks "idle" first, and
passes the epoch it got in every batch of that action; any user message changes the epoch.
Agents send input only in batches, and whatever a batch holds is released when it ends.
"""
from collections import deque
import json
import os
import re
import selectors
import signal
import socket
import stat
import sys
import time

from Xlib import X, XK
from Xlib import display as xdisplay
from Xlib import error
from Xlib.protocol import rq
from Xlib.ext import xtest  # noqa: F401 registers display.xtest_fake_input

MAX_LINE = 512 * 1024
MAX_STEPS = 4096
MAX_QUEUE = 512
MAX_CLIENTS = 16
MAX_WHEEL = 12
BUTTONS = (1, 2, 3, 8, 9)
USER_QUIET = 2.0  # seconds after the user's last key, pointer or wheel message before an agent may act
SEND_TIMEOUT = 0.5
OPS = {
    'key': {'sym', 'down'},
    'move': {'x', 'y'},
    'button': {'n', 'down', 'x', 'y'},
    'wheel': {'n', 'count'},
    'release_all': set(),
    'batch': {'steps'},
}
STEP_OPS = ('key', 'move', 'button', 'wheel')
# Greek letters by the key that gets them, as on the Greek layout; accented letters go on the digits and q.
GREEK = dict(zip('wertyuiopasdfghjklzxcvbnm1234567890q',
                 'ςερτυθιοπασδφγηξκλζχψωβνμάέήίόύώϊϋΐΰ'))


class UseXkb(rq.ReplyRequest):
    _request = rq.Struct(rq.Card8('opcode'), rq.Opcode(0), rq.RequestLength(), rq.Card16('major'), rq.Card16('minor'))
    _reply = rq.Struct(rq.ReplyCode(), rq.Card8('supported'), rq.Card16('sequence_number'), rq.ReplyLength(),
                       rq.Pad(24))


class LockGroup(rq.Request):  # XkbLatchLockState
    _request = rq.Struct(rq.Card8('opcode'), rq.Opcode(5), rq.RequestLength(), rq.Card16('device'),
                         rq.Card8('affect_locks'), rq.Card8('locks'), rq.Card8('lock_group'), rq.Card8('group'),
                         rq.Card8('affect_latches'), rq.Card8('latches'), rq.Pad(1), rq.Card8('latch_group'),
                         rq.Card16('group_latch'))


class Rejected(Exception):
    """A message that is refused. Its text is the error reply."""


class Fatal(Exception):
    """A condition that stops the helper before it serves anything."""


class Client:
    def __init__(self, sock, number):
        self.sock = sock
        self.number = number
        self.buffer = b''
        self.open = True


class Batch:
    def __init__(self, client, actions, epoch):
        self.client = client
        self.actions = actions
        self.epoch = epoch
        self.index = 0


def integer(value, low, high, name):
    if type(value) is not int or not low <= value <= high:
        raise Rejected(f'{name} must be an integer from {low} to {high}')
    return value


def boolean(value, name):
    if type(value) is not bool:
        raise Rejected(f'{name} must be true or false')
    return value


def reject_constant(name):
    raise Rejected('Non-finite numbers are not accepted')


def keysym_of(sym):
    if type(sym) is not str or not 1 <= len(sym) <= 32:
        raise Rejected('sym must be one character or a keysym name')
    if len(sym) == 1:
        code = ord(sym)
        if 0x20 <= code <= 0x7e or 0xa0 <= code <= 0xff:
            return code
        return 0x1000000 + code
    value = XK.string_to_keysym(sym)
    if not value:
        raise Rejected(f'Unknown key name {sym!r}')
    return value


def bind_socket(path):
    """Create the listening socket with mode 0600, refusing unsafe existing paths."""
    if len(os.fsencode(path)) >= 108:
        raise Fatal('Socket path is too long')
    parent = os.path.dirname(os.path.abspath(path))
    info = os.lstat(parent)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise Fatal('Socket directory must be a directory owned by this user and private to it')
    try:
        old = os.lstat(path)
    except FileNotFoundError:
        old = None
    if old is not None:
        if not stat.S_ISSOCK(old.st_mode) or old.st_uid != os.getuid():
            raise Fatal('Refusing to replace a path that is not our socket')
        if is_listening(path):
            raise Fatal('Another input helper is already listening on this socket')
        os.unlink(path)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    previous = os.umask(0o177)
    try:
        listener.bind(path)
    except OSError:
        listener.close()
        raise
    finally:
        os.umask(previous)
    os.chmod(path, 0o600)
    listener.listen(8)
    listener.setblocking(False)
    info = os.lstat(path)
    return listener, (info.st_dev, info.st_ino)


def is_listening(path):
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(1)
    try:
        probe.connect(path)
    except ConnectionRefusedError:
        return False
    except OSError:
        return True
    finally:
        probe.close()
    return True


def remove_socket(path, identity):
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return
    if (info.st_dev, info.st_ino) == identity:
        os.unlink(path)


class Helper:
    def __init__(self, display, listener):
        self.display = display
        self.root = display.screen().root
        self.listener = listener
        self.selector = selectors.DefaultSelector()
        self.selector.register(listener, selectors.EVENT_READ, 'listen')
        self.selector.register(display.fileno(), selectors.EVENT_READ, 'x')
        self.clients = {}
        self.next_number = 1
        self.holders = {}  # ('key', code) or ('button', n) -> (client, src, modifiers it needs, or 'auto')
        self.queue = deque()  # [kind, [clients], payload]
        self.batch = None
        self.user_epoch = 0
        self.user_seen = None  # clock time of the last user key, pointer or wheel message
        self.clock = time.monotonic
        self.stopping = False
        self.levels = {}  # keysym -> (keycode, level): bit 0 needs Shift, bit 1 needs the Greek group
        self.xkb = None
        self.group = None
        low, high = display.display.info.min_keycode, display.display.info.max_keycode
        rows = display.get_keyboard_mapping(low, high - low + 1)
        for level in (0, 1):
            for offset, row in enumerate(rows):
                if level < len(row) and row[level]:
                    self.levels.setdefault(row[level], (low + offset, level))
        self.shift_codes = {self.levels[k][0] for k in (XK.XK_Shift_L, XK.XK_Shift_R)
                            if k in self.levels and self.levels[k][1] == 0}
        left = self.levels.get(XK.XK_Shift_L)
        self.shift_code = left[0] if left is not None and left[1] == 0 else None
        self.add_greek(low, rows)

    def add_greek(self, low, rows):
        """Add a second, Greek group to ordinary keys, as a us,gr keyboard has."""
        extension = self.display.query_extension('XKEYBOARD')
        if extension is None:
            return  # no groups: Greek is refused and the IDE pastes it instead
        self.xkb = extension.major_opcode
        UseXkb(display=self.display.display, opcode=self.xkb, major=1, minor=0)
        for place, letter in GREEK.items():
            upper = letter.upper()
            if letter == 'ς' or len(upper) != 1:
                upper = letter  # no capital of its own
            plain = self.levels.get(ord(place))
            if plain is None or plain[1] != 0:
                continue
            code = plain[0]
            syms = keysym_of(letter), keysym_of(upper)
            if tuple(rows[code - low][2:4]) != syms:
                self.display.change_keyboard_mapping(code, [(*rows[code - low][:2], *syms)])
            self.levels[syms[0]] = (code, 2)
            if syms[1] != syms[0]:
                self.levels[syms[1]] = (code, 3)
        self.set_group(0)
        self.display.sync()

    def prime(self):
        """Xwayland loses the first XTEST events while it looks for another input service, so spend some here."""
        geometry = self.root.get_geometry()
        for x in (geometry.width // 2, geometry.width // 2 + 1):
            self.move(x, geometry.height // 2)
            self.display.sync()
            time.sleep(0.2)

    def set_group(self, group):
        if self.xkb is not None and group != self.group:
            LockGroup(display=self.display.display, opcode=self.xkb, device=0x100, affect_locks=0, locks=0,
                      lock_group=1, group=group, affect_latches=0, latches=0, latch_group=0, group_latch=0)
            self.group = group

    def request_stop(self, _signum, _frame):
        self.stopping = True

    def run(self):
        while not self.stopping:
            busy = bool(self.queue) or self.batch is not None
            for key, _ in self.selector.select(0 if busy else 0.2):
                if key.data == 'x':
                    self.display.sync()  # a round trip; it raises when the X connection is gone
                elif self.stopping or len(self.queue) >= MAX_QUEUE:
                    continue  # stop reading; the queue drains first, nothing is dropped
                elif key.data == 'listen':
                    self.accept()
                else:
                    self.read(key.data)
            if not self.stopping:
                self.step()
        self.shutdown()

    def shutdown(self):
        if self.batch is not None:
            self.end_batch('Input helper is stopping')
        for key in list(self.holders):
            self.release_hold(key)
        self.display.sync()

    # Connections

    def accept(self):
        try:
            conn, _ = self.listener.accept()
        except OSError:
            return  # no connection is ready, or it was aborted before accept
        if len(self.clients) >= MAX_CLIENTS:
            conn.close()
            return
        conn.settimeout(SEND_TIMEOUT)
        client = Client(conn, self.next_number)
        self.next_number += 1
        self.clients[client.number] = client
        self.selector.register(conn, selectors.EVENT_READ, client)

    def read(self, client):
        try:
            data = client.sock.recv(65536)
        except OSError:
            data = b''
        if not data:
            self.close(client)
            return
        client.buffer += data
        while client.open and b'\n' in client.buffer:
            line, client.buffer = client.buffer.split(b'\n', 1)
            self.accept_line(client, line)
        if client.open and len(client.buffer) > MAX_LINE:
            self.too_long(client)

    def accept_line(self, client, line):
        if len(line) > MAX_LINE:
            return self.too_long(client)
        try:
            message = json.loads(line.decode('utf-8'), parse_constant=reject_constant)
            kind, src, payload = self.parse(message)
        except Rejected as refused:
            self.queue.append(['error', [client], str(refused)])
            return
        except ValueError:
            self.queue.append(['error', [client], 'Message is not valid JSON'])
            return
        if src == 'user':
            self.user_epoch += 1
            if kind == 'act' and payload[0] != 'release_all':
                self.user_seen = self.clock()  # agent messages never count as user activity
        if kind == 'batch':
            actions, claimed = payload
            self.queue.append(['batch', [client], (actions, claimed, self.user_epoch)])
        elif kind == 'idle':
            self.queue.append(['idle', [client], None])
        elif payload[0] == 'move' and self.queue and self.queue[-1][0] == 'act' and self.queue[-1][2][0] == 'move':
            # Only the pending move is superseded: the newer position replaces it, and the older
            # message still gets its reply when the newer move runs.
            tail = self.queue[-1]
            tail[1].append(client)
            tail[2] = payload
        else:
            self.queue.append(['act', [client], payload])

    def too_long(self, client):
        self.reply(client, f'Message is longer than {MAX_LINE} bytes')
        self.close(client)

    def close(self, client):
        if not client.open:
            return
        client.open = False
        self.selector.unregister(client.sock)
        client.sock.close()
        del self.clients[client.number]
        if self.batch is not None and self.batch.client is client:
            self.batch = None
        self.queue.append(['drop', [client], None])

    def reply(self, client, error_text=None, **fields):
        if not client.open:
            return
        body = {'ok': True, **fields} if error_text is None else {'ok': False, 'error': error_text}
        try:
            client.sock.sendall(json.dumps(body).encode('utf-8') + b'\n')
        except OSError:
            self.close(client)

    # Parsing: no X request is sent here, so a refused message changes nothing.

    def parse(self, message):
        if not isinstance(message, dict):
            raise Rejected('Message must be a JSON object')
        src = message.get('src')
        if src not in ('user', 'agent'):
            raise Rejected('src must be "user" or "agent"')
        if message.get('op') == 'batch':
            if src != 'agent':
                raise Rejected('Batches are for agents')
            fields = set(message) - {'src'}
            if not {'op', 'steps'} <= fields or fields - {'op', 'steps', 'epoch'}:
                raise Rejected('Fields for batch are steps and an optional epoch')
            claimed = message.get('epoch')
            if 'epoch' in message and (type(claimed) is not int or not 0 <= claimed < 2**63):
                raise Rejected('epoch must be a non-negative integer')
            steps = message['steps']
            if type(steps) is not list or not 1 <= len(steps) <= MAX_STEPS:
                raise Rejected(f'steps must be a list of 1 to {MAX_STEPS} entries')
            actions = []
            for step in steps:
                if not isinstance(step, dict) or step.get('op') not in STEP_OPS:
                    raise Rejected('Batch steps must be key, move, button or wheel')
                actions.append(self.parse_op(step, 'agent'))
            return 'batch', src, (actions, claimed)
        if message.get('op') == 'idle':
            if src != 'agent':
                raise Rejected('Idle is for agents')
            if set(message) - {'src'} != {'op'}:
                raise Rejected('Idle takes no fields')
            return 'idle', src, None
        if src == 'agent' and message.get('op') in STEP_OPS:
            raise Rejected('Agents must send input in a batch')  # so that the user always wins
        return 'act', src, self.parse_op(message, src)

    def parse_op(self, message, src):
        op = message.get('op')
        if type(op) is not str or op not in OPS or op == 'batch':
            raise Rejected('Unknown operation')
        if set(message) - {'src'} != {'op'} | OPS[op]:
            raise Rejected(f'Fields for {op} are {sorted(OPS[op])}')
        if op == 'key':
            code, level = self.resolve(message['sym'])
            return 'key', src, code, level, boolean(message['down'], 'down')
        if op == 'move':
            x, y = self.point(message)
            return 'move', x, y
        if op == 'button':
            n = integer(message['n'], 1, 9, 'n')
            if n not in BUTTONS:
                raise Rejected(f'Button must be one of {BUTTONS}')
            x, y = self.point(message)
            return 'button', src, n, boolean(message['down'], 'down'), x, y
        if op == 'wheel':
            # X buttons 4 (up) and 5 (down).
            n = integer(message['n'], 4, 5, 'n')
            return 'wheel', n, integer(message['count'], 1, MAX_WHEEL, 'count')
        return 'release_all', src

    def point(self, message):
        geometry = self.root.get_geometry()
        x = integer(message['x'], 0, geometry.width - 1, 'x')
        y = integer(message['y'], 0, geometry.height - 1, 'y')
        return x, y

    def resolve(self, sym):
        found = self.levels.get(keysym_of(sym))
        if found is None:
            raise Rejected(f'No key for {sym!r} on this keyboard')
        return found

    # Execution: one message at a time, one X round trip (sync) per message.

    def step(self):
        if self.batch is not None:
            return self.advance_batch()
        if not self.queue:
            return
        kind, clients, payload = self.queue.popleft()
        if kind == 'drop':
            return self.release_client(clients[0])
        if kind == 'error':
            return self.reply(clients[0], payload)
        if kind == 'batch':
            return self.start_batch(clients[0], *payload)
        if kind == 'idle':
            return self.reply_idle(clients[0])
        try:
            self.execute(clients[0], payload)
            self.display.sync()
        except Rejected as refused:
            for client in clients:
                self.reply(client, str(refused))
            return
        for client in clients:
            self.reply(client)

    def quiet(self):
        return self.user_seen is None or self.clock() - self.user_seen >= USER_QUIET

    def reply_idle(self, client):
        if self.user_holds() or not self.quiet():
            return self.reply(client, 'User has control')
        self.reply(client, epoch=self.user_epoch)

    def start_batch(self, client, actions, claimed, epoch):
        if not client.open:
            return  # the agent is gone; its queued batch is not started
        if claimed is not None and claimed != self.user_epoch or epoch != self.user_epoch \
                or self.user_holds() or not self.quiet():
            return self.reply(client, 'User has control')
        self.batch = Batch(client, actions, epoch)

    def advance_batch(self):
        batch = self.batch
        if batch.epoch != self.user_epoch or self.user_holds():
            return self.end_batch('User has control')
        try:
            self.execute(batch.client, batch.actions[batch.index])
            self.display.sync()
        except Rejected as refused:
            return self.end_batch(f'Batch stopped at step {batch.index + 1}: {refused}')
        batch.index += 1
        if batch.index == len(batch.actions):
            self.end_batch(None)  # nothing an agent pressed stays held for the user

    def end_batch(self, error_text):
        batch = self.batch
        self.batch = None
        self.release_client(batch.client, 'agent')
        self.reply(batch.client, error_text)

    def user_holds(self):
        return any(holder[1] == 'user' for holder in self.holders.values())

    def execute(self, client, action):
        kind = action[0]
        if kind == 'move':
            self.move(action[1], action[2])
        elif kind == 'key':
            _, src, code, level, down = action
            if down:
                self.key_down(client, src, code, level)
            else:
                self.key_up(client, code)
        elif kind == 'button':
            _, src, n, down, x, y = action
            self.move(x, y)
            if down:
                self.button_down(client, src, n)
            else:
                self.button_up(client, n)
        elif kind == 'wheel':
            for _ in range(action[2]):
                self.fake(X.ButtonPress, action[1])
                self.fake(X.ButtonRelease, action[1])
        else:
            self.release_client(client)

    def fake(self, event, detail=0, **where):
        self.display.xtest_fake_input(event, detail, **where)

    def move(self, x, y):
        self.fake(X.MotionNotify, root=self.root, x=x, y=y)

    def shift_down(self):
        # The helper's own holds decide this. The server's key map can lag behind XTEST requests.
        return any(('key', code) in self.holders for code in self.shift_codes)

    def press(self, key, client, src, needs):
        self.fake(X.KeyPress if key[0] == 'key' else X.ButtonPress, key[1])
        self.holders[key] = (client, src, needs)

    def key_down(self, client, src, code, level):
        key = ('key', code)
        holder = self.holders.get(key)
        if holder is not None:
            if holder[0] is not client:
                raise Rejected('Key is held by another client')
            return
        shifted = self.shift_down()
        # The user's own Shift is part of what the user typed; agent text must not depend on it.
        if not level & 1 and shifted and src == 'agent':
            raise Rejected('Shift is held, so this character cannot be typed')
        if level & 1 and not shifted and self.shift_code is None:
            raise Rejected('This keyboard has no Shift key')
        self.set_group(level >> 1)
        needs = []
        if level & 1 and not shifted:
            needs.append(('key', self.shift_code))
        for modifier in needs:
            if modifier not in self.holders:
                self.press(modifier, client, src, 'auto')
        self.press(key, client, src, tuple(needs))

    def key_up(self, client, code):
        holder = self.holders.get(('key', code))
        if holder is None or holder[0] is not client:
            raise Rejected('Key is not held by this client')
        self.release_hold(('key', code))

    def button_down(self, client, src, n):
        key = ('button', n)
        holder = self.holders.get(key)
        if holder is not None:
            if holder[0] is not client:
                raise Rejected('Button is held by another client')
            return
        self.press(key, client, src, ())

    def button_up(self, client, n):
        holder = self.holders.get(('button', n))
        if holder is None or holder[0] is not client:
            raise Rejected('Button is not held by this client')
        self.release_hold(('button', n))

    def release_hold(self, key):
        holder = self.holders.pop(key, None)
        if holder is None:
            return
        client, _, needs = holder
        self.fake(X.KeyRelease if key[0] == 'key' else X.ButtonRelease, key[1])
        for modifier in needs if needs != 'auto' else ():
            auto = self.holders.get(modifier)
            if (auto is not None and auto[0] is client and auto[2] == 'auto' and
                    not any(h[0] is client and h[2] != 'auto' and modifier in h[2] for h in self.holders.values())):
                self.release_hold(modifier)

    def release_client(self, client, src=None):
        for key, holder in list(self.holders.items()):
            if holder[0] is client and (src is None or holder[1] == src):
                self.release_hold(key)
        self.display.sync()  # requests are buffered until a sync, and the helper may then sleep


def main(argv):
    if len(argv) != 3 or not re.fullmatch(r':[0-9]+', argv[1]):
        sys.stderr.write('usage: diakonos-browser-input.py :DISPLAY SOCKET\n')
        return 2
    path = argv[2]
    try:
        listener, identity = bind_socket(path)
    except (Fatal, OSError) as failure:
        print(f'diakonos-browser-input: {failure}', file=sys.stderr)
        return 1
    display = None
    try:
        display = xdisplay.Display(argv[1])
        if not display.has_extension('XTEST'):
            raise Fatal('XTEST is not available on this display')
        helper = Helper(display, listener)
        helper.prime()
        signal.signal(signal.SIGTERM, helper.request_stop)
        signal.signal(signal.SIGINT, helper.request_stop)
        helper.run()
        return 0
    except (Fatal, error.DisplayError, error.ConnectionClosedError, OSError) as failure:
        print(f'diakonos-browser-input: X connection lost or unusable: {failure}', file=sys.stderr)
        return 1
    finally:
        remove_socket(path, identity)
        listener.close()
        if display is not None:
            try:
                display.close()
            except (OSError, error.ConnectionClosedError):
                pass


if __name__ == '__main__':
    sys.exit(main(sys.argv))
