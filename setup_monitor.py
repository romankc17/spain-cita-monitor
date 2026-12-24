"""Install and start the Spain Monitor on macOS or Linux."""

import argparse
import getpass
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent
VENV = ROOT / '.venv'
CONFIG = ROOT / '.spain-database-url'
CERTIFICATE = 'supabase/prod-ca-2021.crt'


def install_dependencies():
    python = VENV / 'bin/python'
    if not python.exists():
        subprocess.run([sys.executable, '-m', 'venv', str(VENV)], check=True)
    if Path(sys.prefix).resolve() != VENV.resolve():
        os.execv(python, [str(python), str(__file__), *sys.argv[1:]])
    subprocess.run([sys.executable, '-m', 'pip', 'install', '--disable-pip-version-check',
                    '--quiet', '-r', str(ROOT / 'requirements.txt')], check=True)


def save_private(path, data):
    with path.open('xb') as stream:
        stream.write(data)
    path.chmod(0o600)


def connect(config_dir):
    from shared_database import SharedDatabase

    source = CONFIG if CONFIG.exists() else config_dir / CONFIG.name
    if source.is_file():
        url = source.read_text().strip()
    elif os.environ.get('SPAIN_DATABASE_URL'):
        url = os.environ['SPAIN_DATABASE_URL'].strip()
    elif sys.stdin.isatty():
        url = getpass.getpass('Paste the Spain Monitor connection string (hidden): ').strip()
    else:
        raise SystemExit('Provide .spain-database-url or SPAIN_DATABASE_URL.')

    try:
        parsed = urlsplit(url)
        options = parse_qs(parsed.query)
        valid = (parsed.scheme == 'postgresql' and re.fullmatch(r'aws-[0-9]+-[a-z0-9-]+[.]pooler[.]supabase[.]com', parsed.hostname or '') and parsed.port == 5432
                 and re.fullmatch(r'spain_runner[.][a-z0-9]{20}', parsed.username or '') and parsed.password and parsed.path == '/postgres'
                 and options == {'sslmode': ['verify-full'], 'sslrootcert': [CERTIFICATE]})
    except ValueError:
        valid = False
    if not valid:
        raise SystemExit('Use the original .spain-database-url from the Spain Monitor Mac.')
    if not (ROOT / CERTIFICATE).is_file():
        raise SystemExit(f'Missing {CERTIFICATE}. Restore it from the setup archive.')
    database = SharedDatabase(url)
    database.check()
    if not CONFIG.exists():
        save_private(CONFIG, (url + '\n').encode())
    CONFIG.chmod(0o600)
    # The runner reads the private file, so Chrome never inherits the database URL.
    os.environ.pop('SPAIN_DATABASE_URL', None)
    print('Connected to Spain Monitor on Supabase.', flush=True)
    return database


def configure_inputs(config_dir, province, database):
    from cita_monitor import load_roster
    from monitor_settings import read_location

    target = ROOT / 'applicants.json'
    if not target.exists():
        source = config_dir / target.name
        if not source.is_file():
            raise SystemExit('Missing applicants.json. Copy it here or use --config-dir.')
        save_private(target, source.read_bytes())
    target.chmod(0o600)
    roster = load_roster(target)
    runtime = ROOT / 'tmp' / f'proxy-monitor-{province.lower()}'
    location = read_location(runtime, province)
    # The existing browser bridge reads the Barcelona record for either location.
    if not any(entry.get('province_code') == 8 for entry in roster):
        raise SystemExit('applicants.json needs the Barcelona applicant (province_code 8).')
    proxies = database.read_proxies()
    if not any(enabled for _, _, enabled in proxies):
        raise SystemExit('Supabase has no enabled proxies.')
    for _, proxy, _ in proxies:
        parsed = urlsplit(proxy)
        if parsed.scheme not in {'http', 'https'} or not parsed.hostname or not parsed.username:
            raise SystemExit('Supabase must contain authenticated HTTP(S) proxies.')
    print(f'Loaded {len(proxies)} proxies from Supabase for {location}.', flush=True)
    return runtime


def install_browser():
    import requests

    machine = platform.machine().lower()
    arm = machine in {'arm64', 'aarch64'}
    if machine not in {'arm64', 'aarch64', 'x86_64', 'amd64'}:
        raise SystemExit('Provide a Chromium executable with --browser.')
    if sys.platform == 'darwin':
        target = 'mac-arm64' if arm else 'mac-x64'
        executable = 'Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing'
    else:
        target = 'linux-arm64' if arm else 'linux64'
        executable = 'chrome'
    destination = ROOT / 'tmp/chrome-for-testing-157'
    folder = f'chrome-{target}'
    binary = destination / folder / executable
    if binary.is_file():
        return binary
    destination.mkdir(parents=True, exist_ok=True)
    if (destination / folder).exists():
        raise SystemExit('Incomplete Chrome installation. Supply a working executable with --browser.')
    print(f'Downloading Chrome for Testing 157 for {target}…', flush=True)
    catalog = 'https://googlechromelabs.github.io/chrome-for-testing/latest-versions-per-milestone-with-downloads.json'
    response = requests.get(catalog, timeout=30)
    response.raise_for_status()
    release = response.json()['milestones']['157']
    url = next(item['url'] for item in release['downloads']['chrome'] if item['platform'] == target)
    if not url.startswith('https://storage.googleapis.com/chrome-for-testing-public/'):
        raise SystemExit('Unexpected Chrome download host.')
    with tempfile.TemporaryDirectory(dir=destination) as temporary:
        staging = Path(temporary)
        archive = staging / 'chrome.zip'
        with requests.get(url, stream=True, timeout=60) as download, archive.open('wb') as stream:
            download.raise_for_status()
            for chunk in download.iter_content(1024 * 1024):
                stream.write(chunk)
        # Preserve executable permissions and framework symlinks on macOS.
        command = (['ditto', '-x', '-k', archive, staging] if sys.platform == 'darwin'
                   else ['unzip', '-q', archive, '-d', staging])
        subprocess.run(command, check=True)
        if not (staging / folder / executable).is_file():
            raise SystemExit('The Chrome download is incomplete.')
        (staging / folder).rename(destination / folder)
    return binary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config-dir', type=Path, default=ROOT,
                        help='Folder containing .spain-database-url and applicants.json')
    parser.add_argument('--browser', type=Path, help='Use an existing Chrome for Testing or Chromium executable')
    parser.add_argument('--province', choices=['Madrid', 'Barcelona'], default='Barcelona')
    parser.add_argument('--check', action='store_true', help='Set up and verify without starting the monitor')
    args = parser.parse_args()
    if sys.platform not in {'darwin', 'linux'} or sys.version_info < (3, 10):
        parser.error('Use Python 3.10 or later on macOS or Linux.')
    config_dir = args.config_dir.expanduser().resolve()
    browser = args.browser.expanduser().resolve() if args.browser else os.environ.get('ICP_BROWSER_BINARY')
    os.umask(0o077)
    install_dependencies()
    os.chdir(ROOT)
    from proxy_monitor import browser_binary

    database = connect(config_dir)
    runtime = configure_inputs(config_dir, args.province, database)
    binary = browser_binary(browser or install_browser())
    subprocess.run([binary, '--version'], check=True)
    if args.check:
        print('Setup verified. Run again without --check to start the monitor.')
        return
    if sys.platform == 'linux' and not (os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY')):
        raise SystemExit('Start the monitor from a Linux desktop session.')
    print('Starting the shared monitor. Press Ctrl+C to stop.', flush=True)
    os.execv(sys.executable, [sys.executable, '-u', str(ROOT / 'proxy_monitor.py'),
                              '--require-shared', '--province', args.province,
                              '--runtime-dir', str(runtime), '--browser', str(binary)])


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
        # Connection strings and proxy credentials can appear in parsing exceptions.
        raise SystemExit(f'Setup failed ({type(error).__name__}). Check the private files, network and browser.') from None
