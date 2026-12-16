#!/usr/bin/python3 -I
"""Opt in one managed project to a dedicated OpenSSH agent.

`serve PROJECT` runs /usr/bin/ssh-agent in the foreground on a fixed project
socket. `socket PROJECT` prints that path for explicitly loading a key into
this separate agent. `enroll PROJECT "ssh-ed25519 AAAA..."` compares the
public key with its entire inventory. Stop the guest and terminate this agent
before using `disable PROJECT` or enrolling a replacement.

A participating guest can request signatures in other namespaces and manage
identities in this dedicated agent. Enroll only a trusted project. The normal
desktop SSH_AUTH_SOCK and user SSH/Git configuration are never consulted.
"""
import argparse
import base64
import binascii
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import uuid

DEVICE = 'diakonos-project-signer'
GUEST = '/var/lib/diakonos-project-signer.sock'


def root():
    return Path(pwd.getpwuid(os.getuid()).pw_dir) / '.local/state/diakonos/signers'


def directory(project):
    project = Path(project).resolve(strict=True)
    key = hashlib.sha256(os.fsencode(project)).hexdigest()[:16]
    return root() / key


def private(path):
    if path.resolve(strict=True) != path:
        raise ValueError('Signer path contains a symlink')
    st = path.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o700:
        raise ValueError('Signer directory must be private and owned by the desktop user')


def prepare(project):
    parent = root()
    parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    private(parent)
    folder = directory(project)
    folder.mkdir(mode=0o700, exist_ok=True)
    private(folder)
    return folder


def public_key(line):
    fields = line.strip().split()
    if len(fields) < 2 or len(line) > 16384 or '\n' in line.strip():
        raise ValueError('Expected one OpenSSH public key')
    try:
        blob = base64.b64decode(fields[1], validate=True)
    except binascii.Error as exc:
        raise ValueError('Malformed SSH public key') from exc
    kind = fields[0].encode('ascii')
    if not blob.startswith(struct.pack('!I', len(kind)) + kind) or not kind.startswith((b'ssh-', b'ecdsa-', b'sk-')):
        raise ValueError('Malformed SSH public key')
    return ' '.join(fields[:2])


def validate_agent(endpoint, original, expected):
    uid = os.getuid()
    st = endpoint.lstat()
    if not stat.S_ISSOCK(st.st_mode) or st.st_uid != uid or stat.S_IMODE(st.st_mode) & 0o077:
        raise ValueError('Expected a dedicated private Unix agent socket')
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(3)
        connection.connect(str(endpoint))
        pid, peer_uid, _ = struct.unpack('3i', connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if peer_uid != uid or pid <= 0:
            raise ValueError('Incorrect signer process owner')
        argv = Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0')
        if argv != [b'/usr/bin/ssh-agent', b'-D', b'-a', os.fsencode(original), b'']:
            raise ValueError('Socket is not held by the dedicated project ssh-agent')
    result = subprocess.run(['/usr/bin/ssh-add', '-L'], env={'SSH_AUTH_SOCK': str(endpoint), 'PATH': '/usr/bin:/bin'},
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5)
    if result.returncode or [public_key(line) for line in result.stdout.splitlines()] != [expected]:
        raise ValueError('Dedicated project agent must contain exactly the enrolled public key')


@contextmanager
def edit_selection(folder):
    with (folder / 'selection.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def enroll(project, key):
    folder = prepare(project)
    key = public_key(key)
    live = folder / 'agent.sock'
    pin = uuid.uuid4().hex
    pinned = folder / (pin + '.sock')
    with edit_selection(folder):
        entry = folder / 'selection.json'
        if entry.exists():
            raise ValueError('Disable the previous project signer before enrolling another')
        # Incus connects to this exact socket inode, even after the original
        # pathname has been removed and another agent has bound a new listener.
        os.link(live, pinned, follow_symlinks=False)
        try:
            validate_agent(pinned, live, key)
            record = {'project': str(Path(project).resolve(strict=True)), 'public': key, 'pin': pin}
            with tempfile.NamedTemporaryFile('w', dir=folder, delete=False) as out:
                temporary = Path(out.name)
                try:
                    json.dump(record, out)
                    out.flush()
                    os.replace(temporary, entry)
                finally:
                    temporary.unlink(missing_ok=True)
        except BaseException:
            pinned.unlink()
            raise


def selected(project):
    folder = directory(project)
    entry = folder / 'selection.json'
    if not entry.exists():
        return None
    private(root())
    private(folder)
    st = entry.lstat()
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o022:
        raise ValueError('Unsafe signer enrollment')
    data = json.loads(entry.read_text())
    if data['project'] != str(Path(project).resolve(strict=True)):
        raise ValueError('Signer belongs to another project')
    if not re.fullmatch('[0-9a-f]{32}', data['pin']):
        raise ValueError('Invalid dedicated signer pin')
    return public_key(data['public']), data['pin']


def device(project, pin):
    return dict(type='proxy', listen='unix:' + GUEST, connect='unix:' + str(directory(project) / (pin + '.sock')),
                bind='container', uid=str(os.getuid()), gid=str(os.getgid()), mode='0600')


def validate_device(project, active):
    if active is not None:
        pin = Path(active.get('connect', '')).stem
        if not re.fullmatch('[0-9a-f]{32}', pin) or active != device(project, pin):
            raise ValueError('Unexpected project signer device')


def cold_start(incus, settings, record, project):
    if record['status'] != 'Stopped' or record['config'].get('user.diakonos.project') != str(Path(project).resolve(strict=True)):
        raise ValueError('Signer requires the owned stopped project instance')
    active = record['devices'].get(DEVICE)
    selection = selected(project)
    validate_device(project, active)
    if selection is None:
        if active is not None:
            incus(settings, 'config', 'device', 'remove', record['name'], DEVICE)
        return
    key, pin = selection
    expected = device(project, pin)
    folder = directory(project)
    validate_agent(folder / (pin + '.sock'), folder / 'agent.sock', key)
    if active != expected:
        if active is not None:
            incus(settings, 'config', 'device', 'remove', record['name'], DEVICE)
        incus(settings, 'config', 'device', 'add', record['name'], DEVICE, 'proxy',
              *(f'{k}={v}' for k, v in expected.items() if k != 'type'))


def git_environment(project):
    selection = selected(project)
    if selection is None:
        return {}
    return dict(SSH_AUTH_SOCK=GUEST, GIT_CONFIG_COUNT='2', GIT_CONFIG_KEY_0='gpg.format',
                GIT_CONFIG_VALUE_0='ssh', GIT_CONFIG_KEY_1='user.signingKey', GIT_CONFIG_VALUE_1='key::' + selection[0])


def disable(project):
    folder = directory(project)
    if folder.exists():
        private(root())
        private(folder)
        with edit_selection(folder):
            selection = selected(project)
            if selection:
                (folder / (selection[1] + '.sock')).unlink(missing_ok=True)
                (folder / 'selection.json').unlink()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    for action in ('serve', 'socket', 'enroll', 'disable'):
        sub = commands.add_parser(action)
        sub.add_argument('project', type=Path)
        if action == 'enroll':
            sub.add_argument('public_key')
    args = parser.parse_args()
    try:
        if args.command == 'serve':
            endpoint = prepare(args.project) / 'agent.sock'
            os.execve('/usr/bin/ssh-agent', ['/usr/bin/ssh-agent', '-D', '-a', str(endpoint)], {'PATH': '/usr/bin:/bin'})
        elif args.command == 'socket':
            print(prepare(args.project) / 'agent.sock')
        elif args.command == 'enroll':
            enroll(args.project, args.public_key)
        else:
            disable(args.project)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f'Diakonos project signer: {error}')
