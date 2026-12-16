#!/usr/bin/env python3
"""Build or verify a private, opt-in Diakonos development image in the local Incus project.

    python3 scripts/provision-dev-base.py build --alias diakonos-dev-base-m5-v2
    python3 scripts/provision-dev-base.py verify --alias diakonos-dev-base-m5-v2

Set environment.json's image field to the fingerprint printed by the build to select it.
Each release uses a fresh alias. Requires the locked stock Ubuntu image, Ubuntu packages at
their locked versions, and the existing Diakonos-owned native toolchain on the build host.
"""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import uuid

ROOT = Path(__file__).resolve().parents[1]
PINS = json.loads((ROOT / 'src/runtime/toolchain.json').read_text())
LOCK = json.loads((ROOT / 'scripts/dev-base.lock.json').read_text())
GUEST_TOOLS = '/opt/diakonos/agents'
PREFIX = ['sudo', '-n', 'incus', '--force-local', '--project', 'diakonos-m5']


def incus(*args, input_text=None):
    result = subprocess.run([*PREFIX, *args], input=input_text, text=True, stdout=subprocess.PIPE,
                            stdin=subprocess.DEVNULL if input_text is None else None, check=True, timeout=900)
    return result.stdout


def guest(name, *args, input_text=None):
    return incus('exec', name, '--mode', 'non-interactive', '--', *args, input_text=input_text)


def find_image(alias):
    records = json.loads(incus('image', 'list', alias, '--format', 'json'))
    return next((r for r in records if any(a['name'] == alias for a in r['aliases'])), None)


@contextmanager
def instance(image):
    name = 'dk-dev-image-' + uuid.uuid4().hex
    incus('init', image, name, '-c', 'security.idmap.isolated=true', '-c', 'boot.autostart=false',
          '-c', 'limits.cpu=2', '-c', 'limits.memory=2GiB', '-c', 'limits.memory.swap=false')
    try:
        record, = json.loads(incus('list', f'^{name}$', '--format', 'json'))
        devices = record['expanded_devices']
        config = record['expanded_config']
        if (config.get('security.privileged', 'false') != 'false' or any(k.startswith('raw.') for k in config)
                or any(not (d.get('type') == 'nic' and d.get('network')
                            or d.get('type') == 'disk' and d.get('path') == '/' and d.get('pool') and not d.get('source'))
                       for d in devices.values())):
            raise ValueError('Builder requires a managed NIC and pool root disk without host mounts')
        incus('start', name)
        yield name
    finally:
        incus('delete', name, '--force')


def verify(name):
    packages = guest(name, 'dpkg-query', '-W', '-f=${binary:Package}\\t${Version}\\n')
    lines = sorted(packages.splitlines(), key=lambda line: line.split('\t')[0])
    actual = hashlib.sha256(('\n'.join(lines) + '\n').encode()).hexdigest()
    if actual != LOCK['package_inventory_sha256']:
        raise ValueError('Guest OS package inventory differs from the locked development base')
    checks = ''.join(f'{digest}  {GUEST_TOOLS}/{path}\n' for path, digest in LOCK['files'].items())
    guest(name, 'sha256sum', '--quiet', '-c', '-', input_text=checks)
    account = guest(name, 'getent', 'passwd', str(os.getuid())).strip().split(':')
    if (len(account) != 7 or account[2:4] != [str(os.getuid()), str(os.getgid())]
            or not re.fullmatch(r'/home/[a-zA-Z0-9_-]+', account[5])):
        raise ValueError('Guest developer identity does not match the desktop account')
    # Native version probes may initialize tiny caches. Use a disposable guest
    # home, run as the actual developer UID and remove it before image publication.
    home = guest(name, 'mktemp', '-d', '/home/.diakonos-verify-XXXXXXXX').strip()
    if not re.fullmatch(r'/home/\.diakonos-verify-[a-zA-Z0-9]+', home):
        raise ValueError('Unexpected guest verification directory')
    versions = {}
    try:
        guest(name, 'chown', f'{os.getuid()}:{os.getgid()}', home)
        probe = ['exec', name, '--mode', 'non-interactive', '--user', str(os.getuid()),
                 '--group', str(os.getgid()), '--cwd', home, '--', 'env', '-i',
                 f'HOME={home}', 'PATH=/usr/bin:/bin']
        for agent in ('claude', 'codex'):
            output = incus(*probe, f'{GUEST_TOOLS}/bin/{agent}', '--version').strip()
            if not re.search(r'(?<![\d.])' + re.escape(PINS[agent]) + r'(?![\d.])', output):
                raise ValueError(f'Unexpected {agent} version: {output}')
            versions[agent] = output
        incus(*probe, 'python3', '-I', '-c',
              'import json, os, pathlib, sys; root = pathlib.Path(sys.argv[1]); '
              'inventory = json.loads((root / "codex-package-files.json").read_text()); '
              'sys.exit(any(not os.access(root / item["path"], os.R_OK | '
              '(os.X_OK if item["executable"] else 0)) for item in inventory))', GUEST_TOOLS)
        incus(*probe, 'sh', '-ec', 'for cmd in git python3 ssh-keygen dtach systemctl loginctl; '
              'do command -v "$cmd" >/dev/null; done')
    finally:
        guest(name, 'rm', '-rf', '--', home)
    return versions


def install(name):
    guest(name, 'apt-get', '-o', 'Acquire::Retries=2', 'update', '-qq')
    packages = [f'{p}={v}' for p, v in LOCK['packages'].items()]
    guest(name, 'env', 'DEBIAN_FRONTEND=noninteractive', 'apt-get', 'install', '-y', '-qq',
          '--no-install-recommends', *packages)
    guest(name, 'apt-get', 'clean')
    source = Path.home() / '.local/lib/diakonos/agents' / PINS['directory']
    for path, expected in LOCK['files'].items():
        file = source / path
        if file.resolve(strict=True) != file or not file.is_file():
            raise ValueError(f'Unexpected toolchain file type: {path}')
        with file.open('rb') as handle:
            if hashlib.file_digest(handle, 'sha256').hexdigest() != expected:
                raise ValueError(f'Owned toolchain checksum mismatch: {path}')
        mode = '0755' if os.access(file, os.X_OK) else '0644'
        incus('file', 'push', '--create-dirs', '--uid', '0', '--gid', '0', '--mode', mode,
              str(file), f'{name}{GUEST_TOOLS}/{path}')
    # file push sets --mode on newly created directories too; ensure each parent is traversable.
    guest(name, 'find', GUEST_TOOLS, '-type', 'd', '-exec', 'chmod', '0755', '{}', '+')


def verify_published(image):
    records = json.loads(incus('image', 'list', image, '--format', 'json'))
    record = next((r for r in records if r['fingerprint'] == image), None)
    if (not record or record.get('public') or record['properties'].get('user.diakonos.state-schema') != '1'
            or record['properties'].get('user.diakonos.ubuntu') != LOCK['ubuntu']):
        raise ValueError('Expected a private image from the locked development base recipe')
    with instance(image) as name:
        return verify(name)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('action', choices=['build', 'verify'])
    parser.add_argument('--alias', required=True, help='Fresh, versioned alias starting with diakonos-dev-base-')
    parser.add_argument('--from-staged', metavar='FINGERPRINT',
                        help='Resume a build after publication, rechecking the exact staged image')
    args = parser.parse_args()
    if args.from_staged and (args.action != 'build' or not re.fullmatch('[0-9a-f]{64}', args.from_staged)):
        parser.error('--from-staged requires build and a full lowercase fingerprint')
    if not re.fullmatch(r'diakonos-dev-base-[a-z0-9][a-z0-9-]{0,45}', args.alias):
        parser.error('Expected a versioned diakonos-dev-base- alias')
    existing = find_image(args.alias)
    if args.action == 'verify':
        if not existing:
            parser.error('Development image alias is missing')
        image = existing['fingerprint']
        versions = verify_published(image)
        print(json.dumps(dict(alias=args.alias, image=image, tools=versions)))
        return
    if existing:
        parser.error('Alias already exists; choose a fresh versioned alias')
    image = args.from_staged
    if image is None:
        staging = 'dk-dev-staging-' + uuid.uuid4().hex
        with instance(LOCK['ubuntu']) as name:
            install(name)
            verify(name)
            incus('stop', name)
            incus('file', 'push', '--mode', '0444', '-', f'{name}/etc/machine-id', input_text='')
            incus('publish', name, '--alias', staging, 'os=Ubuntu', 'user.diakonos.state-schema=1',
                  'user.diakonos.ubuntu=' + LOCK['ubuntu'])
        image = find_image(staging)['fingerprint']
        incus('image', 'alias', 'delete', staging)
    try:
        versions = verify_published(image)
        incus('image', 'alias', 'create', args.alias, image)
    except (OSError, ValueError, subprocess.SubprocessError):
        print(f'Staged private image retained. Retry build --alias {args.alias} --from-staged {image}', file=sys.stderr)
        raise
    print(json.dumps(dict(alias=args.alias, image=image, tools=versions)))


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f'Diakonos dev base: {error}')
