"""Optional subscription-store adapter. This module does not create a selection or migrate a login.

The activation record is a 0600 projects/<canonical project path SHA-256, first 16 hex>.json with
{"layout": "subscription-files-v1", "project": "<canonical project directory>"}. It lives beneath
the host account's .local/state/diakonos/subscription-login/v1. Under that same root, stores/codex
contains auth.json and its sibling lock; stores/claude contains store/ and its sibling store.lock.
Keep the directories 0700 and the credential files 0600. The legacy marker selects both providers.
Add a one-element "providers" list to select only Codex or Claude. Only selected store directories enter the guest.
Both harnesses run as the same guest UID and can read any mounted store. Provider selection governs
which host stores enter the project and how the native clients are configured. Provisioning, activation and retirement are external, stopped-environment operations.

A separately coordinated activation must quiesce all participating refreshers, verify each host launcher,
move each authoritative credential once, preserve both clients' locking protocols and establish rollback.
The host Codex auth file must resolve into the canonical Codex directory. Host Claude must select the
canonical Claude store while keeping its normal config directory. Only trusted projects may share these
writable credential parents. On rollback, stop every participant, detach the devices, remove the
selection, move the latest authoritative records back once and undo the launcher overrides and guest
auth link. Preserve private guest histories. Validate native refresh under contention after activation.
A selected project can use or invalidate the shared subscription. No access
to host histories is required. The reviewed versions use undocumented storage details. Offline tests do
not verify provider refresh, native tool use, host keychain compatibility, or subsequent client versions.
"""
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import pwd
import stat
import shutil
import subprocess
import tempfile

IMAGE = '66dc89452c748b48765190f5cfd4179693c1b18f0f2b00218de1d4310f97daa1'
# These exact versions are both the minimum and maximum reviewed by this adapter.
# SHA-256 of the two binary files in the fingerprinted, product-owned base image.
CLIENTS = {
    'claude': ('2.1.322 (Claude Code)', 'bfb3703ad5380242328459bc62ada4bde8ae7ba57c6e1eeadb9c00e08874c478'),
    'codex': ('codex-cli 0.167.0', 'cdcb45aaa01d0f14e298985e09465aebccd47f64ecd298aea44814af7b62bbda'),
}
TARGET = Path('/mnt/diakonos-subscription')
DEVICES = {'codex': 'subscription-codex', 'claude': 'subscription-claude'}


def home():
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def state():
    # The managed-project controller already excludes this entire state hierarchy from project disks.
    return home() / '.local/state/diakonos/subscription-login/v1'


def private_dir(path):
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or
            stat.S_IMODE(info.st_mode) != 0o700 or path != path.resolve(strict=True)):
        raise ValueError('Expected a private owned subscription directory')


def private_file(path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or
            info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600):
        raise ValueError('Expected a private single-link subscription file')


def selection(project):
    root = state()
    path = Path(project).resolve(strict=True)
    key = hashlib.sha256(os.fsencode(path)).hexdigest()[:16]
    marker = root / 'projects' / (key + '.json')
    if not os.path.lexists(marker):
        return False
    for directory in (root, marker.parent):
        private_dir(directory)
    private_file(marker)
    if path.is_relative_to(root) or root.is_relative_to(path):
        raise ValueError('Managed project overlaps subscription state')
    # This marker is the only activation input. Its schema has no source-path field.
    record = json.loads(marker.read_bytes())
    legacy = {'layout': 'subscription-files-v1', 'project': str(path)}
    for provider in DEVICES:
        if record == dict(legacy, providers=[provider]):
            return [provider]
    if record != legacy:
        raise ValueError('Unsupported subscription selection or project mismatch')
    return True


def providers(selected):
    # Boolean values are also present in already rendered legacy guest launch records.
    if selected is True:
        return tuple(DEVICES)
    if selected is False:
        return ()
    for provider in DEVICES:
        if selected == [provider]:
            return (provider,)
    raise ValueError('Unsupported subscription providers')


def store_layout(root, client):
    store = root / client
    layout = ((store, 'auth.json', {'auth.json.lock'}),) if client == 'codex' else (
        (store, 'store', {'store.lock'}),
        (store/'store', '.credentials.json', {'.oauth_refresh.lock', '.oauth_refresh.lock.owner'}),
    )
    for directory, required, locks in layout:
        private_dir(directory)
        entries = {p.name for p in directory.iterdir()}
        if required not in entries or entries - {required} - locks:
            raise ValueError('Unreviewed subscription store layout; retry with quiescent stores')
        if required != 'store':
            private_file(directory / required)
        for lock in entries & locks:
            item = directory / lock
            info = item.lstat()
            # Native locking can use an empty mkdir lock. Its contents are never followed.
            if stat.S_ISDIR(info.st_mode):
                if (lock not in ('store.lock', '.oauth_refresh.lock') or info.st_uid != os.getuid() or
                        info.st_mode & 0o022 or any(item.iterdir())):
                    raise ValueError('Unreviewed subscription lock directory')
            elif (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or
                  info.st_nlink != 1 or info.st_mode & 0o022):
                raise ValueError('Unreviewed subscription lock file')


def planned_devices(project, fingerprint):
    """Call under the environment lock for every candidate, including rollback, before attaching a store."""
    selected = providers(selection(project))
    if not selected:
        return {}
    if fingerprint not in (IMAGE, 'dc65acfc389e984d4f71330911e5cb9fd64dc7bbf9c2e1141760db73d40815de'):
        raise ValueError('Unreviewed base for subscription access')
    root = state() / 'stores'
    private_dir(root)
    entries = {p.name for p in root.iterdir()}
    if not set(selected) <= entries <= DEVICES.keys():
        raise ValueError('Unreviewed subscription store parents')
    for client in selected:
        store_layout(root, client)
    return {DEVICES[client]: {'type': 'disk', 'source': str(root/client), 'path': str(TARGET/client), 'shift': 'true'}
            for client in selected}


def mount_selected(incus, settings, project, record):
    if record['config'].get('user.diakonos.project') != str(Path(project).resolve(strict=True)):
        raise ValueError('Subscription mount project mismatch')
    wanted = planned_devices(project, record['config'].get('volatile.base_image'))
    existing = record['devices']
    for name, device in record.get('expanded_devices', existing).items():
        target = Path(device.get('path', '.'))
        overlaps = target.is_relative_to(TARGET) or (target != Path('/') and target in TARGET.parents)
        if overlaps and (name not in existing or device != wanted.get(name)):
            raise ValueError('Unexpected subscription mount target')
    for name in DEVICES.values():
        if name in existing and existing[name] != wanted.get(name):
            raise ValueError('Unexpected subscription device; retire it while stopped')
    missing = wanted.keys() - existing.keys()
    if missing and record['status'] != 'Stopped':
        raise ValueError('Subscription attachment requires a stopped environment')
    for name in sorted(missing):
        options = [f'{key}={value}' for key, value in wanted[name].items() if key != 'type']
        incus(settings, 'config', 'device', 'add', record['name'], name, 'disk', *options)


def check_client(binary, version, digest, owner):
    info = binary.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != owner or info.st_mode & 0o022 or
            binary.resolve(strict=True) != binary):
        raise ValueError('Invalid guest subscription client')
    with binary.open('rb') as incoming:
        # Python 3.10 guest images need the streaming form rather than hashlib.file_digest.
        actual = hashlib.sha256()
        for block in iter(lambda: incoming.read(1024 * 1024), b''):
            actual.update(block)
    if actual.hexdigest() != digest:
        raise ValueError(f'Unreviewed guest subscription binary: {binary.name}')
    with tempfile.TemporaryDirectory() as empty:
        result = subprocess.run([binary, '--version'], check=True, capture_output=True, text=True,
                                cwd=empty, env={'HOME': empty, 'PATH': '/usr/bin:/bin'},
                                stdin=subprocess.DEVNULL, timeout=20)
    if result.stdout.strip() != version:
        raise ValueError(f'Unreviewed guest subscription client version: {binary.name}')


def mounted_targets():
    return {line.split()[4] for line in Path('/proc/self/mountinfo').read_text().splitlines()}


def guest_container():
    return Path('/run/systemd/container').read_text().strip() == 'lxc'


def guest_environment(selected, agent):
    """Validate the complete mount selection, then configure only the launching guest client."""
    if agent not in DEVICES:
        raise ValueError('Unknown guest subscription client')
    clients = providers(selected)
    mounted = mounted_targets() & {str(TARGET/name) for name in DEVICES}
    expected = {str(TARGET/name) for name in clients}
    if mounted != expected or (clients and not guest_container()):
        raise ValueError('Subscription selection and guest mounts disagree')
    if not clients:
        return {}

    native = home() / ('.' + agent)
    if agent not in clients:
        # A non-participating client keeps its own configuration without credentials.
        native.mkdir(mode=0o700, exist_ok=True)
        info = native.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022
                or native.resolve(strict=True) != native):
            raise ValueError(f'Unsafe unselected guest {agent} home')
        credential = 'auth.json' if agent == 'codex' else '.credentials.json'
        if os.path.lexists(native / credential):
            raise ValueError(f'Unselected guest {agent} home already contains credentials')
        return {}

    for client in clients:
        version, digest = CLIENTS[client]
        check_client(Path('/opt/diakonos/agents/bin') / client, version, digest, 0)
        store_layout(TARGET, client)
    native.mkdir(mode=0o700, exist_ok=True)
    if native.resolve(strict=True) != native:
        raise ValueError('Expected a private owned guest configuration directory')
    fd = os.open(native, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        mode = stat.S_IMODE(info.st_mode)
        if info.st_uid != os.getuid() or mode & 0o022:
            raise ValueError('Expected a private owned guest configuration directory')
        # Older managed launches created this parent with the process umask.
        if mode in (0o750, 0o755):
            os.fchmod(fd, 0o700)
    finally:
        os.close(fd)
    private_dir(native)
    if agent == 'claude':
        if os.path.lexists(native/'.credentials.json'):
            raise ValueError('Guest Claude home already contains credentials')
        return {'CLAUDE_CONFIG_DIR': str(native), 'CLAUDE_SECURESTORAGE_CONFIG_DIR': str(TARGET/'claude/store')}
    link = native/'auth.json'
    target = TARGET/'codex/auth.json'
    try:
        link.symlink_to(target)
    except FileExistsError:
        if not link.is_symlink() or link.readlink() != target:
            raise ValueError('Guest Codex home already contains another login')
    return {'CODEX_HOME': str(native)}


def native_enrollment(client):
    """Run only inside the fixture, against an empty mounted provider store."""
    if not guest_container() or str(TARGET/client) not in mounted_targets():
        raise ValueError('Expected the mounted guest subscription store')
    binary = Path('/opt/diakonos/agents/bin') / client
    check_client(binary, *CLIENTS[client], 0)
    with ExitStack() as cleanup:
        private_home = cleanup.enter_context(tempfile.TemporaryDirectory(prefix='diakonos-login-'))
        native = Path(private_home) / ('.' + client)
        env = {'PATH': '/usr/bin:/bin', 'HOME': private_home, 'TERM': os.environ.get('TERM', 'xterm')}
        if client == 'codex':
            # Login writes into a real private directory. Move its single authoritative
            # auth file on the same filesystem before discarding login-time CLI state.
            native = Path(cleanup.enter_context(tempfile.TemporaryDirectory(dir=TARGET/client)))
            (native/'config.toml').write_text('cli_auth_credentials_store = "file"\n')
            env['CODEX_HOME'] = str(native)
            args = ['-c', 'forced_login_method="chatgpt"', '-c', 'cli_auth_credentials_store="file"',
                    'login', '--device-auth']
        else:
            native.mkdir(mode=0o700)
            env.update(CLAUDE_CONFIG_DIR=str(native), CLAUDE_SECURESTORAGE_CONFIG_DIR=str(TARGET/client/'store'))
            args = ['auth', 'login', '--claudeai']
        subprocess.run([binary, *args], cwd=private_home, env=env, check=True)
        if client == 'codex':
            private_file(native/'auth.json')
            (native/'auth.json').rename(TARGET/client/'auth.json')
    store_layout(TARGET, client)


def login_unit(key, client):
    return f'diakonos-login-{key}-{client}.service'


def recover_enrollment(incus, settings, project, record):
    """Called under the project lock. Touch only reservations owned by this exact instance."""
    root = state()
    key = hashlib.sha256(os.fsencode(project)).hexdigest()[:16]
    # The provider journal reserves its store across projects. Clear it last,
    # so another project's enroll cannot claim this store during recovery.
    changed = False
    for client, device in DEVICES.items():
        journal = root/'projects'/f'{key}-{client}.pending'
        if not os.path.lexists(journal):
            continue
        private_file(journal)
        saved = json.loads(journal.read_text())
        if saved != {'project': str(project), 'instance': record['name'], 'provider': client}:
            raise RuntimeError('Pending sign-in belongs to another instance')
        if client in providers(selection(project)):
            journal.unlink()
            continue
        store = root/'stores'/client
        existing = record['devices'].get(device)
        if existing is not None:
            if existing != dict(type='disk', source=str(store), path=str(TARGET/client), shift='true'):
                raise RuntimeError('Pending sign-in mount has changed')
            if record['status'] == 'Running':
                # Stop the whole transient guest unit before detaching its store.
                unit = login_unit(key, client)
                incus(settings, 'exec', record['name'], '--', 'sh', '-ec',
                      'if systemctl list-units --all --plain --no-legend "$1" | grep -q .; then systemctl stop "$1"; fi',
                      'diakonos', unit)
            incus(settings, 'config', 'device', 'remove', record['name'], device)
            changed = True
        if record['status'] == 'Running':
            # A late native write outside the detached mount requires inspection.
            # Report existence only. Never read or unlink an unexpected credential.
            incus(settings, 'exec', record['name'], '--', '/usr/bin/python3', '-I', '-c',
                  'import os, sys; p = sys.argv[1]; '
                  'sys.exit("Unexpected data at the detached sign-in mountpoint") '
                  'if os.path.lexists(p) and (os.path.islink(p) or not os.path.isdir(p) '
                  'or bool(os.listdir(p))) else None', str(TARGET/client))
        if store.exists():
            private_dir(store)
            shutil.rmtree(store)
        journal.unlink()
    return changed


def enroll(project, client):
    """Enroll one new subscription through its native guest CLI, then publish the project marker."""
    import runpy
    controller = runpy.run_path(str(Path(__file__).with_name('diakonos-env.py')))
    settings = controller['config']()
    path, key = controller['project_key'](project)
    catalog = home()/'.local/share/diakonos/projects'
    if not path.is_relative_to(catalog):
        raise ValueError('Enrollment requires an imported project')
    root = state()
    with controller['locked'](path, sign_in=True), controller['locked'](root, sign_in=True):
        controller['check_project_mount'](path)
        info = controller['status'](settings, path)
        if info['state'] != 'running' or info['base'] not in (IMAGE, 'dc65acfc389e984d4f71330911e5cb9fd64dc7bbf9c2e1141760db73d40815de'):
            raise ValueError('Start the managed guest on a reviewed base before enrollment')
        instance = info['instance']
        record = controller['describe'](settings, instance)
        controller['owned'](record, path)
        if recover_enrollment(controller['incus'], settings, path, record):
            record = controller['owned'](controller['describe'](settings, instance), path)
        selected = providers(selection(path))
        mount_selected(controller['incus'], settings, path, record)
        title = 'Codex' if client == 'codex' else 'Claude'
        if client in selected:
            print(f'{title} subscription is already connected to {path.name}.')
            return
        instruction = ('Open the device page and enter the one-time code shown below.'
                       if client == 'codex' else
                       'Open the link below, authorize Claude and paste the returned code here.')
        print(f'Connect {title} to {path.name}\n{instruction}\nPress Ctrl+C to cancel.\n', flush=True)
        for directory in (root, root/'projects', root/'stores'):
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            private_dir(directory)
        # Reserve exclusively. Never replace an existing authoritative login.
        store = root/'stores'/client
        if os.path.lexists(store) or any((root/'projects').glob(f'*-{client}.pending')):
            raise ValueError(f'{title} already has a store or a sign-in in progress. Keep using the enrolled project.')
        for provider in DEVICES:
            for channel in ('dev', 'stable'):
                unit = f'diakonos-agent-{channel}-{key}-{provider}.service'
                if subprocess.run(['systemctl', '--user', 'is-active', '--quiet', unit]).returncode == 0:
                    raise ValueError('Stop the project agents before connecting another subscription.')
        journal = root/'projects'/f'{key}-{client}.pending'
        with tempfile.NamedTemporaryFile(mode='w', dir=journal.parent, delete=False) as tmp:
            json.dump({'project':str(path), 'instance':instance, 'provider':client}, tmp)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp.name, journal)
        device = DEVICES[client]
        published = False
        try:
            store.mkdir(mode=0o700)
            if client == 'claude':
                (store/'store').mkdir(mode=0o700)
            controller['incus'](settings, 'config', 'device', 'add', instance, device, 'disk',
                                f'source={store}', f'path={TARGET/client}', 'shift=true')
            # Only product source crosses this boundary. Native login owns the terminal.
            code = Path(__file__).read_text() + '\nnative_enrollment(' + repr(client) + ')'
            command = [*settings['incus'], '--project', settings['project'], 'exec', instance, '--',
                       'systemd-run', '--quiet', '--wait', '--collect', '--pty', '--unit=' + login_unit(key, client),
                       '--uid=' + str(os.getuid()), '--gid=' + str(os.getgid()),
                       '--property=UMask=0077', '--working-directory=/tmp',
                       '/usr/bin/python3', '-I', '-c', code]
            result = subprocess.run(command)
            if result.returncode:
                raise RuntimeError(f'{client} guest enrollment failed (exit {result.returncode}); see the native error above')
            store_layout(root/'stores', client)
            marker = {'layout': 'subscription-files-v1', 'project': str(path)}
            if not selected:
                marker['providers'] = [client]
            with tempfile.NamedTemporaryFile(mode='w', dir=root/'projects', delete=False) as tmp:
                json.dump(marker, tmp)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp.name, root/'projects'/(key + '.json'))
            published = True
            print(f'{title} subscription connected to {path.name}.', flush=True)
        finally:
            if published:
                journal.unlink()
            else:
                record = controller['owned'](controller['describe'](settings, instance), path)
                recover_enrollment(controller['incus'], settings, path, record)
