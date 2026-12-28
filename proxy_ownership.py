"""Keep each proxy connection owned by one browser across this project's runners."""
import fcntl
import hashlib
import json
import os
import re
import subprocess
from pathlib import Path
from urllib.parse import urlparse
from monitor_settings import SESSION_PROXY_HOSTS

ROOT = Path(__file__).resolve().parent
LOCKS = ROOT / 'tmp/proxy-browser-locks'


class ProxyInUse(RuntimeError):
    pass


class ProxyOwnership:
    def __init__(self, proxy, profile, *, shared=False):
        parsed = urlparse(proxy)
        port = parsed.port or (443 if parsed.scheme == 'https' else 80)
        self.endpoint = f'{parsed.hostname}:{port}'
        self.ownership_id = proxy if parsed.hostname in SESSION_PROXY_HOSTS else self.endpoint
        self.profile = Path(profile).resolve()
        self.proxy = proxy
        self.shared = shared
        self.handle = None

    def acquire(self, *, current_browser_pid=None, check_running=True):
        if self.handle is not None:
            raise ProxyInUse('This browser already owns the proxy')
        LOCKS.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = LOCKS / (hashlib.sha256(self.ownership_id.encode()).hexdigest() + '.lock')
        handle = os.fdopen(os.open(path, os.O_CREAT | os.O_RDWR, 0o600), 'r+')
        try:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise ProxyInUse('Another browser owns this proxy') from error
            saved = handle.read()
            previous = json.loads(saved).get('profile') if saved else None
            # Older/manual browsers and browsers surviving a runner crash do
            # not necessarily hold our flock. Check their actual process too.
            digests = {hashlib.sha256(self.proxy.encode()).hexdigest()[:12]}
            proxy_file = ROOT / 'proxies.txt'
            if not self.shared and proxy_file.exists():
                from cita_monitor import load_proxies
                for proxy in load_proxies(proxy_file):
                    parsed = urlparse(proxy)
                    port = parsed.port or (443 if parsed.scheme == 'https' else 80)
                    if f'{parsed.hostname}:{port}' == self.endpoint and (self.ownership_id == self.endpoint or proxy == self.proxy):
                        digests.add(hashlib.sha256(proxy.encode()).hexdigest()[:12])
            if check_running:
                fields = 'pid=,command=' if current_browser_pid is not None else 'command='
                commands = subprocess.check_output(['ps', '-axo', fields], text=True)
                legacy_profiles = {f'.chrome-profile{variant}-{digest}'
                                   for variant in ('', '-headless') for digest in digests}
                known_profiles = {str(self.profile)}
                if previous:
                    known_profiles.add(previous)
                for command in commands.splitlines():
                    if current_browser_pid is not None:
                        pid, _, command = command.lstrip().partition(' ')
                        if pid == str(current_browser_pid):
                            continue
                    if '--type=' in command:
                        continue
                    if any(re.search(r'--user-data-dir=' + re.escape(profile) + r'(?=\s|$)', command)
                           for profile in known_profiles):
                        raise ProxyInUse('An existing browser still owns this proxy')
                    profiles = re.findall(
                        r'--user-data-dir=(.*?/(?:profile|\.chrome-profile(?:-headless)?-[a-f0-9]{12}))(?=\s|$)',
                        command)
                    if any(Path(profile).parent.name in digests or Path(profile).name in legacy_profiles
                           for profile in profiles):
                        raise ProxyInUse('An existing browser still owns this proxy')
            handle.seek(0)
            handle.truncate()
            json.dump({'profile': str(self.profile)}, handle)
            handle.flush()
            self.handle = handle
        except BaseException:
            handle.close()
            raise

    def release(self):
        if self.handle is not None:
            self.handle.close()
            self.handle = None
