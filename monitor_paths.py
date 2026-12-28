"""Resolve writable data and bundled resource paths for source and frozen builds."""

import os
import shutil
import sys
from pathlib import Path

FROZEN = bool(getattr(sys, 'frozen', False))
SOURCE = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parent))
DATA_FILES = ('dashboard', 'chrome-monitor', 'applicants.example.json', 'proxies.example.txt')


def data_root():
    override = os.environ.get('SPAIN_MONITOR_HOME')
    if override:
        root = Path(override).expanduser()
    elif not FROZEN:
        return Path(__file__).resolve().parent
    elif sys.platform == 'darwin':
        root = Path.home() / 'Library' / 'Application Support' / 'Spain Cita Monitor'
    elif sys.platform.startswith('linux'):
        base = os.environ.get('XDG_DATA_HOME') or Path.home() / '.local/share'
        root = Path(base) / 'spain-cita-monitor'
    else:
        root = Path.home() / '.spain-cita-monitor'
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    return root.resolve()


ROOT = data_root()
RESOURCES = SOURCE if FROZEN else ROOT


def resource(*parts):
    return RESOURCES.joinpath(*parts)


def prepare_data_root():
    """Copy bundled read-only files into the writable data directory."""
    if not FROZEN:
        return ROOT
    for name in DATA_FILES:
        source = SOURCE / name
        target = ROOT / name
        if source.is_dir():
            shutil.rmtree(target, ignore_errors=True)
            shutil.copytree(source, target)
        elif source.is_file():
            shutil.copyfile(source, target)
    key = SOURCE / 'firestore-service-account.json'
    installed_key = ROOT / 'firestore-service-account.json'
    if key.is_file() and not installed_key.exists():
        shutil.copyfile(key, installed_key)
        installed_key.chmod(0o600)
    return ROOT
