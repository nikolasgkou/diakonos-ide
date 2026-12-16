#!/usr/bin/python3 -I
"""Git4Idea transport. Keep IDE callback capabilities on the desktop side."""
import contextlib
import hashlib
import filecmp
import os
from pathlib import Path
import re
import runpy
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import uuid

GUEST = Path('/mnt/diakonos-git')
LIMIT = 8 * 1024 * 1024
CALLBACKS = {
    'GIT_ASKPASS': ('INTELLIJ_GIT_ASKPASS_HANDLER', 'INTELLIJ_GIT_ASKPASS_PORT', 'gitAskPass'),
    'SSH_ASKPASS': ('INTELLIJ_SSH_ASKPASS_HANDLER', 'INTELLIJ_SSH_ASKPASS_PORT', 'askPass'),
    'GIT_EDITOR': ('INTELLIJ_REBASE_HANDER_NO', 'INTELLIJ_REBASE_HANDER_PORT', 'gitEditor'),
}


def read_limited(stream):
    data = stream.read(LIMIT + 1)
    if len(data) > LIMIT:
        raise ValueError('Git callback or message exceeds the size limit')
    return data


def guest_callback(kind, argument):
    # All paths originating in the guest are opened *in the guest*. Only the
    # contents of an editor buffer reach the portal.
    if kind == 'GIT_EDITOR':
        with open(argument, 'rb') as source:
            body = read_limited(source)
    else:
        body = argument.encode()
    with socket.socket(socket.AF_UNIX) as client:
        client.connect(str(Path(sys.argv[0]).with_name('callback.sock')))
        client.sendall(kind.encode() + b'\n' + body)
        client.shutdown(socket.SHUT_WR)
        with client.makefile('rb') as stream:
            if stream.read(1) != b'0':
                return 1
            result = read_limited(stream)
    if kind == 'GIT_EDITOR':
        Path(argument).write_bytes(result)
    else:
        sys.stdout.buffer.write(result)
    return 0


def endpoints(environment):
    result = {}
    for kind, (handler, port, endpoint) in CALLBACKS.items():
        if handler not in environment and port not in environment:
            continue
        token = uuid.UUID(environment[handler])
        number = int(environment[port])
        if not 1024 <= number <= 65535:
            raise ValueError('Invalid IDE callback port')
        result[kind] = (number, f'/api/{endpoint}?handlerId={token}')
    return result


def ide_request(endpoint, body):
    import http.client
    import ssl

    # The IDE generates its own loopback certificate. Its command-specific UUID
    # and destination come from the launching IDE and never cross into the guest.
    port, path = endpoint
    connection = http.client.HTTPSConnection('127.0.0.1', port, context=ssl._create_unverified_context())
    try:
        connection.request('POST', path, body)
        response = connection.getresponse()
        if response.status == 204:
            return None
        if response.status != 200:
            raise ValueError('IDE rejected the callback')
        return read_limited(response)
    finally:
        connection.close()


def answer(kind, endpoint, body):
    if kind == 'GIT_EDITOR':
        # Keep the native handler's file outside both the project and shared
        # disk. Its repository context was registered by Git4Idea at launch.
        with tempfile.TemporaryDirectory() as directory:
            document = Path(directory) / 'git-editor-buffer'
            document.write_bytes(body)
            result = ide_request(endpoint, f'{document}\n{directory}'.encode())
            if result != b'0':
                return b'1'
            with document.open('rb') as source:
                return b'0' + read_limited(source)
    result = ide_request(endpoint, body)
    if result is None:
        return b'0' if kind == 'GIT_ASKPASS' else b'1'
    return b'0' + result + b'\n'


def guest_index(directory, args):
    # Git creates a sibling .lock file; both must live on writable guest storage.
    with tempfile.TemporaryDirectory() as temporary:
        index = Path(temporary) / 'index'
        if (directory / 'index-input').is_file():
            shutil.copyfile(directory / 'index-input', index)
        env = dict(os.environ, GIT_INDEX_FILE=str(index))
        code = subprocess.call(['git', *args], env=env)
        with socket.socket(socket.AF_UNIX) as client:
            client.connect(str(directory / 'callback.sock'))
            client.sendall(b'index-present\n' if index.is_file() else b'index-absent\n')
            if index.is_file():
                with index.open('rb') as source, client.makefile('wb') as out:
                    shutil.copyfileobj(source, out)
            client.shutdown(socket.SHUT_WR)
            if client.recv(1) != b'0':
                raise ValueError('Could not return the temporary Git index')
        return code


class HostIndex:
    def __init__(self, path, directory, stack):
        self.path = path
        self.lock = path.with_name(path.name + '.lock')
        fd = os.open(self.lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        self.owns_lock = True
        stack.callback(self.cleanup)
        self.output = stack.enter_context(os.fdopen(fd, 'wb'))
        self.input = directory / 'index-input'
        self.result = None
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return
        with os.fdopen(fd, 'rb') as source:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                raise ValueError('Invalid IDE index file')
            os.fchmod(self.output.fileno(), stat.S_IMODE(info.st_mode) & 0o777)
            with self.input.open('wb') as target:
                shutil.copyfileobj(source, target)

    def receive(self, present, stream):
        if self.result is not None:
            raise ValueError('Duplicate index result')
        if present:
            shutil.copyfileobj(stream, self.output)
            self.output.flush()
        self.result = present

    def cleanup(self):
        if self.owns_lock:
            self.lock.unlink(missing_ok=True)

    def finish(self):
        if self.result is None:
            raise ValueError('Git finished without returning its temporary index')
        if self.result:
            if not self.input.exists() or not filecmp.cmp(self.input, self.lock, shallow=False):
                os.replace(self.lock, self.path)
                self.owns_lock = False
        elif self.input.exists():
            self.path.unlink()


def serve(listener, routes, index):
    import http.client

    while True:
        try:
            client, _ = listener.accept()
        except OSError:
            return
        with client:
            try:
                with client.makefile('rb') as stream:
                    kind = stream.readline(32).rstrip(b'\n').decode('ascii')
                    if index is not None and kind in ('index-present', 'index-absent'):
                        index.receive(kind == 'index-present', stream)
                        response = b'0'
                    else:
                        response = answer(kind, routes[kind], read_limited(stream))
                client.sendall(response)
            except (KeyError, OSError, ValueError, http.client.HTTPException):
                with contextlib.suppress(OSError):
                    client.sendall(b'1')


def attach_callbacks(stack, directory, routes, env, index):
    guest = GUEST / directory.name
    for kind in routes:
        helper = directory / kind
        shutil.copyfile(__file__, helper)
        helper.chmod(0o700)
        env[kind] = str(guest / kind)
    if 'SSH_ASKPASS' in routes:
        env.update(SSH_ASKPASS_REQUIRE='force', DISPLAY=':0')
    listener = stack.enter_context(socket.socket(socket.AF_UNIX))
    # Host project state paths can exceed Linux's Unix socket address limit.
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        listener.bind(f'/proc/self/fd/{fd}/callback.sock')
    finally:
        os.close(fd)
    listener.listen(4)
    threading.Thread(target=serve, args=(listener, routes, index), daemon=True).start()


def message_options(args, project, temp_roots):
    # Git4Idea emits literal -F <path> for commit/tag messages. Restrict
    # transfers to its generated file names in the installing IDE's temp roots.
    options = []
    for index, value in enumerate(args):
        if value == '--':
            break
        if value not in ('-F', '--file') or index + 1 == len(args):
            continue
        path = Path(args[index + 1])
        if not path.is_absolute() or path.is_relative_to(project):
            continue
        if (path.parent.resolve() not in temp_roots or
                not re.fullmatch(r'git-(commit-msg|tag-message)-[^/]*\.txt', path.name)):
            raise ValueError('Unsupported external Git message path')
        options.append((index + 1, path))
    return options


def run_git(project, temp_roots, args):
    cwd = project if args == ['--version'] else Path.cwd()
    if not cwd.is_relative_to(project):
        raise ValueError('Git working directory is outside the managed project')
    key = hashlib.sha256(os.fsencode(project)).hexdigest()[:16]
    scratch = Path.home() / '.local/state/diakonos/environments/git-bridge' / ('dk-' + key)
    controller = Path(__file__).with_name('diakonos-env.py')
    routes = endpoints(os.environ)
    env = {key: os.environ[key] for key in ('GIT_OPTIONAL_LOCKS', 'GIT_TERMINAL_PROMPT') if key in os.environ}
    external_index = None
    if 'GIT_INDEX_FILE' in os.environ:
        path = cwd / os.environ['GIT_INDEX_FILE']
        if path.resolve().is_relative_to(project):
            env['GIT_INDEX_FILE'] = str(path.resolve())
        elif path.parent.resolve() in temp_roots and path.name not in ('.', '..') and not path.is_symlink():
            external_index = path
        else:
            raise ValueError('Alternate Git index must be in the managed project or an IDE temp directory')
    messages = message_options(args, project, temp_roots)
    with contextlib.ExitStack() as stack:
        guest_command = ['git', *args]
        index = None
        if routes or messages or external_index:
            directory = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=scratch)))
            for number, (position, path) in enumerate(messages):
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, 'rb') as source:
                    info = os.fstat(fd)
                    if info.st_uid != os.getuid() or not stat.S_ISREG(info.st_mode):
                        raise ValueError('Invalid IDE message file')
                    target = directory / f'message-{number}'
                    target.write_bytes(read_limited(source))
                    args[position] = str(GUEST / directory.name / target.name)
            guest_command = ['git', *args]
            if external_index:
                index = HostIndex(external_index, directory, stack)
                helper = directory / 'git-index'
                shutil.copyfile(__file__, helper)
                helper.chmod(0o700)
                guest_command = [str(GUEST / directory.name / helper.name), *args]
            if routes or index:
                attach_callbacks(stack, directory, routes, env, index)
        guest_git = ['/usr/bin/env', *(f'{key}={value}' for key, value in env.items()), *guest_command]
        runtime = runpy.run_path(str(controller))
        cmd = runtime['guest_command'](runtime['config'](), project, cwd, guest_git)
        if not routes and not messages and not index:
            os.execvp(cmd[0], cmd)
        with subprocess.Popen(cmd) as process:
            # Git4Idea cancels the launcher PID. Forward cancellation to the Incus client.
            old = signal.signal(signal.SIGTERM, lambda *_: process.terminate())
            try:
                code = process.wait()
                if index:
                    index.finish()
                return code
            finally:
                signal.signal(signal.SIGTERM, old)


if __name__ == '__main__':
    try:
        role = Path(sys.argv[0]).name
        if role == 'git-index':
            code = guest_index(Path(sys.argv[0]).parent, sys.argv[1:])
        elif role in CALLBACKS:
            code = guest_callback(role, sys.argv[1])
        else:
            project = Path(sys.argv[1]).resolve(strict=True)
            roots = {Path(arg).resolve() for arg in sys.argv[2:4]}
            code = run_git(project, roots, sys.argv[4:])
    except (OSError, RuntimeError, ValueError, KeyError, IndexError, subprocess.SubprocessError) as error:
        print(f'Diakonos Git: {error}', file=sys.stderr)
        code = 1
    sys.exit(code)
