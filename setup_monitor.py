"""Install and start the Spain Monitor on macOS or Linux."""

import argparse
import getpass
import json
import os
import platform
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent
VENV = ROOT / '.venv'
CERTIFICATE = 'supabase/prod-ca-2021.crt'


def install_dependencies():
    python = VENV / 'bin/python'
    if not python.exists():
        subprocess.run([sys.executable, '-m', 'venv', str(VENV)], check=True)
    if Path(sys.prefix).resolve() != VENV.resolve():
        os.execv(python, [str(python), str(__file__), *sys.argv[1:]])
    subprocess.run([sys.executable, '-m', 'pip', 'install', '--disable-pip-version-check',
                    '--quiet', '-r', str(ROOT / 'requirements.txt')], check=True)


def connect(settings):
    from monitor_settings import MONITOR_CONFIG
    from shared_database import CONFIG, SharedDatabase

    url = settings.get('database_url')
    prompted = False
    if url is None and CONFIG.is_file():
        CONFIG.chmod(0o600)
        url = CONFIG.read_text().strip()
    if url is None:
        if not sys.stdin.isatty():
            raise SystemExit('Set database_url in monitor.config.json or provide .spain-database-url.')
        url = getpass.getpass('Paste the Spain Monitor database URL (hidden): ').strip()
        prompted = True

    try:
        parsed = urlsplit(url)
        options = parse_qs(parsed.query)
        valid = (parsed.scheme == 'postgresql' and re.fullmatch(r'aws-[0-9]+-[a-z0-9-]+[.]pooler[.]supabase[.]com', parsed.hostname or '') and parsed.port == 5432
                 and re.fullmatch(r'spain_runner[.][a-z0-9]{20}', parsed.username or '') and parsed.password and parsed.path == '/postgres'
                 and options == {'sslmode': ['verify-full'], 'sslrootcert': [CERTIFICATE]})
    except ValueError:
        valid = False
    if not valid:
        raise SystemExit('Use the full restricted Spain Monitor database URL.')
    if not (ROOT / CERTIFICATE).is_file():
        raise SystemExit(f'Missing {CERTIFICATE}. Restore it from the setup archive.')
    database = SharedDatabase(url)
    database.check()
    if prompted:
        with tempfile.TemporaryDirectory(dir=ROOT) as directory:
            pending = Path(directory) / MONITOR_CONFIG.name
            pending.write_text(json.dumps({**settings, 'database_url': url}, indent=2) + '\n')
            pending.chmod(0o600)
            pending.replace(MONITOR_CONFIG)
    # Use the verified file even if the shell has a different database URL.
    os.environ.pop('SPAIN_DATABASE_URL', None)
    print('Connected to Spain Monitor on Supabase.', flush=True)
    return database


def configure_inputs(province, runtime, database):
    from monitor_settings import read_location
    location = read_location(runtime, province)
    proxies = database.read_proxies()
    if not any(enabled for _, _, enabled in proxies):
        raise SystemExit('Supabase has no enabled proxies.')
    for _, proxy, _ in proxies:
        parsed = urlsplit(proxy)
        if parsed.scheme not in {'http', 'https'} or not parsed.hostname or not parsed.username:
            raise SystemExit('Supabase must contain authenticated HTTP(S) proxies.')
    print(f'Loaded {len(proxies)} proxies from Supabase for {location}.', flush=True)
    return proxies


def install_browser():
    import requests

    machine = platform.machine().lower()
    arm = machine in {'arm64', 'aarch64'}
    if machine not in {'arm64', 'aarch64', 'x86_64', 'amd64'}:
        raise SystemExit('Set browser in monitor.config.json to a Chromium executable.')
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
        raise SystemExit('Incomplete Chrome installation. Set browser in monitor.config.json.')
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
    parser.add_argument('--browser', type=Path, help='Use an existing Chrome for Testing or Chromium executable')
    parser.add_argument('--province', choices=['Madrid', 'Barcelona'])
    parser.add_argument('--check', action='store_true', help='Set up and verify without starting the monitor')
    args = parser.parse_args()
    if sys.platform not in {'darwin', 'linux'} or sys.version_info < (3, 10):
        parser.error('Use Python 3.10 or later on macOS or Linux.')
    from monitor_settings import MIN_CHECK_INTERVAL_SECONDS, MONITOR_CONFIG, read_monitor_config

    os.umask(0o077)
    if not MONITOR_CONFIG.exists():
        with MONITOR_CONFIG.open('x') as stream:
            stream.write((ROOT / 'monitor.config.example.json').read_text())
    MONITOR_CONFIG.chmod(0o600)
    try:
        settings = read_monitor_config()
    except ValueError as error:
        parser.error(str(error))
    province = args.province or settings.get('province', 'Barcelona')
    interval = settings.get('interval', MIN_CHECK_INTERVAL_SECONDS)
    runtime = ROOT / Path(settings.get('runtime_dir') or f'tmp/proxy-monitor-{province.lower()}').expanduser()
    browser = args.browser or settings.get('browser') or os.environ.get('ICP_BROWSER_BINARY')
    install_dependencies()
    os.chdir(ROOT)
    from proxy_monitor import browser_binary, run_monitor

    database = connect(settings)
    entries = configure_inputs(province, runtime, database)
    try:
        binary = browser_binary(browser or install_browser())
    except ValueError as error:
        parser.error(str(error))
    subprocess.run([binary, '--version'], check=True)
    if args.check:
        from notification_bridge import applicant_for_form

        applicant_for_form(database.read_applicants())
        print('Verified the shared applicant record.')
        print(f'Interval: {interval} seconds. Runtime directory: {runtime}')
        print('Setup verified. Run again without --check to start the monitor.')
        return
    if sys.platform == 'linux' and not (os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY')):
        raise SystemExit('Start the monitor from a Linux desktop session.')
    print(f'Starting {province} monitor with a {interval}-second interval. Press Ctrl+C to stop.', flush=True)
    run_monitor(province=province, interval=interval, runtime_dir=runtime, binary=binary,
                shared_database=database, entries=entries, require_shared=True)


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
        # Connection strings and proxy credentials can appear in parsing exceptions.
        raise SystemExit(f'Setup failed ({type(error).__name__}). Check the private files, network and browser.') from None
