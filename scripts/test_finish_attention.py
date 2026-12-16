"""Compile and exercise the finish-notification decision."""
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / 'src/modules/agents/src/org/diakonos/agents/FinishAttention.java'
JAVA = Path.home() / '.local/lib/diakonos/dev/jbr/bin/java'
PROBE = '''import org.diakonos.agents.FinishAttention;
class Probe {
  static final long S = 1_000_000_000L;
  static void check(boolean ok, String what) { if (!ok) throw new AssertionError(what); }
  public static void main(String[] args) {
    var f = new FinishAttention(100 * S);
    // finish, not focused: silent until the quiet period passes, then once
    check(!f.update("a", true, 5, 200 * S, false, 1000 * S), "early");
    check(f.unread("a"), "unread at first sight");
    check(!f.update("a", true, 5, 200 * S, false, 1019 * S), "just before");
    check(f.update("a", true, 5, 200 * S, false, 1020 * S), "fires");
    check(f.unread("a"), "unread set");
    check(!f.update("a", true, 5, 200 * S, false, 1100 * S), "once per finish");
    // focus clears the marker
    f.update("a", true, 5, 200 * S, true, 1101 * S);
    check(!f.unread("a"), "cleared on focus");
    check(!f.update("a", true, 5, 200 * S, false, 1200 * S), "no repeat after focus");
    // agent resumes work before the quiet period: no notification
    check(!f.update("b", true, 7, 200 * S, false, 2000 * S), "b done");
    check(!f.update("b", false, 8, 201 * S, false, 2010 * S), "b working");
    check(!f.update("b", true, 9, 202 * S, false, 2025 * S), "new finish restarts quiet");
    check(f.update("b", true, 9, 202 * S, false, 2045 * S), "b fires after new quiet");
    // finished while the tab was focused: no notification afterwards
    f.update("c", true, 3, 200 * S, true, 3000 * S);
    check(!f.update("c", true, 3, 200 * S, false, 3100 * S), "focused finish");
    check(!f.unread("c"), "c read");
    // replay of a finish older than the IDE start
    check(!f.update("d", true, 2, 50 * S, false, 4000 * S), "replay");
    check(!f.update("d", true, 2, 50 * S, false, 4100 * S), "replay later");
    check(!f.unread("d"), "replay unread");
    System.out.println("ok");
  }
}'''


class FinishAttentionTest(unittest.TestCase):
    def test_decision(self):
        with tempfile.TemporaryDirectory() as temporary:
            temp = Path(temporary)
            probe = temp / 'Probe.java'
            probe.write_text(PROBE)
            subprocess.run([str(JAVA.with_name('javac')), '-d', str(temp), str(SOURCE), str(probe)],
                           check=True, capture_output=True, timeout=60)
            result = subprocess.run([str(JAVA), '-cp', str(temp), 'Probe'],
                                    check=True, text=True, capture_output=True, timeout=10)
            self.assertEqual(result.stdout.strip(), 'ok')


if __name__ == '__main__':
    unittest.main()
