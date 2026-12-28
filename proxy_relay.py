"""Loopback proxy authentication for Chrome, including HTTP certificate downloads."""

import base64
import json
import logging
import re
import secrets
import select
import socket
import socketserver
import ssl
import threading
import time
from pathlib import Path
from urllib.parse import unquote, urlparse

CONNECT_RESPONSE_TIMEOUT = 15


class _ProxyServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    block_on_close = False

    def __init__(self, address, handler):
        self.lock = threading.Lock()
        self.connections = set()
        super().__init__(address, handler)

    def process_request(self, request, client_address):
        with self.lock:
            self.connections.add(request)
        super().process_request(request, client_address)

    def shutdown_request(self, request):
        with self.lock:
            self.connections.discard(request)
        super().shutdown_request(request)

    def switch(self, relay):
        # A browser can reuse CONNECT tunnels across navigations. Retire every
        # old socket before the next form is allowed to use the new endpoint.
        with self.lock:
            self.relay.stopping.set()
            for connection in self.connections:
                try:
                    connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            self.relay = relay


class _Tunnel(socketserver.BaseRequestHandler):
    def handle(self):
        upstream = None
        relay = self.server.relay
        stage = 'client_request'
        target_category = 'unknown'
        response_started = False
        try:
            self.request.settimeout(10)
            request = b""
            while b"\r\n\r\n" not in request:
                chunk = self.request.recv(4096)
                if not chunk:
                    return
                request += chunk
                if len(request) > 65536:
                    self.request.sendall(b"HTTP/1.1 431 Request Header Fields Too Large\r\n\r\n")
                    return
            headers, body = request.split(b"\r\n\r\n", 1)
            parts = headers.split(b"\r\n", 1)[0].decode("ascii").split()
            if len(parts) != 3 or parts[0] not in {"CONNECT", "GET", "HEAD"}:
                self.request.sendall(b"HTTP/1.1 405 Method Not Allowed\r\n\r\n")
                return
            tunnel = parts[0] == "CONNECT"
            target = urlparse("//" + parts[1] if tunnel else parts[1])
            valid_destination = (target.port == 443 and not target.path and not target.query) if tunnel else (
                target.scheme == "http" and target.port in {None, 80})
            if not target.hostname or target.username or target.password or target.fragment or not valid_destination:
                self.request.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")
                return
            if target.hostname in relay.blocked_hosts:
                self.request.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                logging.debug('[%s] Blocked optional browser traffic: host=%s', relay.log_tag, target.hostname)
                return
            target_category = 'icp' if target.hostname == 'icp.administracionelectronica.gob.es' else 'other'
            forwarded = [] if tunnel else [line for line in headers.split(b"\r\n")[1:]
                if line.split(b":", 1)[0].strip().lower() not in {
                    b"proxy-authorization", b"proxy-connection", b"connection", b"host"}]

            def open_tunnel():
                nonlocal upstream, stage
                stage = 'proxy_connect'
                upstream = socket.create_connection((relay.host, relay.port), timeout=15)
                if relay.tls:
                    stage = 'proxy_tls'
                    upstream = ssl.create_default_context().wrap_socket(upstream, server_hostname=relay.host)
                handshake = (f"{parts[0]} {parts[1]} HTTP/1.1\r\nHost: {target.netloc}\r\n"
                             f"Proxy-Authorization: Basic {relay.authorization}\r\n"
                             f"Connection: {'keep-alive' if tunnel else 'close'}\r\n").encode("ascii")
                handshake += b"\r\n".join(forwarded) + (b"\r\n" if forwarded else b"") + b"\r\n"
                request_bytes = handshake + body
                upstream.sendall(request_bytes)
                relay.record_traffic(target_category, 'upload', len(request_bytes), target.hostname)

            def connect_response():
                nonlocal stage
                stage = 'connect_response'
                upstream.settimeout(CONNECT_RESPONSE_TIMEOUT)
                response = b''
                while b'\r\n\r\n' not in response:
                    chunk = upstream.recv(4096)
                    if not chunk:
                        raise ConnectionError('Proxy closed before CONNECT response')
                    relay.record_traffic(target_category, 'download', len(chunk), target.hostname)
                    response += chunk
                    if len(response) > 65536:
                        raise ValueError('Oversized CONNECT response')
                status = response.split(b'\r\n', 1)[0].split()
                if len(status) < 2 or not status[1].isdigit():
                    raise ValueError('Invalid CONNECT response')
                return status, response

            # Chrome fetches missing certificate intermediates over HTTP before TLS validation.
            open_tunnel()
            if tunnel:
                status, response = connect_response()
                if status[1] == b'502' and b'session ended' in response and relay.rotate_session():
                    logging.getLogger(__name__).info('[%s] Expired Oxylabs session replaced; retrying CONNECT', relay.log_tag)
                    upstream.close()
                    open_tunnel()
                    status, response = connect_response()
                if status[1] != b'200':
                    logging.getLogger(__name__).warning('[%s] CONNECT rejected with HTTP %s; target=%s',
                        relay.log_tag, int(status[1]), target_category)
                response_started = True
                self.request.sendall(response)
            stage = 'tunnel_data' if tunnel else 'http_data'
            peers = (self.request, upstream)
            while not relay.stopping.is_set():
                readable, _, _ = select.select(peers, [], [], 1)
                for source in readable:
                    chunk = source.recv(65536)
                    if not chunk:
                        return
                    destination = upstream if source is self.request else self.request
                    if source is upstream:
                        response_started = True
                        relay.record_traffic(target_category, 'download', len(chunk), target.hostname)
                    destination.sendall(chunk)
                    if source is self.request:
                        relay.record_traffic(target_category, 'upload', len(chunk), target.hostname)
        except (OSError, ValueError, UnicodeError) as error:
            logging.getLogger(__name__).warning('[%s] Proxy connection failed during %s (%s); target=%s',
                relay.log_tag, stage, type(error).__name__, target_category)
            try:
                if not response_started:
                    self.request.sendall(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
            except OSError:
                pass  # The client can close first when Chrome aborts a navigation.
        finally:
            if upstream:
                upstream.close()


class AuthenticatedProxyRelay:
    def __init__(self, proxy, *, log_tag=None, state_path=None, on_rotate=None, log_background_hosts=False,
                 blocked_hosts=(), replace=None):
        parsed = urlparse(proxy)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is None:
            raise ValueError("The Chrome authentication relay requires an authenticated HTTP(S) proxy")
        self.host = parsed.hostname
        self.provider = parsed.hostname
        self.port = parsed.port or (443 if parsed.scheme == "https" else 80)
        self.log_tag = f'{self.host}:{self.port}'
        if log_tag and re.fullmatch(re.escape(self.log_tag) + r'#[a-f0-9]{10}', log_tag):
            self.log_tag = log_tag
        self.tls = parsed.scheme == "https"
        self.username = unquote(parsed.username)
        self.password = unquote(parsed.password or '')
        self.state_path = Path(state_path) if state_path else None
        self.on_rotate = on_rotate
        self.session_lock = threading.Lock()
        self.traffic_lock = threading.Lock()
        self.traffic = {f'{category}_{direction}': 0 for category in ('icp', 'other')
                        for direction in ('upload', 'download')}
        self.other_hosts = {}
        self.log_background_hosts = log_background_hosts
        self.blocked_hosts = frozenset(blocked_hosts)
        self.session_rotated = False
        self.rotated_at = 0
        if self.state_path and self.provider == 'pr.oxylabs.io' and self.state_path.exists():
            try:
                saved = json.loads(self.state_path.read_text())
                if not isinstance(saved, dict) or set(saved) != {'username'} or not isinstance(saved['username'], str):
                    raise ValueError
                self.username = saved['username']
                self.rotated_at = self.state_path.stat().st_mtime_ns // 1_000_000
            except (OSError, ValueError, TypeError):
                logging.getLogger(__name__).warning('[%s] Ignoring invalid saved proxy session state', self.log_tag)
        self._set_authorization()
        self.stopping = threading.Event()
        if replace is not None:
            self.server, self.thread, self.url = replace.server, replace.thread, replace.url
            self.server.switch(self)
            return
        self.server = _ProxyServer(("127.0.0.1", 0), _Tunnel)
        self.server.relay = self
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        self.thread.start()

    def _set_authorization(self):
        credentials = f'{self.username}:{self.password}'
        self.authorization = base64.b64encode(credentials.encode()).decode('ascii')

    def record_traffic(self, category, direction, size, hostname=None):
        with self.traffic_lock:
            self.traffic[f'{category}_{direction}'] += size
            if category == 'other' and hostname and self.log_background_hosts:
                before = self.other_hosts.get(hostname, 0)
                total = before + size
                self.other_hosts[hostname] = total
                if before < 1_000_000 <= total or before // 5_000_000 < total // 5_000_000:
                    logging.info('[%s] Background proxy transfer: host=%s; bytes=%d', self.log_tag, hostname, total)

    def traffic_snapshot(self):
        with self.traffic_lock:
            return self.traffic.copy()

    def other_host_snapshot(self):
        with self.traffic_lock:
            return self.other_hosts.copy()

    def rotate_session(self):
        if self.provider != 'pr.oxylabs.io':
            return False
        rotated = False
        with self.session_lock:
            if not self.session_rotated:
                base = re.sub(r'-sessid_[^-]+', '', self.username)
                sticky = '' if '-sesstime-' in base else '-sesstime-1440'
                session = f'{secrets.randbelow(9000000000) + 1000000000:010d}'
                self.username = f'{base}-sessid_oneip-{session}{sticky}'
                self.session_rotated = True
                rotated = True
                self._set_authorization()
                self.rotated_at = round(time.time() * 1000)
                if self.state_path:
                    try:
                        temporary = self.state_path.with_suffix('.json.tmp')
                        temporary.write_text(json.dumps({'username': self.username}, indent=2) + '\n')
                        temporary.chmod(0o600)
                        temporary.replace(self.state_path)
                    except OSError:
                        logging.getLogger(__name__).warning('[%s] Could not persist the replacement proxy session', self.log_tag)
        if rotated and self.on_rotate:
            self.on_rotate()
        return True

    def close(self):
        if self.stopping.is_set():
            return
        self.stopping.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
