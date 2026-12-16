#!/usr/bin/env python3
"""Run one heavy command inside build.sh's 12 GiB systemd scope."""
import json
import getpass
import os
from pathlib import Path
import resource
import shutil
import signal
import subprocess
import sys
import time

GIB = 1024 ** 3
DEV = Path.home() / '.local/lib/diakonos-dev'


def available():
    return int(next(line.split()[1] for line in Path('/proc/meminfo').read_text().splitlines()
                    if line.startswith('MemAvailable:'))) * 1024


def main():
    if '--' not in sys.argv:
        raise SystemExit('usage: guard.py LABEL -- COMMAND [ARGS...]')
    label = sys.argv[1]
    command = sys.argv[sys.argv.index('--') + 1:]
    tmp = DEV / 'tmp'
    tmp.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    relative = next(x.split(':', 2)[2] for x in Path('/proc/self/cgroup').read_text().splitlines()
                    if x.startswith('0::'))
    cgroup = Path('/sys/fs/cgroup') / relative.lstrip('/')
    if (cgroup / 'memory.max').read_text().strip() != str(12 * GIB):
        raise SystemExit('refusing heavy run outside a 12 GiB scope')
    if (cgroup / 'memory.swap.max').read_text().strip() != '0':
        raise SystemExit('refusing heavy run with swap enabled')
    records = []
    peak = 0
    owned_pids = set()
    status = 1
    try:
        for attempt in range(2):
            disk = shutil.disk_usage('/home').free
            mem = available()
            print(f'[guard] preflight available={mem / GIB:.2f} GiB disk={disk / GIB:.2f} GiB', flush=True)
            processes = subprocess.check_output(['ps', '-eo', 'pid,comm,rss', '--sort=-rss'], text=True)
            print('\n'.join(processes.splitlines()[:9]), flush=True)
            if disk < 15_000_000_000:
                raise RuntimeError('/home free space below 15 GB; stopped')
            if mem < 5 * GIB:
                raise RuntimeError('less than 5 GiB available; user must choose whether to close programs')
            heap = '2g' if attempt == 0 else '1536m'
            ram = min(4096 if attempt == 0 else 2048, int(mem / 1024 ** 2) - 3072)
            env = dict(os.environ, DIAKONOS_HEAP=heap, DIAKONOS_JOBS='1', DIAKONOS_WORKERS='1',
                       DIAKONOS_RAM_MB=str(ram), TMPDIR=str(tmp), XDG_CACHE_HOME=str(DEV / 'cache'),
                       JAVA_TOOL_OPTIONS=f'-Djava.io.tmpdir={tmp}',
                       BAZELISK_HOME=str(DEV / 'bazelisk'),
                       TEMP=str(tmp), TMP=str(tmp), TEST_TMPDIR=str(tmp))
            settings = dict(attempt=attempt + 1, heap=heap, jobs=1, workers=1, action_ram_mb=ram,
                            available_bytes=mem, disk_free_bytes=disk)
            print('[guard] settings ' + json.dumps(settings), flush=True)
            child = subprocess.Popen(command, env=env, start_new_session=True)
            reason = None
            try:
                while child.poll() is None:
                    if (cgroup / 'cgroup.procs').exists():
                        owned_pids.update((cgroup / 'cgroup.procs').read_text().split())
                    current = int((cgroup / 'memory.current').read_text())
                    peak = max(peak, current)
                    if shutil.disk_usage('/home').free < 15_000_000_000:
                        reason = 'disk below 15 GB'
                    elif available() < 1536 * 1024 ** 2 or current > 10.5 * GIB:
                        reason = 'memory headroom low'
                    if reason:
                        print(f'[guard] {reason}; interrupting owned process group', flush=True)
                        os.killpg(child.pid, signal.SIGINT)
                        try:
                            child.wait(timeout=45)
                        except subprocess.TimeoutExpired:
                            os.killpg(child.pid, signal.SIGTERM)
                            try:
                                child.wait(timeout=15)
                            except subprocess.TimeoutExpired:
                                os.killpg(child.pid, signal.SIGKILL)
                                child.wait()
                        break
                    time.sleep(2)
            except BaseException:
                if child.poll() is None:
                    os.killpg(child.pid, signal.SIGTERM)
                    child.wait()
                raise
            settings.update(returncode=child.returncode, stopped_reason=reason)
            records.append(settings)
            status = child.returncode or (75 if reason else 0)
            if reason != 'memory headroom low' or attempt == 1:
                break
            print('[guard] retrying with smaller heap and action budget', flush=True)
    finally:
        peak = max(peak, int((cgroup / 'memory.peak').read_text()))
        outside_removed = []
        # HotSpot perf/attach files can use /tmp even when java.io.tmpdir is set.
        # Only remove known scoped PIDs after they have exited, never other programs' files.
        for pid in owned_pids:
            if Path('/proc', pid).exists():
                continue
            for path in [Path('/tmp', f'hsperfdata_{getpass.getuser()}', pid),
                         Path('/tmp', f'.java_pid{pid}'), Path('/tmp', f'.attach_pid{pid}')]:
                if path.is_file() and path.lstat().st_uid == os.getuid():
                    path.unlink()
                    outside_removed.append(str(path))
        freed = sum(p.stat().st_size for p in tmp.rglob('*') if p.is_file() and not p.is_symlink())
        shutil.rmtree(tmp)
        tmp.mkdir()
        result = dict(label=label, elapsed_seconds=time.monotonic() - started, peak_scope_bytes=peak,
                      peak_child_rss_kib=resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss,
                      temp_bytes_removed=freed, outside_temp_removed=outside_removed,
                      attempts=records, returncode=status)
        if (cgroup / 'memory.events').exists():
            result['memory_events'] = dict(line.split() for line in (cgroup / 'memory.events').read_text().splitlines())
        logs = DEV / 'logs'
        logs.mkdir(exist_ok=True)
        (logs / f'{label}-{time.time_ns()}.json').write_text(json.dumps(result, indent=2) + '\n')
        print('[guard] result ' + json.dumps(result), flush=True)
    return status if status >= 0 else 128 - status


if __name__ == '__main__':
    sys.exit(main())
