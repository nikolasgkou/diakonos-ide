import json
from pathlib import Path
import runpy
import subprocess
import unittest
from unittest.mock import patch

DIRECTORY = Path(__file__).resolve().parents[1] / 'src/runtime'
provision = runpy.run_path(str(DIRECTORY / 'diakonos-build-provision.py'))['provision']


class ProvisionTests(unittest.TestCase):
    def test_selected_instance_receives_packaged_assets(self):
        settings = {'incus': ['custom', 'incus'], 'project': 'test-project'}
        with patch('subprocess.run', return_value=subprocess.CompletedProcess([], 0)) as run:
            provision(settings, 'dk-fixture')
        argv, = run.call_args.args
        self.assertEqual(argv[:6], ['custom', 'incus', '--project', 'test-project', 'exec', 'dk-fixture'])
        self.assertEqual(json.loads(run.call_args.kwargs['input']),
                         (DIRECTORY / 'diakonos-guest-build.py').read_text())

    def test_guest_failure_reaches_controller(self):
        with patch('subprocess.run', return_value=subprocess.CompletedProcess([], 1, '', 'logind unavailable')):
            with self.assertRaisesRegex(RuntimeError, 'logind unavailable'):
                provision({'incus': ['incus'], 'project': 'test-project'}, 'dk-fixture')
