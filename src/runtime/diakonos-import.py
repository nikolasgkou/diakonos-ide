#!/usr/bin/env python3
"""Copy a quiescent Git working tree into an independent, private Btrfs project volume."""
import argparse
import hashlib
import json
import os
import re
import runpy
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid


def inventory(root):
    digest = hashlib.sha256()
    gitfiles = set()
    # ismount() cannot distinguish a bind mount on the same filesystem.
    for line in Path('/proc/self/mountinfo').read_bytes().splitlines():
        encoded = line.split()[4]
        mount = Path(os.fsdecode(re.sub(rb'\\([0-7]{3})', lambda m: bytes([int(m[1], 8)]), encoded)))
        if root in mount.parents:
            raise ValueError(f'Nested mount in source: {mount.relative_to(root)}')
    stack = [root]
    while stack:
        path = stack.pop()
        info = path.lstat()
        rel = path.relative_to(root)
        digest.update(os.fsencode(rel) + b'\0')
        digest.update(f'{info.st_dev}:{info.st_ino}:{info.st_mode}:{info.st_size}:{info.st_ctime_ns}\0'.encode())
        if path.name == '.git':
            gitfiles.add(path)
        if stat.S_ISLNK(info.st_mode):
            target = Path(os.readlink(path))
            depth = len(rel.parent.parts)
            escapes = False
            for part in target.parts:
                depth += -1 if part == '..' else 1
                if depth < 0:
                    escapes = True
                    break
            if '.git' in rel.parts or target.is_absolute() or escapes or not path.resolve().is_relative_to(root):
                raise ValueError(f'Unsupported Git metadata or external symlink: {rel}')
        elif stat.S_ISDIR(info.st_mode):
            if path != root and info.st_ino == 256:
                raise ValueError(f'Nested mount or subvolume: {rel}')
            stack.extend(sorted(path.iterdir(), reverse=True))
        elif not stat.S_ISREG(info.st_mode):
            raise ValueError(f'Unsupported special file: {rel}')
    return digest.digest(), gitfiles


def pointer(path, prefix=b''):
    data = path.read_bytes().removesuffix(b'\n')
    if not data.startswith(prefix) or not data[len(prefix):] or b'\n' in data:
        raise ValueError(f'Unsupported Git pointer: {path}')
    return (path.parent / os.fsdecode(data[len(prefix):])).resolve(strict=True)


# Parse names without evaluating values or opening included files. A subsection
# can use the old section.subsection spelling or the quoted spelling.
SECTION = re.compile(rb'\[([a-zA-Z0-9.-]+)(?:[ \t]+"((?:[^"\\\n]|\\[^\n])*)")?\]')
VARIABLE = re.compile(rb'[a-zA-Z][a-zA-Z0-9-]*')


def audit_config(config):
    data = config.read_bytes().removeprefix(b'\xef\xbb\xbf').replace(b'\r\n', b'\n')
    malformed = f'Malformed or unsupported Git config: {config}'
    if b'\0' in data or b'\r' in data:
        raise ValueError(malformed)
    section = b''
    quoted = continued = False
    for line in data.split(b'\n'):
        if not continued:
            line = line.lstrip(b' \t')
            if line.startswith(b'['):
                header = SECTION.match(line)
                if not header:
                    raise ValueError(malformed)
                section = header[1].lower() + b'.'
                if header[2] is not None:
                    # Only the presence of a subsection matters to the path audit.
                    section += b'.'
                line = line[header.end():].lstrip(b' \t')
            if not line or line.startswith((b'#', b';')):
                continue
            key = VARIABLE.match(line)
            if not key:
                raise ValueError(malformed)
            name = section + key[0].lower()
            if name == b'core.worktree' or name.startswith((b'include.', b'includeif.')):
                raise ValueError(f'External config or explicit worktree path needs review: {config}')
            line = line[key.end():].lstrip(b' \t')
            if not line:  # implicit boolean
                continue
            if not line.startswith(b'='):
                raise ValueError(malformed)
            line = line[1:]

        # Comments and quoted values can both end in a backslash. Only a real
        # continuation consumes the next physical line, including a leading '['.
        continued = False
        pos = 0
        while pos < len(line):
            byte = line[pos]
            pos += 1
            if byte == ord('\\'):
                if pos == len(line):
                    continued = True
                    break
                if line[pos] not in b'\\"ntb':
                    raise ValueError(malformed)
                pos += 1
            elif byte == ord('"'):
                quoted = not quoted
            elif not quoted and byte in b'#;':
                break
        if quoted and not continued:
            raise ValueError(malformed)
    if quoted:
        raise ValueError(malformed)


def audit(root, gitfiles):
    git = root / '.git'
    if not git.is_dir() or git.is_symlink() or not (git / 'HEAD').is_file():
        raise ValueError('Import the main checkout with its own .git directory')
    for unsupported in (git/'objects/info/alternates', git/'objects/info/http-alternates',
                        git/'modules', root/'.gitmodules', git/'commondir'):
        if unsupported.exists():
            raise ValueError(f'Unsupported alternate or submodule layout: {unsupported}')
    expected = {git}
    rewrites = {}
    admin = git / 'worktrees'
    if admin.exists():
        for record in admin.iterdir():
            link = pointer(record/'gitdir')
            if link.name != '.git' or not link.is_relative_to(root) or link == git:
                raise ValueError(f'Worktree outside imported project: {record.name}')
            if pointer(link, b'gitdir: ') != record or pointer(record/'commondir') != git:
                raise ValueError(f'Inconsistent linked worktree: {record.name}')
            expected.add(link)
            rewrites[link.relative_to(root)] = (b'gitdir: ', record.relative_to(root))
            rewrites[(record/'gitdir').relative_to(root)] = (b'', link.relative_to(root))
            rewrites[(record/'commondir').relative_to(root)] = (b'', git.relative_to(root))
    if gitfiles != expected:
        raise ValueError('Nested Git checkout or unregistered worktree in source')
    configs = [git/'config', git/'config.worktree', *git.glob('worktrees/*/config.worktree')]
    for config in configs:
        if not config.exists():
            continue
        audit_config(config)
    return rewrites


def rebind_worktrees(volume, rewrites, published_root=None):
    for rel, (prefix, target) in rewrites.items():
        # Snapshots travel. Live projects use absolute links for older guest Git versions.
        pointer_path = (published_root / target if published_root is not None else
                        os.path.relpath(volume / target, (volume / rel).parent))
        with tempfile.NamedTemporaryFile(dir=(volume/rel).parent, delete=False) as out:
            out.write(prefix + os.fsencode(pointer_path) + b'\n')
        os.replace(out.name, volume/rel)


UUID_PATTERN = r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}'
ROLLOUT = rf'rollout-\d{{4}}-\d{{2}}-\d{{2}}T\d{{2}}-\d{{2}}-\d{{2}}-{UUID_PATTERN}\.jsonl'
CLAUDE_PROJECT = (r'\.claude', 'projects', r'[A-Za-z0-9_-]+')
HISTORY_PATTERNS = (
    (r'\.codex', 'sessions', r'\d{4}', r'\d{2}', r'\d{2}', ROLLOUT),
    (r'\.codex', 'archived_sessions', ROLLOUT),
    (*CLAUDE_PROJECT, rf'{UUID_PATTERN}\.jsonl'),
    (*CLAUDE_PROJECT, UUID_PATTERN, 'subagents', '**', r'agent-[A-Za-z0-9_-]+\.jsonl'),
)


def guest_home(key):
    return Path.home()/'.local/share/diakonos/guest-homes'/key


def transcript_paths(root):
    if root.is_symlink():
        raise ValueError('Invalid project history root')
    if not root.exists():
        return
    for pattern in HISTORY_PATTERNS:
        parents = [root]
        for index, component in enumerate(pattern):
            if component == '**':
                # Claude's optional relative namespace underneath <session>/subagents.
                stack = list(parents)
                while stack:
                    for child in stack.pop().iterdir():
                        if (not re.fullmatch('[A-Za-z0-9_-]+', child.name)
                                or child.name.casefold() in ('auth', 'cache', 'caches', 'config', 'credentials')):
                            continue
                        info = child.lstat()
                        if stat.S_ISLNK(info.st_mode):
                            raise ValueError('Invalid transcript directory')
                        if stat.S_ISDIR(info.st_mode):
                            parents.append(child)
                            stack.append(child)
                continue
            children = []
            for parent in parents:
                for child in parent.iterdir():
                    if not re.fullmatch(component, child.name):
                        continue
                    info = child.lstat()
                    if index == len(pattern) - 1:
                        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                            raise ValueError('Invalid transcript file')
                        yield child.relative_to(root)
                    elif stat.S_ISDIR(info.st_mode):
                        children.append(child)
                    else:
                        raise ValueError('Invalid transcript directory')
            parents = children


def project_cwd(value, old_root, new_root):
    if isinstance(value, str):
        path = Path(value)
        if path.is_relative_to(old_root) and '..' not in path.parts:
            return str(new_root/path.relative_to(old_root))
    return value


def claude_key(path):
    # Claude 2.1.322 encodes JavaScript UTF-16 units, then caps the slug at
    # 200 characters and adds the absolute signed-32-bit hash in base 36.
    raw = str(path).encode('utf-16-le', errors='surrogatepass')
    units = [raw[i] | raw[i + 1] << 8 for i in range(0, len(raw), 2)]
    slug = re.sub(r'[^A-Za-z0-9]', '-', ''.join(chr(unit) for unit in units))
    if len(slug) <= 200:
        return slug
    value = 0
    for unit in units:
        value = (31 * value + unit) & 0xffffffff
    value = abs(value if value < 0x80000000 else value - 0x100000000)
    suffix = ''
    while value:
        value, digit = divmod(value, 36)
        suffix = '0123456789abcdefghijklmnopqrstuvwxyz'[digit] + suffix
    return slug[:200] + '-' + (suffix or '0')


def transcript_metadata(record, claude):
    if not isinstance(record, dict):
        raise ValueError('Invalid transcript record')
    if claude:
        return record
    if record.get('type') in ('session_meta', 'turn_context') and isinstance(record.get('payload'), dict):
        return record['payload']
    return {}


def transcript_project(incoming, old_root, claude_directory):
    # Claude's directory encoding loses path separators. Codex archive names
    # contain no project identity at all. Verify native cwd metadata first.
    matched = None
    for line in incoming:
        record = json.loads(line)
        metadata = transcript_metadata(record, claude_directory is not None)
        if 'cwd' not in metadata:
            continue
        cwd = metadata['cwd']
        if not isinstance(cwd, str):
            return None
        path = Path(cwd)
        if not path.is_relative_to(old_root) or '..' in path.parts:
            return None
        if matched is None and claude_directory is not None:
            matched = next((ancestor for ancestor in (path, *path.parents)
                            if ancestor.is_relative_to(old_root) and claude_key(ancestor) == claude_directory), None)
        elif claude_directory is None and record.get('type') == 'session_meta':
            matched = old_root
    return matched


def copy_history(source, destination, old_root, new_root):
    for relative in transcript_paths(source):
        claude = relative.parts[0] == '.claude'
        directory = relative.parts[2] if claude else None
        if claude:
            prefix = claude_key(old_root)[:200]
            if directory != prefix and not directory.startswith(prefix + '-'):
                continue
        with (source/relative).open('rb') as incoming:
            project = transcript_project(incoming, old_root, directory)
            if project is None:
                continue
            target = relative
            if claude:
                rebound = new_root / project.relative_to(old_root)
                target = Path(*relative.parts[:2], claude_key(rebound), *relative.parts[3:])
            output = destination / target
            incoming.seek(0)
            output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with output.open('xb') as outgoing:
                os.fchmod(outgoing.fileno(), 0o600)
                if old_root == new_root:
                    shutil.copyfileobj(incoming, outgoing)
                    continue
                for line in incoming:
                    record = json.loads(line)
                    meta = transcript_metadata(record, claude)
                    if 'cwd' in meta:
                        cwd = project_cwd(meta['cwd'], old_root, new_root)
                        if cwd != meta['cwd']:
                            meta['cwd'] = cwd
                            line = json.dumps(record, ensure_ascii=True).encode() + b'\n'
                    outgoing.write(line)



def snapshot_project(source, catalog, profile='P'):
    source = source.resolve(strict=True)
    before, gitfiles = inventory(source)
    rewrites = audit(source, gitfiles)
    catalog.mkdir(mode=0o700, parents=True, exist_ok=True)
    snapshot_id = uuid.uuid4().hex
    with tempfile.TemporaryDirectory(dir=catalog, prefix='.snapshot-') as tmp:
        entry = Path(tmp) / snapshot_id
        entry.mkdir(mode=0o700)
        payload = entry / 'project'
        payload.mkdir(mode=0o700)
        volume = payload / source.name
        key = hashlib.sha256(os.fsencode(source)).hexdigest()[:16]
        overrides = Path.home()/'.config/diakonos/projects'/key/'instructions.md'
        try:
            instructions = overrides.read_text(encoding='utf-8')
        except FileNotFoundError:
            instructions = None
        metadata = {'version': 2, 'instructions': instructions, 'project': str(source), 'profile': profile}
        read_mcp = runpy.run_path(str(Path(__file__).with_name('diakonos-mcp.py')))['read_mcp']
        mcp = read_mcp(overrides.with_name('mcp.json'))
        if mcp is not None:
            metadata['mcp'] = mcp
        (entry/'settings.json').write_text(json.dumps(metadata), encoding='utf-8')
        copy_history(guest_home(key), entry/'history', source, source)
        subprocess.run(['btrfs', 'subvolume', 'snapshot', source, volume], check=True, stdout=subprocess.DEVNULL)
        readonly = False
        try:
            if inventory(source)[0] != before:
                raise ValueError('Project changed during snapshot; save and close it before retrying')
            rebind_worktrees(volume, rewrites)
            audit(volume, inventory(volume)[1])
            subprocess.run(['btrfs', 'property', 'set', volume, 'ro', 'true'], check=True)
            readonly = True
            os.rename(entry, catalog/snapshot_id)
        finally:
            if readonly and volume.exists():
                subprocess.run(['btrfs', 'property', 'set', volume, 'ro', 'false'], check=True)
    return {'snapshot': snapshot_id, 'volume': str(catalog/snapshot_id/'project'/source.name)}


def import_project(source, store, history=None, old_root=None):
    source = source.resolve(strict=True)
    store = store.resolve()
    if source.is_relative_to(store) or store.is_relative_to(source):
        raise ValueError('Select a checkout outside the managed project store')
    if not (source / '.git').is_dir() or (source / '.git').is_symlink():
        raise ValueError('Select a main Git checkout with its own .git directory')
    fingerprint, gitfiles = inventory(source)
    rewrites = audit(source, gitfiles)
    store.mkdir(mode=0o700, parents=True, exist_ok=True)
    project_id = uuid.uuid4().hex
    destination = store / project_id / source.name
    # Publish only after the copy and the source consistency check both succeed.
    with tempfile.TemporaryDirectory(dir=store, prefix='.import-') as tmp:
        container = Path(tmp) / project_id
        container.mkdir(mode=0o700)
        staging = container / source.name
        subprocess.run(['btrfs', 'subvolume', 'create', staging], stdout=subprocess.DEVNULL, check=True)
        try:
            subprocess.run(['cp', '-a', '--reflink=always', '--', str(source) + '/.', staging], check=True)
            if inventory(source)[0] != fingerprint:
                raise ValueError('Source changed during import; retry with a quiescent checkout')
            rebind_worktrees(staging, rewrites, destination)
            if history is not None and history.exists():
                key = hashlib.sha256(os.fsencode(destination)).hexdigest()[:16]
                home = guest_home(key)
                home.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                with tempfile.TemporaryDirectory(dir=home.parent) as history_tmp:
                    staged_home = Path(history_tmp)/'home'
                    staged_home.mkdir(mode=0o700)
                    copy_history(history, staged_home, old_root, destination)
                    if home.exists() or home.is_symlink():
                        raise ValueError('Restored guest home already exists')
                    os.rename(staged_home, home)
                    try:
                        os.rename(container, destination.parent)
                    except OSError:
                        shutil.rmtree(home)
                        raise
            else:
                os.rename(container, destination.parent)
        finally:
            if staging.exists():
                shutil.rmtree(staging)
    return {'project': str(destination), 'id': project_id, 'source': str(source)}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('--snapshot', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--restore-history-from', type=Path, help=argparse.SUPPRESS)
    parser.add_argument('--profile', choices=('P', 'Z'), default='P', help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        if args.snapshot:
            result = snapshot_project(args.source, Path.home()/'.local/share/diakonos/snapshots', args.profile)
        else:
            old_root = args.restore_history_from
            result = import_project(args.source, Path.home()/'.local/share/diakonos/projects',
                                    args.source.parent.parent/'history' if old_root else None, old_root)
        print(json.dumps(result))
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f'Diakonos import: {error}')
