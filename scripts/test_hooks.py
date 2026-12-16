"""Real shell producer and production Java store: durability, ordering, privacy and crash recovery."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
from shutil import which
import subprocess
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'src/runtime/diakonos-hook.sh'
TAB = '0123456789abcdef'


class HookTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base = Path.home() / '.local/lib/diakonos-dev/tests'
        base.mkdir(parents=True, exist_ok=True)
        cls.compiled = tempfile.TemporaryDirectory(dir=base)
        cls.java = Path(which('javac')).resolve().with_name('java')
        javac = cls.java.with_name('javac')
        subprocess.run([str(javac), '-d', cls.compiled.name,
                        str(ROOT / 'src/modules/supervisor/src/org/diakonos/supervisor/AgentEventSpool.java'),
                        str(ROOT / 'scripts/fixtures/AgentEventSpoolProbe.java')], check=True, capture_output=True)

    @classmethod
    def tearDownClass(cls):
        cls.compiled.cleanup()

    def setUp(self):
        base = Path.home() / '.local/lib/diakonos-dev/tests'
        self.temp = tempfile.TemporaryDirectory(dir=base)
        self.addCleanup(self.temp.cleanup)
        self.runtime = Path(self.temp.name)
        self.env = dict(os.environ, DIAKONOS_STATE_HOME=str(self.runtime / "state"))
        self.spool = self.runtime / 'state/events/dev'

    def emit(self, event='PermissionRequest', agent='claude', extra=(), env=None):
        result = subprocess.run(['/bin/sh', str(SCRIPT), TAB, agent, 'dev', event, *extra],
                                env=env or self.env, input='{"prompt":"MUST_NOT_LEAVE","secret":"PRIVATE"}',
                                capture_output=True, text=True, timeout=5)
        return result

    def probe(self, mode='once', *args):
        return subprocess.check_output([str(self.java), '-cp', self.compiled.name, 'AgentEventSpoolProbe',
                                        mode, str(self.spool), *args], text=True, timeout=25)

    def test_reader_uses_only_the_host_checkpoint_and_does_not_consume_pending(self):
        scope = '00000000-0000-4000-8000-000000000001'
        self.assertEqual(self.emit('Stop', extra=('', '', scope)).returncode, 0)
        self.assertIn('LAST\t0', self.probe('snapshot', TAB))
        self.assertIn('APPLIED\t1', self.probe())
        self.assertIn(f'STATE\tclaude@{scope}\tStop', self.probe('snapshot', TAB))

        checkpoint = self.spool / 'checkpoints' / TAB
        checkpoint.mkdir(parents=True)
        self.assertIn('LAST\t0', self.probe('snapshot', TAB))
        self.assertEqual(self.emit('UserPromptSubmit', extra=('', '', scope)).returncode, 0)
        self.assertIn('APPLIED\t2', self.probe())
        self.assertEqual(self.emit('Stop', extra=('', '', scope)).returncode, 0)
        self.assertIn(f'STATE\tclaude@{scope}\tUserPromptSubmit', self.probe('snapshot', TAB))
        self.assertEqual(len(list((self.spool / TAB / 'pending').glob('*.event'))), 1)

    def test_event_written_without_ide_replays_once(self):
        result = self.emit()
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, '', ''))
        files = list((self.spool / TAB / 'pending').glob('*.event'))
        self.assertEqual(len(files), 1)
        value = files[0].read_text()
        self.assertNotIn('PRIVATE', value)
        self.assertNotIn('MUST_NOT_LEAVE', value)
        self.assertEqual(len(value.rstrip('\n').split('\t')), 4)
        self.assertIn('APPLIED\t1', self.probe())
        again = self.probe()
        self.assertNotIn('APPLIED', again)
        self.assertIn('STATE\tclaude\tPermissionRequest\t1', again)
        self.assertFalse(list((self.spool / TAB / 'pending').glob('*.event')))

    def plant(self, sequence, epoch=None, event='PermissionRequest'):
        # Guest-style record: the managed consumer must judge it without trusting the hook.
        (self.spool / TAB / 'pending' / f'{sequence:020d}.event').write_text(
            f'claude\t{event}\t{epoch or time.time_ns()}\t{sequence}\n')

    def test_future_epoch_is_refused_and_near_now_is_tolerated(self):
        self.assertEqual(self.emit('Stop').returncode, 0)
        (self.spool / TAB / 'guest-producer').touch()
        self.plant(2, epoch=time.time_ns() + 3600 * 10**9)
        out = self.probe()
        self.assertNotIn('APPLIED\t2', out)
        self.assertIn('LAST\t1', out)
        self.assertTrue(list((self.spool / TAB).glob('invalid-event-*/*.event')))
        self.plant(2, epoch=time.time_ns() + 1 * 10**9)
        self.assertIn('APPLIED\t2', self.probe())

    def test_managed_consumer_recovers_claim_and_ignores_guest_symlink(self):
        self.emit('READY', extra=('a'*40, 'Recovered request'))
        queue = self.spool/TAB
        (queue/'guest-producer').touch()
        claims = queue/'claimed'
        claims.mkdir()
        record, = (queue/'pending').glob('*.event')
        record.rename(claims/record.name)
        private = queue/'host-private'
        private.write_text('keep')
        (queue/'pending'/'00000000000000000002.event').symlink_to(private)
        self.assertIn('Recovered request', self.probe())
        self.assertEqual(private.read_text(), 'keep')
        self.assertFalse(list(claims.iterdir()))
        self.assertEqual(self.emit('READY', extra=('a'*40, 'Must route inside')).returncode, 1)

    def test_restored_project_cannot_consume_original_ready(self):
        self.assertEqual(self.emit('READY', extra=('a' * 40, 'Original only')).returncode, 0)
        original, = (self.spool / TAB / 'pending').glob('*.event')
        content = original.read_bytes()
        self.assertNotIn('Original only', self.probe('project', 'abcdef0123456789'))
        self.assertEqual(original.read_bytes(), content)
        self.assertFalse((self.spool / TAB / 'applied.properties').exists())
        self.assertIn('Original only', self.probe('project', TAB))
        self.assertFalse(original.exists())

    def test_managed_project_cannot_replace_consumer_checkpoint(self):
        private = self.spool / 'checkpoints' / TAB
        private.mkdir(parents=True)
        self.assertEqual(self.emit('READY', extra=('a' * 40, 'Keep me')).returncode, 0)
        self.assertIn('Keep me', self.probe())
        (self.spool / TAB / 'applied.properties').write_text('lastSequence=99\n')
        self.assertIn('Keep me', self.probe())
        self.assertTrue((private / 'applied.properties').is_file())
        self.assertNotIn('Keep me', self.probe('ack', TAB, '1'))
        self.assertEqual((self.spool / TAB / 'applied.properties').read_text(), 'lastSequence=99\n')

    def test_enrollment_preserves_applied_ready_and_unprocessed_record(self):
        self.emit('READY', extra=('a' * 40, 'Before enrollment'))
        self.assertIn('APPLIED\t1', self.probe())
        self.emit('READY', extra=('b' * 40, 'Queued during enrollment'))
        private = self.spool / 'checkpoints' / TAB
        private.mkdir(parents=True)
        migrated = self.probe()
        self.assertNotIn('APPLIED\t1', migrated)
        self.assertIn('APPLIED\t2', migrated)
        self.assertIn('Before enrollment', migrated)
        self.assertIn('Queued during enrollment', migrated)
        self.assertFalse((self.spool / TAB / 'applied.properties').exists())
        self.assertNotIn('APPLIED', self.probe())
        self.assertNotIn('Before enrollment', self.probe('ack', TAB, '1'))
        self.assertIn('Queued during enrollment', self.probe())

    def test_burst_with_live_watcher_applies_every_sequence_in_order(self):
        process = subprocess.Popen([str(self.java), '-cp', self.compiled.name, 'AgentEventSpoolProbe',
                                    'watch', str(self.spool), '100'], stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: process.kill() if process.poll() is None else None)
        self.assertEqual(process.stdout.readline().strip(), 'WATCHING')
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda i: self.emit('PostToolUse' if i % 2 else 'Stop'), range(100)))
        self.assertTrue(all((r.returncode, r.stdout, r.stderr) == (0, '', '') for r in results))
        out, error = process.communicate(timeout=25)
        self.assertEqual(process.returncode, 0, error)
        sequences = [int(line.split('\t')[1]) for line in out.splitlines() if line.startswith('APPLIED\t')]
        self.assertEqual(sequences, list(range(1, 101)))
        self.assertNotIn('APPLIED', self.probe())

    def test_crash_after_apply_before_delete_does_not_duplicate_transition(self):
        self.emit('Stop')
        out = self.probe('crash')
        self.assertIn('CRASHED_AFTER_APPLY', out)
        self.assertTrue(list((self.spool / TAB / 'pending').glob('*.event')))
        out = self.probe()
        self.assertNotIn('APPLIED', out)
        self.assertIn('STATE\tclaude\tStop\t1', out)
        self.assertFalse(list((self.spool / TAB / 'pending').glob('*.event')))

    def test_legacy_six_field_ready_event_remains_readable(self):
        self.assertEqual(self.emit('READY', extra=('a' * 40, 'Legacy ready')).returncode, 0)
        record, = (self.spool / TAB / 'pending').glob('*.event')
        fields = record.read_text().rstrip('\n').split('\t')
        self.assertEqual(fields[-1], '')
        record.write_text('\t'.join(fields[:-1]) + '\n')
        out = self.probe()
        self.assertIn('READY\tclaude\t' + 'a' * 40, out)
        self.assertTrue(any(line.endswith('Legacy ready\t') for line in out.splitlines()))

    def test_scoped_hook_state_is_kept_separate(self):
        scope = '12345678-1234-4234-8234-123456789abc'
        self.assertEqual(self.emit('Stop', agent='claude', extra=('', '', scope)).returncode, 0)
        out = self.probe()
        self.assertIn('STATE\tclaude@' + scope + '\tStop\t1', out)
        self.assertNotIn('STATE\tclaude\t', out)

    def test_scoped_ready_accepts_either_writer(self):
        scope = '12345678-1234-4234-8234-123456789abc'
        for agent in ('claude', 'codex'):
            result = self.emit('READY', agent=agent, extra=('a' * 40, 'Scoped ' + agent, scope))
            self.assertEqual(result.returncode, 0)
        out = self.probe()
        for agent in ('claude', 'codex'):
            self.assertIn('\tScoped ' + agent + '\t' + scope, out)

    def test_ready_queue_survives_reopen_and_ack_preserves_other_requests(self):
        scope = '12345678-1234-4234-8234-123456789abc'
        self.assertEqual(self.emit('READY', extra=('a' * 40, 'First unit')).returncode, 0)
        self.assertEqual(self.emit('READY', agent='codex', extra=('b' * 40, 'Scoped unit', scope)).returncode, 0)
        out = self.probe()
        self.assertEqual(out.count('READY\t'), 2)
        self.assertIn('\tScoped unit\t' + scope, out)
        out = self.probe('ack', TAB, '1')
        self.assertNotIn('First unit', out)
        self.assertIn('Scoped unit', out)
        self.assertIn('Scoped unit', self.probe())

    def test_missing_runtime_and_unwritable_directory_fail_open_but_ready_fails_visible(self):
        blocked = self.runtime / 'not-a-directory'
        blocked.write_text('blocked')
        env = dict(self.env, DIAKONOS_STATE_HOME=str(blocked))
        result = self.emit(env=env)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, '', ''))
        result = self.emit('READY', extra=('a' * 40, 'Cannot be published'), env=env)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.spool.exists())

    def test_state_is_independent_of_runtime_directory_and_sequence_survives_reopen(self):
        first = dict(self.env, XDG_RUNTIME_DIR=str(self.runtime / 'old-runtime'))
        second = dict(self.env, XDG_RUNTIME_DIR=str(self.runtime / 'new-runtime'))
        self.assertEqual(self.emit('Stop', env=first).returncode, 0)
        self.assertIn('APPLIED\t1', self.probe())
        self.assertEqual(self.emit('PostToolUse', env=second).returncode, 0)
        self.assertIn('APPLIED\t2', self.probe())

    def test_unclosed_stdin_is_never_read(self):
        with subprocess.Popen(['/bin/sh', str(SCRIPT), TAB, 'claude', 'dev', 'Stop'], env=self.env,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
            child.wait(timeout=2)
            self.assertEqual(child.returncode, 0)

    def test_codex_payload_is_ignored_and_only_fixed_metadata_is_published(self):
        self.assertEqual(self.emit('notify', 'codex', ('{"private":"PAYLOAD_SECRET' + 'x' * 50000 + '"}',)).returncode, 0)
        value = next((self.spool / TAB / 'pending').glob('*.event')).read_text()
        self.assertNotIn('PAYLOAD_SECRET', value)
        self.assertTrue(value.startswith('codex\tnotify\t'))


if __name__ == '__main__':
    unittest.main()
