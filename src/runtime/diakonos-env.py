#!/usr/bin/env python3
"""Managed project environment lifecycle (Incus). No credentials are mounted, read or copied here.

Lifecycle contract (docs/architecture.md):
- open      -> `ensure`: start the environment if it exists and is stopped; agents stay stopped.
- close     -> nothing; the environment and its agents keep running (detach only).
- Stop      -> `stop`: stop the environment; persistent data stays.
- OS reboot -> instances are created with boot.autostart=false, so they stay stopped until opened.
"""
from contextlib import contextmanager
import argparse
import fcntl
import hashlib
import json
import os
import re
import shlex
import signal
import runpy
from pathlib import Path
import subprocess
import sys
import tempfile
import time

# Access path: one configurable command prefix. TODO(m5): replace passwordless sudo with a
# restricted incus-user project once same-path disks, shift and proxies are verified there.
DEFAULTS = {
    'incus': ['sudo', '-n', 'incus'],
    'project': 'diakonos-m5',
    'image': 'diakonos-dev-base-m5-v2',  # local image produced by scripts/provision-dev-base.py
    # Room for two 4 GiB agents, a 12 GiB build and the guest services.
    'memory': '21GiB',
    'cpus': max(1, (os.cpu_count() or 2) // 2),
    'processes': 4096,
}
# Never mount these, anything inside them, or any directory that contains them.
PRIVATE = ('.claude', '.claude.json', '.codex', '.ssh', '.gnupg', '.config', '.local/share/keyrings',
           '.local/share/gnupg', '.local/state', '.local/share/diakonos/guest-homes', '.docker', '.kube', '.aws', '.netrc')
OWNER_KEY = 'user.diakonos.project'
# Each Incus call is bounded; callers allow for a few calls per operation.
CALL_TIMEOUT = float(os.environ.get('DIAKONOS_ENV_CALL_TIMEOUT', '60'))


def config():
    path = Path(os.environ.get('DIAKONOS_ENV_CONFIG', Path.home() / '.config/diakonos/environment.json'))
    settings = dict(DEFAULTS)
    if path.is_file():
        try:
            overrides = json.loads(path.read_text())
        except ValueError as error:
            raise RuntimeError(f'Invalid environment settings: {path}') from error
        unknown = set(overrides) - set(DEFAULTS)
        if unknown:
            raise RuntimeError(f'Unknown environment settings: {", ".join(sorted(unknown))}')
        settings.update(overrides)
    if not isinstance(settings['incus'], list) or not all(isinstance(p, str) for p in settings['incus']):
        raise RuntimeError('Setting "incus" must be a command list')
    if not str(settings['memory']).endswith(('MiB', 'GiB')):
        raise RuntimeError('Setting "memory" must be in MiB or GiB')
    if int(settings['cpus']) < 1 or int(settings['processes']) < 64:
        raise RuntimeError('cpus must be >= 1 and processes >= 64')
    return settings


def project_key(project):
    path = Path(project).resolve(strict=True)
    if not path.is_dir():
        raise RuntimeError('Project must be a directory')
    return path, hashlib.sha256(os.fsencode(path)).hexdigest()[:16]


def enrollment(key):
    """Local record of managed projects, outside any repository. Unenrolled projects never touch Incus."""
    return Path.home() / '.local/state/diakonos/environments' / f'{key}.json'


def enrolled(settings, project):
    path, key = project_key(project)
    record = enrollment(key)
    if not record.is_file():
        return None
    data = json.loads(record.read_text())
    if data.get('project') != str(path):
        raise RuntimeError('Environment enrollment does not match this project; left untouched')
    if data.get('incus_project') != settings['project']:
        # Never silently target another Incus project after a settings change.
        raise RuntimeError(f'Environment was created in Incus project {data.get("incus_project")!r}, '
                           f'but settings now name {settings["project"]!r}; left untouched')
    if data.get('profile', 'P') not in ('P', 'Z'):
        raise RuntimeError('Invalid managed project profile')
    slots = instance_names(key)
    if data.get('instance') not in slots or data.get('previous', None) not in (None, *slots):
        raise RuntimeError('Invalid managed instance names in enrollment')
    return data


def instance_names(key):
    return [f'dk-{key}', f'dk-{key}-b', f'dk-{key}-c']


def identity(project):
    path, key = project_key(project)
    home = Path.home().resolve()
    if path == home or home not in path.parents:
        raise RuntimeError('Managed projects must live in a directory below the home directory')
    for private in PRIVATE:
        # Check both the literal and the symlink-resolved location of each protected root.
        for secret in {home / private, (home / private).resolve()}:
            if path == secret or secret in path.parents or path in secret.parents:
                raise RuntimeError(f'Refusing to manage a directory that is or contains private data: {secret}')
    return path, f'dk-{key}'


def unmanaged(project):
    path, key = project_key(project)
    return {'project': str(path), 'instance': f'dk-{key}', 'state': 'unmanaged'}


def incus(settings, *args, check=True):
    if '--' in args:
        command = [*settings['incus'], '--project', settings['project'], *args]
    else:
        command = [*settings['incus'], *args, '--project', settings['project']]
    # stdin must be closed: `incus init` reads instance YAML from a non-terminal stdin and would block.
    process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               text=True, start_new_session=True)
    try:
        stdout, stderr = process.communicate(timeout=CALL_TIMEOUT)
    except subprocess.TimeoutExpired:
        # Terminate the whole owned process group; sudo relays SIGTERM to its command.
        for sig, wait in ((signal.SIGTERM, 5), (signal.SIGKILL, 5)):
            try:
                os.killpg(process.pid, sig)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                process.communicate(timeout=wait)
                break
            except subprocess.TimeoutExpired:
                continue
        for stream in (process.stdout, process.stderr):
            stream.close()
        raise RuntimeError(f'incus {args[0]} timed out after {CALL_TIMEOUT:g}s')
    result = subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()[:800]
        raise RuntimeError(f'incus {args[0]} failed: {detail or "exit " + str(result.returncode)}')
    return result


def describe(settings, name, settle=10.0):
    """Return the instance record or None. Missing is not an error."""
    deadline = time.monotonic() + settle
    while True:
        # The JSON record includes instance config, devices, owner and status.
        # Skip the extra guest network/state queries triggered by the default IP columns.
        result = incus(settings, 'list', f'^{name}$', '--columns', 'ns', '--format', 'json')
        records = json.loads(result.stdout or '[]')
        if not records:
            return None
        # Incus reports null config/devices while an instance changes state; wait for a settled record.
        if records[0].get('config') is not None and records[0].get('devices') is not None:
            return records[0]
        if time.monotonic() >= deadline:
            raise RuntimeError(f'Instance {name} did not settle; try again')
        time.sleep(.25)


def owned(record, path):
    owner = (record.get('config') or {}).get(OWNER_KEY)
    if owner != str(path):
        raise RuntimeError(f'Instance {record["name"]} belongs to {owner!r}, not {path}; left untouched')
    return record


def limits(settings):
    return {
        'boot.autostart': 'false',
        'limits.memory': str(settings['memory']),
        'limits.memory.swap': 'false',
        'limits.cpu': str(int(settings['cpus'])),
        'limits.processes': str(int(settings['processes'])),
    }


@contextmanager
def locked(path, *, sign_in=False):
    locks = Path.home() / '.cache/Diakonos/environment-locks'
    locks.mkdir(parents=True, exist_ok=True, mode=0o700)
    handle = (locks / hashlib.sha256(os.fsencode(path)).hexdigest()[:16]).open('a+')
    # An interactive login may own this lock while the user is in the browser.
    # Other lifecycle operations normally serialize; surface sign-in contention.
    try:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                handle.seek(0)
                if handle.read() == 'sign-in':
                    raise RuntimeError('Subscription sign-in in progress. Finish or cancel it in the sign-in tab, then retry.')
                time.sleep(0.1)
        handle.seek(0)
        handle.truncate()
        if sign_in:
            handle.write('sign-in')
            handle.flush()
        try:
            yield handle
        finally:
            if sign_in:
                os.ftruncate(handle.fileno(), 0)
    finally:
        handle.close()


def save_enrollment(key, data):
    record = enrollment(key)
    record.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(mode='w', dir=record.parent, delete=False) as handle:
        json.dump(data, handle)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(handle.name, record)
    directory = os.open(record.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def selected_image(settings):
    target = settings['image']
    if not isinstance(target, str) or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_./-]*', target):
        raise RuntimeError('Select a local Incus image alias or fingerprint')
    images = json.loads(incus(settings, 'image', 'list', target, '--format', 'json').stdout)
    matches = [item for item in images if target == item['fingerprint']
               or any(alias['name'] == target for alias in item.get('aliases', []))]
    if len(matches) != 1 or not re.fullmatch('[0-9a-f]{64}', matches[0]['fingerprint']):
        raise RuntimeError(f'Cannot resolve local image {target} to one immutable fingerprint')
    return matches[0]


def check_image(image):
    properties = image.get('properties', {})
    # The published pilot predates the explicit schema label. Do not infer
    # compatibility for other images based on their Ubuntu version alone.
    schema = properties.get('user.diakonos.state-schema')
    if schema is None and image['fingerprint'] == '66dc89452c748b48765190f5cfd4179693c1b18f0f2b00218de1d4310f97daa1':
        schema = '1'
    if (image.get('type') != 'container' or properties.get('os', '').lower() != 'ubuntu'
            or schema != '1'):
        raise RuntimeError('Incompatible image OS, instance type or persistent-state schema')


def guest_storage(key, create=False):
    path = Path.home() / '.local/share/diakonos/guest-homes' / key
    if path.resolve() != path:
        raise RuntimeError('Guest home location contains a symbolic link')
    if create:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not path.is_dir():
        raise RuntimeError('Persistent guest home is missing')
    if path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077:
        raise RuntimeError('Guest home must be private and owned by the desktop user')
    return path


def base_of(record):
    return record['config'].get('volatile.base_image')


def status(settings, project, *, details=False):
    data = enrolled(settings, project)
    if data is None:
        return unmanaged(project)
    path, canonical = identity(project)
    name = data['instance']
    record = describe(settings, name)
    if record is None:
        return {'project': str(path), 'instance': name, 'state': 'missing'}
    owned(record, path)
    result = {'project': str(path), 'instance': name, 'state': record['status'].lower(),
              'base': base_of(record), 'previous_base': data.get('previous_base'),
              'base_update_held': data.get('hold'),
              'limits': {k: v for k, v in record['config'].items() if k in limits(settings)}}
    if details:
        result['configured_image'] = settings['image']
        revision = record['config'].get('user.diakonos.instructions')
        result['selection'] = instruction_selection(canonical.removeprefix('dk-'), revision, result['state']) if revision else None
    return result


def remove_slot(settings, path, name, stage=False):
    record = describe(settings, name)
    if record is None:
        return
    owned(record, path)
    if record['status'] != 'Stopped':
        if stage and record['status'] == 'Running' and not record['devices']:
            # Only an interrupted candidate probe can be running without project devices.
            incus(settings, 'stop', name)
        else:
            raise RuntimeError(f'Stop the environment before deleting it ({name})')
    incus(settings, 'delete', name)


def prepare_base(settings, path, key, name, fingerprint, expected_home=None):
    flags = []
    for field, value in {**limits(settings), 'security.idmap.isolated': 'true', OWNER_KEY: str(path)}.items():
        flags += ['-c', f'{field}={value}']
    incus(settings, 'init', fingerprint, name, *flags)
    # Probe the clean image without granting access to any project data.
    incus(settings, 'start', name)
    probe = ('set -eu; PATH=/opt/diakonos/agents/bin:$PATH; '
             'for tool in git python3 ssh-keygen dtach claude codex; do '
             'command -v "$tool" >/dev/null || { echo "Missing guest tool: $tool" >&2; exit 1; }; done; '
             'getent passwd "$1"')
    account = incus(settings, 'exec', name, '--', '/bin/sh', '-c', probe, 'probe', str(os.getuid())).stdout.strip().split(':')
    incus(settings, 'stop', name)
    if (len(account) != 7 or account[2:4] != [str(os.getuid()), str(os.getgid())]
            or not re.fullmatch(r'/home/[a-zA-Z0-9_-]+', account[5])
            or expected_home is not None and expected_home != account[5]):
        raise RuntimeError('Image has an incompatible guest account or home')
    home = account[5]
    if path == Path(home) or path in Path(home).parents:
        raise RuntimeError('Guest home and project mounts overlap')
    incus(settings, 'config', 'device', 'add', name, 'guest-home', 'disk',
          f'source={guest_storage(key, create=expected_home is None)}', f'path={home}', 'shift=true')
    incus(settings, 'config', 'device', 'add', name, 'project', 'disk',
          f'source={path}', f'path={path}', 'shift=true')
    return home


def check_project_mount(path):
    store = (Path.home() / '.local/share/diakonos').resolve()
    if not path.is_relative_to(store):
        return
    parts = path.relative_to(store).parts
    if (len(parts) != 3 or parts[0] != 'projects' or len(parts[1]) != 32
            or any(c not in '0123456789abcdef' for c in parts[1]) or path.stat().st_ino != 256):
        raise RuntimeError('Select one imported project volume from the Diakonos project catalog')


def create(settings, project, profile=None):
    if profile not in (None, 'P', 'Z'):
        raise ValueError('Expected managed project profile P or Z')
    path, canonical = identity(project)
    check_project_mount(path)
    key = canonical[3:]
    with locked(path):
        data = enrolled(settings, path)
        if data:
            if profile is not None and profile != data.get('profile', 'P'):
                raise RuntimeError('Existing enrollment belongs to another profile')
            existing = describe(settings, data['instance'])
            if existing is None:
                raise RuntimeError('Enrolled instance is missing; verify its storage before recreating')
            owned(existing, path)
            return status(settings, path)
        record = describe(settings, canonical)
        if record is not None:
            owned(record, path)
            raise RuntimeError('Instance exists without enrollment (interrupted create); delete it before retrying')
        image = selected_image(settings)
        check_image(image)
        try:
            home = prepare_base(settings, path, key, canonical, image['fingerprint'])
        except RuntimeError:
            try:
                remove_slot(settings, path, canonical, stage=True)
            except RuntimeError:
                pass
            raise
        save_enrollment(key, dict(project=str(path), instance=canonical, base=image['fingerprint'],
                                  incus_project=settings['project'], guest_home=home, profile=profile or 'P'))
    return status(settings, path)


def effective_instructions(settings, project):
    enrollment_data = enrolled(settings, project)
    if enrollment_data is None:
        return {'state': 'unmanaged'}
    path, key = project_key(project)
    record = describe(settings, enrollment_data['instance'])
    if record is None:
        raise RuntimeError('Managed environment is missing')
    owned(record, path)
    revision = record['config'].get('user.diakonos.instructions', '')
    selection = instruction_selection(key, revision, record['status'].lower())
    if selection.get('profile') != enrollment_data.get('profile', 'P'):
        raise RuntimeError('Instruction profile differs from managed project enrollment')
    return selection


def instruction_selection(key, revision, state):
    if len(revision) != 64 or any(c not in '0123456789abcdef' for c in revision):
        raise RuntimeError('Start the stopped environment to select its instruction revision')
    snapshot = enrollment(key).parent / 'instructions' / key / revision
    payload = snapshot.read_bytes()
    if hashlib.sha256(payload).hexdigest() != revision:
        raise RuntimeError('Managed instruction snapshot failed its integrity check')
    return dict(json.loads(payload), revision=revision, state=state)


def snapshot_instructions(key, profile='P'):
    if profile not in ('P', 'Z'):
        raise ValueError('Invalid managed project profile')
    config_root = Path.home() / '.config/diakonos'
    product = Path(__file__).with_name('agent-instructions.md')
    sources = [(product, product.read_text(encoding='utf-8'))]
    for source in (config_root / 'instructions.md', config_root / 'profiles' / profile / 'instructions.md',
                   config_root / 'projects' / key / 'instructions.md'):
        try:
            contents = source.read_text(encoding='utf-8')
        except FileNotFoundError:
            continue
        sources.append((source, contents))
    document = {'profile': profile, 'sources': [str(source) for source, _ in sources],
                'instructions': '\n\n'.join(text.rstrip() for _, text in sources) + '\n'}
    mcp_config = runpy.run_path(str(Path(__file__).with_name('diakonos-mcp.py')))
    mcp = mcp_config['selected_mcp'](config_root, key, profile)
    if mcp['sources']:
        document['mcp'] = mcp
    payload = json.dumps(document, ensure_ascii=False).encode('utf-8')
    revision = hashlib.sha256(payload).hexdigest()
    directory = enrollment(key).parent / 'instructions' / key
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as output:
        temporary = Path(output.name)
        try:
            output.write(payload)
            output.flush()
            os.fsync(output.fileno())
            os.replace(temporary, directory / revision)
        finally:
            temporary.unlink(missing_ok=True)
    return revision


def queue_device(key, channel):
    if channel not in ('dev', 'stable'):
        raise RuntimeError('Invalid project queue channel')
    state = Path(os.environ.get('DIAKONOS_STATE_HOME', Path.home() / '.local/state/diakonos'))
    source = state / 'events' / channel / key / 'pending'
    return dict(type='disk', source=str(source), path=f'/run/diakonos-events/{channel}/{key}/pending', shift='true')


def recover_queues(settings, key, data, record):
    channels = data.get('mount_queues', [])
    for channel in channels:
        name = f'events-{channel}'
        wanted = queue_device(key, channel)
        source = Path(wanted['source'])
        existing = record['devices'].get(name)
        if (existing is not None and existing != wanted) or source.resolve() != source or not source.is_dir():
            raise RuntimeError('Event queue device identity changed during start')
        if record['status'] == 'Running':
            # Systemd mounts tmpfs over /run during boot. Wait for that mount
            # before testing visibility and hot-plugging a hidden queue.
            probe = ('i=0; until mountpoint -q /run; do i=$((i+1)); '
                     '[ "$i" -lt 100 ] || exit 2; sleep .1; done; mountpoint -q "$1"')
            result = incus(settings, 'exec', data['instance'], '--', '/bin/sh', '-c',
                           probe, 'queue', wanted['path'], check=False)
            if result.returncode == 0 and existing:
                continue
            if result.returncode not in (0, 1, 32):
                raise RuntimeError('Guest /run did not settle during event queue attachment')
            if existing:
                incus(settings, 'config', 'device', 'remove', data['instance'], name)
                existing = None
        if not existing:
            fields = [f'{field}={value}' for field, value in wanted.items() if field != 'type']
            incus(settings, 'config', 'device', 'add', data['instance'], name, 'disk', *fields)
        if record['status'] == 'Running':
            incus(settings, 'exec', data['instance'], '--', 'mountpoint', '-q', wanted['path'])
    if channels:
        del data['mount_queues']
        save_enrollment(key, data)


def subscription():
    return runpy.run_path(str(Path(__file__).with_name('diakonos-login.py')))


def signer():
    return runpy.run_path(str(Path(__file__).with_name('diakonos-signer.py')))


def build_transport():
    return runpy.run_path(str(Path(__file__).with_name('diakonos-build-transport.py')))


def drain_builds(settings, path):
    worker = runpy.run_path(str(Path(__file__).with_name('diakonos-build-worker.py')))
    worker['drain'](settings, path)


def configure_build_transport(settings, key, record):
    transport = build_transport()
    wanted = transport['device'](key)
    name = 'build-transport'
    existing = record['devices'].get(name)
    expanded = record.get('expanded_devices') or record['devices']
    for device_name, device in expanded.items():
        target = Path(device.get('path', '/'))
        mount = Path(wanted['path'])
        if target != Path('/') and (target.is_relative_to(mount) or mount.is_relative_to(target)):
            if device_name != name or device != wanted or existing != wanted:
                raise RuntimeError('Unexpected build transport mount')
    if existing is not None and existing != wanted:
        raise RuntimeError('Build transport mount does not match this environment')
    transport['start'](key)
    if existing is not None and record['status'] == 'Running':
        socket = str(Path(wanted['path']) / 'build.sock')
        visible = incus(settings, 'exec', record['name'], '--', '/usr/bin/test', '-S', socket, check=False)
        if visible.returncode:
            # A recreated runtime directory leaves the old directory pinned in
            # the guest's bind mount even after the host listener returns.
            incus(settings, 'config', 'device', 'remove', record['name'], name)
            existing = None
    if existing is None:
        incus(settings, 'config', 'device', 'add', record['name'], name, 'disk',
              *(f'{field}={value}' for field, value in wanted.items() if field != 'type'))


def project_devices(path, key, home, record):
    """Validate the exact product-owned device definitions before reproducing them."""
    allowed = {
        'project': (path, str(path), False),
        'guest-home': (guest_storage(key), home, False),
        'git-bridge': (Path.home() / '.local/state/diakonos/environments/git-bridge' / f'dk-{key}',
                       '/mnt/diakonos-git', True),
    }
    for channel in ('dev', 'stable'):
        queue = queue_device(key, channel)
        allowed[f'events-{channel}'] = (Path(queue['source']), queue['path'], False)
    devices = dict(record['devices'])
    if 'build-transport' in devices:
        transport = build_transport()['device'](key)
        allowed['build-transport'] = (Path(transport['source']), transport['path'], True)
    login = subscription()
    approved = login['planned_devices'](path, base_of(record))
    for name in login['DEVICES'].values():
        if name in devices and devices.pop(name) != approved.get(name):
            raise RuntimeError('Unexpected subscription device during base switch')
    signing = signer()
    signing['validate_device'](path, devices.pop(signing['DEVICE'], None))
    if not {'project', 'guest-home'} <= devices.keys() or devices.keys() - allowed.keys():
        raise RuntimeError('Unsupported project devices; base switch requires migration')
    optional = {}
    for name, actual in devices.items():
        source, target, readonly = allowed[name]
        expected = dict(source=str(source), path=target, shift='true')
        if readonly:
            expected['readonly'] = 'true'
        if (actual != dict(expected, type='disk') or source != source.resolve()
                or not source.is_dir()):
            raise RuntimeError(f'Unsupported project device {name}; base switch requires migration')
        if name not in ('project', 'guest-home'):
            optional[name] = expected
    return optional


def sync_devices(settings, instance, existing, desired):
    for name in existing.keys() - desired.keys():
        incus(settings, 'config', 'device', 'remove', instance, name)
    for name in desired.keys() - existing.keys():
        fields = [f'{field}={value}' for field, value in desired[name].items()]
        incus(settings, 'config', 'device', 'add', instance, name, 'disk', *fields)


def switch_base(settings, path, key, data, current, explicit=False):
    image = selected_image(settings)
    target = image['fingerprint']
    if target == base_of(current) or (not explicit and target == data.get('hold')):
        return current
    # Save the held fingerprint first so a retry of Open uses the previous base
    # after an incompatible layout, failed preflight or interrupted prepare.
    data['hold'] = target
    save_enrollment(key, data)
    check_image(image)
    subscription()['planned_devices'](path, target)
    if not data.get('guest_home'):
        if explicit:
            raise RuntimeError('Legacy guest home is on the old root disk; base switch requires safe migration')
        return current
    home = data['guest_home']
    devices = project_devices(path, key, home, current)
    name = next(slot for slot in instance_names(key) if slot not in (data['instance'], data.get('previous')))
    remove_slot(settings, path, name, stage=True)
    prepare_base(settings, path, key, name, target, home)
    sync_devices(settings, name, {}, devices)
    candidate = owned(describe(settings, name), path)
    if base_of(candidate) != target or candidate['status'] != 'Stopped':
        raise RuntimeError('Candidate fingerprint or stopped state changed during preflight')
    obsolete = data.get('previous')
    data.update(previous=data['instance'], previous_base=base_of(current), instance=name, base=target, hold=None)
    save_enrollment(key, data)
    if obsolete:
        remove_slot(settings, path, obsolete)
    return candidate


def provision_builds(settings, instance):
    module = runpy.run_path(str(Path(__file__).with_name('diakonos-build-provision.py')))
    module['provision'](settings, instance)


def lifecycle(settings, project, action):
    path, key = project_key(project)
    with locked(path):
        data = enrolled(settings, path)
        if data is None:
            if action == 'ensure':
                return unmanaged(path)
            raise RuntimeError('This project has no managed environment; create it first')
        identity(path)
        if action != 'stop':
            check_project_mount(path)
        record = describe(settings, data['instance'])
        if record is None:
            if action in ('ensure', 'stop'):
                return dict(project=str(path), instance=data['instance'], state='missing')
            raise RuntimeError('Managed environment is missing')
        owned(record, path)
        if subscription()['recover_enrollment'](incus, settings, path, record):
            record = owned(describe(settings, data['instance']), path)
        state = record['status']
        if action != 'stop' and data.get('base') and data['base'] != base_of(record):
            raise RuntimeError('Selected instance fingerprint differs from enrollment')
        if state == 'Stopped' and data.get('mount_queues'):
            recover_queues(settings, key, data, record)
            record = owned(describe(settings, data['instance']), path)
        if action == 'stop':
            drain_builds(settings, path)
            if state != 'Stopped' and incus(settings, 'stop', data['instance'], '--timeout', '30', check=False).returncode:
                incus(settings, 'stop', data['instance'], '--force')
        elif state == 'Running' and action in ('start', 'ensure'):
            subscription()['mount_selected'](incus, settings, path, record)
            configure_build_transport(settings, key, record)
            recover_queues(settings, key, data, record)
        elif state != 'Stopped':
            raise RuntimeError('Stop the environment before changing its base')
        elif action == 'rollback':
            if not data.get('previous'):
                raise RuntimeError('No previous base is available')
            previous = describe(settings, data['previous'])
            if (not previous or owned(previous, path)['status'] != 'Stopped'
                    or base_of(previous) != data['previous_base']):
                raise RuntimeError('Previous base verification failed')
            subscription()['planned_devices'](path, base_of(previous))
            desired = project_devices(path, key, data['guest_home'], record)
            existing = project_devices(path, key, data['guest_home'], previous)
            sync_devices(settings, previous['name'], existing, desired)
            data.update(instance=data['previous'], previous=data['instance'],
                        base=base_of(previous), previous_base=base_of(record), hold=base_of(record))
            save_enrollment(key, data)
        else:
            record = switch_base(settings, path, key, data, record, explicit=action == 'update')
            if action != 'update':
                if data.get('guest_home'):
                    guest_storage(key)
                subscription()['mount_selected'](incus, settings, path, record)
                signer()['cold_start'](incus, settings, record, path)
                configure_git_bridge(settings, key, data['instance'], record)
                configure_build_transport(settings, key, record)
                revision = snapshot_instructions(key, data.get('profile', 'P'))
                for field, value in {**limits(settings), 'user.diakonos.instructions': revision}.items():
                    incus(settings, 'config', 'set', data['instance'], f'{field}={value}')
                queues = [ch for ch in ('dev', 'stable') if f'events-{ch}' in record['devices']]
                if queues:
                    data['mount_queues'] = queues
                    save_enrollment(key, data)
                incus(settings, 'start', data['instance'])
                try:
                    provision_builds(settings, data['instance'])
                except (OSError, RuntimeError, subprocess.SubprocessError):
                    incus(settings, 'stop', data['instance'], '--force')
                    raise
                if queues:
                    recover_queues(settings, key, data, owned(describe(settings, data['instance']), path))
    return status(settings, path)


def start(settings, project, only_existing=False):
    return lifecycle(settings, project, 'ensure' if only_existing else 'start')


def stop(settings, project):
    result = lifecycle(settings, project, 'stop')
    if result['state'] != 'unmanaged':
        build_transport()['stop'](project_key(project)[1])
    return result


def delete(settings, project):
    path, canonical = identity(project)
    key = canonical[3:]
    with locked(path):
        data = enrolled(settings, path)
        names = [data['instance']] if data else [canonical]
        if data and data.get('guest_home'):
            names += [name for name in instance_names(key) if name not in names]
        records = [describe(settings, name) for name in names]
        if any(record and owned(record, path)['status'] != 'Stopped' for record in records):
            raise RuntimeError('Stop the environment before deleting it')
        if data:
            drain_builds(settings, path)
        for name, record in zip(names, records):
            if record:
                incus(settings, 'delete', name)
        enrollment(key).unlink(missing_ok=True)
    if data:
        build_transport()['stop'](key)
    return status(settings, path)


# Resolve identity using the guest account database. Never use the host home.
GUEST_LOGIN = """
set -eu
entry=$(getent passwd "$(id -u)") || { echo 'No guest account for this UID' >&2; exit 1; }
USER=${entry%%:*}
fields=${entry%:*}
HOME=${fields##*:}
case "$HOME" in /*) ;; *) exit 1 ;; esac
test -d "$HOME" && test -w "$HOME" || { echo 'Guest home is not writable' >&2; exit 1; }
LOGNAME=$USER
export HOME USER LOGNAME
exec "$@"
"""


def event_bridge(settings, project, channel):
    if channel not in ('stable', 'dev') or enrolled(settings, project) is None:
        raise ValueError('An enrolled project and a valid channel are required')
    path, name = identity(project)
    key = name.removeprefix('dk-')
    state = Path(os.environ.get('DIAKONOS_STATE_HOME') or Path.home()/'.local/state/diakonos')
    queue = state/'events'/channel/key
    pending = queue/'pending'
    target = f'/run/diakonos-events/{channel}/{key}/pending'
    device = f'events-{channel}'
    expected = dict(type='disk', source=str(pending), path=target, shift='true')
    with locked(path):
        name = enrolled(settings, path)['instance']
        record = describe(settings, name)
        if record is None or record['status'] != 'Running':
            raise RuntimeError('Start the enrolled project before publishing events')
        owned(record, path)
        existing = record['devices'].get(device)
        if existing is not None and existing != expected:
            raise RuntimeError('Unexpected event mount on the managed environment')
        pending.mkdir(mode=0o700, parents=True, exist_ok=True)
        marker = queue/'guest-producer'
        with (queue/'writer.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if not marker.exists():
                if existing is not None:
                    raise RuntimeError('Missing host ownership record for an active event mount')
                # Initialize before sharing. After publication the host never writes into pending.
                prior = queue/'sequence'
                sequence = int(prior.read_text()) if prior.exists() else 0
                with (pending/'sequence').open('w') as seed:
                    seed.write(f'{sequence}\n')
                    seed.flush()
                    os.fsync(seed.fileno())
                marker.touch(mode=0o600)
                for directory in (pending, queue):
                    fd = os.open(directory, os.O_DIRECTORY)
                    try:
                        os.fsync(fd)
                    finally:
                        os.close(fd)
        if existing is None:
            incus(settings, 'config', 'device', 'add', name, device, 'disk',
                  f'source={pending}', f'path={target}', 'shift=true')
    return target


def guest_command(settings, project, directory, arguments):
    """Build a checked command to run as the desktop user inside an already running managed environment."""
    if not arguments:
        raise ValueError('A guest command is required')
    info = status(settings, project)
    if info['state'] != 'running':
        raise RuntimeError(f"Cannot run project command: environment is {info['state']}")
    root = Path(info['project'])
    cwd = (root / directory).resolve(strict=True)
    if not cwd.is_relative_to(root) or not cwd.is_dir():
        raise ValueError('Working directory must be inside the managed project')
    signing_env = signer()['git_environment'](root)
    flags = [part for key, value in signing_env.items() for part in ('--env', f'{key}={value}')]
    return [*settings['incus'], '--project', settings['project'], 'exec', info['instance'], *flags,
            '--user', str(os.getuid()), '--group', str(os.getgid()), '--cwd', str(cwd),
            '--', '/bin/sh', '-c', GUEST_LOGIN, 'diakonos', *arguments]


def execute(settings, project, directory, arguments):
    command = guest_command(settings, project, directory, arguments)
    os.execvp(command[0], command)


def import_repository(settings, project, instructions=None, history_root=None, mcp=None, profile=None):
    source, _ = identity(project)
    helper = Path(__file__).with_name('diakonos-import.py')
    command = [sys.executable, '-I', str(helper), str(source)]
    if history_root is not None:
        command.extend(['--restore-history-from', str(history_root)])
    copied = subprocess.check_output(command, text=True)
    result = json.loads(copied)
    try:
        if instructions is not None or mcp is not None:
            _, key = project_key(result['project'])
            directory = Path.home()/'.config/diakonos/projects'/key
            directory.mkdir(parents=True, mode=0o700)
            if instructions is not None:
                (directory/'instructions.md').write_text(instructions, encoding='utf-8')
            if mcp is not None:
                (directory/'mcp.json').write_text(json.dumps(mcp), encoding='utf-8')
        environment = create(settings, result['project'], profile)
    except (OSError, RuntimeError) as error:
        raise RuntimeError(f"Imported copy retained at {result['project']}; retry Create Environment there: {error}") from error
    return dict(result, state=environment['state'])


def snapshot(settings, project):
    path, key = project_key(project)
    store = Path.home()/'.local/share/diakonos/projects'
    if path.parent.parent != store or path.stat().st_ino != 256:
        raise RuntimeError('Snapshot requires an imported project volume')
    with locked(path):
        if status(settings, path)['state'] != 'stopped':
            raise RuntimeError('Save and close the project and stop its environment before taking a snapshot')
        drain_builds(settings, path)
        helper = Path(__file__).with_name('diakonos-import.py')
        data = enrolled(settings, path)
        output = subprocess.check_output([sys.executable, '-I', str(helper), str(path), '--snapshot',
                                          '--profile', data.get('profile', 'P')], text=True)
        return json.loads(output)


def restore(settings, snapshot_id):
    if len(snapshot_id) != 32 or any(c not in '0123456789abcdef' for c in snapshot_id):
        raise ValueError('Select a local Diakonos snapshot ID')
    catalog = Path.home()/'.local/share/diakonos/snapshots'
    entry = catalog / snapshot_id
    if entry.is_symlink() or not entry.is_dir():
        raise RuntimeError('Snapshot is missing')
    instructions = None
    history_root = None
    mcp = None
    profile = 'P'
    metadata = entry / 'settings.json'
    payload = entry
    if metadata.is_file():
        if metadata.is_symlink():
            raise RuntimeError('Invalid snapshot settings')
        document = json.loads(metadata.read_text(encoding='utf-8'))
        instructions = document['instructions']
        profile = document.get('profile', 'P')
        if profile not in ('P', 'Z'):
            raise RuntimeError('Invalid snapshot profile')
        if document.get('version') not in (1, 2) or not isinstance(instructions, (str, type(None))):
            raise RuntimeError('Unsupported snapshot settings')
        if document['version'] == 2:
            mcp = document.get('mcp')
            if mcp is not None:
                runpy.run_path(str(Path(__file__).with_name('diakonos-mcp.py')))['mcp_entries'](mcp)
            history_root = Path(document['project'])
            if not history_root.is_absolute() or history_root == Path('/') or '..' in history_root.parts:
                raise RuntimeError('Invalid snapshot project path')
        payload = entry / 'project'
        if payload.is_symlink() or not payload.is_dir():
            raise RuntimeError('Invalid snapshot payload')
    volumes = list(payload.iterdir())
    if len(volumes) != 1 or volumes[0].is_symlink() or not volumes[0].is_dir():
        raise RuntimeError('Invalid snapshot layout')
    volume = volumes[0]
    flag = subprocess.check_output(['btrfs', 'property', 'get', volume, 'ro'], text=True)
    if flag.strip() != 'ro=true':
        raise RuntimeError('Snapshot volume is not read-only')
    return import_repository(settings, volume, instructions, history_root, mcp, profile)


def configure_git_bridge(settings, key, instance, record):
    # The host publishes command-specific helpers and sockets. The guest can connect
    # to a socket, but cannot replace helper programs or edit host scratch files.
    scratch = enrollment(key).parent / 'git-bridge' / ('dk-' + key)
    scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
    device = {'type': 'disk', 'source': str(scratch), 'path': '/mnt/diakonos-git',
              'shift': 'true', 'readonly': 'true'}
    existing = (record.get('devices') or {}).get('git-bridge')
    if existing is None:
        incus(settings, 'config', 'device', 'add', instance, 'git-bridge', 'disk',
              *(f'{key}={value}' for key, value in device.items() if key != 'type'))
    elif any(existing.get(key) != value for key, value in device.items() if key != 'type'):
        raise RuntimeError('Git bridge mount does not match this environment')


def install_git_adapter(settings, project):
    if enrolled(settings, project) is None:
        raise RuntimeError('Git adapter requires a managed project')
    path, key = project_key(project)
    controller = Path(__file__).resolve()
    build_key = hashlib.sha256(os.fsencode(controller)).hexdigest()[:16]
    directory = enrollment(key).parent / 'git' / key / build_key
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    adapter = directory / 'git'
    helper = controller.with_name('diakonos-git.py')
    # Pass the installing IDE's two temp roots as literal arguments. Never read a
    # host temp file selected through guest-controlled configuration.
    roots = [os.environ.get('DIAKONOS_JAVA_TMP', tempfile.gettempdir()),
             os.environ.get('DIAKONOS_IDE_TMP', tempfile.gettempdir())]
    script = ('#!/bin/sh\nexec /usr/bin/python3 -I ' +
              shlex.join([str(helper), str(path), *roots]) + ' "$@"\n')
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as output:
        temporary = Path(output.name)
        try:
            output.write(script.encode())
            output.flush()
            os.fchmod(output.fileno(), 0o700)
            os.replace(temporary, adapter)
        finally:
            temporary.unlink(missing_ok=True)
    return {'adapter': str(adapter)}


def main():
    if sys.argv[1:2] in (['event-bridge'], ['publish-ready']):
        parser = argparse.ArgumentParser()
        parser.add_argument('project')
        parser.add_argument('channel', choices=['dev', 'stable'])
        publish = sys.argv[1] == 'publish-ready'
        if publish:
            parser.add_argument('agent', choices=['claude', 'codex'])
            parser.add_argument('commit')
            parser.add_argument('summary')
            parser.add_argument('scope', nargs='?', default='')
        args = parser.parse_args(sys.argv[2:])
        settings = config()
        target = event_bridge(settings, args.project, args.channel)
        if publish:
            _, key = project_key(args.project)
            with Path(__file__).with_name('diakonos-hook.sh').open('rb') as script:
                os.dup2(script.fileno(), 0)
            execute(settings, args.project, '.', ['/usr/bin/env', 'DIAKONOS_GUEST_PENDING='+target,
                    '/bin/sh', '-s', '--', key, args.agent, args.channel, 'READY', args.commit, args.summary, args.scope])
        print(target)
        return
    if sys.argv[1:2] == ['login']:
        parser = argparse.ArgumentParser(prog='diakonos-env login')
        parser.add_argument('project')
        parser.add_argument('provider', choices=('claude', 'codex'))
        args = parser.parse_args(sys.argv[2:])
        def cancel_login(signum, frame):
            raise KeyboardInterrupt()
        for sig in (signal.SIGHUP, signal.SIGTERM):
            signal.signal(sig, cancel_login)
        try:
            subscription()['enroll'](args.project, args.provider)
        except KeyboardInterrupt:
            sys.exit('Subscription sign-in canceled.')
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
            print(f'Subscription sign-in: {error}', file=sys.stderr, flush=True)
            code = 1
        else:
            code = 0
        if sys.stdin.isatty():
            try:
                input('Press Enter to finish.')
            except (EOFError, KeyboardInterrupt):
                pass
        if code:
            sys.exit(code)
        return
    if sys.argv[1:2] == ['exec']:
        parser = argparse.ArgumentParser(prog='diakonos-env exec')
        parser.add_argument('project')
        parser.add_argument('--cwd', default='.')
        # Delimit the guest argv so flags are never interpreted by this controller.
        if '--' not in sys.argv[2:]:
            parser.error('expected -- followed by a guest command')
        split = sys.argv.index('--', 2)
        args = parser.parse_args(sys.argv[2:split])
        execute(config(), args.project, args.cwd, sys.argv[split + 1:])
        return
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('command', choices=['create', 'ensure', 'start', 'stop', 'status', 'details', 'delete', 'update', 'rollback', 'git-adapter', 'instructions', 'import', 'snapshot', 'restore'])
    parser.add_argument('project')
    parser.add_argument('--yes', action='store_true', help='Confirm delete')
    parser.add_argument('--profile', choices=('P', 'Z'), help='Profile for a new environment enrollment')
    args = parser.parse_args()
    settings = config()
    if args.profile is not None and args.command not in ('create', 'import'):
        parser.error('--profile is only available for create or import')
    if args.command == 'create':
        print(json.dumps(create(settings, args.project, args.profile)))
        return
    if args.command == 'import':
        print(json.dumps(import_repository(settings, args.project, profile=args.profile)))
        return
    if args.command == 'delete' and not args.yes:
        parser.error('delete requires --yes')
    actions = {'details': lambda s, p: status(s, p, details=True), 'update': lambda s, p: lifecycle(s, p, 'update'), 'rollback': lambda s, p: lifecycle(s, p, 'rollback'), 'snapshot': snapshot, 'restore': restore, 'instructions': effective_instructions, 'git-adapter': install_git_adapter, 'start': start, 'stop': stop, 'status': status, 'delete': delete,
               'ensure': lambda s, p: start(s, p, only_existing=True)}
    print(json.dumps(actions[args.command](settings, args.project)))


if __name__ == '__main__':
    try:
        main()
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        raise SystemExit(f'Diakonos environment: {error}')
