#!/usr/bin/env python3
"""Publish an explicit unit of work. Local Git reads only; integration mutates through git4idea."""
import argparse
import hashlib
import importlib.util
import os
from pathlib import Path
import subprocess
import sys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--channel', choices=['stable', 'dev'], default=os.environ.get('DIAKONOS_CHANNEL', 'stable'))
    parser.add_argument('summary')
    args = parser.parse_args()
    summary = args.summary.strip()
    if not summary or any(ord(c) < 32 or ord(c) == 127 for c in summary) or len(summary.encode()) > 1024:
        raise RuntimeError('Summary must be one non-empty line without control characters (at most 1024 UTF-8 bytes)')
    env = dict(os.environ, GIT_OPTIONAL_LOCKS='0')

    def git(cwd, *arguments):
        return subprocess.check_output(['git', '-C', str(cwd), *arguments], env=env, text=True,
                                       stderr=subprocess.PIPE).rstrip('\n')

    worktree = Path(git(Path.cwd(), 'rev-parse', '--show-toplevel')).resolve(strict=True)
    agent = os.environ.get('DIAKONOS_AGENT', worktree.name)
    helper = Path(__file__).with_name('diakonos-scope.py')
    scope = None
    if helper.is_file():
        spec = importlib.util.spec_from_file_location('diakonos_scope', helper)
        scope_names = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(scope_names)
        project, scope, provider = scope_names.worktree_identity(worktree)
        if provider != agent:
            raise RuntimeError('Run diakonos-ready inside the matching Diakonos provider worktree')
        expected_branch = scope_names.agent_branch(agent, scope)
    else:
        if agent not in ('claude', 'codex') or worktree.parent.name != '.worktrees' or worktree.name != agent:
            raise RuntimeError('Run diakonos-ready inside a Diakonos agent worktree')
        project, expected_branch = worktree.parent.parent, 'agent/' + agent
    project = project.resolve(strict=True)
    declared = os.environ.get('DIAKONOS_PROJECT')
    if declared and Path(declared).resolve(strict=True) != project:
        raise RuntimeError('Current worktree does not belong to this agent unit')
    if git(worktree, 'rev-parse', '--path-format=absolute', '--git-common-dir') != git(project, 'rev-parse', '--path-format=absolute', '--git-common-dir'):
        raise RuntimeError('Agent and main must belong to the same repository')
    if git(worktree, 'symbolic-ref', '--quiet', '--short', 'HEAD') != expected_branch:
        raise RuntimeError('Check out the expected ' + expected_branch + ' branch before publishing')
    if scope is not None:
        # The merge gate stays the authority; this only refuses early with the reason.
        # The host build ships diakonos-collab.py; the guest runtime installs it as diakonos-collab.
        collab = next((path for path in (Path(__file__).with_name('diakonos-collab'),
                                         Path(__file__).with_name('diakonos-collab.py')) if path.is_file()), None)
        if collab is None:
            raise RuntimeError('Cannot find diakonos-collab beside diakonos-ready')
        check = subprocess.run([sys.executable, '-I', str(collab), 'check-writer'], cwd=worktree, env=env,
                               capture_output=True, text=True)
        if check.returncode:
            raise RuntimeError((check.stderr.strip().removeprefix('Diakonos collaboration: ') or
                                'Cannot confirm the issue writer'))
    head = git(worktree, 'rev-parse', '--verify', 'HEAD')
    if git(worktree, 'status', '--porcelain=v1', '-z', '--untracked-files=normal'):
        raise RuntimeError('Worktree has uncommitted changes; commit them before running diakonos-ready')
    main_head = git(project, 'rev-parse', '--verify', 'HEAD')
    result = subprocess.run(['git', '-C', str(worktree), 'merge-base', '--is-ancestor', head, main_head],
                            env=env, capture_output=True)
    if result.returncode == 0:
        raise RuntimeError('Agent HEAD is already included in main; nothing is ready to integrate')
    if result.returncode != 1:
        raise RuntimeError('Cannot compare agent HEAD with main; repository left untouched')
    if git(worktree, 'rev-parse', '--verify', 'HEAD') != head:
        raise RuntimeError('Agent HEAD changed during readiness check; retry')
    key = hashlib.sha256(os.fsencode(project)).hexdigest()[:16]
    producer = Path(__file__).with_name('diakonos-hook.sh')
    result = subprocess.run(['/bin/sh', str(producer), key, agent, args.channel, 'READY', head, summary, scope or ''], env=env)
    if result.returncode:
        raise RuntimeError('Cannot persist READY in the runtime spool; fix its permissions and retry diakonos-ready')
    print(f'Ready {expected_branch} {head}: {summary}')


if __name__ == '__main__':
    try:
        main()
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        print('Diakonos ready: ' + str(error), file=sys.stderr)
        raise SystemExit(1)
