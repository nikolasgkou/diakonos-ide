"""Exercise resource-stop behavior with short-lived owned subprocesses."""
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('diakonos_guard', Path(__file__).with_name('guard.py'))
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


class GuardTest(unittest.TestCase):
    def run_guard(self, memory, disk=40_000_000_000):
        real_read = Path.read_text

        def read(path, *args, **kwargs):
            if str(path) == '/proc/self/cgroup':
                return '0::/diakonos-test\n'
            if str(path).startswith('/sys/fs/cgroup/diakonos-test/'):
                return {'memory.max': str(12 * guard.GIB), 'memory.swap.max': '0',
                        'memory.current': '0', 'memory.peak': '0'}[path.name]
            return real_read(path, *args, **kwargs)

        base = Path.home() / '.local/lib/diakonos-dev/tmp'
        base.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=base) as directory:
            dev = Path(directory)
            args = ['guard.py', 'test', '--', sys.executable, '-c', 'import time; time.sleep(30)']
            with patch.object(guard, 'DEV', dev), patch.object(sys, 'argv', args), \
                 patch.object(Path, 'read_text', read), \
                 patch.object(guard, 'available', side_effect=memory), \
                 patch.object(guard.shutil, 'disk_usage', return_value=type('Disk', (), {'free': disk})()), \
                 contextlib.redirect_stdout(io.StringIO()):
                error = None
                try:
                    status = guard.main()
                except RuntimeError as exc:
                    error = str(exc)
                    status = None
            result = json.loads(next((dev / 'logs').glob('*.json')).read_text())
            self.assertEqual(list((dev / 'tmp').iterdir()), [])
            return status, error, result

    def test_memory_pressure_interrupts_and_retries_with_smaller_budget(self):
        status, error, result = self.run_guard([8 * guard.GIB, guard.GIB, 8 * guard.GIB, guard.GIB])
        self.assertNotEqual(status, 0)
        self.assertIsNone(error)
        self.assertEqual(len(result['attempts']), 2)
        first, second = result['attempts']
        self.assertEqual(first['stopped_reason'], 'memory headroom low')
        self.assertLess(second['action_ram_mb'], first['action_ram_mb'])
        self.assertNotEqual(second['heap'], first['heap'])

    def test_disk_floor_prevents_launch(self):
        status, error, result = self.run_guard([8 * guard.GIB], disk=14_000_000_000)
        self.assertIsNone(status)
        self.assertIn('below 15 GB', error)
        self.assertEqual(result['attempts'], [])

    def test_low_initial_memory_prevents_launch(self):
        status, error, result = self.run_guard([4 * guard.GIB])
        self.assertIsNone(status)
        self.assertIn('user must choose', error)
        self.assertEqual(result['attempts'], [])


if __name__ == '__main__':
    unittest.main()
