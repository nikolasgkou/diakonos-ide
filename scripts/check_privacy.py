"""Check the tracked source snapshot without printing matching text."""
import re
import subprocess
from pathlib import Path

RULES = {
    'private key': rb'-----BEGIN (?:OPENSSH |RSA |EC |DSA |ENCRYPTED )?PRIVATE KEY-----',
    'token': rb'\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,}|AKIA[A-Z0-9]{16}|sk-[A-Za-z0-9_-]{32,})',
    'private network': rb'(?<![\d.])(?:192\.168|172\.(?:1[6-9]|2\d|3[01])|10\.\d{1,3})\.\d{1,3}\.\d{1,3}(?![\d.])',
    'home path': rb'/home/(?!ubuntu/|incompatible\b|runner/|user/)[a-z][a-z0-9_-]{2,}/',
    'private email': rb'[\w.+-]+@[\w.-]+\.(?:org|net|gr|com|io)\b',
}


def main():
    tracked = subprocess.check_output(['git', 'ls-files', '-z']).split(b'\0')
    errors = 0
    for name in filter(None, tracked):
        path = Path(name.decode())
        if path.is_symlink() or path.suffix in ('.key', '.pem', '.p12', '.sqlite') or path.name.startswith('.env'):
            print('Disallowed file type in snapshot')
            errors += 1
            continue
        data = path.read_bytes()
        for kind, pattern in RULES.items():
            if re.search(pattern, data):
                print(f'{path}: potential {kind}')
                errors += 1
    print(f'Checked {len(tracked) - 1} tracked paths, {errors} finding(s)')
    return int(bool(errors))


if __name__ == '__main__':
    raise SystemExit(main())
