"""Exercise production title rendering without starting the IDE."""
from pathlib import Path
from shutil import which
import subprocess
import tempfile
import unittest


class TabTitleTest(unittest.TestCase):
    def test_idle_sync_is_quiet_but_user_action_deferrals_stay_visible(self):
        root = Path(__file__).resolve().parents[1]
        base = Path.home() / '.local/lib/diakonos-dev/tests'
        base.mkdir(parents=True, exist_ok=True)
        java = Path(which('javac')).resolve().with_name('java')
        with tempfile.TemporaryDirectory(dir=base) as temp:
            probe = Path(temp) / 'TitleProbe.java'
            probe.write_text('''import org.diakonos.agents.AgentTabPresentation;
class TitleProbe {
  public static void main(String[] args) {
    for (String reason : args) System.out.println(AgentTabPresentation.title("claude", "running", reason));
  }
}''')
            subprocess.run([str(java.with_name('javac')), '-d', temp,
                            str(root / 'src/modules/agents/src/org/diakonos/agents/AgentTabPresentation.java'),
                            str(probe)], check=True, capture_output=True)
            reasons = ['', 'waiting for agent done before branch update', 'commits awaiting diakonos-ready',
                       'agent editor focused', 'external attacher present', 'main has staged changes',
                       'waiting for conflict resolution READY', 'newer user input; publish READY again']
            lines = subprocess.check_output([str(java), '-cp', temp, 'TitleProbe', *reasons], text=True).splitlines()
            self.assertEqual(lines[:2], ['claude · running', 'claude · running'])
            self.assertEqual(lines[2:], ['claude · running · ' + reason for reason in reasons[2:]])
