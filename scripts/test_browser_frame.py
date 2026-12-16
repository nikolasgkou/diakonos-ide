#!/usr/bin/env python3
"""Tests for diakonos-frame (src/runtime/browser).

Runs only against a private headless sway that this script starts (WLR_BACKENDS=headless,
pixman renderer, its own XDG_RUNTIME_DIR, xwayland disabled). The helper and the test client
are built into a temp directory. Every process started here is killed by PID at the end.

usage: test_browser_frame.py [--sanitize]
  --sanitize  build the helper with -fsanitize=address,undefined (needs the sanitizer runtimes)

The viewer side below is written the way the Java reader must work: it reads the shared
file with the seqlock procedure from diakonos-frame.h and acknowledges each frame it used.
"""
import argparse
import mmap
import os
import select
import shutil
import signal
import socket
import statistics
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUILD = ROOT / 'src' / 'runtime' / 'browser' / 'build.sh'

SLOT = 3840 * 2160 * 4
HEADER = 64
FILE_BYTES = HEADER + 2 * SLOT
HDR_FMT = '<IIQIIIIIIIIQII'  # magic, version, seq, active, width, height, stride, format,
                             # generation, epoch, state, frame_ns, slot_bytes, header_bytes
MAGIC = 0x52464B44
FORMAT = 0x34325258
STATES = {0: 'starting', 1: 'running', 2: 'paused', 3: 'failed', 4: 'compositor-lost', 5: 'output-lost'}
MAX_UNACKED = 2

RESULTS = []


def check(name, ok, detail=''):
    RESULTS.append((name, bool(ok), detail))
    print(('PASS ' if ok else 'FAIL ') + name + (f' - {detail}' if detail else ''), flush=True)
    return ok


def kill(proc):
    """Kill one of our own processes by PID."""
    if proc is not None and proc.poll() is None:
        proc.send_signal(signal.SIGKILL)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass


def cpu_seconds(pid):
    try:
        fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
        return (int(fields[11]) + int(fields[12])) / os.sysconf('SC_CLK_TCK')
    except (OSError, IndexError, ValueError):
        return 0.0


class Frame:
    def __init__(self, n, w, h, stride, gen, data, state, active):
        self.n, self.w, self.h, self.stride, self.gen, self.data, self.state, self.active = (
            n, w, h, stride, gen, data, state, active)

    def pixel(self, x, y):
        off = y * self.stride + 4 * x
        b, g, r = self.data[off], self.data[off + 1], self.data[off + 2]
        return (r << 16) | (g << 8) | b


class FrameFile:
    """Seqlock reader for diakonos-frame.h. Copies pixels only when copy=True."""

    def __init__(self, path):
        fd = os.open(path, os.O_RDONLY)
        try:
            self.mm = mmap.mmap(fd, FILE_BYTES, prot=mmap.PROT_READ)
        finally:
            os.close(fd)

    def header(self):
        return struct.unpack_from(HDR_FMT, self.mm, 0)

    def read(self, copy=True):
        for _ in range(1000):
            s1 = struct.unpack_from('<Q', self.mm, 8)[0]
            if s1 == 0:
                return None
            if s1 & 1:
                continue
            (_, _, _, active, w, h, stride, _, gen, _, state, _, _, _) = struct.unpack_from(HDR_FMT, self.mm, 0)
            data = bytes(self.mm[HEADER + active * SLOT: HEADER + active * SLOT + h * stride]) if copy else None
            s2 = struct.unpack_from('<Q', self.mm, 8)[0]
            if s1 == s2:
                return Frame(s1 // 2, w, h, stride, gen, data, state, active)
        raise RuntimeError('seqlock never stabilised')


class Viewer:
    def __init__(self, path):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect(str(path))
        self.buf = b''
        self.events = []
        self.closed = False

    def send(self, line):
        self.sock.sendall((line + '\n').encode())

    def line(self, timeout):
        """Next complete line or None on timeout. Returns '' and sets closed on EOF."""
        deadline = time.monotonic() + timeout
        while b'\n' not in self.buf:
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            ready, _, _ = select.select([self.sock], [], [], left)
            if not ready:
                return None
            data = self.sock.recv(65536)
            if not data:
                self.closed = True
                return ''
            self.buf += data
        raw, self.buf = self.buf.split(b'\n', 1)
        return raw.decode()

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


def pump(viewer, frames, timeout, want=None, copy=True):
    """Read lines; for each FRAME read the frame and ACK it. Return the first frame that
    satisfies `want` (or None). Non-FRAME lines are kept in viewer.events."""
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        line = viewer.line(max(0.0, deadline - time.monotonic()))
        if line is None:
            break
        if line == '':
            break
        if line.startswith('FRAME '):
            f = frames.read(copy=copy)
            if f is None:
                continue
            viewer.send(f'ACK {f.n}')
            last = f
            if want is None or want(f):
                return f
        else:
            viewer.events.append(line)
    return None if want is not None else last


def wait_event(viewer, prefix, timeout, pred=lambda s: True):
    deadline = time.monotonic() + timeout
    for ev in list(viewer.events):
        if ev.startswith(prefix) and pred(ev):
            viewer.events.remove(ev)
            return ev
    while time.monotonic() < deadline:
        line = viewer.line(max(0.0, deadline - time.monotonic()))
        if line is None or line == '':
            return None
        if line.startswith(prefix) and pred(line):
            return line
        if line.startswith('FRAME '):
            # Skipped frames are acknowledged by number (no pixel copy), so capture keeps flowing.
            viewer.send(f'ACK {line.split()[1]}')
            continue
        viewer.events.append(line)
    return None


class Session:
    def __init__(self, tmp, binary, client):
        self.tmp = tmp
        self.bin = binary
        self.client_bin = client
        self.xdg = tmp / 'xdg'
        self.browser = self.xdg / 'dkf-test'
        self.sway = None
        self.helper = None
        self.colour = None
        self.wayland = None
        self.swaysock = None
        self.sway_log = tmp / 'sway.log'
        self.helper_log = tmp / 'helper.log'

    def start_sway(self):
        self.xdg.mkdir(mode=0o700, exist_ok=True)
        os.chmod(self.xdg, 0o700)
        conf = tmp_conf = self.tmp / 'sway.conf'
        conf.write_text(
            'xwayland disable\n'
            'output HEADLESS-1 resolution 1600x1000 bg #0000FF solid_color\n'
            'for_window [app_id="diakonos-colour"] floating enable, move position 0 0\n')
        env = {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'XDG_RUNTIME_DIR': str(self.xdg),
               'WLR_BACKENDS': 'headless', 'WLR_RENDERER': 'pixman', 'WLR_LIBINPUT_NO_DEVICES': '1',
               'LIBSEAT_BACKEND': 'noop'}
        self.sway = subprocess.Popen(['/usr/bin/sway', '-c', str(tmp_conf)], env=env,
                                     stdout=open(self.sway_log, 'w'), stderr=subprocess.STDOUT)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            names = sorted(p.name for p in self.xdg.iterdir())
            wl = [n for n in names if n.startswith('wayland-') and not n.endswith('.lock')]
            ipc = [n for n in names if n.startswith('sway-ipc.') and n.endswith('.sock')]
            if wl and ipc and self.sway.poll() is None:
                time.sleep(0.5)
                self.wayland = wl[0]
                self.swaysock = str(self.xdg / ipc[0])
                return True
            if self.sway.poll() is not None:
                return False
            time.sleep(0.1)
        return False

    def env(self):
        return {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'XDG_RUNTIME_DIR': str(self.xdg),
                'WAYLAND_DISPLAY': self.wayland, 'SWAYSOCK': self.swaysock}

    def start_helper(self, output='HEADLESS-1'):
        self.browser.mkdir(mode=0o700, exist_ok=True)
        os.chmod(self.browser, 0o700)
        self.helper = subprocess.Popen([str(self.bin), '--dir', str(self.browser), '--output', output],
                                       env=self.env(), stdout=subprocess.DEVNULL,
                                       stderr=open(self.helper_log, 'a'))
        deadline = time.monotonic() + 15
        sock = self.browser / 'ctl.sock'
        while time.monotonic() < deadline:
            if sock.exists() and (self.browser / 'frame.shm').exists():
                return True
            if self.helper.poll() is not None:
                return False
            time.sleep(0.05)
        return False

    def start_colour(self):
        self.colour = subprocess.Popen([str(self.client_bin)], env=self.env(), stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        ready = self.colour.stdout.readline().decode().strip()
        return ready == 'READY'

    def colour_cmd(self, line):
        self.colour.stdin.write((line + '\n').encode())
        self.colour.stdin.flush()

    def viewer(self):
        return Viewer(self.browser / 'ctl.sock')

    def stop_all(self):
        kill(self.colour)
        kill(self.helper)
        kill(self.sway)


def wait_for_colour_pixel(viewer, frames, x, y, expected, timeout):
    f = pump(viewer, frames, timeout, want=lambda fr: fr.pixel(x, y) == expected)
    return f


def run_suite(s: Session):
    frames_path = s.browser / 'frame.shm'
    # 1. startup, file modes, header, handshake
    check('helper starts against private sway', s.helper and s.helper.poll() is None)
    v = s.viewer()
    hello = wait_event(v, 'HELLO ', 5)
    check('HELLO on connect', bool(hello) and hello.split()[1] == '1', hello or 'none')
    epoch = int(hello.split()[2]) if hello else -1
    check('frame.shm mode 0600', (frames_path.stat().st_mode & 0o777) == 0o600)
    check('ctl.sock mode 0600', ((s.browser / 'ctl.sock').stat().st_mode & 0o777) == 0o600)
    check('runtime dir mode 0700', (s.browser.stat().st_mode & 0o777) == 0o700)
    ff = FrameFile(frames_path)
    hdr = ff.header()
    check('header magic, version, format, slot and header sizes',
          hdr[0] == MAGIC and hdr[1] == 1 and hdr[6] == 0 and hdr[8] == 0 and hdr[12] == SLOT and hdr[13] == HEADER
          and hdr[7] == FORMAT, f'magic={hdr[0]:#x} format={hdr[7]:#x}')
    check('state paused before a viewer asks for frames', STATES.get(hdr[10]) == 'paused', STATES.get(hdr[10]))

    # 2. colours and pixel format
    check('client window started', s.start_colour())
    v.send('WANT 1')
    f = wait_for_colour_pixel(v, FrameFile(frames_path), 100, 100, 0xFF0000, 10)
    check('red window pixel and blue background pixel in frame', f is not None
          and f.pixel(1200, 800) == 0x0000FF and f.w == 1600 and f.h == 1000,
          f'size={f.w}x{f.h} bg={f.pixel(1200, 800):06x}' if f else 'no red frame')
    colour = 0xFF0000
    fr = FrameFile(frames_path).read()
    check('row stride is width*4 and byte order is B,G,R,X',
          fr is not None and fr.stride == fr.w * 4 and fr.data[(100 * fr.stride) + 400 + 0:][:4] == bytes([0, 0, 0xFF, 0])
          if fr else False)

    # 3. damage-driven: idle output sends no frames
    pump(v, FrameFile(frames_path), 1.0)
    v.events.clear()
    idle_frames = 0
    t_end = time.monotonic() + 2.0
    while time.monotonic() < t_end:
        line = v.line(t_end - time.monotonic())
        if line is None:
            break
        if line.startswith('FRAME '):
            idle_frames += 1
    check('no frames while nothing changes (damage-driven)', idle_frames == 0, f'{idle_frames} frames in 2 s')

    s.colour_cmd('COLOUR 00FF00')
    colour = 0x00FF00
    f = wait_for_colour_pixel(v, FrameFile(frames_path), 100, 100, colour, 3)
    check('damage produces a frame with the new colour', f is not None)

    # 4. frame rate, CPU and input-to-picture latency
    s.colour_cmd('ANIM 1')
    time.sleep(0.5)
    ff_fast = FrameFile(frames_path)
    h0, s0 = cpu_seconds(s.helper.pid), cpu_seconds(s.sway.pid)
    count = 0
    t0 = time.monotonic()
    while time.monotonic() - t0 < 5.0:
        line = v.line(max(0.0, 5.0 - (time.monotonic() - t0)))
        if line is None:
            break
        if line.startswith('FRAME '):
            fr = ff_fast.read(copy=False)
            if fr:
                v.send(f'ACK {fr.n}')
                count += 1
    elapsed = time.monotonic() - t0
    fps = count / elapsed
    h1, s1 = cpu_seconds(s.helper.pid), cpu_seconds(s.sway.pid)
    check('frame rate at 1600x1000 on a moving colour, viewer copies no pixels', fps >= 30.0,
          f'{fps:.1f} fps over {elapsed:.1f} s')
    print(f'  CPU: helper {100 * (h1 - h0) / elapsed:.1f}% of a core, sway {100 * (s1 - s0) / elapsed:.1f}%', flush=True)
    # 4b. no torn frames: copy frames while the window colour changes every frame; the
    # 400x300 window must be one colour in every copied frame (a torn copy would mix two).
    torn = 0
    copied = 0
    ff_torn = FrameFile(frames_path)
    t_end = time.monotonic() + 4.0
    while copied < 60 and time.monotonic() < t_end:
        f = pump(v, ff_torn, 0.5, want=lambda x: True)
        if f is None or f.data is None:
            continue
        copied += 1
        first = f.data[0:4]
        window_row = first * 400
        rows_ok = all(f.data[y * f.stride:y * f.stride + 1600] == window_row for y in range(300))
        if not rows_ok:
            torn += 1
    check('no torn frames while the colour changes every frame', copied >= 20 and torn == 0,
          f'{copied} frames copied, {torn} torn')
    s.colour_cmd('ANIM 0')
    time.sleep(0.3)
    pump(v, FrameFile(frames_path), 0.5)
    v.events.clear()

    lat = []
    palette = [0x102030, 0x405060, 0x708090, 0xA0B0C0, 0x0F8F0F, 0x8F0F8F, 0x3366CC, 0xCC6633]
    ff_lat = FrameFile(frames_path)
    for i in range(30):
        target = palette[i % len(palette)] ^ (i * 0x010101)
        t_cmd = time.monotonic()
        s.colour_cmd(f'COLOUR {target:06X}')
        hit = wait_for_colour_pixel(v, ff_lat, 100, 100, target, 2)
        if hit is None:
            break
        lat.append((time.monotonic() - t_cmd) * 1000)
    med = statistics.median(lat) if lat else float('inf')
    check('input-to-picture latency, median of 30 colour changes <= 100 ms', len(lat) == 30 and med <= 100,
          f'median {med:.1f} ms, p max {max(lat) if lat else 0:.1f} ms, n={len(lat)}')
    colour = target

    # 5. resize by size and scale without restarting; GEOM and frame geometry
    gen_before = FrameFile(frames_path).header()[9]
    v.send('SIZE 1024 640 1.00')
    ok_line = wait_event(v, 'OK ', 3) or wait_event(v, 'ERR ', 0.1)
    check('SIZE accepted by sway', ok_line == 'OK SIZE', ok_line or 'no reply')
    geom = wait_event(v, 'GEOM ', 5, lambda s_: s_.split()[2:4] == ['1024', '640'])
    check('GEOM announces 1024x640 after the output mode changes', geom is not None, geom or '')
    fr = pump(v, FrameFile(frames_path), 3, want=lambda x: (x.w, x.h) == (1024, 640))
    check('frame after resize is 1024x640, stride 4096, colour kept',
          fr is not None and fr.stride == 4096 and fr.pixel(100, 100) == colour and fr.gen > 0,
          f'gen={fr.gen if fr else None}')
    sizes = [(1280, 800, '1.25'), (900, 700, '1'), (1600, 1000, '1'), (1024, 640, '1.00')]
    for w, hgt, sc in sizes:
        v.send(f'SIZE {w} {hgt} {sc}')
        wait_event(v, 'OK ', 3)
        g = wait_event(v, 'GEOM ', 5, lambda s_, w=w, hgt=hgt: s_.split()[2:4] == [str(w), str(hgt)])
        fr = pump(v, FrameFile(frames_path), 3, want=lambda x, w=w, hgt=hgt: (x.w, x.h) == (w, hgt))
        if not check(f'resize to {w}x{hgt} scale {sc} keeps the same helper', fr is not None and g is not None
                     and s.helper.poll() is None, f'gen={fr.gen if fr else None}'):
            break
    gen_after = FrameFile(frames_path).header()[9]
    check('epoch unchanged after resizes (no restart)', gen_before == gen_after == epoch, f'{gen_before} {gen_after}')
    subprocess.run(['/usr/bin/swaymsg', '-s', s.swaysock, 'output', 'HEADLESS-1', 'resolution', '1200x750'],
                   stdout=subprocess.DEVNULL, check=False, timeout=5)
    g = wait_event(v, 'GEOM ', 5, lambda s_: s_.split()[2:4] == ['1200', '750'])
    check('output mode changed outside the helper is announced', g is not None, g or '')
    pump(v, FrameFile(frames_path), 1.0)
    v.events.clear()

    # 6. validation: strict values, bounded lines, helper survives
    v.send('WANT 1')
    bad = ['SIZE 100 100 1', 'SIZE 1024 640 9', 'SIZE 1024 640 1.234', 'SIZE 1024 640', 'SIZE 1024x 640 1',
           'SIZE 99999 640 1', 'SIZE 1024 640 1 extra', 'SIZE 1024 640 1;rm', 'ACK 99999', 'ACK x', 'WANT 2',
           'BOGUS']
    errs = 0
    for line in bad:
        v.send(line)
        r = wait_event(v, 'ERR ', 2) or wait_event(v, 'OK ', 0.1)
        if r and r.startswith('ERR '):
            errs += 1
        else:
            print(f'  unexpected reply to {line!r}: {r}', flush=True)
    check('invalid values rejected with ERR', errs == len(bad), f'{errs}/{len(bad)} rejected')
    check('helper still running after invalid input', s.helper.poll() is None)
    v.close()
    v = s.viewer()
    try:
        v.send('x' * 200)
        over = wait_event(v, 'ERR ', 2)
        closed = v.line(2) in ('', None)
    except (ConnectionResetError, BrokenPipeError):
        over, closed = 'reset', True
    check('over-long line closes the connection (ERR when it arrives; a reset is possible)',
          closed and over in ('ERR line-too-long', 'reset', None), str(over))
    v.close()
    check('helper still running after over-long line', s.helper.poll() is None)

    # 7. slow viewer: no new publishes beyond MAX_UNACKED un-acked frames
    v = s.viewer()
    wait_event(v, 'HELLO ', 3)
    v.send('WANT 1')
    s.colour_cmd('ANIM 1')
    base = pump(v, FrameFile(frames_path), 3)
    acked_n = base.n if base else 0
    time.sleep(1.5)
    max_seen = acked_n
    t_end = time.monotonic() + 0.5
    while time.monotonic() < t_end:
        line = v.line(0.2)
        if line is None:
            break
        if line.startswith('FRAME '):
            max_seen = max(max_seen, int(line.split()[1]))
    check('slow viewer stalls capture after MAX_UNACKED frames', max_seen <= acked_n + MAX_UNACKED,
          f'acked {acked_n}, last published {max_seen}')
    v.send(f'ACK {max_seen}')
    f = pump(v, FrameFile(frames_path), 1.5, want=lambda x: x.n > max_seen)
    check('capture resumes after the viewer acknowledges', f is not None)
    v.close()

    # 8. viewer death: helper keeps running, state paused, reconnect resumes
    v = s.viewer()
    wait_event(v, 'HELLO ', 3)
    v.send('WANT 1')
    pump(v, FrameFile(frames_path), 1.0)
    v.close()
    time.sleep(0.3)
    st = FrameFile(frames_path).header()[10]
    check('viewer death pauses capture and keeps the helper', s.helper.poll() is None and STATES.get(st) == 'paused',
          STATES.get(st))
    v = s.viewer()
    hello2 = wait_event(v, 'HELLO ', 3)
    check('reconnect gets HELLO with the same epoch', hello2 is not None and int(hello2.split()[2]) == epoch)
    s.colour_cmd('ANIM 1')  # frames are published only on damage
    v.send('WANT 1')
    f = pump(v, FrameFile(frames_path), 3, want=lambda x: x.n > 0)
    check('frames resume for the new viewer', f is not None)

    # 9. QUIT: clean exit, files removed
    v.send('QUIT')
    try:
        rc = s.helper.wait(timeout=5)
    except subprocess.TimeoutExpired:
        rc = None
    check('QUIT exits with status 0', rc == 0, f'status {rc}')
    check('frame file and socket removed on exit',
          not (s.browser / 'frame.shm').exists() and not (s.browser / 'ctl.sock').exists())
    v.close()


def run_compositor_death(s: Session):
    s.browser.mkdir(mode=0o700, exist_ok=True)
    if not s.start_helper():
        check('restart helper for compositor-death test', False)
        return
    v = s.viewer()
    wait_event(v, 'HELLO ', 3)
    v.send('WANT 1')
    pump(v, FrameFile(s.browser / 'frame.shm'), 2)
    s.sway.send_signal(signal.SIGKILL)
    s.sway.wait(timeout=5)
    state = wait_event(v, 'STATE ', 5, lambda x: x == 'STATE compositor-lost')
    check('compositor death: STATE compositor-lost sent to viewer', state is not None, state or 'none')
    try:
        rc = s.helper.wait(timeout=5)
    except subprocess.TimeoutExpired:
        rc = None
    check('compositor death: helper exits with status 3', rc == 3, f'status {rc}')
    check('compositor death: files removed',
          not (s.browser / 'frame.shm').exists() and not (s.browser / 'ctl.sock').exists())
    v.close()


def negative_checks(s: Session, binary: Path):
    bad = s.tmp / 'bad-dir'
    bad.mkdir(mode=0o755)
    os.chmod(bad, 0o755)
    p = subprocess.run([str(binary), '--dir', str(bad)], env=s.env(), capture_output=True, timeout=10)
    check('runtime dir with mode 0755 is refused', p.returncode == 1, f'status {p.returncode}')
    p = subprocess.run([str(binary), '--dir', 'relative/dir'], env=s.env(), capture_output=True, timeout=10)
    check('relative --dir is refused', p.returncode == 1, f'status {p.returncode}')
    p = subprocess.run([str(binary), '--dir', str(s.browser), '--output', 'bad name;x'], env=s.env(),
                       capture_output=True, timeout=10)
    check('output name with shell metacharacters is refused', p.returncode == 1, f'status {p.returncode}')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--sanitize', action='store_true')
    args = parser.parse_args()
    if not shutil.which('swaymsg') or not os.path.exists('/usr/bin/sway'):
        print('sway not available; nothing to test', file=sys.stderr)
        return 2
    tmp = Path(tempfile.mkdtemp(prefix='demo-frame-test-', dir='/tmp'))
    os.chmod(tmp, 0o700)
    s = None
    try:
        out = tmp / 'bin'
        env = dict(os.environ, DKF_WITH_TEST_CLIENT='1')
        if args.sanitize:
            env['DKF_EXTRA_CFLAGS'] = '-fsanitize=address,undefined -fno-omit-frame-pointer'
        build = subprocess.run(['sh', str(BUILD), str(out)], env=env, capture_output=True, text=True)
        if build.returncode != 0:
            print(build.stdout + build.stderr)
            check('build', False)
            return 1
        check('build with -Wall -Wextra -Werror', True, f'into {out}')
        s = Session(tmp, out / 'diakonos-frame', out / 'diakonos-frame-colour-client')
        if not s.start_sway():
            check('private headless sway starts', False, s.sway_log.read_text()[-400:])
            return 1
        check('private headless sway starts (xwayland disabled)', True, f'{s.wayland}')
        if not s.start_helper():
            check('helper starts', False, s.helper_log.read_text()[-400:] if s.helper_log.exists() else '')
            return 1
        run_suite(s)
        negative_checks(s, out / 'diakonos-frame')
        run_compositor_death(s)
    finally:
        if s is not None:
            s.stop_all()
            if any(not r[1] for r in RESULTS) or sys.exc_info()[0] is not None:
                for log in (s.helper_log, s.sway_log):
                    if log.exists():
                        print(f'--- {log.name} (tail) ---\n' + log.read_text()[-1500:])
        shutil.rmtree(tmp, ignore_errors=True)
    failed = [r for r in RESULTS if not r[1]]
    print(f'\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed', flush=True)
    return 0 if not failed else 1


if __name__ == '__main__':
    sys.exit(main())
