"""Verify the pinned native Codex package, including its auxiliary executables."""
import json
import os
from pathlib import Path


def verify_codex_package(root, version):
    root = Path(root).resolve(strict=True)
    manifest = json.loads((root / 'codex-package.json').read_text())
    assert manifest['layoutVersion'] == 1, 'Unknown Codex package layout'
    assert manifest['version'] == version, 'Unexpected Codex package version'
    assert manifest['target'] == 'x86_64-unknown-linux-musl'
    assert manifest['variant'] == 'codex'

    def path(name):
        value = (root / name).resolve(strict=True)
        assert value.is_relative_to(root), f'Codex package path escapes installation: {name}'
        return value

    for key in ('entrypoint', 'execServer'):
        value = path(manifest[key])
        assert value.is_file() and os.access(value, os.X_OK), f'Codex executable unavailable: {value}'
    for key in ('resourcesDir', 'pathDir'):
        assert path(manifest[key]).is_dir(), f'Codex directory unavailable: {key}'
    # These helpers are part of the release's package contract but not individual manifest fields.
    required = {manifest['entrypoint'], manifest['execServer'], 'bin/codex-code-mode-host',
                manifest['pathDir'] + '/rg', manifest['resourcesDir'] + '/bwrap'}
    inventory = json.loads((root / 'codex-package-files.json').read_text())
    assert required <= {item['path'] for item in inventory}, 'Codex package inventory lacks required helpers'
    for item in inventory:
        value = path(item['path'])
        assert value.is_file(), f'Codex package file missing: {value}'
        if item['executable'] or item['path'] in required:
            assert os.access(value, os.X_OK), f'Codex package file is not executable: {value}'
    return {'version': version, 'files': len(inventory), 'entrypoint': str(path(manifest['entrypoint']))}
