"""Provision guest build tools during a managed environment's stopped-to-running start."""
import json
import os
from pathlib import Path
import subprocess

# Stdin carries the literal guest build wrapper.
INSTALL = r'''
import json
import os
from pathlib import Path
import pwd
import subprocess
import sys
import tempfile
import time

uid = int(sys.argv[1])
user = pwd.getpwuid(uid).pw_name
if uid == 0 or Path('/run/systemd/container').read_text().strip() != 'lxc':
    sys.exit('Expected an Incus guest and a non-root developer account')

def install(path, content, mode):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        temporary = Path(out.name)
        try:
            out.write(content.encode('utf-8'))
            out.flush()
            os.fchmod(out.fileno(), mode)
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)

helper = json.load(sys.stdin)
install(Path('/usr/local/bin/diakonos-build'), helper, 0o755)

deadline = time.monotonic() + 25
while True:
    linger = subprocess.run(['/usr/bin/loginctl', 'enable-linger', user], capture_output=True, text=True)
    if linger.returncode == 0:
        break
    if time.monotonic() >= deadline:
        sys.exit('Guest logind unavailable: ' + linger.stderr.strip())
    time.sleep(.25)
subprocess.run(['/usr/bin/systemctl', 'start', f'user@{uid}.service'], check=True)
# Drop privileges before contacting the developer's bus or loading user units.
account = pwd.getpwuid(uid)
os.initgroups(user, account.pw_gid)
os.setgid(account.pw_gid)
os.setuid(uid)
runtime = f'/run/user/{uid}'
env = dict(PATH='/usr/bin:/bin', HOME=account.pw_dir, USER=user, LOGNAME=user,
           XDG_RUNTIME_DIR=runtime, DBUS_SESSION_BUS_ADDRESS=f'unix:path={runtime}/bus')
subprocess.run(['/usr/bin/systemctl', '--user', 'daemon-reload'], env=env, check=True)
'''


def provision(settings, name):
    """Call under the controller's project lock after starting its verified instance."""
    directory = Path(__file__).resolve().parent
    payload = (directory / 'diakonos-guest-build.py').read_text(encoding='utf-8')
    command = [*settings['incus'], '--project', settings['project'], 'exec', name,
               '--mode', 'non-interactive', '--', '/usr/bin/python3', '-I', '-c', INSTALL, str(os.getuid())]
    result = subprocess.run(command, input=json.dumps(payload), text=True, capture_output=True, timeout=55)
    if result.returncode:
        raise RuntimeError(f'Guest build provisioning failed: {result.stderr.strip()[:800]}')
