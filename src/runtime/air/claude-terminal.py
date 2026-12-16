#!/usr/bin/env python3
"""Launch the configured Claude CLI for Air and reattach by native session UUID."""
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import uuid


def session_id(arguments):
    options = iter(arguments)
    for arg in options:
        if arg == '--':
            break
        if arg in ('--session-id', '--resume', '-r'):
            value = next(options, '')
            try:
                return str(uuid.UUID(value))
            except ValueError:
                raise ValueError('Air terminal attachment requires a native session UUID') from None
    return None


def managed_terminal(controller, args, session):
    """Attach to the M5 unit for this managed worktree. Preserve its launch policy."""
    channel = os.environ.get('DIAKONOS_CHANNEL', 'dev')
    if channel not in ('stable', 'dev'):
        raise ValueError('Unknown channel')
    cwd = Path.cwd().resolve()
    project, scope, provider = controller['scope_api']()['worktree_identity'](cwd)
    if provider != 'claude':
        raise ValueError('Open the managed Claude worktree in Air')
    if project != Path(os.environ['DIAKONOS_AIR_PROJECT']).resolve():
        raise ValueError('Open this project with its own Diakonos launcher')
    native = []
    options = iter(args)
    for option in options:
        if option in ('--session-id', '--resume', '-r'):
            native.extend([option, next(options)])
        elif option == '--settings':
            # M5 supplies its own guest settings and hooks.
            next(options)
        elif option == '--':
            native.extend(['--', *options])
            break
        else:
            raise ValueError(f'Unsupported Air terminal option: {option}')
    _, unit, directory = controller['identity'](project, channel, 'claude', scope)
    with controller['agent_lock'](project, 'claude', scope):
        if controller['active'](unit):
            launch = json.loads((directory/'claude-launch.json').read_text())
            if launch.get('air_session') != session or launch.get('worktree') != str(cwd):
                raise ValueError('A different Claude unit is already running for this worktree')
        else:
            other = 'dev' if channel == 'stable' else 'stable'
            if controller['busy'](controller['identity'](project, other, 'claude', scope)[1]):
                raise ValueError('The other channel already owns this Claude worktree')
            controller['start_locked'](project, channel, 'claude', cwd, {'session':session,'arguments':native}, scope)
    controller['attach'](str(controller['ROOT']/'tools/dtach-0.9/bin/dtach'), directory/'claude.sock')


def main():
    base = Path(__file__).resolve().parent.parent
    controller = runpy.run_path(str(base/'diakonos-agent.py'))
    args = sys.argv[1:]
    session = session_id(args)
    if args in (['--version'], ['-v']):
        version = json.loads((base/'toolchain.json').read_text())['directory']
        binary = controller['ROOT']/'agents'/version/'bin/claude'
        os.execv(binary, [str(binary), *args])
    if not session or not os.isatty(0):
        # Air Chat and existing ACP adapters keep their own original CLI.
        previous = os.environ.get('DIAKONOS_AIR_PREVIOUS_CLAUDE')
        if previous and Path(previous).is_absolute() and Path(previous).resolve() != Path(__file__).resolve():
            os.execve(previous, [previous, *args], {k:v for k,v in os.environ.items()
                                   if k not in ('CODEX_HOME', 'CLAUDE_CONFIG_DIR', 'CLAUDE_CODE_EXECUTABLE')})
        raise ValueError('Expected an interactive Claude Air terminal session')
    managed_terminal(controller, args, session)


if __name__ == '__main__':
    try:
        main()
    except (KeyError, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        sys.exit(f'Diakonos Claude terminal: {exc}')
