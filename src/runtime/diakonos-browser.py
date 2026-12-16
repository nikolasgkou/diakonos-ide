#!/usr/bin/env python3
"""Own a local browser profile and its compositor in one user service."""
import argparse
import base64
import fcntl
import json
import os
from pathlib import Path
import re
import runpy
import secrets
import shlex
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

EMPTY_PROFILE = re.compile(r'empty-[0-9a-f]{16}')
CHROME = Path.home() / '.local/lib/diakonos-browser/current/chrome'
SYSFS_DRM = Path('/sys/class/drm')
DEVICE_DIR = Path('/dev/dri')
GPU_DRIVERS = ('i915', 'xe', 'amdgpu')
GPU_ATTEMPTS = 100
SOFTWARE_ATTEMPTS = 150
FRAME_HELPER = Path(__file__).with_name('diakonos-frame')  # built from browser/ at install time; optional
FRAME_DIR = 'frame'
FRAME_ATTEMPTS = 50
FRAME_STARTS = 4  # the first start and three restarts after the helper dies
INPUT_HELPER = Path(__file__).with_name('diakonos-browser-input.py')
INPUT_SOCKET = 'input.sock'
INPUT_ATTEMPTS = 50
INPUT_STARTS = 4  # the first start and three restarts after the helper dies
INPUT_TIMEOUT = 5  # seconds, plus STEP_SECONDS for each step of a batch
STEP_SECONDS = 0.02
MAX_BATCH_STEPS = 4096  # the helper's limit; it checks for the user before every step
PAGE_HELPER = Path(__file__).with_name('diakonos-browser-cdp.py')
PAGE_SOCKET = 'cdp.sock'
PAGE_ATTEMPTS = 50
PAGE_TIMEOUT = 75  # seconds for one page call; a navigate, reload or wait may take up to 60 of them
PAGE_REPLY = 3 * 1024**2  # the guest reads at most 3 MiB per reply
TREE_BYTES = 1024**2  # sway's tree for the private display
TREE_NODES = 2000
SCROLLBAR = 15  # a horizontal scrollbar below the page area, as in the page helper
PRESS_KEYS = {'Enter': 'Return', 'Tab': 'Tab', 'Escape': 'Escape', 'Backspace': 'BackSpace',
              'ArrowUp': 'Up', 'ArrowDown': 'Down', 'PageUp': 'Page_Up', 'PageDown': 'Page_Down'}
PAGE_ACTIONS = frozenset({'tabs', 'new_tab', 'select_tab', 'close_tab', 'back', 'forward', 'reload',
                          'snapshot', 'wait', 'observe', 'dialog'})
# Accepted argument sets per agent action: (required, optional) pairs. Any other key set is refused.
AGENT_FORMS = {
    'tabs': [(set(), set())],
    'new_tab': [(set(), {'url'})],
    'select_tab': [({'tab'}, set())],
    'close_tab': [({'tab'}, set())],
    'navigate': [({'url'}, set()), ({'url', 'tab'}, {'timeout'})],
    'back': [({'tab'}, {'timeout'})],
    'forward': [({'tab'}, {'timeout'})],
    'reload': [({'tab'}, {'timeout'})],
    'snapshot': [({'tab'}, set())],
    'click': [({'x', 'y'}, set()), ({'tab', 'ref'}, set())],
    'type': [({'text'}, set()), ({'text', 'tab'}, set())],
    'press': [({'key'}, set()), ({'key', 'tab'}, set())],
    'scroll': [({'x', 'y', 'direction', 'amount'}, set()), ({'tab', 'direction', 'amount'}, set())],
    'screenshot': [(set(), {'tab'})],
    'wait': [({'tab', 'for'}, {'text', 'timeout'})],
    'observe': [({'tab', 'what', 'seconds'}, set())],
    'dialog': [({'tab', 'action'}, {'prompt_text'})],
}
GREEK ='αβγδεζηθικλμνξοπρστυφχψωάέήίόύώϊϋςΐΰΑΒΓΔΕΖΗΘΙΚΛΜΝΞΟΠΡΣΤΥΦΧΨΩΆΈΉΊΌΎΏΪΫ'


def checked_profile(value):
    if value in ('personal', 'work') or EMPTY_PROFILE.fullmatch(value):
        return value
    raise argparse.ArgumentTypeError('Expected personal, work or a project-scoped Empty profile')


def state_root():
    return Path(os.environ.get('XDG_STATE_HOME', Path.home() / '.local/state')) / 'diakonos/browser'


def runtime(profile):
    return Path(os.environ['XDG_RUNTIME_DIR']) / ('diakonos-browser-' + profile)


def unit(profile):
    return 'diakonos-browser-' + profile + '.service'


def properties(profile):
    output = subprocess.check_output(
        ['systemctl', '--user', 'show', '-p', 'ActiveState', '-p', 'Result', '-p', 'InvocationID',
         '-p', 'ControlGroup', unit(profile)], text=True)
    return dict(line.split('=', 1) for line in output.splitlines() if '=' in line)


def launch_record(profile):
    return state_root() / 'launches' / (profile + '.json')


def record_launch(profile, owner, invocation):
    if not re.fullmatch(r'[0-9a-f]{32}', invocation):
        return
    target = launch_record(profile)
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(mode='w', dir=target.parent, delete=False) as out:
        temporary = Path(out.name)
        try:
            json.dump({'invocation': invocation, 'owner': owner}, out)
            out.flush()
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)


def observed_status(profile, owner=None):
    info = properties(profile)
    if info['ActiveState'] in ('active', 'activating', 'deactivating'):
        return info
    try:
        last = json.loads(launch_record(profile).read_text())
        invocation = last['invocation']
        if not re.fullmatch(r'[0-9a-f]{32}', invocation):
            return info
        if owner is not None and last.get('owner') != owner:
            return info | {'Result': 'success', 'InvocationID': ''}
        if info.get('InvocationID'):
            return info
        # The service manager logs the failure outside the browser cgroup.
        # An ExecStopPost inside a full cgroup can itself be OOM-killed.
        output = subprocess.check_output(
            ['journalctl', '--user', '--no-pager', '-n', '1', '-o', 'json',
             'USER_UNIT=' + unit(profile), 'USER_INVOCATION_ID=' + invocation, 'UNIT_RESULT=oom-kill'],
            text=True, timeout=3)
        if output.strip():
            return info | {'Result': 'oom-kill', 'InvocationID': invocation}
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        pass
    return info


def cloak_binary():
    path = Path(os.environ.get('DIAKONOS_CLOAK_BINARY') or CHROME)
    if not path.is_absolute() or not path.is_file() or not os.access(path, os.X_OK):
        raise ValueError(f'CloakBrowser is unavailable at {path}; expected an absolute path to an executable file')
    return path


def render_device(env=None, sysfs=SYSFS_DRM, device_dir=DEVICE_DIR):
    """The render node for the GPU compositor, or None to use the software compositor.

    An override in DIAKONOS_BROWSER_RENDER_NODE is used as given. Otherwise the first render node in sorted
    order whose kernel driver is a supported GPU driver is used; render node numbers vary between machines.
    """
    env = os.environ if env is None else env
    override = env.get('DIAKONOS_BROWSER_RENDER_NODE')
    candidates = [override] if override else []
    if not override:
        for entry in sorted(Path(sysfs).glob('renderD*')):
            driver = entry / 'device/driver'
            if driver.exists() and driver.resolve().name in GPU_DRIVERS:
                candidates.append(str(Path(device_dir) / entry.name))
                break
    for node in candidates:
        try:
            mode = os.stat(node).st_mode
        except OSError:
            continue
        if stat.S_ISCHR(mode) and os.access(node, os.R_OK | os.W_OK):
            return node
    return None


def new_seed():
    return str(secrets.randbelow(2**31 - 1) + 1)


def seed_file(profile):
    return state_root() / (profile + '.seed')


def read_seed(path):
    damaged = ValueError(f'Browser fingerprint seed is damaged at {path}; it was not replaced')
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as stored:
            info = os.fstat(stored.fileno())
            value = stored.read(64).decode('ascii', 'replace')
    except OSError:
        raise damaged from None
    if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_uid != os.getuid() or not re.fullmatch(r'[1-9][0-9]{0,9}\n', value)
            or int(value) >= 2**31):
        raise damaged
    return value.strip()


def create_seed(path):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix='.seed-')
    try:
        with os.fdopen(fd, 'w') as out:
            out.write(new_seed() + '\n')
            out.flush()
            os.fsync(out.fileno())
        try:
            os.link(temporary, path)  # publishes the complete file, or fails if another start won
        except FileExistsError:
            pass
        return read_seed(path)
    finally:
        os.unlink(temporary)


def persistent_seed(profile):
    """The one fingerprint seed of a persistent profile, created atomically on first use."""
    path = seed_file(profile)
    return read_seed(path) if os.path.lexists(path) else create_seed(path)


def fingerprint(profile):
    return new_seed() if EMPTY_PROFILE.fullmatch(profile) else persistent_seed(profile)


def profile_dir(profile):
    return runtime(profile) / 'profile' if EMPTY_PROFILE.fullmatch(profile) else state_root() / profile


def download_folder():
    home = Path.home()
    config = Path(os.environ.get('XDG_CONFIG_HOME') or home / '.config')
    selected = home / 'Downloads'
    try:
        with (config / 'user-dirs.dirs').open(encoding='utf-8') as stream:
            for line in stream:
                key, _, value = line.strip().partition('=')
                if key != 'XDG_DOWNLOAD_DIR':
                    continue
                fields = shlex.split(value, comments=True)
                if len(fields) == 1:
                    value = fields[0]
                    if value.startswith('$HOME/'):
                        value = str(home / value.removeprefix('$HOME/'))
                    candidate = Path(value)
                    if candidate.is_absolute() and candidate != home:
                        selected = candidate
                break
    except (OSError, ValueError):
        pass
    return selected / 'Diakonos'


def seed_download_preferences(profile, destination):
    flags = os.O_DIRECTORY | os.O_NOFOLLOW
    profile_fd = os.open(profile, flags)
    try:
        try:
            os.mkdir('Default', mode=0o700, dir_fd=profile_fd)
        except FileExistsError:
            pass
        preferences_fd = os.open('Default', flags, dir_fd=profile_fd)
    finally:
        os.close(profile_fd)
    try:
        try:
            descriptor = os.open('Preferences', os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=preferences_fd)
        except FileNotFoundError:
            contents = {}
        else:
            with os.fdopen(descriptor, encoding='utf-8') as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    return
                try:
                    contents = json.load(stream)
                except (ValueError, UnicodeError):
                    return
        if not isinstance(contents, dict):
            return
        values = {'download': {'default_directory': str(destination), 'prompt_for_download': False},
                  'savefile': {'default_directory': str(destination)}}
        changed = False
        for section, defaults in values.items():
            settings = contents.setdefault(section, {})
            if isinstance(settings, dict):
                for key, value in defaults.items():
                    if key not in settings:
                        settings[key] = value
                        changed = True
        if not changed:
            return
        destination.mkdir(mode=0o700, parents=True, exist_ok=True)
        if destination.is_symlink():
            return
        temporary = '.Preferences-' + secrets.token_hex(8)
        descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=preferences_fd)
        try:
            with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
                json.dump(contents, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, 'Preferences', src_dir_fd=preferences_fd, dst_dir_fd=preferences_fd)
        finally:
            try:
                os.unlink(temporary, dir_fd=preferences_fd)
            except FileNotFoundError:
                pass
    finally:
        os.close(preferences_fd)


def browser_args(profile, binary, seed):
    return [str(binary), '--ozone-platform=x11', '--fingerprint=' + seed,
            '--fingerprint-screen-width=3840', '--fingerprint-screen-height=2160',
            '--user-data-dir=' + str(profile_dir(profile)),
            '--no-first-run', '--no-default-browser-check', 'about:blank']


def start(profile, owner=None):
    cloak_binary()
    info = properties(profile)
    if info['ActiveState'] in ('active', 'activating'):
        if owner is not None:
            require_owner(profile, owner)
        return
    if info['ActiveState'] == 'failed':
        subprocess.run(['systemctl', '--user', 'reset-failed', unit(profile)], check=True)
    if not EMPTY_PROFILE.fullmatch(profile):
        persistent_seed(profile)
    command = ['systemd-run', '--user', '--quiet', '--unit', unit(profile),
               '--property=Type=exec', '--property=OOMPolicy=kill', '--property=MemoryMax=4G',
               '--property=OOMScoreAdjust=500',
               '--property=MemorySwapMax=0', '--property=KillMode=mixed', '--property=TimeoutStopSec=15s', '--property=Restart=no', '--property=UMask=0077',
               '--property=RuntimeDirectory=' + runtime(profile).name, '--property=RuntimeDirectoryMode=0700']
    for name in ('XDG_CONFIG_HOME', 'XDG_STATE_HOME', 'XDG_RUNTIME_DIR', 'DIAKONOS_CLOAK_BINARY', 'DIAKONOS_BROWSER_RENDER_NODE'):
        if name in os.environ:
            command.append('--setenv=' + name + '=' + os.environ[name])
    owner_args = ['--owner', owner] if owner is not None else []
    runner = [sys.executable, '-I', str(Path(__file__).resolve())]
    subprocess.run([*command, *runner, '_run', profile, *owner_args], check=True)
    record_launch(profile, owner, properties(profile).get('InvocationID', ''))


def stop(profile):
    if properties(profile)['ActiveState'] != 'inactive':
        subprocess.run(['systemctl', '--user', 'stop', unit(profile)], check=True)


def wait_for(get, compositor, attempts=150):
    for _ in range(attempts):
        if compositor.poll() is not None:
            raise RuntimeError('Private compositor exited')
        result = get()
        if result:
            return result
        time.sleep(0.1)
    raise RuntimeError('Private compositor did not become ready')


def clear_compositor_files(directory):
    for path in [directory / 'display', *directory.glob('sway-ipc.*.sock'), *directory.glob('wayland-*')]:
        path.unlink(missing_ok=True)


def start_sway(directory, config, env, node, attempts):
    """Start one sway compositor and wait for its IPC socket, Xwayland display and Wayland socket."""
    compositor_env = dict(env)
    if node is None:
        compositor_env['WLR_RENDERER'] = 'pixman'
        command = ['/usr/bin/sway', '-c', str(config)]
    else:
        compositor_env.update(WLR_RENDERER='gles2', WLR_RENDER_DRM_DEVICE=node)
        command = ['/usr/bin/sway', '--unsupported-gpu', '-c', str(config)]
    clear_compositor_files(directory)
    display_file = directory / 'display'
    supervisor = subprocess.Popen(command, env=compositor_env)
    try:
        socket = wait_for(lambda: next(directory.glob('sway-ipc.*.sock'), None), supervisor, attempts)
        subprocess.run(['/usr/bin/swaymsg', '-s', str(socket), 'exec',
                        'printenv DISPLAY > ' + shlex.quote(str(display_file))],
                       check=True, stdout=subprocess.DEVNULL)
        display = wait_for(lambda: display_file.read_text().strip() if display_file.is_file() else None,
                           supervisor, attempts)
        wayland = wait_for(lambda: next((p.name for p in directory.glob('wayland-*') if p.is_socket()), None),
                           supervisor, attempts)
    except (RuntimeError, subprocess.SubprocessError):
        if supervisor.poll() is None:
            supervisor.kill()
        supervisor.wait()
        raise
    return supervisor, display, wayland


def input_ready(path):
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.settimeout(1)
            probe.connect(str(path))
    except OSError:
        return False
    return True


def start_input(directory, display, env, attempts=INPUT_ATTEMPTS):
    """Start the keyboard and pointer helper on the private display; it is a child of this service."""
    path = directory / INPUT_SOCKET
    if path.is_socket():
        path.unlink()  # left behind by a helper that died without removing it
    helper = subprocess.Popen([sys.executable, '-I', str(INPUT_HELPER), display, str(path)],
                              env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    for _ in range(attempts):
        if helper.poll() is not None:
            raise RuntimeError('Input helper exited')
        if input_ready(path):
            return helper
        time.sleep(0.1)
    stop_input(helper)
    raise RuntimeError('Input helper did not become ready')


def stop_input(helper):
    if helper is not None and helper.poll() is None:
        helper.terminate()  # the helper releases every key and button it holds before it exits
        try:
            helper.wait(timeout=5)
        except subprocess.TimeoutExpired:
            helper.kill()
            helper.wait()


def supervise_input(helper, starts, directory, display, env):
    """Keep the input helper running. A helper that died is restarted until INPUT_STARTS starts are used.

    The browser keeps running without input; agent and IDE input then fails with a clear error."""
    if helper is not None and helper.poll() is None:
        return helper, starts
    if helper is not None:
        print('diakonos-browser: input helper exited', file=sys.stderr)
    if starts >= INPUT_STARTS:
        return None, starts
    try:
        return start_input(directory, display, env), starts + 1
    except (RuntimeError, OSError) as failure:
        print(f'diakonos-browser: input helper unavailable: {failure}', file=sys.stderr)
        return None, starts + 1


def browser_command(profile, binary, seed, pipes):
    """The browser's command. With pipes, its fd 3 reads and its fd 4 writes the page helper's CDP pipes."""
    args = browser_args(profile, binary, seed)
    if not pipes:
        return args
    args[-1:-1] = ['--remote-debugging-pipe']  # before about:blank
    return ['/bin/sh', '-c', 'exec "$@" 3<&%d 4>&%d' % pipes, 'sh', *args]


def start_page(directory, env, attempts=PAGE_ATTEMPTS):
    """Start the page helper on two pipes shared with the browser. Returns (helper, the browser's pipe ends, the helper's).

    The caller keeps the helper's ends open: the browser quits when its pipe closes, and a helper that dies must not
    close the user's browser. Without a helper the browser runs with no agent page tools: (None, (), ())."""
    to_browser_read, to_browser_write = os.pipe()
    from_browser_read, from_browser_write = os.pipe()
    helper = None
    try:
        command = ['/bin/sh', '-c', 'exec "$@" 3>&%d 4<&%d' % (to_browser_write, from_browser_read), 'sh',
                   sys.executable, '-I', str(PAGE_HELPER), str(directory / PAGE_SOCKET)]
        helper = subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  pass_fds=(to_browser_write, from_browser_read))
        for _ in range(attempts):
            if helper.poll() is not None:
                raise RuntimeError('Page helper exited')
            if input_ready(directory / PAGE_SOCKET):
                return helper, (to_browser_read, from_browser_write), (to_browser_write, from_browser_read)
            time.sleep(0.1)
        raise RuntimeError('Page helper did not become ready')
    except (RuntimeError, OSError) as failure:
        stop_page(helper)
        for fd in (to_browser_read, to_browser_write, from_browser_read, from_browser_write):
            os.close(fd)
        print(f'diakonos-browser: agent page tools unavailable: {failure}', file=sys.stderr)
        return None, (), ()


def stop_page(helper):
    if helper is not None and helper.poll() is None:
        helper.terminate()
        try:
            helper.wait(timeout=5)
        except subprocess.TimeoutExpired:
            helper.kill()
            helper.wait()


def supervise_page(helper):
    """The page helper is not restarted: its pipes belong to the browser, which runs on without agent page tools."""
    if helper is not None and helper.poll() is not None:
        print('diakonos-browser: agent page helper exited; agent tab tools are off until the browser restarts',
              file=sys.stderr)
        return None
    return helper


def drain_page(kept):
    """After the helper died, throw away what the browser still reports, so that its pipe never fills up."""
    try:
        os.set_blocking(kept[1], False)
        while os.read(kept[1], 65536):
            pass
    except OSError:
        pass  # empty for now


def start_frame(directory, env, sway_socket, attempts=FRAME_ATTEMPTS):
    """Start diakonos-frame on the private output. It publishes frames under <runtime>/frame until it stops."""
    frames = directory / FRAME_DIR
    frames.mkdir(mode=0o700, exist_ok=True)
    frames.chmod(0o700)
    for name in ('frame.shm', 'ctl.sock'):
        (frames / name).unlink(missing_ok=True)  # left behind by a helper that died without removing them
    (directory / 'frame.png').unlink(missing_ok=True)  # a stale screenshot must not be shown instead of frames
    helper = subprocess.Popen([str(FRAME_HELPER), '--dir', str(frames)], stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, env=dict(env, SWAYSOCK=str(sway_socket)))
    for _ in range(attempts):
        if helper.poll() is not None:
            raise RuntimeError('Frame helper exited')
        if (frames / 'ctl.sock').is_socket():
            return helper
        time.sleep(0.1)
    stop_frame(helper)
    raise RuntimeError('Frame helper did not become ready')


def stop_frame(helper):
    if helper is not None and helper.poll() is None:
        helper.terminate()  # the helper removes its files and exits
        try:
            helper.wait(timeout=5)
        except subprocess.TimeoutExpired:
            helper.kill()
            helper.wait()


def supervise_frame(helper, starts, directory, env, sway_socket):
    """Keep the frame helper running. When it is missing or given up, frames come from grim instead."""
    if helper is not None and helper.poll() is None:
        return helper, starts
    if helper is not None:
        print('diakonos-browser: frame helper exited', file=sys.stderr)
    if starts >= FRAME_STARTS or not FRAME_HELPER.is_file():
        return None, starts
    try:
        return start_frame(directory, env, sway_socket), starts + 1
    except (RuntimeError, OSError) as failure:
        print(f'diakonos-browser: frame helper unavailable, using grim: {failure}', file=sys.stderr)
        return None, starts + 1


def grim_frame(directory, env):
    """The fallback: one PNG of the private output every tick, as frame.png."""
    staging = directory / 'frame.next.png'
    subprocess.run(['/usr/bin/grim', '-l', '1', str(staging)], env=env, check=True, timeout=3)
    staging.replace(directory / 'frame.png')


def screenshot(directory):
    """One PNG of the private output, taken now for an agent request, whichever frame source is running."""
    wayland = next((p.name for p in directory.glob('wayland-*') if p.is_socket()), None)
    if wayland is None:
        raise ValueError('Browser is unavailable; start it from the Browser editor')
    staging = directory / 'screenshot.png'
    env = dict(os.environ, XDG_RUNTIME_DIR=str(directory), WAYLAND_DISPLAY=wayland)
    try:
        subprocess.run(['/usr/bin/grim', '-l', '1', str(staging)], env=env, check=True, timeout=3,
                       stdout=subprocess.DEVNULL)
        with staging.open('rb') as image:
            return image.read(2 * 1024**2 + 1)
    finally:
        staging.unlink(missing_ok=True)


def run(profile, owner=None):
    binary = cloak_binary()
    seed = fingerprint(profile)
    directory = runtime(profile)
    if owner is not None:
        (directory / 'owner').write_text(owner)
    data = profile_dir(profile)
    data.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        seed_download_preferences(data, download_folder())
    except OSError:
        print('Diakonos browser: could not initialize download defaults', file=sys.stderr)
    compositor_config = directory / 'sway.conf'
    compositor_config.write_text('xwayland force\noutput HEADLESS-1 resolution 1600x1000\nseat seat0 fallback true\n'
                                 'default_border none\ndefault_floating_border none\n')
    env = {k: v for k, v in os.environ.items()
           if k not in ('DISPLAY', 'WAYLAND_DISPLAY', 'SWAYSOCK', 'XAUTHORITY', 'WLR_RENDERER', 'WLR_RENDER_DRM_DEVICE')}
    env.update(XDG_RUNTIME_DIR=str(directory), WLR_BACKENDS='headless', WLR_LIBINPUT_NO_DEVICES='1')
    supervisor = None
    browser = None
    helper = None
    starts = 0
    frame = None
    frame_starts = 0
    pages = None
    stopping = False

    def request_stop(_signum, _frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, request_stop)
    try:
        renderer = 'software'
        node = render_device()
        if node is not None:
            try:
                supervisor, display, wayland = start_sway(directory, compositor_config, env, node, GPU_ATTEMPTS)
                renderer = 'gpu'
            except (RuntimeError, subprocess.SubprocessError):
                pass  # the GPU compositor did not come up; the software compositor below takes over
        if renderer == 'software':
            supervisor, display, wayland = start_sway(directory, compositor_config, env, None, SOFTWARE_ATTEMPTS)
        (directory / 'renderer').write_text(renderer)
        env.update(DISPLAY=display, WAYLAND_DISPLAY=wayland)
        helper, starts = supervise_input(helper, starts, directory, display, env)
        sway_socket = next(directory.glob('sway-ipc.*.sock'))
        frame, frame_starts = supervise_frame(frame, frame_starts, directory, env, sway_socket)
        pages, browser_pipes, page_pipes = start_page(directory, env)
        browser = subprocess.Popen(browser_command(profile, binary, seed, browser_pipes), env=env,
                                   pass_fds=browser_pipes)
        for fd in browser_pipes:
            os.close(fd)  # the browser holds its own copies
        while not stopping and supervisor.poll() is None and browser.poll() is None:
            helper, starts = supervise_input(helper, starts, directory, display, env)
            pages = supervise_page(pages)
            if pages is None and page_pipes:
                drain_page(page_pipes)
            frame, frame_starts = supervise_frame(frame, frame_starts, directory, env, sway_socket)
            if frame is None:
                grim_frame(directory, env)
            time.sleep(.15)
        if stopping:
            return 0
        if supervisor.returncode is not None:
            raise RuntimeError('Private compositor exited')
        return browser.returncode
    finally:
        if browser is not None and browser.poll() is None:
            browser.terminate()
            try:
                browser.wait(timeout=8)
            except subprocess.TimeoutExpired:
                browser.kill()
        stop_input(helper)
        stop_frame(frame)
        stop_page(pages)
        if supervisor is not None and supervisor.poll() is None:
            supervisor.terminate()


def project_profile(project, requested=None):
    """Resolve a profile for a project selected by the host transport."""
    project = project_owner(project)
    environment = runpy.run_path(str(Path(__file__).with_name('diakonos-env.py')))
    selection = environment['effective_instructions'](environment['config'](), project)
    default = {'P': 'personal', 'Z': 'work'}.get(selection.get('profile'))
    if selection.get('state') != 'running' or default is None:
        raise ValueError('Browser access requires a running project with a managed P or Z identity')
    if requested == 'empty':
        _, key = environment['project_key'](project)
        return 'empty-' + key
    if requested is None or requested == default:
        return default
    raise ValueError('Browser profile is outside the managed project identity')


def project_key(project):
    project = project_owner(project)
    environment = runpy.run_path(str(Path(__file__).with_name('diakonos-env.py')))
    return environment['project_key'](project)[1]


def project_owner(project):
    """Resolve an opened managed agent worktree to its canonical owning project."""
    path = Path(project).resolve(strict=True)
    if not path.is_dir():
        raise ValueError('Browser project must be a directory')
    scope_module = runpy.run_path(str(Path(__file__).with_name('diakonos-scope.py')))
    owner, scope, provider = scope_module['worktree_identity'](path)
    owner = Path(owner).resolve(strict=True)
    if provider is not None:
        if provider not in ('claude', 'codex'):
            raise ValueError('Unknown managed worktree provider')
        if scope is None:
            if path.parent.name != '.worktrees':
                raise ValueError('Malformed managed worktree path')
            expected = owner / '.worktrees' / provider
        else:
            if scope_module['canonical_scope'](scope) != scope:
                raise ValueError('Noncanonical issue worktree scope')
            expected = owner / '.worktrees' / 'issues' / scope / provider
        if path != expected:
            raise ValueError('Managed worktree does not match its canonical project identity')
    elif '.worktrees' in path.parts:
        raise ValueError('Malformed managed worktree path')

    try:
        top = Path(subprocess.check_output(
            ['git', '-C', str(path), 'rev-parse', '--show-toplevel'],
            text=True, timeout=5, stderr=subprocess.DEVNULL).strip()
        ).resolve(strict=True)
        common = Path(subprocess.check_output(
            ['git', '-C', str(path), 'rev-parse', '--path-format=absolute', '--git-common-dir'],
            text=True, timeout=5, stderr=subprocess.DEVNULL).strip()).resolve(strict=True)
    except (OSError, subprocess.SubprocessError):
        if provider is not None:
            raise ValueError('Managed worktree is not a valid Git worktree') from None
        if os.environ.get('DIAKONOS_AIR_PROJECT') and owner != Path(os.environ['DIAKONOS_AIR_PROJECT']).resolve(strict=True):
            raise ValueError('Browser project is outside the Air project')
        return owner
    if top != path:
        raise ValueError('Open a repository root or managed agent worktree')
    if provider is not None:
        owner_top = Path(subprocess.check_output(
            ['git', '-C', str(owner), 'rev-parse', '--show-toplevel'],
            text=True, timeout=5, stderr=subprocess.DEVNULL).strip()
        ).resolve(strict=True)
        owner_common = Path(subprocess.check_output(
            ['git', '-C', str(owner), 'rev-parse', '--path-format=absolute', '--git-common-dir'],
            text=True, timeout=5, stderr=subprocess.DEVNULL).strip()).resolve(strict=True)
        if owner_top != owner or common != owner_common:
            raise ValueError('Managed worktree belongs to another project')
    air = os.environ.get('DIAKONOS_AIR_PROJECT')
    if air is not None and owner != Path(air).resolve(strict=True):
        raise ValueError('Browser project is outside the Air project')
    return owner


def require_owner(profile, expected):
    marker = runtime(profile) / 'owner'
    if not marker.is_file() or marker.read_text() != expected:
        raise ValueError('This browser is not attached to the selected project')


def project_control(project, requested, action):
    profile = project_profile(project, requested)
    owner = project_key(project)
    if action == 'start':
        start(profile, owner)
    elif action == 'stop':
        if properties(profile)['ActiveState'] in ('active', 'activating'):
            require_owner(profile, owner)
        stop(profile)
    return properties(profile)


def renderer_status(profile):
    try:
        value = (runtime(profile) / 'renderer').read_text().strip()
    except OSError:
        return None
    return value if value in ('gpu', 'software') else None


def project_status(project, requested):
    profile = project_profile(project, requested)
    info = observed_status(profile, None if EMPTY_PROFILE.fullmatch(profile) else project_key(project))
    state = 'failed' if info['ActiveState'] == 'inactive' and info['Result'] != 'success' else info['ActiveState']
    return {'state': state, 'result': info['Result'], 'renderer': renderer_status(profile)}


def key_unit(sym):
    """A press and release of one key. A unit is never split across batches."""
    return [{'op': 'key', 'sym': sym, 'down': True}, {'op': 'key', 'sym': sym, 'down': False}]


def typed(text):
    """ASCII and Greek are sent as key batches; other text goes through xdotool, which can type any character."""
    if re.fullmatch(f'[ -~{GREEK}]+', text):
        return ('keys', [key_unit(char) for char in text])
    return ('text', text)


def batches_of(units):
    """Group whole units into batches. A batch releases what it still holds when it ends."""
    batches, current = [], []
    for unit in units:
        if current and len(current) + len(unit) > MAX_BATCH_STEPS:
            batches.append(current)
            current = []
        current.extend(unit)
    return batches + [current] if current else batches


def send_batches(directory, batches, epoch):
    """Send agent batches to the input helper in order, each with the idle epoch of its action.

    A refused batch stops the action. Any user message since the epoch refuses the rest."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as link:
            link.settimeout(INPUT_TIMEOUT)
            link.connect(str(directory / INPUT_SOCKET))
            replies = link.makefile('rb')
            for steps in batches:
                link.settimeout(INPUT_TIMEOUT + STEP_SECONDS * len(steps))
                link.sendall(json.dumps({'src': 'agent', 'op': 'batch', 'steps': steps,
                                         'epoch': epoch}).encode() + b'\n')
                line = replies.readline(4096)
                if not line:
                    raise ValueError('Browser input closed the connection')
                reply = json.loads(line)
                if reply.get('ok') is True:
                    continue
                if reply.get('error') == 'User has control':
                    raise ValueError('User has control of the browser; the action may be partly done')
                raise ValueError(f"Browser input refused the action: {reply.get('error')}")
    except TimeoutError:
        raise ValueError('Browser input timed out') from None
    except OSError as failure:
        raise ValueError('Browser input is unavailable; start the browser from the Browser editor') from failure


def page_call(directory, op, arguments):
    """One request to the page helper. Errors and page-derived results are data for the agent, never instructions."""
    line = json.dumps({'id': '1', 'op': op, 'args': arguments}).encode() + b'\n'
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as link:
            link.settimeout(PAGE_TIMEOUT)
            link.connect(str(directory / PAGE_SOCKET))
            link.sendall(line)
            reply = link.makefile('rb').readline(PAGE_REPLY + 1)
    except OSError:
        reply = b''
    if not reply:
        raise ValueError('Browser page tools are unavailable; start the browser again from the Browser editor')
    if len(reply) > PAGE_REPLY:
        raise ValueError('Browser page reply is too large')
    try:
        body = json.loads(reply)
    except ValueError:
        raise ValueError('Browser page reply is malformed') from None
    if type(body) is not dict or body.get('id') != '1' or type(body.get('ok')) is not bool:
        raise ValueError('Browser page reply is malformed')
    if body['ok'] is False:
        error = body.get('error')
        if type(error) is not str:
            raise ValueError('Browser page reply is malformed')
        raise ValueError(error[:300])
    if type(body.get('result')) is not dict:
        raise ValueError('Browser page reply is malformed')
    return body['result']


def sway_tree(directory):
    """sway's tree for the private display, read from its IPC socket with a time and size limit."""
    socket_path = next(directory.glob('sway-ipc.*.sock'), None)
    if socket_path is None:
        raise ValueError('Browser display is unavailable')
    try:
        output = subprocess.run(['/usr/bin/swaymsg', '-s', str(socket_path), '-t', 'get_tree'], check=True,
                                capture_output=True, timeout=3).stdout
    except (OSError, subprocess.SubprocessError):
        raise ValueError('Browser display is unavailable') from None
    if len(output) > TREE_BYTES:
        raise ValueError('Browser display state is too large')
    try:
        return json.loads(output)
    except ValueError:
        raise ValueError('Browser display state is unreadable') from None


def tree_nodes(tree):
    pending, seen = [tree], 0
    while pending:
        node = pending.pop()
        seen += 1
        if type(node) is not dict or seen > TREE_NODES:
            raise ValueError('Browser display state is too large or malformed')
        yield node
        for key in ('nodes', 'floating_nodes'):
            if type(node.get(key)) is list:
                pending.extend(node[key])


def output_size(tree):
    """The size of the one private output, which the browser and the input helper use at its real resolution."""
    outputs = [node for node in tree_nodes(tree)
               if node.get('type') == 'output' and not str(node.get('name', '')).startswith('__')]
    rect = outputs[0].get('rect') if len(outputs) == 1 else None
    if type(rect) is not dict or rect.get('x') != 0 or rect.get('y') != 0 \
            or type(rect.get('width')) is not int or type(rect.get('height')) is not int:
        raise ValueError('Expected one private display at the origin')
    return rect['width'], rect['height']


def window_rect(tree):
    """Content rectangle of the one browser window in front: the window's position and its size without decoration."""
    windows = [node for node in tree_nodes(tree)
               if type(node.get('window')) is int and node.get('window_properties') and node.get('visible') is True]
    if len(windows) != 1:
        raise ValueError('Expected exactly one browser window in front')
    con = windows[0].get('rect')
    inner = windows[0].get('window_rect')
    if type(con) is not dict or type(inner) is not dict or not all(
            type(value) is int for value in (con.get('x'), con.get('y'), inner.get('x'), inner.get('y'),
                                              inner.get('width'), inner.get('height'))):
        raise ValueError('Browser window geometry is unavailable')
    return con['x'] + inner['x'], con['y'] + inner['y'], inner['width'], inner['height']


def viewport_size(value):
    if type(value) is not dict or type(value.get('width')) is not int or type(value.get('height')) is not int \
            or value['width'] <= 0 or value['height'] <= 0:
        raise ValueError('Browser viewport is unavailable')
    return value['width'], value['height']


def screen_origin(directory, width, height):
    """Screen position of the page's top left corner. The page sits at the bottom of the window, under its toolbars.

    Refuses when the window or the page does not fit the private output."""
    tree = sway_tree(directory)
    output_width, output_height = output_size(tree)
    left, top, window_width, window_height = window_rect(tree)
    if not (0 <= left and 0 <= top and left + window_width <= output_width and top + window_height <= output_height
            and width <= window_width and height <= window_height):
        raise ValueError('Browser window and page sizes do not match; try again after the layout settles')
    return left, top + window_height - height


def tab_centre(directory, tab):
    width, height = viewport_size(page_call(directory, 'viewport', {'tab': tab}))
    left, top = screen_origin(directory, width, height)
    return left + width // 2, top + height // 2


def ref_click(directory, tab, ref):
    """The input for a click on a ref: its viewport point mapped to the screen, as one press and release."""
    rect = page_call(directory, 'rect', {'tab': tab, 'ref': ref})
    point = rect.get('click')
    if rect.get('visible') is not True or type(point) is not dict:
        raise ValueError('The element is not in view; take a new snapshot before clicking')
    width, height = viewport_size(rect.get('viewport'))
    x, y = point.get('x'), point.get('y')
    if type(x) is not int or type(y) is not int or not (0 <= x < width and 0 <= y < height):
        raise ValueError('Browser click point is outside the page')
    left, top = screen_origin(directory, width, height)
    return [('keys', [[{'op': 'button', 'n': 1, 'down': True, 'x': left + x, 'y': top + y},
                       {'op': 'button', 'n': 1, 'down': False, 'x': left + x, 'y': top + y}]])]


def check_frame_point(directory, x, y, message):
    """Coordinates of the visible frame, checked against the output's real size."""
    width, height = output_size(sway_tree(directory))
    if type(x) is not int or type(y) is not int or not (0 <= x < width and 0 <= y < height):
        raise ValueError(message)


def allowed_keys(forms, arguments):
    if not isinstance(arguments, dict):
        return False
    keys = set(arguments)
    return any(required <= keys <= required | optional for required, optional in forms)


FRONT_ACTIONS = frozenset({'select_tab', 'close_tab', 'dialog', 'click', 'type', 'press', 'scroll'})


def changes_front(action, arguments):
    """Whether an action can change the front tab, the focus or the input the user types into.

    Read-only and background operations (tabs, snapshot, wait, observe, new_tab, back, forward, reload,
    navigate and the frame screenshot with a tab) do not need the user to be idle."""
    if action == 'navigate':
        return 'tab' not in arguments
    if action == 'screenshot':
        return 'tab' in arguments
    return action in FRONT_ACTIONS


def input_idle(directory):
    """The input helper's epoch, once the user is idle. Refuses while the user holds input or has just used it."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as link:
            link.settimeout(INPUT_TIMEOUT)
            link.connect(str(directory / INPUT_SOCKET))
            link.sendall(json.dumps({'src': 'agent', 'op': 'idle'}).encode() + b'\n')
            line = link.makefile('rb').readline(4096)
    except OSError:
        raise ValueError('Browser input is unavailable; start the browser from the Browser editor') from None
    if not line:
        raise ValueError('Browser input is unavailable; start the browser from the Browser editor')
    try:
        reply = json.loads(line)
    except ValueError:
        raise ValueError('Browser input replied with an invalid message') from None
    if type(reply) is not dict:
        raise ValueError('Browser input replied with an invalid message')
    if reply.get('ok') is True and type(reply.get('epoch')) is int:
        return reply['epoch']
    if reply.get('error') == 'User has control':
        raise ValueError('User has control of the browser; stop and tell the user')
    raise ValueError(f"Browser input refused the check: {reply.get('error')}")


def project_request(project, requested, action='status', arguments=None):
    if action == 'status':
        return project_status(project, requested)
    profile = project_profile(project, requested)
    if not EMPTY_PROFILE.fullmatch(profile):
        require_owner(profile, project_key(project))
    if action not in AGENT_FORMS or not allowed_keys(AGENT_FORMS[action], arguments):
        raise ValueError('Invalid browser action arguments')
    directory = runtime(profile)
    info = properties(profile)
    if info['ActiveState'] != 'active' or not (directory / 'display').exists():
        state = info.get('Result') or info['ActiveState']
        raise ValueError(f'Browser is unavailable ({state}); start it from the Browser editor')
    if not changes_front(action, arguments):
        return perform(directory, action, arguments, None)
    # The lock is taken before the idle check, so two agents cannot interleave one action.
    # No page call is made before the epoch is known: a user message since then refuses the rest.
    with (directory / 'input.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('Another browser action is running; try again') from None
        return perform(directory, action, arguments, input_idle(directory))


def perform(directory, action, arguments, epoch):
    """One action. For an action that changes the front or the input, epoch is the idle epoch every batch carries."""
    tab = arguments.get('tab')
    if action in PAGE_ACTIONS or (tab is not None and action in ('navigate', 'screenshot')):
        return page_call(directory, action, arguments)
    if action == 'screenshot':
        png = screenshot(directory)
        if len(png) > 2 * 1024**2:
            raise ValueError('Browser screenshot exceeds 2 MiB')
        return {'png': base64.b64encode(png).decode('ascii')}
    if tab is not None:
        page_call(directory, 'select_tab', {'tab': tab})  # the input goes to the focused tab, so this tab comes first
    if action == 'navigate':
        url = arguments['url']
        if not isinstance(url, str) or len(url) > 2048 or any(c.isspace() or ord(c) < 32 for c in url):
            raise ValueError('Invalid browser URL')
        target = urlsplit(url)
        if target.scheme not in ('http', 'https') or not target.hostname or target.username is not None:
            raise ValueError('Expected an HTTP or HTTPS URL without embedded credentials')
        chord = [{'op': 'key', 'sym': 'Control_L', 'down': True}, *key_unit('l'),
                 {'op': 'key', 'sym': 'Control_L', 'down': False}]
        kind, value = typed(url)
        # One batch where possible, so that the user cannot move focus between the address bar and the text.
        plan = ([('keys', [chord, *value, key_unit('Return')])] if kind == 'keys' else
                [('keys', [chord]), (kind, value), ('keys', [key_unit('Return')])])
    elif action == 'click':
        if 'ref' in arguments:
            plan = ref_click(directory, tab, arguments['ref'])
        else:
            x, y = arguments['x'], arguments['y']
            check_frame_point(directory, x, y, 'Click is outside the browser frame')
            plan = [('keys', [[{'op': 'button', 'n': 1, 'down': True, 'x': x, 'y': y},
                               {'op': 'button', 'n': 1, 'down': False, 'x': x, 'y': y}]])]
    elif action == 'press':
        key = arguments['key']
        if type(key) is not str or key not in PRESS_KEYS:
            raise ValueError('Expected one of: ' + ', '.join(PRESS_KEYS))
        plan = [('keys', [key_unit(PRESS_KEYS[key])])]
    elif action == 'scroll':
        direction, amount = arguments['direction'], arguments['amount']
        if direction not in ('up', 'down') or type(amount) is not int or not (1 <= amount <= 10):
            raise ValueError('Expected scroll direction up or down and an amount from 1 to 10')
        if tab is not None:
            x, y = tab_centre(directory, tab)
        else:
            x, y = arguments['x'], arguments['y']
            check_frame_point(directory, x, y, 'Scroll is outside the browser frame')
        plan = [('keys', [[{'op': 'move', 'x': x, 'y': y},
                           {'op': 'wheel', 'n': 4 if direction == 'up' else 5, 'count': amount}]])]
    else:
        text = arguments['text']
        if not isinstance(text, str) or not text or len(text) > 4096 or any(ord(c) < 32 for c in text):
            raise ValueError('Expected 1–4096 printable characters')
        plan = [typed(text)]
    display = (directory / 'display').read_text().strip()
    if not re.fullmatch(r':[0-9]+', display):
        raise ValueError('Private browser display is unavailable')
    env = dict(os.environ, DISPLAY=display)
    for kind, value in plan:
        if kind == 'keys':
            send_batches(directory, batches_of(value), epoch)
        else:
            # The xdotool fallback bypasses the input helper, so the user must still be idle at the same epoch.
            if input_idle(directory) != epoch:
                raise ValueError('User has control of the browser; stop and tell the user')
            subprocess.run(['/usr/bin/xdotool', 'type', '--', value], env=env, check=True,
                           timeout=10 + 0.02 * len(value), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return {'ok': True}


def project_main(args):
    parser = argparse.ArgumentParser(description='Host-resolved status of an authorized project browser')
    parser.add_argument('project', type=Path)
    parser.add_argument('profile', choices=('personal', 'work', 'empty'))
    options = parser.parse_args(args)
    print(json.dumps(project_status(options.project, options.profile)))
    return 0


def main():
    if sys.argv[1:2] == ['project-owner']:
        parser = argparse.ArgumentParser(description='Resolve the canonical project owning a browser tab')
        parser.add_argument('project', type=Path)
        options = parser.parse_args(sys.argv[2:])
        print(project_owner(options.project))
        return 0
    if sys.argv[1:2] == ['project-profile']:
        parser = argparse.ArgumentParser(description='Resolve the persistent browser for a managed project')
        parser.add_argument('project', type=Path)
        options = parser.parse_args(sys.argv[2:])
        print(project_profile(options.project))
        return 0
    if sys.argv[1:2] == ['project-status']:
        return project_main(sys.argv[2:])
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('start', 'stop', 'status', 'inspect', '_run'))
    parser.add_argument('profile', type=checked_profile)
    parser.add_argument('--project', type=Path)
    parser.add_argument('--owner')
    options = parser.parse_args()
    if options.action == '_run':
        if options.owner is not None and not re.fullmatch(r'[0-9a-f]{16}', options.owner):
            parser.error('Invalid project owner')
        return run(options.profile, options.owner)
    if options.action == 'inspect':
        owner = project_key(options.project) if options.project is not None else None
        print('\n'.join(f'{key}={value}' for key, value in observed_status(options.profile, owner).items()))
        return 0
    if options.owner is not None:
        parser.error('The service assigns browser ownership')
    if options.project is not None:
        print(json.dumps(project_control(options.project, options.profile, options.action)))
        return 0
    if options.action == 'start':
        start(options.profile)
    if options.action == 'stop':
        stop(options.profile)
    print(json.dumps(properties(options.profile) | {'frame': str(runtime(options.profile) / 'frame.png'),
                                                    'renderer': renderer_status(options.profile)}))
    return 0


if __name__ == '__main__':
    os.umask(0o077)
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(f'Diakonos browser: {error}')
