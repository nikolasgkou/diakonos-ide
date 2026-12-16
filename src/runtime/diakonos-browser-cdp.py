#!/usr/bin/env python3
"""Let agents read and steer their own tabs in the embedded browser, over CDP pipes.

Usage: diakonos-browser-cdp.py SOCKET

The browser runs with --remote-debugging-pipe. This helper is its only client: fd 3 is
the write end toward the browser's pipe input and fd 4 is the read end of its output.
Each CDP message is JSON ended by a NUL byte. There is no port and no WebSocket.

Clients connect to SOCKET (0600 inside a private 0700 directory) and send one JSON
object per line: {"id": "1", "op": "tabs", "args": {}}. Each request gets one reply
line with the same id: {"id": "1", "ok": true, "result": {...}} or
{"id": "1", "ok": false, "error": "..."}. Replies may come out of order.

Operations (optional arguments in brackets):
  tabs | new_tab [url] | close_tab tab | select_tab tab
  navigate tab url [timeout] | back tab [timeout] | forward tab [timeout] | reload tab [timeout]
  snapshot tab | rect tab ref | viewport tab | screenshot tab
  wait tab load [timeout] | wait tab text text [timeout]
  observe tab console|network seconds
  dialog tab accept|dismiss [prompt_text]

Only tabs this helper created are visible or reachable. Every CDP method goes through
Hub.send, which refuses anything outside ALLOWED_METHODS. Input is never sent here:
rect returns a click point and the viewport size in viewport coordinates; the caller maps
them to the screen from the window's position. rect and screenshot bring their tab to the
front first, because a background tab produces no layout and no capture. A "load" wait
succeeds only for a load event that starts after the call, so use it right after an action.
"""
import argparse
import json
import os
import re
import selectors
import signal
import socket
import stat
import sys
import time
from urllib.parse import urlsplit

BROWSER_WRITE = 3
BROWSER_READ = 4
MAX_LINE = 64 * 1024
MAX_REPLY = 3 * 1024 ** 2  # the guest reads at most 3 MiB per reply
MAX_CLIENT_OUT = 8 * 1024 ** 2
MAX_CLIENTS = 8
MAX_INFLIGHT = 8
MAX_FRAME = 16 * 1024 ** 2
MAX_BROWSER_OUT = 8 * 1024 ** 2
MAX_TABS = 16
MAX_TREE = 300
MAX_REFS = 2000
MAX_EVENTS = 200
MAX_PNG = 2 * 1024 ** 2
PNG_BASE64_LIMIT = MAX_PNG * 4 // 3 + 4
CDP_TIMEOUT = 10
WAIT_POLL = 0.25
SCROLLBAR = 15  # pixels a classic horizontal scrollbar takes below the page area
TARGET = re.compile(r'[0-9A-Za-z]{1,64}')
SESSION = re.compile(r'[0-9A-Za-z-]{1,128}')
REF = re.compile(r'e[0-9]{1,6}')
LOST_MARKERS = ('target closed', 'session with given id', 'no target with given id', 'crash',
                'navigated or closed')
VALUE_ROLES = frozenset({'textbox', 'searchbox', 'combobox', 'spinbutton', 'slider'})
ACTION_ROLES = frozenset({'button', 'link', 'checkbox', 'radio', 'menuitem', 'tab', 'option', 'switch'})
SKIP_ROLES = frozenset({'none', 'generic', 'InlineTextBox', 'LineBreak'})
ALLOWED_METHODS = frozenset({
    'Target.getTargets', 'Target.createTarget', 'Target.attachToTarget', 'Target.closeTarget',
    'Target.activateTarget',
    'Page.enable', 'Page.navigate', 'Page.navigateToHistoryEntry', 'Page.getNavigationHistory',
    'Page.reload', 'Page.captureScreenshot', 'Page.handleJavaScriptDialog', 'Page.getLayoutMetrics',
    'DOM.enable', 'DOM.scrollIntoViewIfNeeded', 'DOM.getBoxModel',
    'Accessibility.getFullAXTree',
    'Network.enable', 'Network.disable',
    'Log.enable', 'Log.disable',
})


class Rejected(Exception):
    """A refusal for the client. Its text is the reply, so it never holds page text."""


class Forbidden(Exception):
    """A CDP method outside ALLOWED_METHODS."""


class CdpError(Exception):
    """The browser refused a call. Its own text is not passed on."""


class Timeout(Exception):
    """A browser call or a wait ran out of time."""


class Fatal(Exception):
    """The browser or the socket cannot be used; the helper stops."""


class Call:
    def __init__(self, method, params=None, session=None):
        self.method = method
        self.params = params or {}
        self.session = session


class Sleep:
    def __init__(self, seconds):
        self.seconds = seconds


class Load:
    def __init__(self, tab, baseline, timeout):
        self.tab = tab
        self.baseline = baseline
        self.timeout = timeout


class Task:
    def __init__(self, gen, client=None, rid=None):
        self.gen = gen
        self.client = client
        self.rid = rid
        self.waiting = None
        self.due = None
        self.cdp_id = None


class Tab:
    def __init__(self, target, session):
        self.target = target
        self.session = session
        self.url = 'about:blank'
        self.loads = 0
        self.waiters = []
        self.dialog = None
        self.refs = {}
        self.ref_ids = {}
        self.next_ref = 0
        self.observing = None
        self.records = None
        self.refusals = 0  # main-frame moves to refused URLs, so an operation can see one that was undone


class Client:
    def __init__(self, sock):
        self.sock = sock
        self.fd = sock.fileno()
        self.inbuf = bytearray()
        self.out = bytearray()
        self.inflight = 0
        self.open = True


def reject_constant(name):
    raise ValueError('Non-finite numbers are not accepted')


def printable(text):
    return ''.join(c if c.isprintable() else ' ' for c in text)


def clip(value, limit):
    return printable(value if type(value) is str else '')[:limit]


def allowed_url(url):
    """Only http, https and exactly about:blank, without credentials or whitespace."""
    if url == 'about:blank':
        return True
    if type(url) is not str or not 0 < len(url) <= 2048:
        return False
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url):
        return False
    try:
        parts = urlsplit(url)
        parts.port
    except ValueError:
        return False
    return parts.scheme in ('http', 'https') and bool(parts.hostname) and '@' not in parts.netloc


def check_url(url):
    if not allowed_url(url):
        raise Rejected('Only http, https and about:blank URLs are allowed')
    return url


def safe_url(url):
    """Scheme, host and path only. Query, fragment, credentials and data: bodies are dropped."""
    if url == 'about:blank':
        return url
    if type(url) is not str:
        return ''
    try:
        parts = urlsplit(url)
    except ValueError:
        return ''
    if parts.scheme not in ('http', 'https'):
        return parts.scheme + ':' if parts.scheme else ''
    return clip(parts.scheme + '://' + parts.netloc.rsplit('@', 1)[-1] + parts.path, 300)


def sub(obj, key):
    value = obj.get(key) if type(obj) is dict else None
    return value if type(value) is dict else {}


def read_value(field):
    if type(field) is dict and isinstance(field.get('value'), (str, int, float, bool)):
        return field['value']
    return ''


def property_of(node, name):
    for item in node.get('properties') or []:
        if type(item) is dict and item.get('name') == name:
            return read_value(item.get('value'))
    return None


def ax_nodes(tree):
    nodes = tree.get('nodes') if type(tree) is dict else None
    return nodes if type(nodes) is list else []


def ref_for(tab, backend):
    ref = tab.refs.get(backend)
    if ref is None:
        tab.next_ref += 1
        ref = 'e%d' % tab.next_ref
        tab.refs[backend] = ref
        tab.ref_ids[ref] = backend
    return ref


def ax_snapshot(tab, nodes):
    """Bounded list of actionable nodes. Values of password-like fields are never returned."""
    if len(tab.refs) > MAX_REFS:
        tab.refs.clear()
        tab.ref_ids.clear()
    out = []
    truncated = False
    for node in nodes:
        if type(node) is not dict or node.get('ignored'):
            continue
        role = clip(read_value(node.get('role')), 40)
        name = clip(read_value(node.get('name')), 120)
        backend = node.get('backendDOMNodeId')
        if type(backend) is not int or not role or role in SKIP_ROLES:
            continue
        if not name and role not in VALUE_ROLES and role not in ACTION_ROLES:
            continue
        if len(out) >= MAX_TREE:
            truncated = True
            break
        entry = {'ref': ref_for(tab, backend), 'role': role, 'name': name}
        if role in VALUE_ROLES:
            if property_of(node, 'protected') is False:
                entry['value'] = clip(str(read_value(node.get('value'))), 120)
            else:
                entry['redacted'] = True
        out.append(entry)
    return out, truncated


def ax_names(nodes):
    """Lower-cased accessible names only; values stay out of text search."""
    for node in nodes:
        if type(node) is dict and not node.get('ignored'):
            yield read_value(node.get('name')).lower()


def record_event(tab, method, params):
    records = tab.records
    if tab.observing == 'network' and method.startswith('Network.'):
        request_id = params.get('requestId')
        if type(request_id) is not str or len(request_id) > 64:
            return
        entry = records.get(request_id)
        if entry is None:
            if len(records) >= MAX_EVENTS:
                return
            entry = records[request_id] = {}
        if method == 'Network.requestWillBeSent':
            request = sub(params, 'request')
            entry.update(method=clip(request.get('method'), 16), url=safe_url(request.get('url')),
                         type=clip(params.get('type'), 32))
        elif method == 'Network.responseReceived':
            status = sub(params, 'response').get('status')
            entry['status'] = status if type(status) is int else None
        elif method == 'Network.loadingFailed':
            entry['error'] = clip(params.get('errorText'), 80)
    elif tab.observing == 'console' and method == 'Log.entryAdded' and len(records) < MAX_EVENTS:
        entry = sub(params, 'entry')
        records.append({'level': clip(entry.get('level'), 16), 'source': clip(entry.get('source'), 32),
                        'text': clip(entry.get('text'), 200), 'url': safe_url(entry.get('url'))})


def text_arg(value, low, high, name):
    if type(value) is not str or not low <= len(value) <= high or any(
            ord(c) < 32 or ord(c) == 127 for c in value):
        raise Rejected(f'{name} must be {low} to {high} printable characters')
    return value


def int_arg(value, low, high, name):
    if type(value) is not int or not low <= value <= high:
        raise Rejected(f'{name} must be an integer from {low} to {high}')
    return value


def choice(*options):
    def check(value):
        if type(value) is str and value in options:
            return value
        raise Rejected('Expected one of: ' + ', '.join(options))
    return check


def v_tab(value):
    if type(value) is str and TARGET.fullmatch(value):
        return value
    raise Rejected('Unknown tab')


def v_ref(value):
    if type(value) is str and REF.fullmatch(value):
        return value
    raise Rejected('Invalid ref')


def v_url(value):
    return text_arg(value, 1, 2048, 'url')


def v_text(value):
    return text_arg(value, 1, 200, 'text')


def v_prompt(value):
    return text_arg(value, 0, 512, 'prompt_text')


def v_timeout(value):
    return int_arg(value, 1, 60, 'timeout')


def v_seconds(value):
    return int_arg(value, 1, 10, 'seconds')


REQUIRED = True
OPTIONAL = False
NAV = {'tab': (v_tab, REQUIRED), 'timeout': (v_timeout, OPTIONAL)}
SPECS = {
    'tabs': {},
    'new_tab': {'url': (v_url, OPTIONAL)},
    'close_tab': {'tab': (v_tab, REQUIRED)},
    'select_tab': {'tab': (v_tab, REQUIRED)},
    'navigate': {'tab': (v_tab, REQUIRED), 'url': (v_url, REQUIRED), 'timeout': (v_timeout, OPTIONAL)},
    'back': NAV,
    'forward': NAV,
    'reload': NAV,
    'snapshot': {'tab': (v_tab, REQUIRED)},
    'rect': {'tab': (v_tab, REQUIRED), 'ref': (v_ref, REQUIRED)},
    'viewport': {'tab': (v_tab, REQUIRED)},
    'screenshot': {'tab': (v_tab, REQUIRED)},
    'wait': {'tab': (v_tab, REQUIRED), 'for': (choice('load', 'text'), REQUIRED),
             'text': (v_text, OPTIONAL), 'timeout': (v_timeout, OPTIONAL)},
    'observe': {'tab': (v_tab, REQUIRED), 'what': (choice('console', 'network'), REQUIRED),
                'seconds': (v_seconds, REQUIRED)},
    'dialog': {'tab': (v_tab, REQUIRED), 'action': (choice('accept', 'dismiss'), REQUIRED),
               'prompt_text': (v_prompt, OPTIONAL)},
}


def parse_args(op, args):
    if args is None:
        args = {}
    if type(args) is not dict:
        raise Rejected('args must be an object')
    spec = SPECS[op]
    if set(args) - set(spec):
        raise Rejected('Unknown argument')
    parsed = {}
    for name, (check, required) in spec.items():
        if name in args:
            parsed[name] = check(args[name])
        elif required:
            raise Rejected(f'Missing argument: {name}')
    return parsed


def failure_text(failure):
    if isinstance(failure, Rejected):
        return str(failure)
    if isinstance(failure, Timeout):
        return 'Timed out waiting for the browser'
    return 'The browser did not complete the request'


def settle(tab, baseline, timeout):
    """Wait for a load event after baseline. Returns False on timeout instead of failing."""
    try:
        yield Load(tab, baseline, timeout)
        return True
    except Timeout:
        return False


def history_of(tab):
    history = yield Call('Page.getNavigationHistory', {}, tab.session)
    entries, index = history.get('entries'), history.get('currentIndex')
    if type(entries) is not list or type(index) is not int or not 0 <= index < len(entries) \
            or type(entries[index]) is not dict:
        raise Rejected('Browser history is unavailable')
    return entries, index


def final_check(tab, refusals):
    """A redirect or history entry that ends on, or passed through, a refused URL fails the operation."""
    entries, index = yield from history_of(tab)
    if tab.refusals != refusals or not allowed_url(entries[index].get('url')) or not allowed_url(tab.url):
        raise Rejected('The page ended on a refused URL')


def navigate_tab(tab, url, timeout):
    check_url(url)
    baseline, refusals = tab.loads, tab.refusals
    done = yield Call('Page.navigate', {'url': url}, tab.session)
    if done.get('errorText'):
        raise Rejected('Navigation failed')
    loaded = False
    if url != 'about:blank':
        loaded = yield from settle(tab, baseline, timeout)
    yield from final_check(tab, refusals)
    return {'loaded': loaded, 'url': safe_url(tab.url)}


def history_step(tab, delta, timeout):
    entries, index = yield from history_of(tab)
    target = index + delta
    if not 0 <= target < len(entries) or type(entries[target]) is not dict:
        raise Rejected('No history entry in that direction')
    entry = entries[target]
    if type(entry.get('id')) is not int or not allowed_url(entry.get('url')):
        raise Rejected('History entry is refused or invalid')
    baseline, refusals = tab.loads, tab.refusals
    yield Call('Page.navigateToHistoryEntry', {'entryId': entry['id']}, tab.session)
    loaded = yield from settle(tab, baseline, timeout)
    yield from final_check(tab, refusals)
    return {'loaded': loaded, 'url': safe_url(tab.url)}


def close_quietly(target):
    try:
        yield Call('Target.closeTarget', {'targetId': target})
    except (Rejected, CdpError, Timeout):
        pass


def op_tabs(hub, args):
    listed = yield Call('Target.getTargets')
    items = listed.get('targetInfos')
    infos = {item['targetId']: item for item in (items if type(items) is list else [])
             if type(item) is dict and type(item.get('targetId')) is str}
    tabs = []
    for tab in list(hub.tabs.values()):
        info = infos.get(tab.target)
        if info is None:
            hub.lose(tab.session)  # closed outside the helper
            continue
        usable = allowed_url(tab.url)
        tabs.append({'tab': tab.target, 'title': clip(info.get('title'), 120),
                     'url': safe_url(tab.url) if usable else '', 'refused': not usable})
    return {'tabs': tabs}


def op_new_tab(hub, args):
    url = args.get('url')
    if url is not None:
        check_url(url)
    if len(hub.tabs) >= MAX_TABS:
        raise Rejected('Too many tabs')
    created = yield Call('Target.createTarget', {'url': 'about:blank', 'background': True})
    target = created.get('targetId')
    if type(target) is not str or not TARGET.fullmatch(target):
        raise Rejected('Browser returned an invalid tab')
    session = None
    try:
        attached = yield Call('Target.attachToTarget', {'targetId': target, 'flatten': True})
        session = attached.get('sessionId')
        if type(session) is not str or not SESSION.fullmatch(session):
            raise Rejected('Browser returned an invalid session')
        tab = hub.add(target, session)
        yield Call('Page.enable', {}, session)
        yield Call('DOM.enable', {}, session)
    except (Rejected, CdpError, Timeout) as failure:
        if session is not None:
            hub.lose(session)
        yield from close_quietly(target)
        raise failure
    if url is not None and url != 'about:blank':
        yield from navigate_tab(tab, url, args.get('timeout', 15))
    return {'tab': target, 'url': safe_url(tab.url)}


def op_close_tab(hub, args):
    tab = hub.find(args)
    yield Call('Target.closeTarget', {'targetId': tab.target})
    hub.lose(tab.session)
    return {'ok': True}


def op_select_tab(hub, args):
    tab = hub.find(args)
    yield Call('Target.activateTarget', {'targetId': tab.target})
    return {'ok': True}


def op_navigate(hub, args):
    tab = hub.find(args)  # a refused tab may be navigated back to an allowed URL
    result = yield from navigate_tab(tab, args['url'], args.get('timeout', 15))
    return result


def op_back(hub, args):
    result = yield from history_step(hub.usable(args), -1, args.get('timeout', 15))
    return result


def op_forward(hub, args):
    result = yield from history_step(hub.usable(args), 1, args.get('timeout', 15))
    return result


def op_reload(hub, args):
    tab = hub.usable(args)
    baseline, refusals = tab.loads, tab.refusals
    yield Call('Page.reload', {}, tab.session)
    loaded = yield from settle(tab, baseline, args.get('timeout', 15))
    yield from final_check(tab, refusals)
    return {'loaded': loaded, 'url': safe_url(tab.url)}


def op_snapshot(hub, args):
    tab = hub.usable(args)
    tree = yield Call('Accessibility.getFullAXTree', {}, tab.session)
    entries, truncated = ax_snapshot(tab, ax_nodes(tree))
    return {'nodes': entries, 'truncated': truncated, 'url': safe_url(tab.url), 'dialog': tab.dialog}


def viewport_of(tab):
    """Page area size and the viewport size the caller maps to the screen (a horizontal scrollbar adds 15 px)."""
    layout = yield Call('Page.getLayoutMetrics', {}, tab.session)
    view = sub(layout, 'cssLayoutViewport')
    width, height = view.get('clientWidth'), view.get('clientHeight')
    if type(width) is not int or type(height) is not int or width <= 0 or height <= 0:
        raise Rejected('Browser viewport is unavailable')
    content = sub(layout, 'cssContentSize').get('width')
    total = height + SCROLLBAR if type(content) in (int, float) and content > width else height
    return width, height, total


def op_rect(hub, args):
    tab = hub.usable(args)
    ref = args['ref']
    backend = tab.ref_ids.get(ref)
    if backend is None:
        raise Rejected('Unknown or stale ref')
    yield Call('Target.activateTarget', {'targetId': tab.target})  # a background tab has no layout
    try:
        yield Call('DOM.scrollIntoViewIfNeeded', {'backendNodeId': backend}, tab.session)
        box = yield Call('DOM.getBoxModel', {'backendNodeId': backend}, tab.session)
        width, height, total = yield from viewport_of(tab)
    except CdpError:
        tab.ref_ids.pop(ref, None)
        tab.refs.pop(backend, None)
        raise Rejected('Unknown, stale or hidden ref')
    quad = sub(box, 'model').get('content')
    if type(quad) is not list or len(quad) != 8 or not all(type(v) in (int, float) for v in quad):
        raise Rejected('Element has no box')
    xs, ys = quad[0::2], quad[1::2]
    left, top, right, bottom = min(xs), min(ys), max(xs), max(ys)
    visible = right > 0 and bottom > 0 and left < width and top < height
    result = {'ref': ref, 'x': round(left, 1), 'y': round(top, 1),
              'width': round(right - left, 1), 'height': round(bottom - top, 1), 'visible': visible,
              'viewport': {'width': width, 'height': total}}
    if visible:  # viewport coordinates of the centre of the visible part, from the top left of the page area
        centre_x = (max(left, 0) + min(right, width)) / 2
        centre_y = (max(top, 0) + min(bottom, height)) / 2
        result['click'] = {'x': round(centre_x), 'y': round(centre_y)}
    return result


def op_viewport(hub, args):
    tab = hub.usable(args)
    width, _, total = yield from viewport_of(tab)
    return {'width': width, 'height': total}


def op_screenshot(hub, args):
    tab = hub.usable(args)
    yield Call('Target.activateTarget', {'targetId': tab.target})  # a background tab never captures
    shot = yield Call('Page.captureScreenshot', {'format': 'png'}, tab.session)
    data = shot.get('data')
    if type(data) is not str or len(data) > PNG_BASE64_LIMIT:
        raise Rejected('Screenshot is missing or larger than 2 MiB')
    return {'png': data}


def op_wait(hub, args):
    tab = hub.usable(args)
    timeout = args.get('timeout', 15)
    if args['for'] == 'load':
        loaded = yield from settle(tab, tab.loads, timeout)
        return {'loaded': loaded}
    if 'text' not in args:
        raise Rejected('wait for text needs text')
    needle = args['text'].lower()
    end = time.monotonic() + timeout
    while True:
        tree = yield Call('Accessibility.getFullAXTree', {}, tab.session)
        if any(needle in name for name in ax_names(ax_nodes(tree))):
            return {'found': True}
        if time.monotonic() >= end:
            raise Rejected('Text did not appear before the timeout')
        yield Sleep(WAIT_POLL)


def op_observe(hub, args):
    tab = hub.usable(args)
    if tab.observing is not None:
        raise Rejected('An observation is already running on this tab')
    what, seconds = args['what'], args['seconds']
    domain = 'Network' if what == 'network' else 'Log'
    tab.observing = what
    tab.records = {} if what == 'network' else []
    try:
        yield Call(domain + '.enable', {}, tab.session)
        yield Sleep(seconds)
    finally:
        records = tab.records
        tab.observing = None
        tab.records = None
    try:
        yield Call(domain + '.disable', {}, tab.session)
    except (Rejected, CdpError, Timeout):
        pass
    entries = list(records.values()) if what == 'network' else records
    return {'what': what, 'entries': entries[:MAX_EVENTS]}


def op_dialog(hub, args):
    tab = hub.usable(args)
    if tab.dialog is None:
        raise Rejected('No dialog is open on this tab')
    accept = args['action'] == 'accept'
    params = {'accept': accept}
    if 'prompt_text' in args:
        if not accept:
            raise Rejected('prompt_text needs accept')
        params['promptText'] = args['prompt_text']
    yield Call('Page.handleJavaScriptDialog', params, tab.session)
    tab.dialog = None
    return {'ok': True}


OPS = {
    'tabs': op_tabs, 'new_tab': op_new_tab, 'close_tab': op_close_tab, 'select_tab': op_select_tab,
    'navigate': op_navigate, 'back': op_back, 'forward': op_forward, 'reload': op_reload,
    'snapshot': op_snapshot, 'rect': op_rect, 'viewport': op_viewport, 'screenshot': op_screenshot,
    'wait': op_wait,
    'observe': op_observe, 'dialog': op_dialog,
}


class Hub:
    """Owns the browser pipe, the client sockets and every running operation."""

    def __init__(self, write_fd, read_fd, listener):
        os.set_blocking(write_fd, False)
        os.set_blocking(read_fd, False)
        self.write_fd = write_fd
        self.read_fd = read_fd
        self.listener = listener
        self.selector = selectors.DefaultSelector()
        self.out = bytearray()
        self.inbuf = bytearray()
        self.write_registered = False
        self.next_id = 0
        self.pending = {}  # CDP id -> (task, session)
        self.tabs = {}  # target id -> Tab, only tabs this helper created
        self.by_session = {}
        self.tasks = set()
        self.clients = {}
        self.stopping = False

    # Browser side

    def send(self, method, params, session, task):
        """The only function that builds a CDP frame. Every call passes the allowlist here."""
        if method not in ALLOWED_METHODS:
            raise Forbidden(method)
        self.next_id += 1
        frame = {'id': self.next_id, 'method': method, 'params': params}
        if session is not None:
            frame['sessionId'] = session
        data = json.dumps(frame, separators=(',', ':')).encode() + b'\0'
        if len(self.out) + len(data) > MAX_BROWSER_OUT:
            raise Fatal('Browser is not reading its pipe')
        self.pending[self.next_id] = (task, session)
        task.cdp_id = self.next_id
        self.out += data
        self.flush_browser()

    def flush_browser(self):
        while self.out:
            try:
                written = os.write(self.write_fd, bytes(self.out[:65536]))
            except BlockingIOError:
                break
            except OSError:
                raise Fatal('Browser pipe is closed') from None
            del self.out[:written]
        wanted = bool(self.out)
        if wanted and not self.write_registered:
            self.selector.register(self.write_fd, selectors.EVENT_WRITE, ('browser-write', None))
        elif not wanted and self.write_registered:
            self.selector.unregister(self.write_fd)
        self.write_registered = wanted

    def read_browser(self):
        try:
            chunk = os.read(self.read_fd, 65536)
        except BlockingIOError:
            return
        except OSError:
            chunk = b''
        if not chunk:
            raise Fatal('Browser closed its pipe')
        self.on_bytes(chunk)

    def on_bytes(self, chunk):
        """Split NUL-terminated frames; a frame may arrive in any number of pieces."""
        self.inbuf += chunk
        while True:
            end = self.inbuf.find(b'\0')
            if end < 0:
                if len(self.inbuf) > MAX_FRAME:
                    raise Fatal('Browser message is too large')
                return
            raw = bytes(self.inbuf[:end])
            del self.inbuf[:end + 1]
            self.on_message(raw)

    def on_message(self, raw):
        try:
            message = json.loads(raw, parse_constant=reject_constant)
        except ValueError:
            raise Fatal('Browser sent a malformed message') from None
        if type(message) is not dict:
            raise Fatal('Browser sent a message that is not an object')
        if 'id' in message:
            entry = self.pending.pop(message['id'], None) if type(message['id']) is int else None
            if entry is None:
                return  # a reply that came after its call timed out or its tab was lost
            task, session = entry
            if 'error' in message:
                text = json.dumps(message['error'])[:400].lower()
                if session is not None and any(marker in text for marker in LOST_MARKERS):
                    self.lose(session)
                self.resume(task, error=CdpError())
            else:
                result = message.get('result')
                self.resume(task, value=result if type(result) is dict else {})
        elif type(message.get('method')) is str:
            self.on_event(message)

    def on_event(self, message):
        method = message['method']
        params = message.get('params') if type(message.get('params')) is dict else {}
        session = message.get('sessionId')
        if method == 'Target.detachedFromTarget':
            self.lose(params.get('sessionId'))
            return
        tab = self.by_session.get(session)
        if tab is None:
            return
        if method == 'Page.loadEventFired':
            self.main_loaded(tab)
        elif method == 'Page.frameNavigated':
            frame = sub(params, 'frame')
            if 'parentId' not in frame and type(frame.get('url')) is str:
                self.main_navigated(tab, frame['url'])
                if params.get('type') == 'BackForwardCacheRestore':
                    self.main_loaded(tab)  # a page restored whole fires no load event
        elif method == 'Page.javascriptDialogOpening':
            tab.dialog = {'type': clip(params.get('type'), 32), 'message': clip(params.get('message'), 200)}
        elif method == 'Page.javascriptDialogClosed':
            tab.dialog = None
        elif tab.observing is not None:
            record_event(tab, method, params)

    def main_loaded(self, tab):
        tab.loads += 1
        for task in list(tab.waiters):
            if tab.loads > task.waiting[2]:
                tab.waiters.remove(task)
                self.resume(task, value=True)

    def main_navigated(self, tab, url):
        tab.url = url
        tab.refs.clear()
        tab.ref_ids.clear()
        if not allowed_url(url):
            tab.refusals += 1
            self.spawn(enforce_blank(tab))

    # Tasks

    def spawn(self, gen, client=None, rid=None):
        task = Task(gen, client, rid)
        self.tasks.add(task)
        self.resume(task)

    def resume(self, task, value=None, error=None):
        task.waiting = task.due = task.cdp_id = None
        while True:
            try:
                command = task.gen.throw(error) if error is not None else task.gen.send(value)
            except StopIteration as done:
                return self.finish(task, {'ok': True, 'result': done.value or {}})
            except (Rejected, CdpError, Timeout) as failure:
                return self.finish(task, {'ok': False, 'error': failure_text(failure)})
            value = error = None
            if type(command) is Call:
                try:
                    self.send(command.method, command.params, command.session, task)
                except Forbidden:
                    error = Rejected('Refused by the browser helper')
                    continue
                task.waiting = ('cdp',)
                task.due = time.monotonic() + CDP_TIMEOUT
                return
            if type(command) is Sleep:
                task.waiting = ('sleep',)
                task.due = time.monotonic() + command.seconds
                return
            if type(command) is Load:
                if command.tab.loads > command.baseline:
                    value = True
                    continue
                task.waiting = ('load', command.tab, command.baseline)
                task.due = time.monotonic() + command.timeout
                command.tab.waiters.append(task)
                return
            raise AssertionError('Unknown operation step')

    def expire(self):
        now = time.monotonic()
        for task in list(self.tasks):
            if task.due is None or task.due > now:
                continue
            kind = task.waiting[0]
            if kind == 'sleep':
                self.resume(task)
                continue
            if kind == 'cdp':
                self.pending.pop(task.cdp_id, None)
            elif kind == 'load' and task in task.waiting[1].waiters:
                task.waiting[1].waiters.remove(task)
            self.resume(task, error=Timeout())

    def wait_time(self):
        dues = [task.due for task in self.tasks if task.due is not None]
        if not dues:
            return 1.0
        return max(0.0, min(1.0, min(dues) - time.monotonic()))

    def finish(self, task, body):
        self.tasks.discard(task)
        if task.client is not None:
            task.client.inflight -= 1
            self.send_body(task.client, task.rid, body)

    def lose(self, session):
        """A tab is gone (closed, detached or crashed): fail what waits on it, forget it."""
        tab = self.by_session.pop(session, None)
        if tab is None:
            return
        self.tabs.pop(tab.target, None)
        for cdp_id, (task, owner) in list(self.pending.items()):
            if owner == session:
                del self.pending[cdp_id]
                self.resume(task, error=Rejected('The tab is gone'))
        for task in list(tab.waiters):
            self.resume(task, error=Rejected('The tab is gone'))
        tab.waiters = []

    def find(self, args):
        tab = self.tabs.get(args['tab'])
        if tab is None:
            raise Rejected('Unknown tab')
        return tab

    def usable(self, args):
        tab = self.find(args)
        if not allowed_url(tab.url):
            raise Rejected('Tab is on a refused URL; navigate it to an allowed page or close it')
        return tab

    def add(self, target, session):
        if len(self.tabs) >= MAX_TABS:
            raise Rejected('Too many tabs')
        tab = Tab(target, session)
        self.tabs[target] = tab
        self.by_session[session] = tab
        return tab

    # Clients

    def accept(self):
        try:
            sock, _ = self.listener.accept()
        except BlockingIOError:
            return
        if len(self.clients) >= MAX_CLIENTS:
            sock.close()
            return
        sock.setblocking(False)
        client = Client(sock)
        self.clients[client.fd] = client
        self.selector.register(sock, selectors.EVENT_READ, ('client', client))

    def read_client(self, client):
        try:
            chunk = client.sock.recv(65536)
        except BlockingIOError:
            return
        except OSError:
            chunk = b''
        if not chunk:
            self.close_client(client)
            return
        client.inbuf += chunk
        while client.open:
            end = client.inbuf.find(b'\n')
            if end < 0:
                if len(client.inbuf) > MAX_LINE:
                    self.send_body(client, None, {'ok': False, 'error': 'Request is too large'})
                    self.close_client(client)
                return
            line = bytes(client.inbuf[:end])
            del client.inbuf[:end + 1]
            if len(line) > MAX_LINE:
                self.send_body(client, None, {'ok': False, 'error': 'Request is too large'})
                self.close_client(client)
                return
            self.request(client, line)

    def request(self, client, line):
        rid = None
        try:
            body = json.loads(line, parse_constant=reject_constant)
            if type(body) is not dict:
                raise Rejected('Request must be a JSON object')
            rid = body.get('id') if type(body.get('id')) is str and len(body['id']) <= 64 else None
            op = body.get('op')
            if type(op) is not str or op not in OPS:
                raise Rejected('Unknown operation')
            args = parse_args(op, body.get('args'))
            if client.inflight >= MAX_INFLIGHT:
                raise Rejected('Too many requests in flight')
        except (ValueError, Rejected) as failure:
            text = str(failure) if isinstance(failure, Rejected) else 'Request is not valid JSON'
            self.send_body(client, rid, {'ok': False, 'error': text})
            return
        client.inflight += 1
        self.spawn(OPS[op](self, args), client, rid)

    def send_body(self, client, rid, body):
        if not client.open:
            return
        data = json.dumps({'id': rid, **body}).encode() + b'\n'
        if len(data) > MAX_REPLY:
            data = json.dumps({'id': rid, 'ok': False, 'error': 'Result is too large'}).encode() + b'\n'
        client.out += data
        if len(client.out) > MAX_CLIENT_OUT:
            self.close_client(client)  # a client that does not read is dropped
            return
        self.flush_client(client)

    def flush_client(self, client):
        while client.open and client.out:
            try:
                sent = client.sock.send(bytes(client.out[:65536]))
            except BlockingIOError:
                break
            except OSError:
                self.close_client(client)
                return
            del client.out[:sent]
        if client.open:
            events = selectors.EVENT_READ | (selectors.EVENT_WRITE if client.out else 0)
            try:
                self.selector.modify(client.sock, events, ('client', client))
            except (KeyError, ValueError):
                pass

    def close_client(self, client):
        if not client.open:
            return
        client.open = False
        self.clients.pop(client.fd, None)
        try:
            self.selector.unregister(client.sock)
        except (KeyError, ValueError):
            pass
        client.sock.close()

    def serve(self):
        self.selector.register(self.listener, selectors.EVENT_READ, ('listen', None))
        self.selector.register(self.read_fd, selectors.EVENT_READ, ('browser', None))
        while not self.stopping:
            self.expire()
            for key, mask in self.selector.select(self.wait_time()):
                kind, client = key.data
                if kind == 'listen':
                    self.accept()
                elif kind == 'browser':
                    self.read_browser()
                elif kind == 'browser-write':
                    self.flush_browser()
                elif client.open:
                    if mask & selectors.EVENT_READ:
                        self.read_client(client)
                    if mask & selectors.EVENT_WRITE and client.open:
                        self.flush_client(client)

    def shutdown(self, reason):
        for task in list(self.tasks):
            if task.client is not None:
                self.finish(task, {'ok': False, 'error': reason})
        for client in list(self.clients.values()):
            self.close_client(client)


def enforce_blank(tab):
    """Move a tab that landed on a refused URL to a blank page. Its reply goes nowhere."""
    yield Call('Page.navigate', {'url': 'about:blank'}, tab.session)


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
            raise Fatal('Another browser helper is already listening on this socket')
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


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('socket')
    options = parser.parse_args(argv)
    for fd in (BROWSER_WRITE, BROWSER_READ):
        if not stat.S_ISFIFO(os.fstat(fd).st_mode):
            raise Fatal('Browser pipes must be on fd 3 and fd 4')
    listener, identity = bind_socket(options.socket)
    hub = Hub(BROWSER_WRITE, BROWSER_READ, listener)
    signal.signal(signal.SIGTERM, lambda _signum, _frame: setattr(hub, 'stopping', True))
    status = 0
    try:
        hub.serve()
    except Fatal as failure:
        status = 1
        hub.shutdown('Browser is unavailable')
        print(f'Diakonos browser CDP: {failure}', file=sys.stderr)
    finally:
        listener.close()
        remove_socket(options.socket, identity)
    return status


if __name__ == '__main__':
    os.umask(0o077)
    try:
        sys.exit(main(sys.argv[1:]))
    except (OSError, ValueError, RuntimeError, Fatal) as failure:
        sys.exit(f'Diakonos browser CDP: {failure}')
