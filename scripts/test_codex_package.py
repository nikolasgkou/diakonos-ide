"""Incomplete native packages must fail verification before an agent is launched."""
import json
from pathlib import Path
import tempfile
import unittest

from codex_package import verify_codex_package


class CodexPackageTest(unittest.TestCase):
    def setUp(self):
        base = Path.home() / '.local/lib/diakonos-dev/tests'
        base.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=base)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.executables = ['bin/codex', 'bin/codex-exec-server', 'bin/codex-code-mode-host',
                            'codex-path/rg', 'codex-resources/bwrap']
        files = self.executables + ['codex-resources/voice/NOTICE.md']
        for name in files:
            file = self.root / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text('fixture')
            file.chmod(0o755 if name in self.executables else 0o644)
        (self.root / 'codex-package.json').write_text(json.dumps({
            'layoutVersion': 1, 'version': '0.167.0', 'target': 'x86_64-unknown-linux-musl',
            'variant': 'codex', 'entrypoint': 'bin/codex', 'execServer': 'bin/codex-exec-server',
            'resourcesDir': 'codex-resources', 'pathDir': 'codex-path'}))
        self.inventory = [{'path': name, 'executable': name in self.executables} for name in files]
        self.save_inventory()

    def save_inventory(self):
        (self.root / 'codex-package-files.json').write_text(json.dumps(self.inventory))

    def test_complete_layout(self):
        self.assertEqual(verify_codex_package(self.root, '0.167.0')['files'], 6)

    def test_missing_code_mode_host_is_rejected(self):
        (self.root / 'bin/codex-code-mode-host').unlink()
        with self.assertRaises(FileNotFoundError):
            verify_codex_package(self.root, '0.167.0')

    def test_inventory_cannot_omit_code_mode_host(self):
        self.inventory = [item for item in self.inventory if item['path'] != 'bin/codex-code-mode-host']
        self.save_inventory()
        with self.assertRaisesRegex(AssertionError, 'required helpers'):
            verify_codex_package(self.root, '0.167.0')

    def test_nonexecutable_helper_is_rejected(self):
        (self.root / 'codex-path/rg').chmod(0o644)
        with self.assertRaisesRegex(AssertionError, 'not executable'):
            verify_codex_package(self.root, '0.167.0')

    def test_missing_ancillary_package_file_is_rejected(self):
        (self.root / 'codex-resources/voice/NOTICE.md').unlink()
        with self.assertRaises(FileNotFoundError):
            verify_codex_package(self.root, '0.167.0')


if __name__ == '__main__':
    unittest.main()
