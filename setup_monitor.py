"""Open the Spain Monitor dashboard on macOS or Linux."""

import argparse
import getpass
import http.client
import json
import os
import platform
import subprocess
import sys
import tempfile
import webbrowser
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent
VENV = ROOT / '.venv'
CERTIFICATE = 'supabase/prod-ca-2021.crt'
POOLER = 'aws-0-eu-west-1.pooler.supabase.com'
LOGIN = 'spain_runner.hsipgvswvoexgszjaowo'


def install_dependencies():
    python = VENV / 'bin/python'
    if not python.exists():
        subprocess.run([sys.executable, '-m', 'venv', str(VENV)], check=True)
    if Path(sys.prefix).resolve() != VENV.resolve():
        os.execv(python, [str(python), str(__file__), *sys.argv[1:]])
    subprocess.run([sys.executable, '-m', 'pip', 'install', '--disable-pip-version-check',
                    '--quiet', '-r', str(ROOT / 'requirements.txt')], check=True)


def connect(settings):
    from shared_database import open_database

    database = open_database(settings)
    database.check()
    os.environ.pop('SPAIN_DATABASE_URL', None)
    print('Connected to the local Spain Monitor database.', flush=True)
    return database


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


def open_existing_dashboard():
    connection = http.client.HTTPConnection('127.0.0.1', 8766, timeout=2)
    try:
        connection.request('GET', '/')
        response = connection.getresponse()
        if response.status != 200 or b'Spain \xc2\xb7 Appointment watch' not in response.read(4096):
            raise SystemExit('Port 8766 is in use by another service.')
    except ConnectionRefusedError:
        return False
    finally:
        connection.close()
    print('Dashboard available at http://127.0.0.1:8766')
    webbrowser.open('http://127.0.0.1:8766')
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--browser', type=Path, help='Use an existing Chrome for Testing or Chromium executable')
    parser.add_argument('--check', action='store_true', help='Verify setup without opening the dashboard')
    args = parser.parse_args()
    if sys.platform not in {'darwin', 'linux'} or sys.version_info < (3, 10):
        parser.error('Use Python 3.10 or later on macOS or Linux.')
    if not args.check and not args.browser and open_existing_dashboard():
        return
    from monitor_settings import (MIN_CHECK_INTERVAL_SECONDS, MONITOR_CONFIG, monitor_runtime,
                                  read_location, read_monitor_config)

    os.umask(0o077)
    if not MONITOR_CONFIG.exists():
        with MONITOR_CONFIG.open('x') as stream:
            stream.write((ROOT / 'monitor.config.example.json').read_text())
    MONITOR_CONFIG.chmod(0o600)
    try:
        settings = read_monitor_config()
    except ValueError as error:
        parser.error(str(error))
    default = settings.get('province', 'Barcelona')
    interval = settings.get('interval', MIN_CHECK_INTERVAL_SECONDS)
    runtime = monitor_runtime(settings)
    browser = args.browser or settings.get('browser') or os.environ.get('ICP_BROWSER_BINARY')
    install_dependencies()
    os.chdir(ROOT)
    from proxy_monitor import browser_binary

    location = read_location(runtime, default)
    label = 'Madrid + Barcelona' if location == 'alternate' else location
    print(f'Check location: {label}. Runtime directory: {runtime}', flush=True)
    database = connect(settings)
    try:
        binary = browser_binary(browser or install_browser())
    except ValueError as error:
        parser.error(str(error))
    subprocess.run([binary, '--version'], check=True)
    if args.check:
        from notification_bridge import applicant_for_form

        print(f'Loaded {len(database.monitor_proxies())} proxies from the local database for {label}.', flush=True)
        applicant_for_form(database.read_applicants())
        print('Verified the shared applicant record.')
        print(f'Interval: {interval} seconds.')
        print('Setup verified. Run again without --check to open the dashboard.')
        return
    if sys.platform == 'linux' and not (os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY')):
        raise SystemExit('Start the monitor from a Linux desktop session.')
    from monitor_dashboard import serve_dashboard

    serve_dashboard(runtime, 8766, settings={**settings, 'browser': str(binary)},
                    shared_database=database, open_browser=True)


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
        # Connection strings and proxy credentials can appear in parsing exceptions.
        raise SystemExit(f'Setup failed ({type(error).__name__}). Check the private files, network and browser.') from None
