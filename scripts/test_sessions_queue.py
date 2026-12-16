"""Compile and exercise the read-only Sessions view of managed issue dispatch."""
from contextlib import closing
import hashlib
from pathlib import Path
from shutil import which
import sqlite3
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
READER = ROOT / 'src/modules/agents/src/org/diakonos/agents/DispatchQueueReader.java'
JAVA = Path(which('javac')).resolve().with_name('java')


class SessionsQueueTest(unittest.TestCase):
    def test_reads_only_safe_queue_fields_and_does_not_modify_dispatch_database(self):
        issue_scope = '37d6bcd5-90b4-45de-9f38-cfa9ce78c08b'
        with tempfile.TemporaryDirectory() as temporary:
            temp = Path(temporary)
            database = temp / 'dispatch.sqlite'
            with closing(sqlite3.connect(database)) as db, db:
                db.execute('CREATE TABLE jobs(issue TEXT, goal TEXT, scope TEXT, state TEXT, error TEXT)')
                db.executemany('INSERT INTO jobs VALUES (?,?,?,?,?)', [
                    ('DEMO-1', 'secret goal text', None, 'queued', 'private raw error'),
                    ('DEMO-2', 'secret goal text', issue_scope, 'starting', 'private raw error'),
                    ('DEMO-3', 'secret goal text', issue_scope, 'active', 'private raw error'),
                    ('DEMO-4', 'secret goal text', issue_scope, 'writeback', 'private raw error'),
                    ('DEMO-5', 'secret goal text', issue_scope, 'merged', 'private raw error'),
                    ('DEMO-6', 'secret goal text', issue_scope, 'failed-private-state', 'private raw error'),
                    ('DEMO-7', 'secret goal text', issue_scope, 'retiring', 'private raw error'),
                    ('DEMO-8', 'secret goal text', issue_scope, 'retiring-manual', 'private raw error'),
                    ('DEMO-9', 'secret goal text', issue_scope, 'manual-close', 'private raw error'),
                    ('bad issue', 'secret goal text', issue_scope, 'active', 'private raw error'),
                ])
            before = hashlib.sha256(database.read_bytes()).digest()
            probe = temp / 'QueueProbe.java'
            probe.write_text('''import java.nio.file.Path;
import org.diakonos.agents.DispatchQueueReader;
class QueueProbe {
  public static void main(String[] args) {
    var jobs = DispatchQueueReader.read(Path.of(args[0]));
    if (jobs == null) {
      System.out.println("unavailable");
      return;
    }
    for (DispatchQueueReader.Job job : jobs) {
      System.out.println(job.issue() + "\\t" + (job.scope() == null ? "" : job.scope()) + "\\t" + job.state());
    }
  }
}''')
            subprocess.run([str(JAVA.with_name('javac')), '-d', str(temp), str(READER), str(probe)],
                           check=True, capture_output=True)
            result = subprocess.run([str(JAVA), '-cp', str(temp), 'QueueProbe', str(database)],
                                   check=True, text=True, capture_output=True, timeout=10)
            self.assertEqual(result.stdout.splitlines(), [
                'DEMO-1\t\tqueued',
                f'DEMO-2\t{issue_scope}\tstarting',
                f'DEMO-3\t{issue_scope}\tactive',
                f'DEMO-4\t{issue_scope}\twriteback',
                f'DEMO-5\t{issue_scope}\tmerged',
                f'DEMO-7\t{issue_scope}\tretiring',
                f'DEMO-8\t{issue_scope}\tretiring-manual',
                f'DEMO-9\t{issue_scope}\tmanual-close',
            ])
            self.assertNotIn('secret goal', result.stdout)
            self.assertNotIn('private raw error', result.stdout)
            self.assertEqual(hashlib.sha256(database.read_bytes()).digest(), before)
            with closing(sqlite3.connect(database)) as lock:
                lock.execute('BEGIN EXCLUSIVE')
                locked = subprocess.run([str(JAVA), '-cp', str(temp), 'QueueProbe', str(database)],
                                        check=True, text=True, capture_output=True, timeout=10)
                self.assertEqual(locked.stdout.strip(), 'unavailable')


    def test_missing_database_is_not_created(self):
        with tempfile.TemporaryDirectory() as temporary:
            temp = Path(temporary)
            probe = temp / 'EmptyProbe.java'
            probe.write_text('''import java.nio.file.Path;
import org.diakonos.agents.DispatchQueueReader;
class EmptyProbe {
  public static void main(String[] args) {
    System.out.println(DispatchQueueReader.read(Path.of(args[0])).size());
  }
}''')
            subprocess.run([str(JAVA.with_name('javac')), '-d', str(temp), str(READER), str(probe)],
                           check=True, capture_output=True)
            missing = temp / 'missing.sqlite'
            result = subprocess.run([str(JAVA), '-cp', str(temp), 'EmptyProbe', str(missing)],
                                    check=True, text=True, capture_output=True, timeout=10)
            self.assertEqual(result.stdout.strip(), '0')
            self.assertFalse(missing.exists())


if __name__ == '__main__':
    unittest.main()
