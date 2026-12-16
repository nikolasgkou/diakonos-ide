"""Exercise the ignored-path merge guard on real Git path lists."""
from pathlib import Path
from shutil import which
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / 'src/modules/supervisor/src/org/diakonos/supervisor/IgnoredMergePaths.java'
JAVA = Path(which('javac')).resolve().with_name('java')
PROBE = r'''import java.nio.file.*;
import java.util.Arrays;
import org.diakonos.supervisor.IgnoredMergePaths;
class Probe {
  public static void main(String[] args) throws Exception {
    var incoming = Arrays.asList(Files.readString(Path.of(args[0])).split(String.valueOf((char) 0)));
    var ignored = Files.readString(Path.of(args[1]));
    var overlap = IgnoredMergePaths.firstOverlap(incoming, ignored);
    if (overlap != null) System.out.print(overlap);
  }
}'''


class IgnoredMergePathsTest(unittest.TestCase):
    def test_git_paths(self):
        cases = [
            ('local.conf', 'local.conf', 'local.conf'),
            ('config/secret', 'config', 'config/secret'),
            ('config', 'config/secret', 'config'),
            ('local name\n.conf', 'local name\n.conf', 'local name.conf'),
            ('private/local.conf', 'tracked/file', ''),
            ('nested/x', 'nested/x', 'nested'),
        ]
        with tempfile.TemporaryDirectory() as temporary:
            temp = Path(temporary)
            probe = temp / 'Probe.java'
            probe.write_text(PROBE)
            subprocess.run([JAVA.with_name('javac'), '-d', temp, SOURCE, probe], check=True, timeout=60)
            for i, (ignored, incoming, expected) in enumerate(cases):
                with self.subTest(ignored=ignored, incoming=incoming):
                    repo = temp / str(i)
                    repo.mkdir()

                    def git(*args, cwd=repo):
                        return subprocess.check_output(
                            ['git', '-C', cwd, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                             '-c', 'commit.gpgSign=false', *args], stderr=subprocess.PIPE, timeout=10)

                    def write(path, content):
                        file = repo / path
                        file.parent.mkdir(parents=True, exist_ok=True)
                        file.write_text(content)

                    git('init', '-b', 'main')
                    write('.gitignore', '*\n!.gitignore\n')
                    git('add', '.gitignore')
                    git('commit', '-m', 'base')
                    git('switch', '-c', 'incoming')
                    write(incoming, 'incoming')
                    git('add', '-f', incoming)
                    git('commit', '-m', 'incoming')
                    git('switch', 'main')
                    # Git can leave empty directories after switching branches.
                    if (repo / ignored).is_dir():
                        (repo / ignored).rmdir()
                    write(ignored, 'keep')
                    if expected == 'nested':
                        nested = repo / 'nested'
                        git('init', '-b', 'main', cwd=nested)
                        git('add', 'x', cwd=nested)
                        git('commit', '-m', 'nested file', cwd=nested)
                    incoming_paths = temp / 'incoming'
                    ignored_paths = temp / 'ignored'
                    incoming_paths.write_bytes(git('diff', '--name-only', '--no-renames', '-z', 'HEAD', 'incoming'))
                    ignored_paths.write_bytes(git('ls-files', '--others', '--ignored', '--exclude-standard', '-z'))
                    if expected == 'nested':
                        self.assertIn(b'nested/\0', ignored_paths.read_bytes())
                    overlap = subprocess.check_output(
                        [JAVA, '-cp', temp, 'Probe', incoming_paths, ignored_paths], text=True, timeout=10)
                    self.assertEqual(overlap, expected)
                    if not expected:
                        git('merge', '--no-ff', '--no-overwrite-ignore', '--no-edit', 'incoming')
                        self.assertEqual((repo / incoming).read_text(), 'incoming')
                    self.assertEqual((repo / ignored).read_text(), 'keep')
