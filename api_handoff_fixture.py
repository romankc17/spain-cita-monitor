"""Exercise the API-to-browser handoff against an isolated local HTTPS site."""

import argparse
import base64
import datetime
import gzip
import hashlib
import json
import os
import secrets
import select
import shutil
import socket
import socketserver
import ssl
import subprocess
import tempfile
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs
from urllib.request import urlopen
from types import SimpleNamespace

from api_monitor import ApiCheckBridge, ApiCheckError
from proxy_monitor import Controller
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID


ROOT = Path(__file__).resolve().parent
HOST = 'icp.administracionelectronica.gob.es'
MENU = '/icpplustiem/acValidarEntrada'
RESULT = '/icpplustiem/acCitar'
BROWSER = ROOT / 'tmp/chrome-for-testing-157/chrome-mac-arm64/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing'
CSS_SCENARIOS = {'css_no_slots': 'no_slots', 'css_hidden_notice': 'attention', 'css_possible_slots': 'possible_slots'}
SCENARIOS = ('no_slots', 'possible_slots', 'bridge_error', 'wrong_navigation', 'missing_navigation', 'lost_result_ack',
             'python_no_slots', 'python_possible_slots', *CSS_SCENARIOS)


def private_file(path, data):
    with os.fdopen(os.open(path, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600), 'wb') as handle:
        handle.write(data if isinstance(data, bytes) else data.encode())


def certificate(directory):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, HOST)])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=1))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(HOST)]), critical=False)
            .sign(key, hashes.SHA256()))
    private_file(directory / 'key.pem', key.private_bytes(serialization.Encoding.PEM,
                 serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    private_file(directory / 'certificate.pem', cert.public_bytes(serialization.Encoding.PEM))
    spki = key.public_key().public_bytes(serialization.Encoding.DER,
                                       serialization.PublicFormat.SubjectPublicKeyInfo)
    return base64.b64encode(hashlib.sha256(spki).digest()).decode()


def result_document(scenario):
    possible = scenario in {'possible_slots', 'wrong_navigation', 'missing_navigation', 'python_possible_slots',
                            'css_possible_slots'}
    label = 'Seleccione la fecha' if possible else 'En este momento no hay citas disponibles.'
    availability = '<select id="txtFecha"><option value="1">07/12/2026</option></select>' if possible else ''
    stylesheet = '<link rel="stylesheet" href="/fixture/result.css">' if scenario in CSS_SCENARIOS else ''
    label_class = ' class="hide-notice"' if scenario == 'css_hidden_notice' else ''
    return f'''<!doctype html><html><head><meta charset="utf-8"><title>fixture-result</title>{stylesheet}</head>
      <body><p{label_class}>{label}</p>{availability}<form method="post" action="/fixture/continue">
      <input name="resultToken" value="from-result"><input name="scriptActivated" value="no">
      <button id="interactive" type="submit">Continue local fixture</button></form>
      <script src="/fixture/result.js"></script></body></html>'''


class ConnectProxyHandler(socketserver.BaseRequestHandler):
    def handle(self):
        upstream = None
        try:
            request = b''
            while b'\r\n\r\n' not in request and len(request) <= 65536:
                chunk = self.request.recv(4096)
                if not chunk:
                    return
                request += chunk
            destination = request.split(b' ', 2)[1].decode('ascii').rsplit(':', 1)
            if not request.startswith(b'CONNECT ') or destination != [HOST, '443']:
                self.request.sendall(b'HTTP/1.1 403 Forbidden\r\n\r\n')
                return
            upstream = socket.create_connection(('127.0.0.1', self.server.target_port), timeout=5)
            self.request.sendall(b'HTTP/1.1 200 Connection Established\r\n\r\n')
            while True:
                readable, _, _ = select.select([self.request, upstream], [], [], 1)
                for source in readable:
                    data = source.recv(65536)
                    if not data:
                        return
                    (upstream if source is self.request else self.request).sendall(data)
        except (OSError, ValueError, IndexError):
            return
        finally:
            if upstream is not None:
                upstream.close()


class ConnectProxyServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    block_on_close = False


class Fixture:
    def __init__(self, scenario):
        self.scenario = scenario
        self.token = secrets.token_hex(24)
        self.counts = Counter()
        self.events = []
        self.report = None
        self.api_check = None
        self.done = threading.Event()
        self.lock = threading.Lock()

    def record(self, event):
        with self.lock:
            self.events.append(event)


class LocalHandler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *_args):
        pass

    def send(self, status, body=b'', headers=()):
        body = body.encode() if isinstance(body, str) else body
        self.send_response(status)
        for key, value in headers:
            self.send_header(key, value)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Connection', 'close')
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass
        self.close_connection = True

    def json(self, status, value):
        self.send(status, json.dumps(value), [('Content-Type', 'application/json')])

    def do_GET(self):
        fixture = self.server.fixture
        with fixture.lock:
            fixture.counts['GET ' + self.path] += 1
        if self.path == '/health':
            self.json(200, {'token': fixture.token})
        elif self.path == MENU:
            self.send(200, '''<!doctype html><html><head><meta charset="utf-8"></head><body>
              <form method="post" action="acCitar"><input name="fixtureSession" value="fixture-only">
              <input name="fixtureNonce" value="initial"><input id="btnEnviar" type="submit" value="Solicitar Cita"></form>
              </body></html>''', [('Content-Type', 'text/html; charset=UTF-8')])
        elif self.path == '/fixture/result.js':
            self.send(200, '''document.documentElement.dataset.fixtureScript = "executed";
              document.querySelector("#interactive").addEventListener("click", () => {
                document.querySelector('[name="scriptActivated"]').value = "yes";
              });''', [('Content-Type', 'text/javascript')])
        elif self.path == '/fixture/result.css':
            self.send(200, '.hide-notice {display: none}', [('Content-Type', 'text/css')])
        else:
            self.send(404)

    def do_POST(self):
        fixture = self.server.fixture
        size = int(self.headers.get('Content-Length', '0'))
        if not 0 <= size <= 6 * 1024 * 1024:
            self.send(413)
            return
        body = self.rfile.read(size)
        with fixture.lock:
            fixture.counts['POST ' + self.path] += 1
        if self.path.startswith('/api-') and self.headers.get('Authorization') != 'Bearer ' + fixture.token:
            self.json(403, {'error': 'Unauthorized fixture'})
            return
        if self.path == '/api-attempt':
            if fixture.api_check is not None:
                self.json(200, fixture.api_check.begin(json.loads(body)))
            else:
                self.json(200, {'granted': True})
        elif self.path == '/api-native':
            try:
                self.json(200, fixture.api_check.execute(json.loads(body)))
            except ApiCheckError as error:
                self.json(error.status, {'error': error.message})
        elif self.path == '/api-result':
            payload = json.loads(body)
            decoded = base64.b64decode(payload['bodyBase64'], validate=True)
            fixture.record({'resultReceived': True, 'bodyPreserved': b'fixture-result' in decoded,
                            'status': payload['status'], 'fieldCount': payload['fieldCount']})
            if fixture.scenario in CSS_SCENARIOS:
                try:
                    self.json(200, fixture.api_check.result(payload))
                except ApiCheckError as error:
                    self.json(error.status, {'error': error.message})
            elif fixture.scenario in {'bridge_error', 'lost_result_ack'}:
                self.json(503, {'error': 'Intentional fixture persistence failure'})
            else:
                possible = fixture.scenario in {'possible_slots', 'wrong_navigation', 'missing_navigation'}
                self.json(200, {'outcome': 'possible_slots' if possible else 'no_slots', 'possibleSlots': possible})
        elif self.path == '/api-state':
            if fixture.scenario == 'lost_result_ack':
                self.json(200, {'outcome': 'no_slots', 'possibleSlots': False})
            else:
                self.json(200, {'outcome': None, 'possibleSlots': False})
        elif self.path == '/fixture-report':
            fixture.report = json.loads(body)
            if fixture.scenario in CSS_SCENARIOS and fixture.report.get('renderedOutcome') in {'no_slots', 'possible_slots'}:
                bridge = fixture.api_check
                status = bridge.controller.saved_statuses[bridge.tag]
                bridge.controller.report(bridge.tag, {**status, 'kind': fixture.report['renderedOutcome'],
                    'checks': 1, 'pendingAt': None, 'lastCheck': time.time() * 1000, 'phase': None})
                bridge.finish_rendered(fixture.report.get('bookingEvidence'))
            fixture.done.set()
            self.json(200, {'received': True})
        elif self.path == '/fixture-content-error':
            fixture.record({'contentError': body.decode()})
            self.json(200, {'received': True})
        elif self.path == RESULT:
            if fixture.scenario.startswith('python_'):
                fields = parse_qs(body.decode())
                fixture.record({'productionPythonRequest': True,
                                'capturedFieldsPreserved': fields.get('fixtureSession') == ['fixture-only']})
            headers = [('Content-Type', 'text/html; charset=UTF-8'),
                       ('Content-Encoding', 'gzip'),
                       ('Content-Security-Policy', "default-src 'self'; script-src 'self'"),
                       ('Set-Cookie', 'fixtureHttp=renewed; Path=/; Secure; HttpOnly; SameSite=Lax'),
                       ('Set-Cookie', 'fixtureReadable=renewed; Path=/; Secure; SameSite=Lax')]
            self.send(200, gzip.compress(result_document(fixture.scenario).encode()), headers)
        elif self.path == '/fixture/continue':
            fields = parse_qs(body.decode())
            cookie = self.headers.get('Cookie', '')
            fixture.record({'interactivePost': True,
                            'resultFieldsPreserved': fields.get('resultToken') == ['from-result'],
                            'resultScriptExecuted': fields.get('scriptActivated') == ['yes'],
                            'cookiesPreserved': 'fixtureHttp=renewed' in cookie and 'fixtureReadable=renewed' in cookie})
            self.send(200, '<!doctype html><html><title>fixture-complete</title><body>Local fixture complete</body></html>',
                      [('Content-Type', 'text/html; charset=UTF-8')])
        else:
            self.send(404)


CONTENT = r'''
chrome.runtime.onMessage.addListener((message, sender, reply) => {
  if (sender.id !== chrome.runtime.id) return;
  if (message.type === 'submit-parked-menu') {
    reply({submitted:true});
    if (SCENARIO === 'missing_navigation') return;
    if (SCENARIO === 'wrong_navigation') document.querySelector('form').action = '/fixture/unexpected';
    document.querySelector('#btnEnviar').click();
  } else if (message.type === 'continue-fixture') {
    reply({clicked:true});
    document.querySelector('#interactive').click();
  }
});
if (location.pathname.endsWith('/acValidarEntrada')) {
  chrome.runtime.sendMessage({type:'fixture-menu'}).catch(error => fetch('/fixture-content-error', {
    method:'POST',body:error.message}));
} else if (location.pathname.endsWith('/acCitar')) {
  chrome.runtime.sendMessage({type:'fixture-result', url:location.href,
    scriptExecuted:document.documentElement.dataset.fixtureScript === 'executed',
    cookieApplied:document.cookie.includes('fixtureReadable=renewed')});
} else if (location.pathname === '/fixture/continue') {
  chrome.runtime.sendMessage({type:'fixture-complete', url:location.href});
}
'''


WORKER = r'''
importScripts('api-check.js');
let started = false, handoffDone = false, resultPage = null, finishing = false;
const evidence = {scenario:SCENARIO};
async function report(extra) {
  if (finishing) return;
  finishing = true;
  await fetch(`${BRIDGE}/fixture-report`, {method:'POST', headers:{'Content-Type':'application/json'},
    body:JSON.stringify({...evidence,...extra})});
}
async function continueFixture() {
  if (!handoffDone || !resultPage || finishing) return;
  evidence.nativeResult = resultPage.message;
  if (SCENARIO.startsWith('css_')) {
    if (!evidence.renderedOutcome) return;
    if (evidence.renderedOutcome !== 'possible_slots') {
      await report({complete:true});
      return;
    }
  }
  await chrome.tabs.sendMessage(resultPage.tabId, {type:'continue-fixture'}, {documentId:resultPage.documentId});
}
chrome.runtime.onMessage.addListener((message, sender, respond) => {
  if (message.type === 'fixture-menu' && !started) {
    started = true;
    submitDirectAvailability(sender.tab, {province:'Madrid', menuDocumentId:sender.documentId, pendingAt:Date.now()})
      .then(async result => { evidence.helperResult = result; handoffDone = true;
        if (['no_slots', 'clave_only'].includes(result.outcome)) await report({complete:true, directResult:true});
        else await continueFixture(); })
      .catch(error => report({helperError:error.message}));
  } else if (message.type === 'fixture-result') {
    resultPage = {message,tabId:sender.tab.id,documentId:sender.documentId};
    continueFixture().catch(error => report({fixtureError:error.message}));
  } else if (message.type === 'page' && message.phase === 'result' && SCENARIO.startsWith('css_')) {
    respond({});
    evidence.renderedOutcome = message.kind;
    if (message.bookingEvidence) evidence.bookingEvidence = message.bookingEvidence;
    continueFixture().catch(error => report({fixtureError:error.message}));
  } else if (message.type === 'fixture-complete') {
    report({complete:true,completeUrl:message.url});
  }
});
chrome.runtime.onInstalled.addListener(() => chrome.tabs.create({url:MENU_URL}));
'''


def extension(directory, bridge, scenario):
    directory.mkdir(mode=0o700)
    manifest = {'manifest_version': 3, 'name': 'Local API handoff fixture', 'version': '1.0',
                'permissions': ['debugger', 'cookies'],
                'host_permissions': [f'https://{HOST}/*', bridge + '/*'],
                'background': {'service_worker': 'worker.js'},
                'content_scripts': [{'matches': [f'https://{HOST}/*'], 'js': ['content.js'], 'run_at': 'document_idle'}]}
    if scenario in CSS_SCENARIOS:
        manifest['content_scripts'].append({'matches': [f'https://{HOST}{RESULT}*'],
                                            'js': ['classify.js', 'monitor-content.js'], 'run_at': 'document_idle'})
        shutil.copyfile(ROOT / 'chrome-monitor/classify.js', directory / 'classify.js')
        shutil.copyfile(ROOT / 'chrome-monitor/content.js', directory / 'monitor-content.js')
    private_file(directory / 'manifest.json', json.dumps(manifest))
    runner = {'directApi': True, 'pythonApi': True} if scenario.startswith('python_') else None
    config = f'const BRIDGE = {json.dumps(bridge)}; const SCENARIO = {json.dumps(scenario)}; const MENU_URL = {json.dumps("https://" + HOST + MENU)};\n'
    config += f'const ICP_RUNNER = {json.dumps(runner)};\n'
    private_file(directory / 'worker.js', config + WORKER)
    private_file(directory / 'content.js', 'const SCENARIO = ' + json.dumps(scenario) + ';\n' + CONTENT)
    shutil.copyfile(ROOT / 'chrome-monitor/api-check.js', directory / 'api-check.js')
    (directory / 'api-check.js').chmod(0o600)


def verify(fixture):
    python_transport = fixture.scenario.startswith('python_')
    count = fixture.counts['POST ' + RESULT]
    if count != 1:
        raise AssertionError(f'Expected one upstream availability request, observed {count}')
    if python_transport and fixture.counts['POST /api-native'] != 1:
        raise AssertionError('Expected one Python capture request')
    if python_transport and not any(event.get('productionPythonRequest') and event.get('capturedFieldsPreserved')
                                    for event in fixture.events):
        raise AssertionError('The production Python request did not preserve captured form fields')
    if fixture.counts['POST /fixture/unexpected']:
        raise AssertionError('Unexpected native navigation reached the upstream server')
    report = fixture.report or {}
    if fixture.scenario in CSS_SCENARIOS:
        expected = CSS_SCENARIOS[fixture.scenario]
        if (not report.get('complete') or report.get('renderedOutcome') != expected or report.get('directResult')
                or not report.get('nativeResult') or fixture.counts['GET /fixture/result.css'] != 1):
            raise AssertionError('The result must be decided after Chrome applies the linked stylesheet')
        if expected == 'possible_slots':
            saved = fixture.api_check.directory / 'api-possible-slot' / 'response.html'
            booking = fixture.api_check.controller.saved_statuses[fixture.api_check.tag].get('bookingEvidence', {})
            if (saved.read_text() != result_document(fixture.scenario) or fixture.counts['POST /fixture/continue'] != 1
                    or booking.get('dates') != ['2026-12-07']):
                raise AssertionError('The rendered slot must remain interactive and retain its original response')
        elif fixture.counts['POST /fixture/continue']:
            raise AssertionError('A negative or unknown result cannot trigger the interactive form')
    if fixture.scenario in {'no_slots', 'lost_result_ack', 'python_no_slots'}:
        if not report.get('complete') or not report.get('directResult') or report.get('nativeResult'):
            raise AssertionError('A validated negative result should complete without native display')
        if fixture.counts['POST /fixture/continue']:
            raise AssertionError('A negative result unexpectedly used the interactive result form')
        if fixture.scenario == 'lost_result_ack' and fixture.counts['POST /api-state'] != 1:
            raise AssertionError('Lost acknowledgement did not use exactly one local state lookup')
    elif fixture.scenario in {'possible_slots', 'python_possible_slots'}:
        if not report.get('complete') or report.get('nativeResult', {}).get('url') != 'https://' + HOST + RESULT:
            raise AssertionError('The native result document did not remain interactive')
        if not report['nativeResult'].get('scriptExecuted') or not report['nativeResult'].get('cookieApplied'):
            raise AssertionError('The native document script or cookie state was not restored')
        interaction = next((event for event in fixture.events if event.get('interactivePost')), {})
        if not all(interaction.get(key) for key in ('resultFieldsPreserved', 'resultScriptExecuted', 'cookiesPreserved')):
            raise AssertionError('Interactive result form or cookies were not preserved')
    elif fixture.scenario not in CSS_SCENARIOS and (not report.get('helperError') or fixture.counts['POST /fixture/continue']):
        raise AssertionError('Expected handoff failure without another upstream action')
    return {'scenario': fixture.scenario, 'passed': True, 'upstreamAvailabilityPosts': count,
            'localStateLookups': fixture.counts['POST /api-state'],
            'interactiveResult': bool(report.get('nativeResult')), 'directResult': bool(report.get('directResult')),
            'fixtureEvents': fixture.events,
            'browserReport': report}


def run_fixture(scenario, browser=BROWSER, timeout=35, headless=False):
    fixture = Fixture(scenario)
    output = ROOT / 'output/playwright'
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='api-handoff-', dir=output) as temporary:
        directory = Path(temporary)
        directory.chmod(0o700)
        pin = certificate(directory)
        https = ThreadingHTTPServer(('127.0.0.1', 0), LocalHandler)
        bridge = ThreadingHTTPServer(('127.0.0.1', 0), LocalHandler)
        https.fixture = bridge.fixture = fixture
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(directory / 'certificate.pem', directory / 'key.pem')
        https.socket = context.wrap_socket(https.socket, server_side=True)
        servers = [https, bridge]
        if scenario.startswith('python_') or scenario in CSS_SCENARIOS:
            controller = Controller(directory)
            tag = 'fixture-proxy'
            controller.saved_statuses = {tag: {'checks': 0, 'kind': 'checking', 'running': True,
                'phase': 'result', 'preparingAt': None, 'pendingAt': 2000, 'lastAttemptAt': 2000,
                'lastStart': 1000, 'grantIndex': 1, 'province': 'Madrid', 'assignedProvince': 'Madrid',
                'lastCheck': 0}}
            ownership = SimpleNamespace(endpoint=tag, handle=SimpleNamespace(closed=False))
            fixture.api_check = ApiCheckBridge(controller, tag, ownership, directory / 'api')
            if scenario.startswith('python_'):
                proxy = ConnectProxyServer(('127.0.0.1', 0), ConnectProxyHandler)
                proxy.target_port = https.server_address[1]
                servers.append(proxy)
                fixture.api_check.proxy = f'http://127.0.0.1:{proxy.server_address[1]}'
                fixture.api_check.verify = str(directory / 'certificate.pem')
        for server in servers:
            threading.Thread(target=server.serve_forever, daemon=True).start()
        address = f'http://127.0.0.1:{bridge.server_address[1]}'
        extension_path = directory / 'extension'
        extension(extension_path, address, scenario)
        helper_hash = hashlib.sha256((extension_path / 'api-check.js').read_bytes()).hexdigest()
        commands = [str(browser), f'--user-data-dir={directory / "profile"}',
                    f'--load-extension={extension_path}', '--no-first-run', '--no-default-browser-check',
                    '--remote-debugging-port=0',
                    '--disable-background-networking', '--disable-component-update', '--no-proxy-server',
                    f'--host-resolver-rules=MAP {HOST} 127.0.0.1:{https.server_address[1]}, EXCLUDE 127.0.0.1, EXCLUDE localhost, MAP * ~NOTFOUND',
                    f'--ignore-certificate-errors-spki-list={pin}', 'about:blank']
        if headless:
            commands.insert(1, '--headless=new')
        with (directory / 'chrome.log').open('wb') as log:
            process = subprocess.Popen(commands, stdout=log, stderr=log)
            try:
                if not fixture.done.wait(timeout):
                    port = (directory / 'profile/DevToolsActivePort').read_text().splitlines()[0]
                    with urlopen(f'http://127.0.0.1:{port}/json/list', timeout=2) as response:
                        targets = json.load(response)
                    raise TimeoutError('Local browser handoff fixture timed out; counts=' + json.dumps(fixture.counts)
                                       + '; events=' + json.dumps(fixture.events)
                                       + '; targets=' + json.dumps([{'type': t['type'], 'url': t['url']} for t in targets]))
                time.sleep(0.15)
                return {**verify(fixture), 'helperSha256': helper_hash, 'headless': headless}
            finally:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
                for server in servers:
                    server.shutdown()
                    server.server_close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--scenario', choices=SCENARIOS, action='append')
    parser.add_argument('--browser', type=Path, default=BROWSER)
    parser.add_argument('--timeout', type=int, default=35)
    parser.add_argument('--headless', action='store_true', help='Run Chrome without a visible window')
    args = parser.parse_args()
    results = [run_fixture(scenario, args.browser, args.timeout, args.headless) for scenario in args.scenario or SCENARIOS]
    print(json.dumps(results, indent=2))
