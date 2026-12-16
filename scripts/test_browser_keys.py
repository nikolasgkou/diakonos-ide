"""Key and pointer mapping of BrowserInput, and its socket messages, from production Java against a fake helper."""
from pathlib import Path
import json
import shutil
import socket
import subprocess
import tempfile
import sys
import threading
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_browser_input import Xserver, clean_env, wait_until  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
SOURCES = [ROOT / 'src/modules/agents/src/org/diakonos/agents/browser/BrowserInput.java',
           ROOT / 'src/modules/agents/src/org/diakonos/agents/browser/BrowserViewport.java',
           ROOT / 'src/modules/agents/src/org/diakonos/agents/browser/BrowserCapture.java',
           ROOT / 'src/modules/agents/src/org/diakonos/agents/browser/BrowserShortcuts.java']

MAPPING_PROBE = r'''
package org.diakonos.agents.browser;

import java.awt.event.KeyEvent;
import java.awt.event.MouseEvent;

public class BrowserKeyProbe {
  static final javax.swing.JPanel SOURCE = new javax.swing.JPanel();
  static void line(String label, Object value) { System.out.println(label + "=" + value); }

  public static void main(String[] args) {
    Object[][] named = {{"Enter", KeyEvent.VK_ENTER}, {"F1", KeyEvent.VK_F1}, {"F11", KeyEvent.VK_F11},
      {"F12", KeyEvent.VK_F12}, {"F13", KeyEvent.VK_F13}, {"F24", KeyEvent.VK_F24},
      {"Numpad7", KeyEvent.VK_NUMPAD7}, {"Multiply", KeyEvent.VK_MULTIPLY}, {"Left", KeyEvent.VK_LEFT},
      {"PageUp", KeyEvent.VK_PAGE_UP}, {"PageDown", KeyEvent.VK_PAGE_DOWN}, {"Delete", KeyEvent.VK_DELETE},
      {"Insert", KeyEvent.VK_INSERT}, {"Home", KeyEvent.VK_HOME}, {"End", KeyEvent.VK_END},
      {"BackSpace", KeyEvent.VK_BACK_SPACE}, {"Tab", KeyEvent.VK_TAB}, {"Escape", KeyEvent.VK_ESCAPE},
      {"Shift", KeyEvent.VK_SHIFT}, {"Control", KeyEvent.VK_CONTROL}, {"Alt", KeyEvent.VK_ALT}};
    for (Object[] entry : named) {
      line("named." + entry[0], BrowserInput.keysym((Integer)entry[1], KeyEvent.CHAR_UNDEFINED, false));
    }
    line("plain.1", BrowserInput.keysym(KeyEvent.VK_1, '1', false));
    line("plain.bang", BrowserInput.keysym(KeyEvent.VK_1, '!', false));
    line("plain.A", BrowserInput.keysym(KeyEvent.VK_A, 'A', false));
    line("plain.space", BrowserInput.keysym(KeyEvent.VK_SPACE, ' ', false));
    line("plain.greek", BrowserInput.keysym(KeyEvent.VK_UNDEFINED, (char)0x3B1, false));
    line("plain.ctrlchar", BrowserInput.keysym(KeyEvent.VK_UNDEFINED, (char)3, false));
    line("short.C", BrowserInput.keysym(KeyEvent.VK_C, (char)3, true));
    line("short.1", BrowserInput.keysym(KeyEvent.VK_1, (char)0, true));
    line("short.slash", BrowserInput.keysym(KeyEvent.VK_SLASH, '/', true));
    line("short.greek_psi", BrowserInput.keysym(KeyEvent.VK_UNDEFINED, (char)0x3C8, true));
    line("short.greek_PSI", BrowserInput.keysym(KeyEvent.VK_UNDEFINED, (char)0x3A8, true));
    line("short.greek_final_sigma", BrowserInput.keysym(KeyEvent.VK_UNDEFINED, (char)0x3C2, true));
    line("short.greek_question", BrowserInput.keysym(KeyEvent.VK_UNDEFINED, (char)0x37E, true));
    line("short.ctrlchar_unmapped", BrowserInput.keysym(KeyEvent.VK_UNDEFINED, (char)3, true));
    int[] greek = {0x3C2, 0x3B5, 0x3C1, 0x3C4, 0x3C5, 0x3B8, 0x3B9, 0x3BF, 0x3C0, 0x3B1, 0x3C3, 0x3B4, 0x3C6,
      0x3B3, 0x3B7, 0x3BE, 0x3BA, 0x3BB, 0x3B6, 0x3C7, 0x3C8, 0x3C9, 0x3B2, 0x3BD, 0x3BC, 0x37E};
    StringBuilder latin = new StringBuilder();
    for (int cp : greek) latin.append(BrowserInput.greekToLatin((char)cp));
    line("greek.table", latin);
    line("greek.upper_psi", BrowserInput.greekToLatin((char)0x3A8));
    line("reserved.F12", BrowserInput.reserved(KeyEvent.VK_F12, (char)0, false, false));
    line("reserved.ctrl_shift_I", BrowserInput.reserved(KeyEvent.VK_I, (char)9, true, true));
    line("reserved.ctrl_shift_J", BrowserInput.reserved(KeyEvent.VK_J, (char)10, true, true));
    line("reserved.ctrl_shift_C", BrowserInput.reserved(KeyEvent.VK_C, (char)3, true, true));
    line("reserved.greek_ctrl_shift_psi", BrowserInput.reserved(KeyEvent.VK_UNDEFINED, (char)0x3C8, true, true));
    line("reserved.ctrl_I_only", BrowserInput.reserved(KeyEvent.VK_I, (char)9, true, false));
    line("reserved.ctrl_shift_V", BrowserInput.reserved(KeyEvent.VK_V, (char)22, true, true));
    int ctrl = java.awt.event.InputEvent.CTRL_DOWN_MASK;
    int alt = java.awt.event.InputEvent.ALT_DOWN_MASK;
    int shift = java.awt.event.InputEvent.SHIFT_DOWN_MASK;
    line("copy.ctrl_C", BrowserInput.copyKey(KeyEvent.VK_C, (char)3, true, false, false, false));
    line("copy.ctrl_X", BrowserInput.copyKey(KeyEvent.VK_X, (char)24, true, false, false, false));
    line("copy.ctrl_Insert", BrowserInput.copyKey(KeyEvent.VK_INSERT, KeyEvent.CHAR_UNDEFINED, true, false, false, false));
    line("copy.greek_ctrl_psi", BrowserInput.copyKey(KeyEvent.VK_UNDEFINED, (char)0x3C8, true, false, false, false));
    line("copy.plain_C", BrowserInput.copyKey(KeyEvent.VK_C, 'c', false, false, false, false));
    line("copy.ctrl_shift_C", BrowserInput.copyKey(KeyEvent.VK_C, (char)3, true, false, false, true));
    line("copy.ctrl_alt_C", BrowserInput.copyKey(KeyEvent.VK_C, (char)3, true, true, false, false));
    line("copy.ctrl_V", BrowserInput.copyKey(KeyEvent.VK_V, (char)22, true, false, false, false));
    line("copy.shift_Insert", BrowserInput.copyKey(KeyEvent.VK_INSERT, KeyEvent.CHAR_UNDEFINED, false, false, false, true));
    line("ide.alt_1", BrowserShortcuts.ideKeeps(KeyEvent.VK_1, '1', alt));
    line("ide.alt_0", BrowserShortcuts.ideKeeps(KeyEvent.VK_0, '0', alt));
    line("ide.alt_A", BrowserShortcuts.ideKeeps(KeyEvent.VK_A, 'a', alt));
    line("ide.alt_shift_1", BrowserShortcuts.ideKeeps(KeyEvent.VK_1, '!', alt | shift));
    line("ide.ctrl_F4", BrowserShortcuts.ideKeeps(KeyEvent.VK_F4, KeyEvent.CHAR_UNDEFINED, ctrl));
    line("ide.F4", BrowserShortcuts.ideKeeps(KeyEvent.VK_F4, KeyEvent.CHAR_UNDEFINED, 0));
    line("ide.ctrl_shift_A", BrowserShortcuts.ideKeeps(KeyEvent.VK_A, (char)1, ctrl | shift));
    line("ide.greek_ctrl_shift_alpha", BrowserShortcuts.ideKeeps(KeyEvent.VK_UNDEFINED, (char)0x391, ctrl | shift));
    line("ide.ctrl_A", BrowserShortcuts.ideKeeps(KeyEvent.VK_A, (char)1, ctrl));
    for (int code : new int[]{KeyEvent.VK_T, KeyEvent.VK_W, KeyEvent.VK_F, KeyEvent.VK_L, KeyEvent.VK_TAB}) {
      line("ide.page_ctrl_" + KeyEvent.getKeyText(code), BrowserShortcuts.ideKeeps(code, (char)0, ctrl));
    }
    line("ide.page_F5", BrowserShortcuts.ideKeeps(KeyEvent.VK_F5, KeyEvent.CHAR_UNDEFINED, 0));
    line("ide.page_Escape", BrowserShortcuts.ideKeeps(KeyEvent.VK_ESCAPE, (char)27, 0));
    line("ide.page_ctrl_shift_T", BrowserShortcuts.ideKeeps(KeyEvent.VK_T, (char)20, ctrl | shift));
    line("ide.page_shift", BrowserShortcuts.ideKeeps(KeyEvent.VK_SHIFT, KeyEvent.CHAR_UNDEFINED, shift));
    int[] buttons = {1, 2, 3, 4, 5, 6, 0};
    for (int button : buttons) line("x11." + button, BrowserInput.x11Button(button));
    line("tracking.undefined", BrowserInput.trackingKey(KeyEvent.VK_UNDEFINED));
    line("tracking.A", BrowserInput.trackingKey(KeyEvent.VK_A));
  }
}
'''

SOCKET_PROBE = r'''
package org.diakonos.agents.browser;

import java.awt.event.InputEvent;
import java.awt.event.KeyEvent;
import java.awt.event.MouseEvent;
import java.awt.event.MouseWheelEvent;
import java.nio.file.Path;

public class BrowserSocketProbe {
  static final javax.swing.JPanel SOURCE = new javax.swing.JPanel();
  static KeyEvent key(int id, int code, char c, int modifiers) {
    return new KeyEvent(SOURCE, id, 0L, modifiers, code, c);
  }
  static void pointer(BrowserInput input, int id, int x, int y, int button) {
    input.pointer(new MouseEvent(SOURCE, id, 0L, 0, x, y, 1, false, button), x, y);
  }

  public static void main(String[] args) throws Exception {
    BrowserInput input = new BrowserInput(() -> ":7", () -> Path.of(args[0]));
    int ctrl = InputEvent.CTRL_DOWN_MASK;
    int shift = InputEvent.SHIFT_DOWN_MASK;
    input.key(key(KeyEvent.KEY_PRESSED, KeyEvent.VK_A, 'a', 0));
    input.key(key(KeyEvent.KEY_TYPED, KeyEvent.VK_UNDEFINED, 'a', 0));  // ASCII is never typed twice
    input.key(key(KeyEvent.KEY_RELEASED, KeyEvent.VK_A, 'a', 0));
    input.key(key(KeyEvent.KEY_PRESSED, KeyEvent.VK_CONTROL, KeyEvent.CHAR_UNDEFINED, ctrl));
    input.key(key(KeyEvent.KEY_PRESSED, KeyEvent.VK_C, (char)3, ctrl));
    input.key(key(KeyEvent.KEY_RELEASED, KeyEvent.VK_C, (char)3, ctrl));
    input.key(key(KeyEvent.KEY_RELEASED, KeyEvent.VK_CONTROL, KeyEvent.CHAR_UNDEFINED, 0));
    input.key(key(KeyEvent.KEY_PRESSED, KeyEvent.VK_UNDEFINED, (char)0x3C8, ctrl));
    input.key(key(KeyEvent.KEY_RELEASED, KeyEvent.VK_UNDEFINED, (char)3, 0));
    input.key(key(KeyEvent.KEY_PRESSED, KeyEvent.VK_A, 'A', shift));
    input.key(key(KeyEvent.KEY_RELEASED, KeyEvent.VK_A, 'A', 0));
    input.key(key(KeyEvent.KEY_PRESSED, KeyEvent.VK_F12, KeyEvent.CHAR_UNDEFINED, 0));       // swallowed
    input.key(key(KeyEvent.KEY_PRESSED, KeyEvent.VK_I, (char)9, ctrl | shift));             // swallowed
    input.key(key(KeyEvent.KEY_TYPED, KeyEvent.VK_UNDEFINED, (char)0xE9, 0));               // paste: no display here
    pointer(input, MouseEvent.MOUSE_MOVED, 10, 10, MouseEvent.NOBUTTON);
    pointer(input, MouseEvent.MOUSE_MOVED, 20, 20, MouseEvent.NOBUTTON);
    pointer(input, MouseEvent.MOUSE_MOVED, 30, 30, MouseEvent.NOBUTTON);
    pointer(input, MouseEvent.MOUSE_PRESSED, 30, 30, 4);
    pointer(input, MouseEvent.MOUSE_RELEASED, 30, 30, 4);
    input.pointer(new MouseWheelEvent(SOURCE, MouseEvent.MOUSE_WHEEL, 0L, 0, 30, 30, 1, false,
      MouseWheelEvent.WHEEL_UNIT_SCROLL, 1, -2), 30, 30);
    input.key(key(KeyEvent.KEY_PRESSED, KeyEvent.VK_PAGE_DOWN, KeyEvent.CHAR_UNDEFINED, 0));
    input.key(key(KeyEvent.KEY_RELEASED, KeyEvent.VK_PAGE_DOWN, KeyEvent.CHAR_UNDEFINED, 0));
    input.key(key(KeyEvent.KEY_PRESSED, KeyEvent.VK_ENTER, '\n', 0));
    input.key(key(KeyEvent.KEY_RELEASED, KeyEvent.VK_ENTER, '\n', 0));
    input.key(key(KeyEvent.KEY_PRESSED, KeyEvent.VK_QUOTE, '"', 0));
    input.key(key(KeyEvent.KEY_RELEASED, KeyEvent.VK_QUOTE, '"', 0));
    input.releaseAll();
    input.close();
    for (Thread thread : Thread.getAllStackTraces().keySet()) {
      if (thread.getName().equals("browser-input")) thread.join(10_000);
    }
    System.out.println("done");
  }
}
'''


COPY_PROBE = r'''
package org.diakonos.agents.browser;

import java.awt.event.InputEvent;
import java.awt.event.KeyEvent;
import java.nio.file.Path;

public class BrowserCopyProbe {
  static final javax.swing.JPanel SOURCE = new javax.swing.JPanel();
  static KeyEvent key(int id, int code, char c, int modifiers) {
    return new KeyEvent(SOURCE, id, 0L, modifiers, code, c);
  }

  public static void main(String[] args) throws Exception {
    BrowserInput input = new BrowserInput(() -> args[1], () -> Path.of(args[0]),
      text -> System.out.println("copied=" + text.length() + ":" + (text.length() > 20 ? "" : text)));
    int ctrl = InputEvent.CTRL_DOWN_MASK;
    input.key(key(KeyEvent.KEY_PRESSED, KeyEvent.VK_CONTROL, KeyEvent.CHAR_UNDEFINED, ctrl));
    input.key(key(KeyEvent.KEY_PRESSED, KeyEvent.VK_C, (char)3, ctrl));
    input.key(key(KeyEvent.KEY_RELEASED, KeyEvent.VK_C, (char)3, ctrl));
    input.key(key(KeyEvent.KEY_RELEASED, KeyEvent.VK_CONTROL, KeyEvent.CHAR_UNDEFINED, 0));
    System.in.read();  // until the test has seen what it waits for
    input.close();
    for (Thread thread : Thread.getAllStackTraces().keySet()) {
      if (thread.getName().equals("browser-input")) thread.join(20_000);
    }
    System.out.println("done");
  }
}
'''


class FakeHelper:
    """Answers each JSON line with {"ok": true}. With `drop_after`, the first connection closes after that many lines."""

    def __init__(self, path, drop_after=None, on_line=None):
        self.path = path
        self.on_line = on_line
        self.drop_after = drop_after
        self.connections = 0
        self.lines = []
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(str(path))
        self.server.listen(4)
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self):
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            self.connections += 1
            with conn:
                count = 0
                for line in conn.makefile('rb'):
                    self.lines.append((self.connections, line.decode().strip()))
                    if self.on_line is not None:
                        self.on_line(line.decode().strip())
                    count += 1
                    if self.connections == 1 and self.drop_after == count:
                        break  # close without replying, as a lost helper would
                    conn.sendall(b'{"ok": true}\n')

    def close(self):
        self.server.close()


@unittest.skipUnless(shutil.which('javac') and shutil.which('java'), 'a JDK is needed for the Java probe')
class BrowserKeysTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temp.cleanup)
        cls.classes = Path(cls.temp.name) / 'classes'
        cls.classes.mkdir()
        probe_dir = Path(cls.temp.name) / 'src/org/diakonos/agents/browser'
        probe_dir.mkdir(parents=True)
        (probe_dir / 'BrowserKeyProbe.java').write_text(MAPPING_PROBE)
        (probe_dir / 'BrowserSocketProbe.java').write_text(SOCKET_PROBE)
        (probe_dir / 'BrowserCopyProbe.java').write_text(COPY_PROBE)
        subprocess.run(['javac', '-d', str(cls.classes), *map(str, SOURCES),
                        str(probe_dir / 'BrowserKeyProbe.java'), str(probe_dir / 'BrowserSocketProbe.java'), str(probe_dir / 'BrowserCopyProbe.java')],
                       check=True, capture_output=True)

    def run_java(self, main, *args):
        return subprocess.run(['java', '-cp', str(self.classes), f'org.diakonos.agents.browser.{main}', *args],
                              check=True, capture_output=True, text=True, timeout=60).stdout

    def test_key_pointer_mapping(self):
        values = dict(line.split('=', 1) for line in self.run_java('BrowserKeyProbe').splitlines())
        expected = {
            'named.Enter': 'Return', 'named.F1': 'F1', 'named.F11': 'F11', 'named.F12': 'null',
            'named.F13': 'F13', 'named.F24': 'F24', 'named.Numpad7': '7', 'named.Multiply': 'KP_Multiply',
            'named.Left': 'Left', 'named.PageUp': 'Prior', 'named.PageDown': 'Next', 'named.Delete': 'Delete',
            'named.Insert': 'Insert', 'named.Home': 'Home', 'named.End': 'End', 'named.BackSpace': 'BackSpace',
            'named.Tab': 'Tab', 'named.Escape': 'Escape', 'named.Shift': 'Shift_L', 'named.Control': 'Control_L',
            'named.Alt': 'Alt_L',
            'plain.1': '1', 'plain.bang': '!', 'plain.A': 'A', 'plain.space': ' ', 'plain.greek': 'null',
            'plain.ctrlchar': 'null',
            'short.C': 'c', 'short.1': '1', 'short.slash': 'slash', 'short.greek_psi': 'c',
            'short.greek_PSI': 'c', 'short.greek_final_sigma': 'w', 'short.greek_question': 'q',
            'short.ctrlchar_unmapped': 'c',
            'greek.table': 'wertyuiopasdfghjklzxcvbnmq', 'greek.upper_psi': 'c',
            'reserved.F12': 'true', 'reserved.ctrl_shift_I': 'true', 'reserved.ctrl_shift_J': 'true',
            'reserved.ctrl_shift_C': 'true', 'reserved.greek_ctrl_shift_psi': 'true',
            'reserved.ctrl_I_only': 'false', 'reserved.ctrl_shift_V': 'false',
            'x11.1': '1', 'x11.2': '2', 'x11.3': '3', 'x11.4': '8', 'x11.5': '9', 'x11.6': '0', 'x11.0': '0',
            'tracking.undefined': '-1', 'tracking.A': '65',
            'copy.ctrl_C': 'true', 'copy.ctrl_X': 'true', 'copy.ctrl_Insert': 'true', 'copy.greek_ctrl_psi': 'true',
            'copy.plain_C': 'false', 'copy.ctrl_shift_C': 'false', 'copy.ctrl_alt_C': 'false',
            'copy.ctrl_V': 'false', 'copy.shift_Insert': 'false',
            'ide.alt_1': 'true', 'ide.alt_0': 'true', 'ide.alt_A': 'false', 'ide.alt_shift_1': 'false',
            'ide.ctrl_F4': 'true', 'ide.F4': 'false', 'ide.ctrl_shift_A': 'true',
            'ide.greek_ctrl_shift_alpha': 'true', 'ide.ctrl_A': 'false',
            'ide.page_ctrl_T': 'false', 'ide.page_ctrl_W': 'false', 'ide.page_ctrl_F': 'false',
            'ide.page_ctrl_L': 'false', 'ide.page_ctrl_Tab': 'false', 'ide.page_F5': 'false',
            'ide.page_Escape': 'false', 'ide.page_ctrl_shift_T': 'false', 'ide.page_shift': 'false',
        }
        self.assertEqual({key: values[key] for key in expected}, expected)
        self.assertEqual(set(values), set(expected))

    def test_messages_reach_the_helper_in_order_with_releases(self):
        directory = Path(self.temp.name) / 'helper'
        directory.mkdir()
        helper = FakeHelper(directory / 'input.sock')
        self.addCleanup(helper.close)
        self.assertIn('done', self.run_java('BrowserSocketProbe', str(directory / 'input.sock')))
        self.assertEqual({connection for connection, _ in helper.lines}, {1})
        moves = [json.loads(line) for _, line in helper.lines if '"move"' in line]
        self.assertEqual(moves[-1], {'src': 'user', 'op': 'move', 'x': 30, 'y': 30})
        self.assertLessEqual(len(moves), 3)
        ordered = [json.loads(line) for _, line in helper.lines if '"move"' not in line]
        self.assertEqual(ordered, [
            {'src': 'user', 'op': 'key', 'sym': 'a', 'down': True},
            {'src': 'user', 'op': 'key', 'sym': 'a', 'down': False},
            {'src': 'user', 'op': 'key', 'sym': 'Control_L', 'down': True},
            {'src': 'user', 'op': 'key', 'sym': 'c', 'down': True},
            {'src': 'user', 'op': 'key', 'sym': 'c', 'down': False},
            {'src': 'user', 'op': 'key', 'sym': 'Control_L', 'down': False},
            {'src': 'user', 'op': 'key', 'sym': 'c', 'down': True},
            {'src': 'user', 'op': 'key', 'sym': 'c', 'down': False},
            {'src': 'user', 'op': 'key', 'sym': 'A', 'down': True},
            {'src': 'user', 'op': 'key', 'sym': 'A', 'down': False},
            {'src': 'user', 'op': 'key', 'sym': 'é', 'down': True},
            {'src': 'user', 'op': 'key', 'sym': 'é', 'down': False},
            {'src': 'user', 'op': 'button', 'n': 8, 'down': True, 'x': 30, 'y': 30},
            {'src': 'user', 'op': 'button', 'n': 8, 'down': False, 'x': 30, 'y': 30},
            {'src': 'user', 'op': 'wheel', 'n': 4, 'count': 2},
            {'src': 'user', 'op': 'key', 'sym': 'Next', 'down': True},
            {'src': 'user', 'op': 'key', 'sym': 'Next', 'down': False},
            {'src': 'user', 'op': 'key', 'sym': 'Return', 'down': True},
            {'src': 'user', 'op': 'key', 'sym': 'Return', 'down': False},
            {'src': 'user', 'op': 'key', 'sym': '"', 'down': True},
            {'src': 'user', 'op': 'key', 'sym': '"', 'down': False},
            {'src': 'user', 'op': 'release_all'},  # the probe's own releaseAll
            {'src': 'user', 'op': 'release_all'},  # close() releases again, which is harmless
        ])

    def test_a_lost_connection_is_reopened_and_later_messages_arrive(self):
        directory = Path(self.temp.name) / 'lost'
        directory.mkdir()
        helper = FakeHelper(directory / 'input.sock', drop_after=2)
        self.addCleanup(helper.close)
        self.assertIn('done', self.run_java('BrowserSocketProbe', str(directory / 'input.sock')))
        self.assertEqual(helper.connections, 2)
        first = [line for connection, line in helper.lines if connection == 1]
        self.assertEqual(first, ['{"src": "user", "op": "key", "sym": "a", "down": true}',
                                 '{"src": "user", "op": "key", "sym": "a", "down": false}'])
        second = [json.loads(line) for connection, line in helper.lines
                  if connection == 2 and '"move"' not in line]
        self.assertEqual(second[0], {'src': 'user', 'op': 'key', 'sym': 'Control_L', 'down': True})
        self.assertEqual(second[-1], {'src': 'user', 'op': 'release_all'})


@unittest.skipUnless(shutil.which('javac') and shutil.which('java') and shutil.which('Xvfb') and shutil.which('xsel'),
                     'a JDK, Xvfb and xsel are needed for the copy-out probe')
class BrowserCopyOutTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temp.cleanup)
        cls.classes = Path(cls.temp.name) / 'classes'
        cls.classes.mkdir()
        source = Path(cls.temp.name) / 'src/org/diakonos/agents/browser'
        source.mkdir(parents=True)
        (source / 'BrowserCopyProbe.java').write_text(COPY_PROBE)
        subprocess.run(['javac', '-d', str(cls.classes), *map(str, SOURCES), str(source / 'BrowserCopyProbe.java')],
                       check=True, capture_output=True)

    def setUp(self):
        self.xserver = Xserver()
        self.addCleanup(self.xserver.stop)

    def xsel(self, *args, data=None):
        return subprocess.run(['xsel', '--clipboard', *args], input=data, capture_output=True, timeout=10,
                              env={**clean_env(), 'DISPLAY': self.xserver.name})

    def clipboard(self):
        return self.xsel('--output').stdout

    def copy_probe(self, page):
        """Runs one Ctrl+C through BrowserInput; page(clipboard) plays the page's reaction to the key."""
        directory = Path(self.temp.name) / f'copy{id(page)}'
        directory.mkdir()
        def on_line(line):
            if '"sym": "c", "down": true' in line:
                page()

        helper = FakeHelper(directory / 'input.sock', on_line=on_line)
        self.addCleanup(helper.close)
        probe = subprocess.Popen(['java', '-cp', str(self.classes), 'org.diakonos.agents.browser.BrowserCopyProbe',
                                  str(directory / 'input.sock'), self.xserver.name],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(probe.kill)
        # The Ctrl release reaches the helper while the copy is still being waited for.
        self.assertTrue(wait_until(lambda: any('"Control_L", "down": false' in line for _, line in helper.lines), 10))
        time.sleep(1.5)  # longer than the copy wait
        self.private_text = self.clipboard()
        out, _ = probe.communicate('\n', timeout=30)
        self.assertEqual(probe.returncode, 0)
        return [line for line in out.splitlines() if line != 'done']

    def test_text_the_page_copies_after_the_key_reaches_the_desktop(self):
        self.xsel('--input', data=b'old')
        self.assertEqual(self.copy_probe(lambda: self.xsel('--input', data='héllo'.encode())), ['copied=5:héllo'])

    def test_a_copy_with_nothing_selected_changes_nothing_and_keeps_the_private_text(self):
        self.xsel('--input', data=b'old')
        self.assertEqual(self.copy_probe(lambda: None), [])
        self.assertEqual(self.private_text, b'old')

    def test_text_over_one_mebibyte_is_not_copied(self):
        big = b'x' * (1024 * 1024 + 1)
        self.assertEqual(self.copy_probe(lambda: self.xsel('--input', data=big)), [])

    def test_text_of_exactly_one_mebibyte_is_copied(self):
        text = b'y' * (1024 * 1024)
        self.assertEqual(self.copy_probe(lambda: self.xsel('--input', data=text)), ['copied=1048576:'])


if __name__ == '__main__':
    unittest.main()
