"""Fail-closed checks for the host build worker; live Incus verification is separate."""
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / 'src/runtime/diakonos-build-worker.py'
spec = importlib.util.spec_from_file_location('worker', SCRIPT)
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)


class BuildWorkerTest(unittest.TestCase):
    def test_only_selected_image_and_project_disk_are_shared(self):
        project = Path('/fixture/project')
        image = 'e' * 64
        record = {'profiles': [], 'config': {'volatile.base_image': image},
                  'expanded_devices': {'root': {'pool': 'pool', 'type': 'disk', 'path': '/'},
                                       'project': worker.expected_disk(project)},
                  'expanded_config': {'raw.lxc': 'placement', 'security.idmap.isolated': 'true',
                                      'security.privileged': 'false', 'limits.memory': '12GiB',
                                      'limits.memory.swap': 'false', 'boot.autostart': 'false'}}
        worker.check_layout(record, project, image, 'pool', 'placement')
        for changed in ({'profiles': ['default']},
                        {'expanded_devices': dict(record['expanded_devices'], home={'source': '/home'})},
                        {'expanded_config': dict(record['expanded_config'], **{'raw.lxc': 'other'})},
                        {'config': {'volatile.base_image': 'f' * 64}}):
            with self.subTest(changed=changed), self.assertRaises(RuntimeError):
                worker.check_layout(dict(record, **changed), project, image, 'pool', 'placement')

    def test_cleanup_requires_matching_ephemeral_worker_and_project(self):
        path = Path('/fixture/project')
        data = {'name': 'job', 'ephemeral': True, 'config': {
            worker.WORKER: 'job', worker.ENV['OWNER_KEY']: str(path)}}
        worker.check_worker(data, 'job', path)
        for invalid in (dict(data, ephemeral=False), dict(data, name='other'), dict(data, config={})):
            with self.assertRaises(RuntimeError):
                worker.check_worker(invalid, 'job', path)

    def test_exact_limit_and_zero_swap_are_required(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for cap, swap in ((str(worker.BUDGET), '0'), ('max', '0'), (str(worker.BUDGET), 'max')):
                (root/'memory.max').write_text(cap)
                (root/'memory.swap.max').write_text(swap)
                if cap == str(worker.BUDGET) and swap == '0':
                    worker.verify_pool(root)
                else:
                    with self.assertRaises(RuntimeError):
                        worker.verify_pool(root)

    def test_outside_working_directory_cannot_reach_incus(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/'project').mkdir()
            with patch.object(Path, 'home', return_value=root), self.assertRaisesRegex(ValueError, 'working directory'):
                worker.run({}, root/'project', root, ['true'], lambda: 0)


if __name__ == '__main__':
    unittest.main()
