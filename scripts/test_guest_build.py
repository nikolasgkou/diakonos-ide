import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

RUNTIME = Path(__file__).resolve().parents[1] / 'src/runtime'


class BuildGuardTests(unittest.TestCase):
    def test_host_wrapper_refuses_unavailable_enrollment(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            project = home / '.local/share/diakonos/projects/fixture/repo'
            nested = project / 'subdir'
            nested.mkdir(parents=True)
            sentinel = home / 'executed'
            def attempt():
                return subprocess.run([sys.executable, RUNTIME / 'diakonos-build.py', 'touch', sentinel],
                                      cwd=nested, env=dict(os.environ, HOME=tmp), capture_output=True, text=True)
            self.assertIn('no build environment enrollment', attempt().stderr)
            key = hashlib.sha256(os.fsencode(project)).hexdigest()[:16]
            entry = home / f'.local/state/diakonos/environments/{key}.json'
            entry.parent.mkdir(parents=True)
            entry.write_text('{}')
            self.assertIn('Select one imported project volume', attempt().stderr)
            self.assertFalse(sentinel.exists())
