#!/usr/bin/env python3
"""Build the self-contained Python sidecar that ships inside the desktop app."""

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DESKTOP = ROOT / 'desktop'
BINARIES = DESKTOP / 'binaries'
DATA = ('dashboard', 'chrome-monitor', 'applicants.example.json', 'proxies.example.txt')
COLLECT = ('google.cloud.firestore', 'google.auth', 'google.api_core', 'grpc', 'certifi')


def host_triple():
    output = subprocess.run(['rustc', '-vV'], capture_output=True, text=True, check=True).stdout
    for line in output.splitlines():
        if line.startswith('host: '):
            return line.split(': ', 1)[1].strip()
    raise SystemExit('Could not detect the Rust target triple; install Rust first.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--key', type=Path, help='Bundle this Firestore service-account file')
    parser.add_argument('--environment', type=Path, help='Import a requirements file before building')
    args = parser.parse_args()
    if args.environment:
        python = args.environment / 'bin' / 'python'
        if python.exists():
            os.execv(str(python), [str(python), str(Path(__file__).resolve()), *sys.argv[1:]])
    key = args.key or (ROOT / 'firestore-service-account.json' if (ROOT / 'firestore-service-account.json').is_file() else None)
    triple = host_triple()
    BINARIES.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='spain-sidecar-') as temporary:
        staging = Path(temporary)
        command = [sys.executable, '-m', 'PyInstaller', '--noconfirm', '--clean', '--onefile',
                   '--name', 'spain-monitor', '--paths', str(ROOT),
                   '--distpath', str(staging / 'dist'), '--workpath', str(staging / 'build'),
                   '--specpath', str(staging), '--log-level', 'WARN']
        for name in DATA:
            destination = name if (ROOT / name).is_dir() else '.'
            command.extend(['--add-data', f'{ROOT / name}{os.pathsep}{destination}'])
        if key is not None:
            command.extend(['--add-data', f'{key}{os.pathsep}.'])
        for module in COLLECT:
            command.extend(['--collect-all', module])
        command.append(str(DESKTOP / 'sidecar.py'))
        subprocess.run(command, check=True, cwd=ROOT)
        built = staging / 'dist' / ('spain-monitor.exe' if os.name == 'nt' else 'spain-monitor')
        target = BINARIES / f'spain-monitor-{triple}'
        shutil.copy2(built, target)
        target.chmod(0o755)
        print(f'Bundled sidecar: {target.relative_to(ROOT)} ({target.stat().st_size // (1024 * 1024)} MB, '
              f'Firestore key {"bundled" if key is not None else "not bundled"})')


if __name__ == '__main__':
    main()
