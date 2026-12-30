"""Open the Spain Monitor dashboard on macOS or Linux."""

import argparse
import hashlib
import http.client
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import webbrowser
import zipfile
from pathlib import Path

from monitor_paths import FROZEN, ROOT

VENV = ROOT / '.venv'
REQUIREMENTS = ROOT / 'requirements.txt'


def requirements_stamp():
    return Path(sys.prefix) / '.spain-requirements.sha256'


def requirements_digest():
    return hashlib.sha256(REQUIREMENTS.read_bytes()).hexdigest()


def install_requirements():
    subprocess.run([sys.executable, '-m', 'pip', 'install', '--disable-pip-version-check',
                    '--quiet', '-r', str(REQUIREMENTS)], check=True)
    requirements_stamp().write_text(requirements_digest())


def ensure_dependencies():
    if FROZEN:
        return
    try:
        recorded = requirements_stamp().read_text().strip()
    except OSError:
        return
    if recorded == requirements_digest():
        return
    try:
        install_requirements()
    except (OSError, subprocess.CalledProcessError) as error:
        raise RuntimeError('Required Python packages are missing or out of date. '
                           'Check your internet connection and restart the dashboard.') from error


def install_dependencies():
    if FROZEN:
        return
    python = VENV / 'bin/python'
    if not python.exists():
        subprocess.run([sys.executable, '-m', 'venv', str(VENV)], check=True)
    if Path(sys.prefix).resolve() != VENV.resolve():
        os.execv(python, [str(python), str(__file__), *sys.argv[1:]])
    try:
        subprocess.run([sys.executable, '-m', 'pip', 'install', '--help'], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.CalledProcessError):
        subprocess.run([sys._base_executable, '-m', 'venv', '--clear', str(VENV)], check=True)
        os.execv(python, [str(python), str(__file__), *sys.argv[1:]])
    install_requirements()


def connect():
    from sqlite_database import open_database

    database = open_database()
    database.check()
    print('Connected to the local Spain Monitor database.', flush=True)
    return database


def extract_archive(archive, destination):
    if sys.platform == 'darwin':
        # Preserve executable permissions and framework symlinks on macOS.
        subprocess.run(['ditto', '-x', '-k', archive, destination], check=True)
        return
    with zipfile.ZipFile(archive) as bundle:
        for info in bundle.infolist():
            target = destination / info.filename
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.symlink_to(bundle.read(info).decode())
                continue
            bundle.extract(info, destination)
            permissions = (info.external_attr >> 16) & 0o777
            if permissions and target.is_file():
                target.chmod(permissions)


def install_browser():
    import requests

    machine = platform.machine().lower()
    arm = machine in {'arm64', 'aarch64'}
    if machine not in {'arm64', 'aarch64', 'x86_64', 'amd64'}:
        raise SystemExit('Pass --browser or set ICP_BROWSER_BINARY to a Chromium executable.')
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
        raise SystemExit('Incomplete Chrome installation. Pass --browser or set ICP_BROWSER_BINARY.')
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
        extract_archive(archive, staging)
        if not (staging / folder / executable).is_file():
            raise SystemExit('The Chrome download is incomplete.')
        (staging / folder).rename(destination / folder)
    return binary


LINUX_CHROME_PACKAGES = ('libnss3', 'libatk1.0-0', 'libatk-bridge2.0-0', 'libgbm1', 'libasound2',
                         'libxkbcommon0', 'libxcomposite1', 'libxdamage1', 'libxrandr2', 'libcups2',
                         'libpango-1.0-0', 'libcairo2', 'libatspi2.0-0', 'libxfixes3')


def missing_shared_libraries(binary):
    try:
        result = subprocess.run(['ldd', str(binary)], stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return []
    if result.returncode != 0:
        return []
    return sorted({line.split()[0] for line in result.stdout.splitlines() if 'not found' in line})


def report_linux_libraries(binary):
    if sys.platform != 'linux':
        return
    missing = missing_shared_libraries(binary)
    if not missing:
        return
    print('Chrome is missing system libraries: ' + ', '.join(missing), flush=True)
    if shutil.which('apt-get'):
        print('Install them with: sudo apt-get install -y ' + ' '.join(LINUX_CHROME_PACKAGES), flush=True)
    elif shutil.which('dnf'):
        print('Install them with: sudo dnf install -y nss atk at-spi2-atk mesa-libgbm alsa-lib libxkbcommon '
              'libXcomposite libXdamage libXrandr cups-libs pango cairo', flush=True)
    elif shutil.which('pacman'):
        print('Install them with: sudo pacman -S --needed nss atk at-spi2-atk mesa alsa-lib libxkbcommon '
              'libxcomposite libxdamage libxrandr libcups pango cairo', flush=True)
    raise SystemExit('Install the missing Chrome libraries and run again.')


def open_existing_dashboard(open_browser=True):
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
    if open_browser:
        webbrowser.open('http://127.0.0.1:8766')
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--browser', type=Path, help='Use an existing Chrome for Testing or Chromium executable')
    parser.add_argument('--check', action='store_true', help='Verify setup without opening the dashboard')
    parser.add_argument('--no-browser', action='store_true', help='Serve the dashboard without opening a browser tab')
    args = parser.parse_args()
    if sys.platform not in {'darwin', 'linux'} or sys.version_info < (3, 10):
        parser.error('Use Python 3.10 or later on macOS or Linux.')
    if not args.check and not args.browser and open_existing_dashboard(open_browser=not args.no_browser):
        return
    from monitor_settings import MIN_CHECK_INTERVAL_SECONDS, monitor_runtime, read_location

    os.umask(0o077)
    default = 'Barcelona'
    interval = MIN_CHECK_INTERVAL_SECONDS
    runtime = monitor_runtime()
    browser = args.browser or os.environ.get('ICP_BROWSER_BINARY')
    install_dependencies()
    os.chdir(ROOT)
    from proxy_monitor import browser_binary

    location = read_location(runtime, default)
    label = 'Madrid + Barcelona' if location == 'alternate' else location
    print(f'Check location: {label}. Runtime directory: {runtime}', flush=True)
    database = connect()
    try:
        binary = browser_binary(browser or install_browser())
    except ValueError as error:
        parser.error(str(error))
    report_linux_libraries(binary)
    subprocess.run([binary, '--version'], check=True)
    if args.check:
        if sys.platform == 'linux' and not (os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY')):
            print('No graphical session detected (DISPLAY/WAYLAND_DISPLAY); start from a Linux desktop to launch Chrome.', flush=True)
        from notification_bridge import applicant_for_form

        try:
            proxies = database.monitor_proxies()
        except ValueError as error:
            proxies = []
            print(f'Proxy list: {error}', flush=True)
        print(f'Loaded {len(proxies)} proxies from the shared database for {label}.', flush=True)
        try:
            applicant_for_form(database.read_applicants())
            print('Verified the shared applicant record.')
        except ValueError as error:
            print(f'Applicant record: {error}', flush=True)
        print(f'Interval: {interval} seconds.')
        print('Setup verified. Run again without --check to open the dashboard.')
        return
    if sys.platform == 'linux' and not (os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY')):
        raise SystemExit('Start the monitor from a Linux desktop session.')
    from monitor_dashboard import serve_dashboard

    serve_dashboard(runtime, 8766, settings={'browser': str(binary)},
                    shared_database=database, open_browser=not args.no_browser)


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
        # Connection strings and proxy credentials can appear in parsing exceptions.
        raise SystemExit(f'Setup failed ({type(error).__name__}). Check the private files, network and browser.') from None
