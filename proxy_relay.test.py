import base64
import json
import socket
import socketserver
import stat
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import urlparse

from proxy_relay import AuthenticatedProxyRelay


def receive_headers(connection):
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = connection.recv(4096)
        if not chunk:
            raise AssertionError("Connection closed before response")
        data += chunk
    return data


class Upstream(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.settimeout(3)
        self.server.received.append(receive_headers(self.request))
        if getattr(self.server, 'session_expired', False):
            self.server.session_expired = False
            self.request.sendall(b"HTTP/1.1 502 Bad Gateway\r\nx-error-description: Bad gateway: exit node not found (session ended).\r\n\r\n")
            return
        if getattr(self.server, 'bad_gateway', False):
            self.request.sendall(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
            return
        if getattr(self.server, 'withhold_response', False):
            self.server.release_response.wait(2)
            return
        self.request.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        while chunk := self.request.recv(4096):
            self.request.sendall(chunk)


class ProxyRelayTest(unittest.TestCase):
    def setUp(self):
        self.upstream = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Upstream)
        self.upstream.daemon_threads = True
        self.upstream.received = []
        self.upstream.release_response = threading.Event()
        self.thread = threading.Thread(target=self.upstream.serve_forever, daemon=True)
        self.thread.start()
        self.relays = []

    def tearDown(self):
        self.upstream.release_response.set()
        for relay in self.relays:
            relay.close()
        self.upstream.shutdown()
        self.upstream.server_close()
        self.thread.join()

    def relay(self, credentials="user:secret", scheme="http"):
        relay = AuthenticatedProxyRelay(f"{scheme}://{credentials}@127.0.0.1:{self.upstream.server_address[1]}")
        self.relays.append(relay)
        return relay

    def connect(self, relay):
        return socket.create_connection(("127.0.0.1", urlparse(relay.url).port), timeout=3)

    def test_authenticates_upstream_and_preserves_tunnel_bytes(self):
        relay = self.relay("user:p%40ss")
        relay.log_background_hosts = True
        with self.connect(relay) as client:
            client.sendall(b"CONNECT example.test:443 HTTP/1.1\r\nProxy-Authorization: Basic WRONG\r\n\r\n")
            self.assertIn(b"200 Connection Established", receive_headers(client))
            payload = b"opaque end-to-end TLS bytes"
            client.sendall(payload)
            self.assertEqual(client.recv(4096), payload)
        headers = self.upstream.received[0]
        self.assertIn(b"Proxy-Authorization: Basic " + base64.b64encode(b"user:p@ss"), headers)
        self.assertNotIn(b"WRONG", headers)
        self.assertEqual(relay.server.server_address[0], "127.0.0.1")
        self.assertNotIn("secret", relay.url)
        traffic = relay.traffic_snapshot()
        self.assertEqual(traffic['other_upload'], len(headers) + len(payload))
        self.assertEqual(traffic['other_download'], len(b"HTTP/1.1 200 Connection Established\r\n\r\n") + len(payload))
        self.assertEqual(traffic['icp_upload'], 0)
        self.assertEqual(traffic['icp_download'], 0)
        self.assertEqual(relay.other_host_snapshot(), {'example.test': traffic['other_upload'] + traffic['other_download']})

    def test_optional_analytics_block_uses_no_upstream_connection(self):
        relay = AuthenticatedProxyRelay(f'http://user:secret@127.0.0.1:{self.upstream.server_address[1]}',
                                        blocked_hosts=('ssl.google-analytics.com',))
        self.relays.append(relay)
        with self.connect(relay) as client:
            client.sendall(b'CONNECT ssl.google-analytics.com:443 HTTP/1.1\r\n\r\n')
            self.assertIn(b'403 Forbidden', receive_headers(client))
        self.assertEqual(self.upstream.received, [])
        self.assertEqual(sum(relay.traffic_snapshot().values()), 0)

    def test_shared_listener_retires_old_tunnels_before_using_next_proxy(self):
        first = self.relay("first:one")
        request = b"CONNECT example.test:443 HTTP/1.1\r\n\r\n"
        with self.connect(first) as previous:
            previous.sendall(request)
            receive_headers(previous)
            second = AuthenticatedProxyRelay(f"http://second:two@127.0.0.1:{self.upstream.server_address[1]}",
                                             replace=first)
            self.relays.append(second)
            self.assertEqual(first.url, second.url)
            self.assertEqual(previous.recv(1), b"")
            with self.connect(second) as current:
                current.sendall(request)
                receive_headers(current)
            self.assertIn(base64.b64encode(b"first:one"), self.upstream.received[0])
            self.assertIn(base64.b64encode(b"second:two"), self.upstream.received[1])

    def test_parallel_relays_keep_different_proxy_credentials_isolated(self):
        relays = [self.relay("first:one"), self.relay("second:two")]
        self.assertNotEqual(relays[0].url, relays[1].url)
        clients = [self.connect(relay) for relay in relays]
        try:
            for client in clients:
                client.sendall(b"CONNECT example.test:443 HTTP/1.1\r\n\r\n")
                receive_headers(client)
            for index, client in enumerate(clients):
                payload = f"connection {index}".encode()
                client.sendall(payload)
                self.assertEqual(client.recv(100), payload)
            auth_headers = b"\n".join(self.upstream.received)
            self.assertIn(base64.b64encode(b"first:one"), auth_headers)
            self.assertIn(base64.b64encode(b"second:two"), auth_headers)
        finally:
            for client in clients:
                client.close()

    def test_refuses_unsupported_methods_and_non_https_tunnels(self):
        relay = self.relay()
        for request, expected in [(b"POST http://example.test/ HTTP/1.1\r\n\r\n", b"405"),
                                  (b"CONNECT example.test:80 HTTP/1.1\r\n\r\n", b"400")]:
            with self.connect(relay) as client:
                client.sendall(request)
                self.assertIn(expected, receive_headers(client))
        self.assertEqual(self.upstream.received, [])

    def test_forwards_http_certificate_downloads_through_the_same_proxy(self):
        relay = self.relay()
        with self.connect(relay) as client:
            client.sendall(b"GET http://ca.example/intermediate.crt HTTP/1.1\r\nHost: ca.example\r\nProxy-Authorization: Basic WRONG\r\n\r\n")
            receive_headers(client)
        headers = self.upstream.received[0]
        self.assertIn(b"GET http://ca.example/intermediate.crt HTTP/1.1", headers)
        self.assertIn(base64.b64encode(b"user:secret"), headers)
        self.assertNotIn(b"WRONG", headers)

    def test_upstream_failure_has_no_direct_connection_fallback(self):
        relay = self.relay()
        with self.connect(relay) as client, patch("proxy_relay.socket.create_connection", side_effect=OSError("offline")) as connect:
            client.sendall(b"CONNECT example.test:443 HTTP/1.1\r\n\r\n")
            self.assertIn(b"502", receive_headers(client))
            connect.assert_called_once_with(("127.0.0.1", self.upstream.server_address[1]), timeout=15)
        relay.close()
        relay.close()
        self.assertFalse(relay.thread.is_alive())

    def test_https_upstream_uses_default_certificate_verification(self):
        relay = self.relay(scheme="https")
        context = Mock()
        context.wrap_socket.side_effect = lambda connection, **kwargs: connection
        with patch("proxy_relay.ssl.create_default_context", return_value=context) as verified_context:
            with self.connect(relay) as client:
                client.sendall(b"CONNECT example.test:443 HTTP/1.1\r\n\r\n")
                receive_headers(client)
            verified_context.assert_called_once_with()
            self.assertEqual(context.wrap_socket.call_args.kwargs["server_hostname"], "127.0.0.1")

    def test_expired_oxylabs_session_rotates_once_and_persists_for_future_relays(self):
        proxy = 'http://customer-mobile_c1952130-cc-es-sessid_oneip-0000000001-sesstime-1440:secret@pr.oxylabs.io:7777'
        self.upstream.session_expired = True
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / 'proxy-session.json'
            rotated = Mock()
            relay = AuthenticatedProxyRelay(proxy, state_path=state, on_rotate=rotated)
            relay.host = '127.0.0.1'
            relay.port = self.upstream.server_address[1]
            self.relays.append(relay)
            with self.connect(relay) as client:
                client.sendall(b"CONNECT example.test:443 HTTP/1.1\r\n\r\n")
                self.assertIn(b"200 Connection Established", receive_headers(client))
                payload = b"opaque end-to-end TLS bytes"
                client.sendall(payload)
                self.assertEqual(client.recv(4096), payload)
            rotated.assert_called_once_with()
            self.assertEqual(len(self.upstream.received), 2)
            credentials = [base64.b64decode(headers.split(b'Proxy-Authorization: Basic ', 1)[1].split(b'\r\n', 1)[0]).decode()
                           for headers in self.upstream.received]
            self.assertIn('sessid_oneip-0000000001', credentials[0])
            self.assertNotIn('sessid_oneip-0000000001', credentials[1])
            saved = json.loads(state.read_text())
            self.assertIn('sessid_oneip-', saved['username'])
            self.assertEqual(stat.S_IMODE(state.stat().st_mode), 0o600)
            restored = AuthenticatedProxyRelay(proxy, state_path=state)
            self.relays.append(restored)
            self.assertEqual(restored.username, saved['username'])

    def test_generic_bad_gateway_does_not_rotate_session(self):
        proxy = 'http://customer-mobile_c1952130-cc-es:secret@pr.oxylabs.io:7777'
        self.upstream.bad_gateway = True
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / 'proxy-session.json'
            relay = AuthenticatedProxyRelay(proxy, state_path=state)
            relay.host = '127.0.0.1'
            relay.port = self.upstream.server_address[1]
            self.relays.append(relay)
            with self.connect(relay) as client:
                client.sendall(b"CONNECT example.test:443 HTTP/1.1\r\n\r\n")
                self.assertIn(b"502 Bad Gateway", receive_headers(client))
            self.assertEqual(len(self.upstream.received), 1)
            self.assertFalse(state.exists())

    def test_log_tag_only_accepts_the_matching_endpoint_and_an_opaque_suffix(self):
        endpoint = f'127.0.0.1:{self.upstream.server_address[1]}'
        for suffix in ('#0123456789', '#user:secret', '#0123456789\n'):
            relay = AuthenticatedProxyRelay(f'http://user:secret@{endpoint}', log_tag=endpoint+suffix)
            self.relays.append(relay)
            self.assertEqual(relay.log_tag, endpoint+suffix if suffix == '#0123456789' else endpoint)

    def test_silent_connect_response_times_out_without_logging_credentials(self):
        self.upstream.withhold_response = True
        relay = self.relay()
        with patch('proxy_relay.CONNECT_RESPONSE_TIMEOUT', 0.1), self.assertLogs('proxy_relay', level='WARNING') as logs:
            with self.connect(relay) as client:
                client.sendall(b'CONNECT example.test:443 HTTP/1.1\r\n\r\n')
                self.assertIn(b'502', receive_headers(client))
        output = '\n'.join(logs.output)
        self.assertIn('connect_response', output)
        self.assertIn('target=other', output)
        self.assertNotIn('example.test', output)
        self.assertNotIn('secret', output)


if __name__ == "__main__":
    unittest.main()
