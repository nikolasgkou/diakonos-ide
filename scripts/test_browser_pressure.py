import runpy
import unittest
from pathlib import Path

runtime = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'src/runtime/diakonos-pressure.py'))
Policy, Workload = runtime['PressurePolicy'], runtime['Workload']


class PressureTest(unittest.TestCase):
    def setUp(self):
        self.policy = Policy(min_pressure_seconds=5, settle_seconds=3)
        self.browser = Workload('empty.service', 'browser-a', 'browser', 10)
        self.agent = Workload('codex.service', 'agent-a', 'agent', 30)
        self.ide = Workload('diakonos.service', 'ide-a', 'ide', 60)
        self.all = [self.browser, self.agent, self.ide]

    def test_persistent_pressure_orders_workload_types(self):
        choose = self.policy.choose
        self.assertIsNone(choose(0, True, self.all))
        self.assertEqual(choose(5, True, self.all), self.browser)
        self.assertIsNone(choose(10, True, self.all))
        remaining = self.all[1:]
        self.assertIsNone(choose(11, True, remaining))
        self.assertIsNone(choose(14, True, remaining))
        self.assertEqual(choose(19, True, remaining), self.agent)
        self.assertIsNone(choose(20, True, [self.ide]))
        self.assertIsNone(choose(23, True, [self.ide]))
        self.assertEqual(choose(28, True, [self.ide]), self.ide)

    def test_recovery_after_browser_exit_preserves_agent_and_ide(self):
        choose = self.policy.choose
        self.assertIsNone(choose(0, True, self.all))
        self.assertEqual(choose(5, True, self.all), self.browser)
        self.assertIsNone(choose(6, False, self.all[1:]))
        self.assertIsNone(choose(50, False, self.all[1:]))
        self.assertIsNone(choose(60, True, self.all[1:]))
        self.assertIsNone(choose(61, False, self.all[1:]))
        self.assertIsNone(choose(70, True, self.all[1:]))
