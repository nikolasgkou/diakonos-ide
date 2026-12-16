#!/usr/bin/env python3
"""Install pinned, independently owned native clients and dtach; never touch logins."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request
from codex_package import verify_codex_package

ROOT = Path.home() / '.local/lib/diakonos'
CACHE = Path.home() / '.local/lib/diakonos-dev/downloads'
PINS = json.loads((Path(__file__).resolve().parents[1] / 'src/runtime/toolchain.json').read_text())
VERSION = PINS['directory']
SOURCES = {
    'dtach-0.9.tar.gz': ('https://downloads.sourceforge.net/project/dtach/dtach/0.9/dtach-0.9.tar.gz',
                         '32e9fd6923c553c443fab4ec9c1f95d83fa47b771e6e1dafb018c567291492f3'),
    'claude-2.1.322': ('https://downloads.claude.ai/claude-code-releases/2.1.322/linux-x64/claude',
                       'bfb3703ad5380242328459bc62ada4bde8ae7ba57c6e1eeadb9c00e08874c478'),
    'codex-package-0.167.0.tar.gz': ('https://github.com/openai/codex/releases/download/rust-v0.167.0/codex-package-x86_64-unknown-linux-musl.tar.gz',
                                    '3bbf75e83de6b58aed28f2cf6e33ad423ec31fd4700a1457b94be557ea5a7c6e'),
}


def digest(path):
    with path.open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def download(name):
    CACHE.mkdir(parents=True, exist_ok=True)
    path = CACHE / name
    url, expected = SOURCES[name]
    if not path.exists() or digest(path) != expected:
        if shutil.disk_usage('/home').free < 16_000_000_000:
            raise RuntimeError('not enough disk headroom for toolchain download')
        temp = path.with_suffix(path.suffix + '.part')
        try:
            with urllib.request.urlopen(url, timeout=60) as source, temp.open('wb') as out:
                shutil.copyfileobj(source, out)
            if digest(temp) != expected:
                raise RuntimeError(f'Checksum mismatch: {name}')
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)
    return path


def install():
    tools = ROOT / 'tools/dtach-0.9'
    if not (tools / 'bin/dtach').exists():
        archive = download('dtach-0.9.tar.gz')
        with tempfile.TemporaryDirectory(dir=os.environ['TMPDIR']) as work:
            work = Path(work)
            with tarfile.open(archive) as tar:
                tar.extractall(work, filter='data')
            source = work / 'dtach-0.9'
            subprocess.run(['./configure'], cwd=source, check=True)
            # This 2016 release uses pre-C23 empty-parameter signal handlers.
            subprocess.run(['make', 'CC=/usr/bin/gcc', 'CFLAGS=-O2 -std=gnu17 -Wall -I.'], cwd=source, check=True)
            (tools / 'bin').mkdir(parents=True, exist_ok=True)
            shutil.copy2(source / 'dtach', tools / 'bin/dtach')
            shutil.copy2(source / 'COPYING', tools / 'COPYING')
    versions = ROOT / 'agents'
    versions.mkdir(parents=True, exist_ok=True)
    target = versions / VERSION
    if not target.exists():
        claude = download('claude-2.1.322')
        codex = download('codex-package-0.167.0.tar.gz')
        with tempfile.TemporaryDirectory(dir=versions, prefix='.install-') as work:
            work = Path(work)
            stage = work / VERSION
            stage.mkdir()
            with tarfile.open(codex) as tar:
                inventory = [{'path': member.name, 'executable': bool(member.mode & 0o111)}
                             for member in tar.getmembers() if member.isfile() or member.issym() or member.islnk()]
                tar.extractall(stage, filter='data')
            (stage / 'codex-package-files.json').write_text(json.dumps(inventory, indent=2) + '\n')
            verify_codex_package(stage, PINS['codex'])
            shutil.copy2(claude, stage / 'bin/claude')
            (stage / 'bin/claude').chmod(0o755)
            (stage / 'sources.json').write_text(json.dumps(SOURCES, indent=2) + '\n')
            stage.rename(target)
    pins = PINS
    print(json.dumps(verify_codex_package(target, pins['codex'])))
    for agent in ('claude', 'codex'):
        result = subprocess.run([str(target / 'bin' / agent), '--version'], check=True, capture_output=True, text=True)
        if pins[agent] not in result.stdout:
            raise RuntimeError(f'Unexpected {agent} version in owned toolchain')
        print(result.stdout.strip())
    pending = versions / '.dev-new'
    pending.unlink(missing_ok=True)
    pending.symlink_to(target.name)
    pending.replace(versions / 'dev')
    print(f'Installed dev tools: {target}; dtach: {tools}')
    # Large archives are disposable after a verified immutable installation.
    for name in ('claude-2.1.322', 'codex-package-0.167.0.tar.gz'):
        (CACHE / name).unlink(missing_ok=True)


if __name__ == '__main__':
    install()
