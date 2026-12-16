#!/usr/bin/env python3
"""Run a build outside the agent's cgroup, inside Diakonos's shared build budget."""
import os
from pathlib import Path
import runpy
import subprocess
import sys


def main():
    if len(sys.argv) < 2 or sys.argv[1] in ('-h', '--help'):
        print('usage: diakonos-build COMMAND [ARG ...]\n'
              'Shared limit: 12 GiB, no swap.\n'
              'Commands run in diakonos-builds.slice, outside the agent limit.')
        return 0 if len(sys.argv) > 1 else 2
    cwd = Path.cwd()
    controller = Path(__file__).with_name('diakonos-env.py')
    worker = controller.with_name('diakonos-build-worker.py')
    runtime = runpy.run_path(str(controller))
    for parent in (cwd, *cwd.parents):
        _, key = runtime['project_key'](parent)
        if runtime['enrollment'](key).exists():
            arguments = sys.argv[1:]
            if arguments[:1] == ['--channel']:
                if arguments[1:2] not in (['dev'], ['stable']):
                    raise SystemExit('Expected --channel dev or stable')
                arguments = arguments[2:]
            if arguments[:1] == ['--']:
                arguments = arguments[1:]
            if not arguments:
                raise SystemExit('Missing build command')
            os.execv('/usr/bin/python3', ['python3', '-I', str(worker), 'run', str(parent),
                                         '--cwd', str(cwd), '--', *arguments])
    if cwd.is_relative_to(Path.home() / '.local/share/diakonos/projects'):
        raise SystemExit('Managed project has no build environment enrollment')
    # Runtime properties belong to systemd, with no user unit file or repository file.
    subprocess.run(['systemctl', '--user', 'set-property', '--runtime', 'diakonos-builds.slice',
                    'MemoryMax=12G', 'MemorySwapMax=0'], check=True)
    # OOMPolicy is a scope/service property, not a slice property. Applying it to each
    # build scope keeps a killed tool from stopping its siblings; the slice shares the cap.
    command = ['systemd-run', '--user', '--scope', '--quiet', '--slice=diakonos-builds.slice',
               '--property=OOMPolicy=continue', '--property=MemorySwapMax=0', '--', *sys.argv[1:]]
    os.execvp(command[0], command)


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (OSError, subprocess.SubprocessError) as error:
        raise SystemExit(f'Diakonos build: {error}')
