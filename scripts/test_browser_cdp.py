#!/usr/bin/env python3
"""Tests for src/runtime/diakonos-browser-cdp.py with a scripted fake browser over real pipes.

No browser is started. Most tests drive the Hub in-process: the browser side is a pipe pair
read and answered by FakeChrome. The socket and process tests start the helper as a child
with its pipes on fd 3 and fd 4, as the launcher will.
"""
import importlib.util
import json
import os
from pathlib import Path
import selectors
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HELPER = Path(__file__).resolve().parents[1] / 'src/runtime/diakonos-browser-cdp.py'
spec = importlib.util.spec_from_file_location('diakonos_browser_cdp', HELPER)
cdp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cdp)

FORBIDDEN = [
    'Runtime.enable', 'Runtime.evaluate', 'Runtime.callFunctionOn', 'Debugger.enable', 'Console.enable',
    'Page.addScriptToEvaluateOnNewDocument', 'Network.getAllCookies', 'Network.getCookies',
    'Network.setCookie', 'Network.getResponseBody', 'Storage.getCookies', 'Fetch.enable',
    'Input.dispatchMouseEvent', 'Input.dispatchKeyEvent', 'Input.insertText', 'Browser.close',
    'Browser.setDownloadBehavior', 'Target.setAutoAttach', 'Target.setDiscoverTargets',
    'Target.createBrowserContext', 'DOM.setFileInputFiles', 'Target.sendMessageToTarget',
]
AX_PASSWORD = {'nodeId': '1', 'backendDOMNodeId': 7, 'role': {'value': 'textbox'},
               'name': {'value': 'Password'}, 'value': {'value': 'hunter2'},
               'properties': [{'name': 'protected', 'value': {'value': True}}]}


def quad(left, top, right, bottom):
    return [left, top, right, top, right, bottom, left, bottom]


class FakeChrome:
    """Answers CDP frames the way the browser would, and records what it was sent."""

    def __init__(self):
        self.sent = []
        self.created = []
        self.count = 0
        self.history = {}
        self.redirect = {}
        self.fail = {}
        self.silent = set()
        self.emit = []
        self.ax = []
        self.quad = quad(10, 10, 110, 60)
        self.layout_width = 1600
        self.layout_height = 1000
        self.content_width = None  # wider than the page area: a horizontal scrollbar
        self.shot = 'iVBORw0K'

    def handle(self, frame):
        method, params, session = frame['method'], frame.get('params') or {}, frame.get('sessionId')
        self.sent.append(frame)
        if method in self.silent:
            return []
        if method in self.fail:
            reply = {'id': frame['id'], 'error': {'code': -32000, 'message': self.fail[method]}}
        else:
            reply = {'id': frame['id'], 'result': self.result(method, params, session)}
        events, self.emit = self.emit, []
        return [reply] + events

    def result(self, method, params, session):
        if method == 'Target.getTargets':
            infos = [{'targetId': t, 'title': 'Tab ' + t, 'type': 'page'} for t in self.created]
            infos.append({'targetId': 'USER1', 'title': 'Private bank', 'type': 'page'})
            return {'targetInfos': infos}
        if method == 'Target.createTarget':
            self.count += 1
            self.created.append('T%d' % self.count)
            return {'targetId': 'T%d' % self.count}
        if method == 'Target.attachToTarget':
            self.history['S' + params['targetId']] = (['about:blank'], 0)
            return {'sessionId': 'S' + params['targetId']}
        if method == 'Target.closeTarget':
            self.created = [t for t in self.created if t != params['targetId']]
            return {'success': True}
        if method == 'Page.navigate':
            self.navigate(session, params['url'])
            return {'frameId': 'F'}
        if method == 'Page.reload':
            self.navigate(session, self.history[session][0][self.history[session][1]])
            return {}
        if method == 'Page.navigateToHistoryEntry':
            self.navigate(session, self.history[session][0][params['entryId']], index=params['entryId'])
            return {}
        if method == 'Page.getNavigationHistory':
            urls, index = self.history[session]
            return {'currentIndex': index, 'entries': [{'id': i, 'url': u} for i, u in enumerate(urls)]}
        if method == 'Page.captureScreenshot':
            return {'data': self.shot}
        if method == 'Accessibility.getFullAXTree':
            return {'nodes': self.ax}
        if method == 'DOM.getBoxModel':
            return {'model': {'content': self.quad}}
        if method == 'Page.getLayoutMetrics':
            return {'cssLayoutViewport': {'clientWidth': self.layout_width, 'clientHeight': self.layout_height},
                    'cssContentSize': {'width': self.content_width or self.layout_width}}
        if method == 'Page.handleJavaScriptDialog':
            self.emit.append({'method': 'Page.javascriptDialogClosed', 'sessionId': session, 'params': {}})
        return {}

    def navigate(self, session, url, index=None):
        final = self.redirect.get(url, url)
        urls, current = self.history[session]
        if index is None:
            urls, current = urls[:current + 1] + [final], current + 1
        else:
            urls[index] = final
            current = index
        self.history[session] = (urls, current)
        self.emit.append({'method': 'Page.frameNavigated', 'sessionId': session,
                          'params': {'frame': {'id': 'F', 'url': final}}})
        self.emit.append({'method': 'Page.loadEventFired', 'sessionId': session, 'params': {'timestamp': 1}})


class Harness:
    """Drives one Hub in-process: frames it writes are answered by FakeChrome, replies go back in."""

    def __init__(self):
        self.chrome = FakeChrome()
        self.to_chrome_r, self.to_chrome_w = os.pipe()
        self.to_hub_r, self.to_hub_w = os.pipe()
        os.set_blocking(self.to_chrome_r, False)
        self.hub = cdp.Hub(self.to_chrome_w, self.to_hub_r, None)
        self.results = []
        self.hub.finish = self.record
        self.buffer = b''

    def record(self, task, body):
        if task.gen.__name__ != 'enforce_blank':  # internal moves are not part of the operation
            self.results.append(body)
        self.hub.tasks.discard(task)
        if task.client is not None:
            self.hub.send_body(task.client, task.rid, body)

    def frames(self):
        while True:
            try:
                chunk = os.read(self.to_chrome_r, 65536)
            except BlockingIOError:
                break
            self.buffer += chunk
        out = []
        while b'\0' in self.buffer:
            raw, self.buffer = self.buffer.split(b'\0', 1)
            out.append(json.loads(raw))
        return out

    def pump(self, limit=5.0):
        end = time.monotonic() + limit
        while self.hub.tasks and time.monotonic() < end:
            frames = self.frames()
            for frame in frames:
                for message in self.chrome.handle(frame):
                    self.hub.on_bytes(json.dumps(message).encode() + b'\0')
            self.hub.expire()
            if not frames:
                time.sleep(0.005)
        return self.frames()

    def start(self, op, **args):
        self.results = []
        try:
            parsed = cdp.parse_args(op, args)
        except cdp.Rejected as refused:  # what the request path would answer
            self.results = [{'ok': False, 'error': str(refused)}]
            return self
        self.hub.spawn(cdp.OPS[op](self.hub, parsed))
        return self

    def run(self, op, **args):
        self.start(op, **args)
        self.pump()
        self.assertOne()
        return self.results[-1]

    def assertOne(self):
        assert len(self.results) == 1, self.results

    def ok(self, op, **args):
        body = self.run(op, **args)
        if not body['ok']:
            raise AssertionError(body)
        return body['result']

    def sent_methods(self):
        return [frame['method'] for frame in self.chrome.sent]

    def open_tab(self):
        return self.ok('new_tab')['tab']

    def close(self):
        for fd in (self.to_chrome_r, self.to_chrome_w, self.to_hub_r, self.to_hub_w):
            if fd is None:
                continue
            try:
                os.close(fd)
            except OSError:
                pass


class FramingTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.addCleanup(self.h.close)

    def test_split_and_multiple_frames(self):
        self.h.start('tabs')
        frames = self.h.frames()
        self.assertEqual(frames[0]['method'], 'Target.getTargets')
        wire = b''
        wire += json.dumps({'method': 'Page.loadEventFired', 'sessionId': 'X', 'params': {}}).encode() + b'\0'
        wire += json.dumps({'id': frames[0]['id'], 'result': {'targetInfos': []}}).encode() + b'\0'
        for i in range(0, len(wire), 3):  # arbitrary splits across reads
            self.h.hub.on_bytes(wire[i:i + 3])
        self.assertEqual(self.h.results, [{'ok': True, 'result': {'tabs': []}}])

    def test_out_of_order_replies_go_to_their_own_calls(self):
        self.h.start('tabs')
        self.h.start('tabs')
        frames = self.h.frames()
        self.assertEqual(len(frames), 2)
        self.h.hub.on_bytes(json.dumps({'id': frames[1]['id'], 'result': {'targetInfos': []}}).encode() + b'\0')
        self.assertEqual(len(self.h.results), 1)
        self.h.hub.on_bytes(json.dumps({'id': frames[0]['id'], 'error': {'message': 'x'}}).encode() + b'\0')
        self.assertEqual(len(self.h.results), 2)
        self.assertFalse(self.h.results[1]['ok'])

    def test_malformed_frame_is_fatal(self):
        with self.assertRaises(cdp.Fatal):
            self.h.hub.on_bytes(b'{bad\0')

    def test_non_object_frame_is_fatal(self):
        with self.assertRaises(cdp.Fatal):
            self.h.hub.on_bytes(b'[1,2]\0')

    def test_oversized_frame_is_fatal(self):
        original = cdp.MAX_FRAME
        cdp.MAX_FRAME = 64
        self.addCleanup(setattr, cdp, 'MAX_FRAME', original)
        with self.assertRaises(cdp.Fatal):
            self.h.hub.on_bytes(b'x' * 65)

    def test_browser_eof_is_fatal(self):
        os.close(self.h.to_hub_w)
        self.h.to_hub_w = None
        with self.assertRaises(cdp.Fatal):
            self.h.hub.read_browser()

    def test_timed_out_call_ignores_its_late_reply(self):
        original = cdp.CDP_TIMEOUT
        cdp.CDP_TIMEOUT = 0.05
        self.addCleanup(setattr, cdp, 'CDP_TIMEOUT', original)
        self.h.chrome.silent.add('Target.getTargets')
        self.h.start('tabs')
        self.h.pump(limit=2)
        self.assertEqual(self.h.results, [{'ok': False, 'error': 'Timed out waiting for the browser'}])
        frame = self.h.chrome.sent[-1]
        self.h.hub.on_bytes(json.dumps({'id': frame['id'], 'result': {'targetInfos': []}}).encode() + b'\0')
        self.assertEqual(len(self.h.results), 1)


class AllowlistTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.addCleanup(self.h.close)

    def test_forbidden_methods_are_refused_and_never_written(self):
        for method in FORBIDDEN:
            self.assertNotIn(method, cdp.ALLOWED_METHODS)
            task = cdp.Task(iter(()))
            with self.assertRaises(cdp.Forbidden):
                self.h.hub.send(method, {}, 'S1', task)
        with self.assertRaises(BlockingIOError):
            os.read(self.h.to_chrome_r, 1024)

    def test_allowlist_is_exact(self):
        self.assertEqual(len(cdp.ALLOWED_METHODS), 21)
        self.assertFalse(any(m.startswith(('Runtime.', 'Debugger.', 'Console.', 'Storage.', 'Fetch.', 'Input.',
                                           'Browser.')) for m in cdp.ALLOWED_METHODS))

    def test_attach_does_not_enable_network_or_log(self):
        self.h.open_tab()
        self.assertFalse([m for m in self.h.sent_methods() if m.startswith(('Network.', 'Log.'))])

    def test_observe_enables_only_for_its_window(self):
        tab = self.h.open_tab()
        self.h.ok('observe', tab=tab, what='network', seconds=1)
        methods = self.h.sent_methods()
        self.assertEqual([m for m in methods if m.startswith('Network.')], ['Network.enable', 'Network.disable'])
        self.assertNotIn('Log.enable', methods)

    def test_every_sent_frame_is_from_the_allowlist(self):
        tab = self.h.open_tab()
        self.h.ok('navigate', tab=tab, url='https://example.test/')
        self.h.ok('snapshot', tab=tab)
        self.h.ok('screenshot', tab=tab)
        self.h.ok('tabs')
        self.assertTrue(set(self.h.sent_methods()) <= cdp.ALLOWED_METHODS)


class UrlTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.addCleanup(self.h.close)

    def test_url_table(self):
        for url in ('http://example.test/', 'https://example.test/a?b=1#c', 'about:blank'):
            self.assertTrue(cdp.allowed_url(url), url)
        refused = ['file:///etc/passwd', 'chrome://settings', 'devtools://devtools/x', 'javascript:alert(1)',
                   'data:text/html,hi', 'view-source:https://example.test/', 'chrome-extension://abc/x.html',
                   'https://user:pw@example.test/', 'https://a b.test/', 'https://a.test/\n', '', 'ftp://x.test/',
                   'about:srcdoc', 'blob:https://x.test/1', 'http://', 'https://[::1', None, 5]
        for url in refused:
            self.assertFalse(cdp.allowed_url(url), url)

    def test_navigate_refuses_before_sending(self):
        tab = self.h.open_tab()
        before = len(self.h.chrome.sent)
        body = self.h.run('navigate', tab=tab, url='file:///etc/passwd')
        self.assertEqual(body, {'ok': False, 'error': 'Only http, https and about:blank URLs are allowed'})
        self.assertEqual([f['method'] for f in self.h.chrome.sent[before:]], [])

    def test_redirect_to_refused_url_is_undone(self):
        tab = self.h.open_tab()
        self.h.chrome.redirect['https://example.test/r'] = 'file:///etc/passwd'
        self.h.start('navigate', tab=tab, url='https://example.test/r')
        self.h.pump()
        self.assertEqual(self.h.results[-1], {'ok': False, 'error': 'The page ended on a refused URL'})
        self.assertIn('about:blank', [f['params'].get('url') for f in self.h.chrome.sent
                                      if f['method'] == 'Page.navigate'])
        self.assertNotIn('file:///etc/passwd', [f['params'].get('url') for f in self.h.chrome.sent
                                                if f['method'] == 'Page.navigate'])

    def test_tab_already_on_refused_url_is_blocked(self):
        tab = self.h.open_tab()
        self.h.hub.tabs[tab].url = 'file:///etc/passwd'  # already there, before any move
        listing = self.h.ok('tabs')['tabs']
        self.assertEqual(listing[0]['url'], '')
        self.assertTrue(listing[0]['refused'])
        self.assertFalse(self.h.run('snapshot', tab=tab)['ok'])
        self.assertFalse(self.h.run('dialog', tab=tab, action='dismiss')['ok'])
        self.h.ok('close_tab', tab=tab)

    def test_back_into_refused_entry_is_refused(self):
        tab = self.h.open_tab()
        self.h.ok('navigate', tab=tab, url='https://example.test/')
        self.h.chrome.history['S' + tab] = (['about:blank', 'file:///x', 'https://example.test/'], 2)
        body = self.h.run('back', tab=tab)
        self.assertEqual(body, {'ok': False, 'error': 'History entry is refused or invalid'})

    def test_safe_url_drops_query_and_data_bodies(self):
        self.assertEqual(cdp.safe_url('https://u:p@h.test/p?token=secret#f'), 'https://h.test/p')
        self.assertEqual(cdp.safe_url('data:text/html,<secret>'), 'data:')


class TabTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.addCleanup(self.h.close)

    def test_only_tabs_this_helper_created_are_visible(self):
        mine = self.h.open_tab()
        listing = self.h.ok('tabs')['tabs']
        self.assertEqual([t['tab'] for t in listing], [mine])
        self.assertNotIn('USER1', json.dumps(listing))

    def test_foreign_tabs_are_unreachable(self):
        self.h.open_tab()
        for op, args in (('select_tab', {}), ('close_tab', {}), ('navigate', {'url': 'https://a.test/'}),
                         ('snapshot', {}), ('observe', {'what': 'console', 'seconds': 1})):
            body = self.h.run(op, tab='USER1', **args)
            self.assertEqual(body, {'ok': False, 'error': 'Unknown tab'}, op)
        self.assertNotIn('USER1', [f['params'].get('targetId') for f in self.h.chrome.sent
                                   if f['method'].startswith('Target.')])
        self.assertNotIn('USER1', [f.get('sessionId') for f in self.h.chrome.sent])

    def test_tab_closed_outside_is_forgotten(self):
        tab = self.h.open_tab()
        self.h.chrome.created = []
        self.assertEqual(self.h.ok('tabs')['tabs'], [])
        self.assertEqual(self.h.run('snapshot', tab=tab), {'ok': False, 'error': 'Unknown tab'})

    def test_tab_limit(self):
        original = cdp.MAX_TABS
        cdp.MAX_TABS = 1
        self.addCleanup(setattr, cdp, 'MAX_TABS', original)
        self.h.open_tab()
        self.assertEqual(self.h.run('new_tab'), {'ok': False, 'error': 'Too many tabs'})

    def test_target_crash_forgets_the_tab(self):
        tab = self.h.open_tab()
        self.h.chrome.fail['Accessibility.getFullAXTree'] = 'Inspected target navigated or closed'
        self.assertFalse(self.h.run('snapshot', tab=tab)['ok'])
        self.assertEqual(self.h.ok('tabs')['tabs'], [])

    def test_detach_event_fails_waiting_work(self):
        tab = self.h.open_tab()
        self.h.chrome.silent.add('Page.navigate')
        self.h.start('navigate', tab=tab, url='https://example.test/')
        self.h.chrome.emit = []
        self.h.frames()
        self.h.hub.on_bytes(json.dumps({'method': 'Target.detachedFromTarget',
                                        'params': {'sessionId': 'S' + tab}}).encode() + b'\0')
        self.assertEqual(self.h.results, [{'ok': False, 'error': 'The tab is gone'}])
        self.assertEqual(self.h.ok('tabs')['tabs'], [])


class BoundTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.addCleanup(self.h.close)
        self.patch('MAX_TREE', 300)

    def patch(self, name, value):
        original = getattr(cdp, name)
        setattr(cdp, name, value)
        self.addCleanup(setattr, cdp, name, original)

    def test_tree_is_bounded(self):
        tab = self.h.open_tab()
        self.h.chrome.ax = [{'nodeId': str(i), 'backendDOMNodeId': i, 'role': {'value': 'button'},
                             'name': {'value': 'b%d' % i}} for i in range(1, 401)]
        result = self.h.ok('snapshot', tab=tab)
        self.assertEqual(len(result['nodes']), 300)
        self.assertTrue(result['truncated'])

    def test_names_are_clipped_and_controls_removed(self):
        tab = self.h.open_tab()
        self.h.chrome.ax = [{'nodeId': '1', 'backendDOMNodeId': 3, 'role': {'value': 'link'},
                             'name': {'value': 'x' * 500 + '\x1b[31m'}}]
        name = self.h.ok('snapshot', tab=tab)['nodes'][0]['name']
        self.assertEqual(len(name), 120)
        self.assertNotIn('\x1b', name)

    def test_screenshot_size_is_bounded(self):
        tab = self.h.open_tab()
        self.h.chrome.shot = 'A' * (cdp.PNG_BASE64_LIMIT + 1)
        self.assertEqual(self.h.run('screenshot', tab=tab),
                         {'ok': False, 'error': 'Screenshot is missing or larger than 2 MiB'})

    def test_request_line_limit_closes_the_client(self):
        self.patch('MAX_LINE', 100)
        mine, theirs = socket.socketpair()
        self.addCleanup(theirs.close)
        self.addCleanup(mine.close)
        client = cdp.Client(mine)
        mine.setblocking(False)
        theirs.sendall(b'x' * 200)
        self.h.hub.read_client(client)
        self.assertFalse(client.open)
        theirs.settimeout(1)
        self.assertIn(b'Request is too large', theirs.recv(4096))

    def test_in_flight_limit(self):
        self.patch('MAX_INFLIGHT', 1)
        mine, theirs = socket.socketpair()
        self.addCleanup(theirs.close)
        self.addCleanup(mine.close)
        mine.setblocking(False)
        client = cdp.Client(mine)
        theirs.sendall(b'{"id":"a","op":"tabs"}\n{"id":"b","op":"tabs"}\n')
        self.h.hub.read_client(client)
        theirs.settimeout(1)
        reply = json.loads(theirs.recv(4096).split(b'\n')[0])
        self.assertEqual(reply, {'id': 'b', 'ok': False, 'error': 'Too many requests in flight'})

    def test_slow_client_is_dropped(self):
        self.patch('MAX_CLIENT_OUT', 50)
        mine, theirs = socket.socketpair()
        self.addCleanup(theirs.close)
        mine.setblocking(False)
        client = cdp.Client(mine)
        for _ in range(200):  # nobody reads theirs, so the kernel buffer fills and replies queue up
            self.h.hub.send_body(client, 'x', {'ok': True, 'result': {'pad': 'y' * 100000}})
            if not client.open:
                break
        self.assertFalse(client.open)

    def test_bad_requests_get_clear_errors(self):
        mine, theirs = socket.socketpair()
        self.addCleanup(theirs.close)
        self.addCleanup(mine.close)
        mine.setblocking(False)
        client = cdp.Client(mine)
        theirs.sendall(b'[1]\n{"id":"q","op":"runtime_eval"}\n{"id":"r","op":"navigate","args":{"tab":"T1"}}\n'
                       b'{"id":"s","op":"tabs","args":{"x":1}}\nnot json\n')
        self.h.hub.read_client(client)
        theirs.settimeout(1)
        lines = theirs.recv(65536).splitlines()
        self.assertEqual(len(lines), 5, lines)
        replies = [json.loads(line) for line in lines]
        self.assertEqual(replies[0]['error'], 'Request must be a JSON object')
        self.assertEqual(replies[1]['error'], 'Unknown operation')
        self.assertEqual(replies[2]['error'], 'Missing argument: url')
        self.assertEqual(replies[3]['error'], 'Unknown argument')
        self.assertEqual(replies[4]['error'], 'Request is not valid JSON')


class PasswordTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.addCleanup(self.h.close)

    def test_password_values_are_never_returned(self):
        tab = self.h.open_tab()
        unknown = dict(AX_PASSWORD, backendDOMNodeId=8, properties=[])
        visible = {'nodeId': '3', 'backendDOMNodeId': 9, 'role': {'value': 'textbox'},
                   'name': {'value': 'Email'}, 'value': {'value': 'me@example.test'},
                   'properties': [{'name': 'protected', 'value': {'value': False}}]}
        self.h.chrome.ax = [AX_PASSWORD, unknown, visible]
        result = self.h.ok('snapshot', tab=tab)
        dumped = json.dumps(result)
        self.assertNotIn('hunter2', dumped)
        self.assertNotIn('value', result['nodes'][0])
        self.assertTrue(result['nodes'][0]['redacted'])
        self.assertTrue(result['nodes'][1]['redacted'])
        self.assertEqual(result['nodes'][2]['value'], 'me@example.test')

    def test_text_search_ignores_values(self):
        tab = self.h.open_tab()
        self.h.chrome.ax = [AX_PASSWORD]
        body = self.h.run('wait', tab=tab, **{'for': 'text'}, text='hunter2', timeout=1)
        self.assertFalse(body['ok'])
        self.assertIn('did not appear', body['error'])


class RefTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.addCleanup(self.h.close)
        self.tab = self.h.open_tab()
        self.h.chrome.ax = [{'nodeId': '1', 'backendDOMNodeId': 42, 'role': {'value': 'button'},
                             'name': {'value': 'Save'}}]

    def test_refs_are_stable_within_a_page(self):
        first = self.h.ok('snapshot', tab=self.tab)['nodes'][0]['ref']
        second = self.h.ok('snapshot', tab=self.tab)['nodes'][0]['ref']
        self.assertEqual(first, second)

    def test_rect_gives_a_viewport_point_and_size(self):
        ref = self.h.ok('snapshot', tab=self.tab)['nodes'][0]['ref']
        result = self.h.ok('rect', tab=self.tab, ref=ref)
        self.assertTrue(result['visible'])
        self.assertEqual(result['width'], 100)
        self.assertEqual(result['click'], {'x': 60, 'y': 35})
        self.assertEqual(result['viewport'], {'width': 1600, 'height': 1000})
        self.assertNotIn('screen', result)
        scroll = [f for f in self.h.chrome.sent if f['method'] == 'DOM.scrollIntoViewIfNeeded']
        self.assertEqual(scroll[-1]['params'], {'backendNodeId': 42})

    def test_rect_brings_the_tab_to_the_front_before_layout(self):
        ref = self.h.ok('snapshot', tab=self.tab)['nodes'][0]['ref']
        self.h.ok('rect', tab=self.tab, ref=ref)
        methods = self.sent_methods_after_snapshot()
        self.assertLess(methods.index('Target.activateTarget'), methods.index('DOM.getBoxModel'))

    def sent_methods_after_snapshot(self):
        frames = self.h.chrome.sent
        start = max(i for i, f in enumerate(frames) if f['method'] == 'Accessibility.getFullAXTree')
        return [f['method'] for f in frames[start:]]

    def test_screenshot_brings_the_tab_to_the_front_first(self):
        self.h.ok('screenshot', tab=self.tab)
        self.assertEqual(self.h.chrome.sent[-2]['method'], 'Target.activateTarget')
        self.assertEqual(self.h.chrome.sent[-1]['method'], 'Page.captureScreenshot')

    def test_horizontal_scrollbar_adds_15_pixels_to_the_viewport_height(self):
        self.h.chrome.content_width = 1700
        ref = self.h.ok('snapshot', tab=self.tab)['nodes'][0]['ref']
        self.assertEqual(self.h.ok('rect', tab=self.tab, ref=ref)['viewport'], {'width': 1600, 'height': 1015})
        self.assertEqual(self.h.ok('viewport', tab=self.tab), {'width': 1600, 'height': 1015})

    def test_click_point_stays_inside_the_page_area_above_the_scrollbar(self):
        self.h.chrome.content_width = 1700
        self.h.chrome.quad = quad(10, 990, 110, 1040)  # the bottom of the element is under the scrollbar
        ref = self.h.ok('snapshot', tab=self.tab)['nodes'][0]['ref']
        result = self.h.ok('rect', tab=self.tab, ref=ref)
        self.assertEqual(result['click'], {'x': 60, 'y': 995})

    def test_offscreen_element_has_no_click_point(self):
        ref = self.h.ok('snapshot', tab=self.tab)['nodes'][0]['ref']
        self.h.chrome.quad = quad(10, 1200, 110, 1260)
        result = self.h.ok('rect', tab=self.tab, ref=ref)
        self.assertFalse(result['visible'])
        self.assertNotIn('click', result)

    def test_viewport_reports_the_layout_size(self):
        self.h.chrome.layout_width = 1596
        self.h.chrome.layout_height = 850
        self.assertEqual(self.h.ok('viewport', tab=self.tab), {'width': 1596, 'height': 850})

    def test_viewport_rejects_an_empty_layout(self):
        self.h.chrome.layout_height = 0
        self.assertEqual(self.h.run('viewport', tab=self.tab),
                         {'ok': False, 'error': 'Browser viewport is unavailable'})

    def test_navigation_makes_refs_stale(self):
        ref = self.h.ok('snapshot', tab=self.tab)['nodes'][0]['ref']
        self.h.ok('navigate', tab=self.tab, url='https://example.test/next')
        self.assertEqual(self.h.run('rect', tab=self.tab, ref=ref),
                         {'ok': False, 'error': 'Unknown or stale ref'})

    def test_failed_scroll_is_a_stale_ref(self):
        ref = self.h.ok('snapshot', tab=self.tab)['nodes'][0]['ref']
        self.h.chrome.fail['DOM.scrollIntoViewIfNeeded'] = 'Could not find node with given id'
        self.assertFalse(self.h.run('rect', tab=self.tab, ref=ref)['ok'])
        self.assertEqual(self.h.run('rect', tab=self.tab, ref=ref),
                         {'ok': False, 'error': 'Unknown or stale ref'})

    def test_malformed_and_unknown_refs(self):
        self.assertEqual(self.h.run('rect', tab=self.tab, ref='x1'), {'ok': False, 'error': 'Invalid ref'})
        self.assertEqual(self.h.run('rect', tab=self.tab, ref='e999'),
                         {'ok': False, 'error': 'Unknown or stale ref'})


class DialogAndObserveTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.addCleanup(self.h.close)
        self.tab = self.h.open_tab()

    def open_dialog(self, kind='prompt', message='Enter name'):
        self.h.hub.on_bytes(json.dumps({'method': 'Page.javascriptDialogOpening', 'sessionId': 'S' + self.tab,
                                        'params': {'type': kind, 'message': message}}).encode() + b'\0')

    def test_dialog_accept_with_prompt_text(self):
        self.open_dialog()
        self.assertEqual(self.h.ok('snapshot', tab=self.tab)['dialog'],
                         {'type': 'prompt', 'message': 'Enter name'})
        self.h.ok('dialog', tab=self.tab, action='accept', prompt_text='Ana')
        sent = [f for f in self.h.chrome.sent if f['method'] == 'Page.handleJavaScriptDialog'][-1]
        self.assertEqual(sent['params'], {'accept': True, 'promptText': 'Ana'})
        self.assertEqual(self.h.run('dialog', tab=self.tab, action='accept'),
                         {'ok': False, 'error': 'No dialog is open on this tab'})

    def test_dismiss_refuses_prompt_text(self):
        self.open_dialog()
        self.assertEqual(self.h.run('dialog', tab=self.tab, action='dismiss', prompt_text='x'),
                         {'ok': False, 'error': 'prompt_text needs accept'})

    def test_network_summary_has_no_query_headers_or_bodies(self):
        self.h.chrome.emit = []
        self.h.start('observe', tab=self.tab, what='network', seconds=1)
        self.h.hub.on_bytes(json.dumps({'method': 'Network.requestWillBeSent', 'sessionId': 'S' + self.tab,
                                        'params': {'requestId': 'R1', 'type': 'Fetch', 'request': {
                                            'method': 'GET', 'url': 'https://h.test/api?token=secret',
                                            'headers': {'Cookie': 'sid=secret'}}}}).encode() + b'\0')
        self.h.hub.on_bytes(json.dumps({'method': 'Network.loadingFailed', 'sessionId': 'S' + self.tab,
                                        'params': {'requestId': 'R1', 'errorText': 'net::ERR_FAILED'}}).encode() + b'\0')
        self.h.pump()
        entries = self.h.results[-1]['result']['entries']
        self.assertEqual(entries, [{'method': 'GET', 'url': 'https://h.test/api', 'type': 'Fetch',
                                    'error': 'net::ERR_FAILED'}])
        self.assertNotIn('secret', json.dumps(self.h.results[-1]))

    def test_console_summary_is_bounded_and_clipped(self):
        self.h.start('observe', tab=self.tab, what='console', seconds=1)
        self.h.hub.on_bytes(json.dumps({'method': 'Log.entryAdded', 'sessionId': 'S' + self.tab,
                                        'params': {'entry': {'level': 'error', 'source': 'network',
                                                             'text': 'y' * 500,
                                                             'url': 'https://h.test/a?k=v'}}}).encode() + b'\0')
        self.h.pump()
        entry = self.h.results[-1]['result']['entries'][0]
        self.assertEqual(len(entry['text']), 200)
        self.assertEqual(entry['url'], 'https://h.test/a')
        self.assertIn('Log.disable', self.h.sent_methods())

    def test_one_observation_per_tab(self):
        self.h.start('observe', tab=self.tab, what='console', seconds=1)
        self.h.start('observe', tab=self.tab, what='network', seconds=1)
        self.h.pump()
        errors = [r for r in self.h.results if not r['ok']]
        self.assertEqual(errors, [{'ok': False, 'error': 'An observation is already running on this tab'}])


class WaitTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.addCleanup(self.h.close)
        self.tab = self.h.open_tab()

    def test_wait_for_text_finds_accessible_name(self):
        self.h.chrome.ax = [{'nodeId': '1', 'backendDOMNodeId': 5, 'role': {'value': 'heading'},
                             'name': {'value': 'Welcome back'}}]
        self.assertEqual(self.h.ok('wait', tab=self.tab, **{'for': 'text'}, text='welcome'), {'found': True})

    def test_wait_for_load_reports_false_on_timeout(self):
        self.assertEqual(self.h.ok('wait', tab=self.tab, **{'for': 'load'}, timeout=1), {'loaded': False})

    def test_navigate_reports_loaded(self):
        self.assertEqual(self.h.ok('navigate', tab=self.tab, url='https://example.test/')['loaded'], True)


class SocketAndProcessTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.mkdtemp(prefix='cdp-test-')
        os.chmod(self.directory, 0o700)
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.socket_path = os.path.join(self.directory, 'cdp.sock')
        self.procs = []
        self.addCleanup(self.stop_all)

    def stop_all(self):
        for proc, pipes in self.procs:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
            for fd in pipes:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def spawn(self, path=None):
        """Start the helper with pipe A on fd 3 (helper writes) and pipe B on fd 4 (helper reads)."""
        to_browser_r, to_browser_w = os.pipe()
        from_browser_r, from_browser_w = os.pipe()
        child_w = fcntl_dup(to_browser_w)
        child_r = fcntl_dup(from_browser_r)
        for fd in (to_browser_w, from_browser_r):
            os.close(fd)

        # sh redirections place the pipe ends on fd 3 and fd 4 after the child's fd table is set up
        script = 'exec "$0" "$@" 3<&%d 4<&%d' % (child_w, child_r)
        proc = subprocess.Popen(['/bin/sh', '-c', script, sys.executable, str(HELPER),
                                 path or self.socket_path],
                                pass_fds=(child_w, child_r), stderr=subprocess.PIPE)
        os.close(child_w)
        os.close(child_r)
        self.procs.append((proc, [to_browser_r, from_browser_w]))
        return proc, to_browser_r, from_browser_w

    def wait_for_socket(self, proc, path=None):
        path = path or self.socket_path
        end = time.monotonic() + 5
        while time.monotonic() < end:
            if os.path.exists(path) or proc.poll() is not None:
                return
            time.sleep(0.02)

    def test_socket_permissions_and_cleanup(self):
        proc, _, _ = self.spawn()
        self.wait_for_socket(proc)
        self.assertEqual(stat.S_IMODE(os.stat(self.socket_path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.directory).st_mode), 0o700)
        proc.terminate()
        proc.wait(timeout=5)
        self.assertFalse(os.path.exists(self.socket_path))

    def test_refuses_existing_regular_file(self):
        with open(self.socket_path, 'w') as handle:
            handle.write('not ours')
        proc, _, _ = self.spawn()
        self.assertNotEqual(proc.wait(timeout=5), 0)
        self.assertIn(b'not our socket', proc.stderr.read())
        with open(self.socket_path) as handle:
            self.assertEqual(handle.read(), 'not ours')

    def test_refuses_shared_directory(self):
        shared = os.path.join(self.directory, 'shared')
        os.mkdir(shared)
        os.chmod(shared, 0o755)
        proc, _, _ = self.spawn(os.path.join(shared, 's.sock'))
        self.assertNotEqual(proc.wait(timeout=5), 0)

    def test_client_limit_and_round_trip(self):
        proc, from_helper, to_helper = self.spawn()
        self.wait_for_socket(proc)
        chrome = threading.Thread(target=answer_frames, args=(from_helper, to_helper, FakeChrome()), daemon=True)
        chrome.start()
        clients = []
        for _ in range(cdp.MAX_CLIENTS):
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.connect(self.socket_path)
            clients.append(sock)
        extra = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        extra.connect(self.socket_path)
        extra.settimeout(2)
        self.assertEqual(extra.recv(10), b'')
        clients[0].settimeout(5)
        clients[0].sendall(b'{"id":"1","op":"tabs"}\n')
        reader = clients[0].makefile('rb')
        self.assertEqual(json.loads(reader.readline()), {'id': '1', 'ok': True, 'result': {'tabs': []}})
        for sock in clients:
            sock.close()
        extra.close()

    def test_browser_death_stops_the_helper_and_tells_clients(self):
        proc, from_helper, to_helper = self.spawn()
        self.wait_for_socket(proc)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.connect(self.socket_path)
        sock.settimeout(5)
        reader = sock.makefile('rb')
        sock.sendall(b'{"id":"9","op":"tabs"}\n')
        os.read(from_helper, 65536)  # the tabs call reached the browser pipe
        os.close(to_helper)  # the browser is gone: the helper sees EOF on fd 4
        self.assertNotEqual(proc.wait(timeout=5), 0)
        self.assertIn(b'Diakonos browser CDP', proc.stderr.read())
        self.assertEqual(json.loads(reader.readline()), {'id': '9', 'ok': False, 'error': 'Browser is unavailable'})
        sock.close()
        self.assertFalse(os.path.exists(self.socket_path))

    def test_concurrent_clients_get_their_own_replies(self):
        proc, from_helper, to_helper = self.spawn()
        self.wait_for_socket(proc)
        threading.Thread(target=answer_frames, args=(from_helper, to_helper, FakeChrome()), daemon=True).start()
        results = {}

        def client(name):
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.connect(self.socket_path)
            sock.settimeout(5)
            for i in range(5):
                sock.sendall(json.dumps({'id': '%s%d' % (name, i), 'op': 'tabs'}).encode() + b'\n')
            reader = sock.makefile('rb')
            results[name] = [json.loads(reader.readline())['id'] for _ in range(5)]
            sock.close()

        threads = [threading.Thread(target=client, args=(n,)) for n in ('a', 'b')]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(sorted(results['a']), ['a%d' % i for i in range(5)])
        self.assertEqual(sorted(results['b']), ['b%d' % i for i in range(5)])


def fcntl_dup(fd):
    import fcntl
    return fcntl.fcntl(fd, fcntl.F_DUPFD, 100)


def answer_frames(from_helper, to_helper, chrome):
    """Fake browser process: read NUL frames from the helper, answer them on the return pipe."""
    buffer = b''
    while True:
        try:
            chunk = os.read(from_helper, 65536)
        except OSError:
            return
        if not chunk:
            return
        buffer += chunk
        while b'\0' in buffer:
            raw, buffer = buffer.split(b'\0', 1)
            for message in chrome.handle(json.loads(raw)):
                os.write(to_helper, json.dumps(message).encode() + b'\0')


if __name__ == '__main__':
    unittest.main(verbosity=2)
