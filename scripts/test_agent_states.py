"""Keep issue-scoped agent phase and event metadata visible to scoped callers."""
from pathlib import Path
import re
import unittest


SOURCE = (Path(__file__).resolve().parents[1] /
          'src/modules/supervisor/src/org/diakonos/supervisor/AgentStates.kt')
INTEGRATION = (Path(__file__).resolve().parents[1] /
               'src/modules/supervisor/src/org/diakonos/supervisor/AgentIntegration.kt')


class AgentStatesTest(unittest.TestCase):
    def test_scoped_state_reads_and_updates_its_own_state(self):
        source = SOURCE.read_text()
        state = re.search(r'fun state\(tab: String, agent: String, scope: String\? = null\): AgentState \{(.*?)\n  \}',
                          source, re.S)
        self.assertIsNotNone(state)
        body = state.group(1)
        self.assertIn('if (scope == null) return states["$tab/$agent"] ?: AgentState()', body)
        self.assertIn('return scopedStates["$tab/$agent/$scope"] ?: AgentState()', body)
        self.assertNotIn('base.copy(', body)

        change = re.search(r'fun change\(tab: String, agent: String, scope: String\?, transform: \(AgentState\) -> AgentState\) \{(.*?)\n  \}',
                           source, re.S)
        self.assertIsNotNone(change)
        self.assertIn('transform(old ?: AgentState())', change.group(1))
        self.assertNotIn('transform(state(tab, agent, scope))', change.group(1))

    def test_conflict_deduplication_is_scoped_to_the_agent_lane(self):
        source = INTEGRATION.read_text()
        self.assertIn('val conflictPrefix = "$agent/${scope.orEmpty()}/"', source)
        self.assertIn('conflictMessages.removeIf { it.startsWith(conflictPrefix) && it != conflictKey }', source)
        self.assertNotIn('conflictMessages.removeIf { it.startsWith("$agent/")', source)

        first = 'claude/scope-one/main/1'
        other_scope = 'claude/scope-two/main/2'
        prefix = 'claude/scope-one/'
        self.assertTrue(first.startswith(prefix))
        self.assertFalse(other_scope.startswith(prefix))


if __name__ == '__main__':
    unittest.main()
