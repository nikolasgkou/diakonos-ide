"""Read product-owned local stdio definitions from common, profile and project mcp.json files.

Each file contains {"servers": {"name": {"command": "/absolute/guest/executable", "args": []}}}.
A later layer replaces the whole named entry; {"enabled": false} disables it. Guest executables
must be root-owned and unmodifiable by project processes. No host-native configuration is imported.
"""
import json
import os
from pathlib import Path
import re
import stat


def mcp_entries(document):
    if not isinstance(document, dict) or set(document) != {'servers'} or not isinstance(document['servers'], dict):
        raise ValueError('MCP settings require a servers object')
    for name, entry in document['servers'].items():
        if not re.fullmatch(r'[A-Za-z0-9_-]+', name) or not isinstance(entry, dict):
            raise ValueError('Invalid MCP server name or definition')
        if set(entry) == {'enabled'} and entry['enabled'] is False:
            continue
        command = entry.get('command')
        args = entry.get('args', [])
        if (set(entry) - {'command', 'args'} or not isinstance(command, str) or not Path(command).is_absolute()
                or '..' in Path(command).parts or '\0' in command or not isinstance(args, list)
                or any(not isinstance(arg, str) or '\0' in arg for arg in args)):
            raise ValueError(f'MCP server {name} requires an absolute guest command and optional string arguments')
    return document['servers']


def read_mcp(path):
    if path.parent.resolve() != path.parent:
        raise ValueError('MCP settings cannot be read through a linked directory')
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, 'r', encoding='utf-8') as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or info.st_mode & 0o022):
            raise ValueError('MCP settings must be an owned regular file')
        document = json.load(stream)
    mcp_entries(document)
    return document


def selected_mcp(config_root, key, profile="P"):
    sources = []
    entries = {}
    for directory in (config_root, config_root / 'profiles' / profile, config_root / 'projects' / key):
        source = directory / 'mcp.json'
        document = read_mcp(source)
        if document is None:
            continue
        entries.update(document['servers'])
        sources.append(str(source))
    return {'sources': sources, 'servers': {n: {'command': v['command'], 'args': v.get('args', [])}
                                            for n, v in entries.items() if 'command' in v},
            'disabled': sorted(n for n, v in entries.items() if 'command' not in v)}
