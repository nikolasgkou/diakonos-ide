"""Owned file layers, stopped-start selection and native inventory boundaries."""
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import test_env
import test_import

MODULE = Path(__file__).resolve().parents[1]/'src/runtime'
mcp = runpy.run_path(str(MODULE/'diakonos-mcp.py'))
FALSE = {'command': '/usr/bin/false', 'args': ['offline fixture']}
OFF = {'enabled': False}


def write_layer(path, servers):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text(json.dumps({'servers': servers}))


class SelectionTest(unittest.TestCase):
    def test_two_projects_pin_common_profile_and_local_disable(self):
        # Reuse the same recording Incus as the environment lifecycle suite.
        fixture = test_env.EnvironmentTest()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        env = test_env.runtime
        home, one = fixture.home, fixture.project
        two = home/'other'
        two.mkdir()
        settings = home/'.config/diakonos'
        write_layer(settings/'mcp.json', {'inherited': FALSE})
        write_layer(settings/'profiles/P/mcp.json', {'from_profile': FALSE})
        key = env.project_key(one)[1]
        project_layer = settings/'projects'/key/'mcp.json'
        write_layer(project_layer, {'inherited': OFF, 'project_only': FALSE})
        for project in (one, two):
            env.create(fixture.settings, project)
            env.start(fixture.settings, project)
        def selected(project):
            return env.status(fixture.settings, project, details=True)['selection']
        first = selected(one)
        self.assertEqual(set(first['mcp']['servers']), {'from_profile', 'project_only'})
        self.assertEqual(first['mcp']['disabled'], ['inherited'])
        self.assertEqual(first['mcp']['sources'][-1], str(project_layer))
        self.assertEqual(set(selected(two)['mcp']['servers']), {'inherited', 'from_profile'})
        write_layer(settings/'mcp.json', {'later': FALSE})
        self.assertEqual(first, selected(one))
        env.stop(fixture.settings, one)
        env.start(fixture.settings, one)
        self.assertIn('later', selected(one)['mcp']['servers'])
        self.assertNotIn('later', selected(two)['mcp']['servers'])

    def test_new_work_enrollment_selects_work_layers_only(self):
        fixture = test_env.EnvironmentTest()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        env = test_env.runtime
        settings = fixture.home / '.config/diakonos'
        write_layer(settings / 'profiles/P/mcp.json', {'personal': FALSE})
        write_layer(settings / 'profiles/Z/mcp.json', {'work': FALSE})
        env.create(fixture.settings, fixture.project, 'Z')
        with self.assertRaisesRegex(RuntimeError, 'another profile'):
            env.create(fixture.settings, fixture.project, 'P')
        env.start(fixture.settings, fixture.project)
        selection = env.effective_instructions(fixture.settings, fixture.project)
        self.assertEqual(selection['profile'], 'Z')
        self.assertEqual(set(selection['mcp']['servers']), {'work'})

    def test_files_reject_unsupported_transports_fields_and_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root/'mcp.json'
            for entry in ({'url': 'https://invalid.example'}, {'command':'relative'},
                          {'command':'/usr/bin/false','env':{}}, {'enabled':True}):
                write_layer(path, {'fixture': entry})
                with self.assertRaises(ValueError):
                    mcp['read_mcp'](path)
            path.rename(root/'unowned')
            path.symlink_to('unowned')
            with self.assertRaises(OSError):
                mcp['read_mcp'](path)

    def test_snapshot_restores_only_project_override_under_the_new_key(self):
        fixture = test_import.ImportTest()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        if not shutil.which('btrfs') or subprocess.check_output(['stat','-f','-c','%T',fixture.root]).strip()!=b'btrfs':
            self.skipTest('requires Btrfs')
        env = test_env.runtime
        original_code = {'fixture': OFF}
        with patch.dict(os.environ, HOME=str(fixture.root)):
            native = test_import.runtime
            store = fixture.root/'.local/share/diakonos/projects'
            original = Path(native.import_project(fixture.source, store)['project'])
            key = env.project_key(original)[1]
            settings = fixture.root/'.config/diakonos'
            write_layer(settings/'projects'/key/'mcp.json', original_code)
            write_layer(settings/'mcp.json', {'fixture': FALSE, 'common': FALSE})
            saved = native.snapshot_project(original, fixture.root/'.local/share/diakonos/snapshots')
            volume = Path(saved['volume'])
            self.addCleanup(subprocess.run, ['btrfs','property','set',volume,'ro','false'], check=True)
            with patch.object(env, 'create', return_value={'state':'stopped'}):
                restored = Path(env.restore({}, saved['snapshot'])['project'])
            other = env.project_key(restored)[1]
            self.assertNotEqual(key, other)
            self.assertEqual(mcp['read_mcp'](settings/'projects'/other/'mcp.json'), {'servers': original_code})
            self.assertEqual(set(mcp['selected_mcp'](settings, other)['servers']), {'common'})
