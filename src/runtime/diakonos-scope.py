"""Shared names for issue-scoped and legacy managed worktrees."""
from pathlib import Path
from uuid import UUID

PROVIDERS = ('claude', 'codex')


def canonical_scope(value):
    return str(UUID(str(value)))


def agent_branch(provider, scope=None):
    if provider not in PROVIDERS:
        raise ValueError('Unknown managed agent provider')
    if scope is None:
        return f'agent/{provider}'
    return f'agent/issues/{canonical_scope(scope)}/{provider}'


def agent_worktree(project, provider, scope=None):
    branch = agent_branch(provider, scope)
    return Path(project) / '.worktrees' / branch.removeprefix('agent/')


def worktree_identity(path):
    path = Path(path).resolve()
    if path.name not in PROVIDERS:
        return path, None, None
    if path.parent.name == '.worktrees':
        return path.parent.parent, None, path.name
    if path.parent.parent.name != 'issues' or path.parent.parent.parent.name != '.worktrees':
        return path, None, None
    scope = canonical_scope(path.parent.name)
    if scope != path.parent.name:
        raise ValueError('Expected a canonical issue scope in the worktree path')
    return path.parent.parent.parent.parent, scope, path.name
