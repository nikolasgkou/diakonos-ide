#!/usr/bin/env python3
"""Run one managed build in a project-only Incus worker under the host build slice."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import runpy
import select
import signal
import subprocess
import sys
import uuid

ENV = runpy.run_path(str(Path(__file__).with_name('diakonos-env.py')))
SLICE = 'diakonos-builds.slice'
CGROOT = Path('/sys/fs/cgroup')
BUDGET = 12 * 1024 ** 3
WORKER = 'user.diakonos.build-worker'


def systemctl(*args, check=True):
    return subprocess.run(['/usr/bin/systemctl', '--user', *args], stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, check=check, timeout=30)


def unit_properties(unit):
    output = systemctl('show', unit, '-p', 'LoadState,ActiveState,ControlGroup,Description,Transient').stdout
    return dict(line.split('=', 1) for line in output.splitlines())


def anchor(pid, start):
    # A pidfd releases the delegated service if the host launcher is killed.
    with os.fdopen(os.pidfd_open(pid), 'rb', buffering=0) as handle:
        if process_start(pid) == start:
            poll = select.poll()
            poll.register(handle, select.POLLIN)
            poll.poll()


def process_start(pid):
    return Path(f'/proc/{pid}/stat').read_text().rsplit(') ', 1)[1].split()[19]


def unit_group(properties, expected):
    group = Path(properties['ControlGroup'])
    if (not group.is_absolute() or group.name != expected or '..' in group.parts
            or f'user@{os.getuid()}.service' not in group.parts
            or not re.fullmatch(r'/[A-Za-z0-9@/_.:-]+', str(group))):
        raise RuntimeError(f'Unexpected cgroup for {expected}')
    return CGROOT / group.relative_to('/')


def verify_pool(pool):
    if ((pool/'memory.max').read_text().strip() != str(BUDGET)
            or (pool/'memory.swap.max').read_text().strip() != '0'):
        raise RuntimeError('Host build slice does not enforce 12 GiB and zero swap')


def start_anchor(name):
    unit = name + '.service'
    subprocess.run(['/usr/bin/systemd-run', '--user', '--quiet', '--collect', '--unit', unit,
                    '--description', 'Diakonos build worker ' + name, '--slice', SLICE,
                    '-p', 'Delegate=yes', '-p', 'DelegateSubgroup=owner', '-p', 'MemoryAccounting=yes',
                    '--', '/usr/bin/python3', '-I', str(Path(__file__).resolve()), '_anchor',
                    str(os.getpid()), process_start(os.getpid())], check=True, stdin=subprocess.DEVNULL,
                   timeout=30)
    group = unit_group(unit_properties(unit), unit)
    pool = unit_group(unit_properties(SLICE), SLICE)
    if group.parent != pool or (group/'cgroup.procs').read_text().strip():
        raise RuntimeError('Worker delegation is outside the build slice or contains processes')
    systemctl('set-property', '--runtime', SLICE, 'MemoryMax=12G', 'MemorySwapMax=0')
    verify_pool(pool)
    controllers = (group/'cgroup.controllers').read_text().split()
    if 'memory' not in controllers or 'pids' not in controllers:
        raise RuntimeError('Host build service lacks delegated memory and process controllers')
    (group/'cgroup.subtree_control').write_text(' '.join('+' + c for c in controllers))
    (group/'cleanup').mkdir()
    return group


def raw_placement(group):
    root = str(group.relative_to(CGROOT))
    return (f'lxc.cgroup.dir.container = {root}/payload\n'
            'lxc.cgroup.dir.container.inner = guest\n'
            f'lxc.cgroup.dir.monitor = {root}/monitor\n'
            f'lxc.cgroup.dir.monitor.pivot = {root}/cleanup')


def expected_disk(path):
    return {'type': 'disk', 'source': str(path), 'path': str(path), 'shift': 'true'}


def active_base(settings, path):
    data = ENV['enrolled'](settings, path)
    if not data:
        raise RuntimeError('A managed project is required for a build worker')
    record = ENV['describe'](settings, data['instance'])
    if not record or ENV['owned'](record, path)['status'] != 'Running':
        raise RuntimeError('Start the project before launching a build')
    version = ENV['base_of'](record)
    if not re.fullmatch('[a-f0-9]{64}', version or '') or data.get('base', version) != version:
        raise RuntimeError('Active project image fingerprint differs from enrollment')
    devices = record['expanded_devices']
    if devices.get('project') != expected_disk(path):
        raise RuntimeError('Active project mount differs from the enrolled checkout')
    roots = [d for d in devices.values() if d.get('path') == '/' and d.get('type') == 'disk']
    if len(roots) != 1 or not re.fullmatch('[A-Za-z0-9_.-]+', roots[0].get('pool', '')):
        raise RuntimeError('Cannot identify the project root storage pool')
    return version, roots[0]['pool']


def check_worker(record, name, path):
    if (not record or record.get('name') != name or record['config'].get(WORKER) != name
            or record['config'].get(ENV['OWNER_KEY']) != str(path) or not record.get('ephemeral')):
        raise RuntimeError(f'Unrecognized build worker {name}; left untouched')


def check_layout(record, path, image, pool, raw):
    devices = record['expanded_devices']
    cfg = record['expanded_config']
    expected = {'root': {'type': 'disk', 'path': '/', 'pool': pool}, 'project': expected_disk(path)}
    if (devices != expected or record['profiles'] or ENV['base_of'](record) != image
            or cfg.get('raw.lxc') != raw or cfg.get('security.idmap.isolated') != 'true'
            or cfg.get('security.privileged') != 'false' or cfg.get('limits.memory') != '12GiB'
            or cfg.get('limits.memory.swap') != 'false' or cfg.get('boot.autostart') != 'false'):
        raise RuntimeError('Unexpected build worker image, mount, security setting or cgroup placement')


def ready_group(settings, name, group):
    output = ENV['incus'](settings, 'list', '^' + name + '$', '--columns', 'np', '--format', 'json')
    records = json.loads(output.stdout)
    if len(records) != 1 or records[0]['name'] != name:
        raise RuntimeError('Cannot identify running build worker')
    pid = int(records[0]['state']['pid'])
    entries = Path(f'/proc/{pid}/cgroup').read_text().splitlines()
    membership = next((line[3:] for line in entries if line.startswith('0::/')), None)
    if not membership or not (CGROOT / membership.lstrip('/')).is_relative_to(group/'payload/guest'):
        raise RuntimeError('Worker init is outside its delegated build cgroup')
    verify_pool(group.parent)


def prepare(settings, path, name, image, pool):
    group = start_anchor(name)
    raw = raw_placement(group)
    cfg = {ENV['OWNER_KEY']: str(path), WORKER: name, 'boot.autostart': 'false',
           'security.privileged': 'false', 'security.idmap.isolated': 'true', 'limits.memory': '12GiB',
           'limits.memory.swap': 'false', 'limits.processes': str(settings['processes']), 'raw.lxc': raw}
    # Use CFS bandwidth so that this also works with a delegated memory/cpu
    # hierarchy where the user manager cannot delegate cpusets.
    cfg['limits.cpu.allowance'] = f"{int(settings['cpus']) * 100}ms/100ms"
    flags = [part for key, value in cfg.items() for part in ('-c', f'{key}={value}')]
    incus = ENV['incus']
    created = incus(settings, 'init', image, name, '--ephemeral', '--no-profiles', '--storage', pool, *flags, check=False)
    if created.returncode:
        diagnostic = created.stderr.strip()
        if 'Not enough uid/gid available for the container' in diagnostic:
            raise RuntimeError('Incus has no free isolated UID/GID range for this build worker. '
                               'Retry after an active worker exits, or ask the host administrator to expand the allocation.')
        raise RuntimeError(f'incus init failed: {diagnostic}')
    incus(settings, 'config', 'device', 'add', name, 'project', 'disk',
          'source=' + str(path), 'path=' + str(path), 'shift=true')
    record = ENV['describe'](settings, name)
    check_worker(record, name, path)
    check_layout(record, path, image, pool, raw)
    incus(settings, 'start', name)
    ready_group(settings, name, group)


def registry(key):
    return ENV['enrollment'](key).parent / 'build-workers' / key


def clean(settings, path, marker):
    name = marker.name
    record = ENV['describe'](settings, name)
    if record:
        check_worker(record, name, path)
        ENV['incus'](settings, 'delete', name, '--force')
    unit = name + '.service'
    props = unit_properties(unit)
    if props.get('LoadState') != 'not-found' and props.get('ActiveState') not in ('inactive', 'failed'):
        if props.get('Description') != 'Diakonos build worker ' + name or props.get('Transient') != 'yes':
            raise RuntimeError('Foreign worker service; left untouched')
        systemctl('stop', unit)
    marker.unlink(missing_ok=True)


def sweep(settings, path, key, *, active):
    directory = registry(key)
    if not directory.exists():
        return
    for marker in directory.iterdir():
        if not re.fullmatch(f'dkw-{key}-[a-f0-9]{{32}}', marker.name) or marker.is_symlink() or not marker.is_file():
            raise RuntimeError('Invalid build worker registration')
        with marker.open('rb') as handle:
            if not active:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
            clean(settings, path, marker)


def drain(settings, project):
    """Called by the host environment controller while holding its lifecycle lock."""
    path, key = ENV['project_key'](project)
    sweep(settings, path, key, active=True)


# Validate unified-cgroup membership from the guest's own cgroup namespace
# before interpreting the untrusted argv. Relative '..' denotes an outsider.
GUEST = """
import os, pwd, sys
from pathlib import Path
groups = Path('/proc/self/cgroup').read_text().splitlines()
if len(groups) != 1 or not groups[0].startswith('0::/') or '..' in Path(groups[0][3:]).parts:
    sys.exit('Invalid guest build cgroup')
account = pwd.getpwuid(os.getuid())
if not Path.cwd().is_relative_to(Path(sys.argv[1])) or os.getuid() == 0:
    sys.exit('Invalid guest build directory or user')
os.environ.update(HOME=account.pw_dir, USER=account.pw_name, LOGNAME=account.pw_name)
os.execvp(sys.argv[2], sys.argv[2:])
"""


def run(settings, project, cwd, argv, cancelled):
    path, _ = ENV['identity'](project)
    ENV['check_project_mount'](path)
    _, key = ENV['project_key'](path)
    directory = (path / cwd).resolve(strict=True)
    if not directory.is_dir() or not directory.is_relative_to(path) or not argv or not argv[0]:
        raise ValueError('Build needs a command and a working directory within its project')
    name = f'dkw-{key}-{uuid.uuid4().hex}'
    marker = registry(key)/name
    registration = None
    child = None
    try:
        with ENV['locked'](path):
            image, pool = active_base(settings, path)
            sweep(settings, path, key, active=False)
            marker.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            registration = marker.open('xb')
            fcntl.flock(registration, fcntl.LOCK_EX)
            prepare(settings, path, name, image, pool)
            if not cancelled():
                command = [*settings['incus'], '--project', settings['project'], 'exec', name,
                           '--cwd', str(directory), '--user', str(os.getuid()), '--group', str(os.getgid()),
                           '--', '/usr/bin/python3', '-I', '-c', GUEST, str(path), *argv]
                child = subprocess.Popen(command)
        while child and not cancelled():
            try:
                return child.wait(timeout=.2)
            except subprocess.TimeoutExpired:
                continue
        return 128 + cancelled()
    finally:
        try:
            if registration:
                with ENV['locked'](path):
                    if marker.exists():
                        clean(settings, path, marker)
        finally:
            if registration:
                registration.close()
            if child and child.poll() is None:
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()


def main():
    if sys.argv[1:2] == ['_anchor'] and len(sys.argv) == 4:
        anchor(int(sys.argv[2]), sys.argv[3])
        return 0
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['run'])
    parser.add_argument('project')
    parser.add_argument('--cwd', required=True)
    if '--' not in sys.argv:
        parser.error('expected -- followed by guest argv')
    index = sys.argv.index('--')
    args = parser.parse_args(sys.argv[1:index])
    received = []
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, lambda number, frame: received.append(number))
    return run(ENV['config'](), args.project, args.cwd, sys.argv[index + 1:], lambda: received[0] if received else 0)


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f'Diakonos build worker: {error}')
