const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(`${__dirname}/api-check.js`, 'utf8');
const URL = 'https://icp.administracionelectronica.gob.es/icpplustiem/acCitar';

function assertClosedBeforeDetach(calls) {
  assert.ok(calls.includes('close'));
  assert.ok(!calls.includes('detach') || calls.indexOf('close') < calls.indexOf('detach'));
}

function fixture(options = {}) {
  const events = new Set(), detaches = new Set(), calls = [], bridge = [];
  const captured = {province: 'Madrid', url: URL, status: 200, contentType: 'text/html',
    bodyBase64: Buffer.from('No hay citas disponibles').toString('base64'), elapsedMs: 12, fieldCount: 2,
    responseHeaders: [{name: 'content-type', value: 'text/html'}], ...options.captured};
  const emit = (method, params) => { for (const callback of [...events]) callback({tabId: 7}, method, params); };
  const request = {requestId: 'one', frameId: 'top', resourceType: 'Document', request: {method: 'POST', url: URL}};
  const chrome = {
    runtime: {id: 'extension'},
    debugger: {
      onEvent: {addListener: cb => events.add(cb), removeListener: cb => events.delete(cb)},
      onDetach: {addListener: cb => detaches.add(cb), removeListener: cb => detaches.delete(cb)},
      attach: async () => { calls.push('attach'); if (options.attachFails) throw new Error('PRIVATE_ATTACH_ERROR'); },
      detach: async () => { calls.push('detach'); if (options.detachFails) throw new Error('Detach failed'); },
      sendCommand: async (target, method, params) => {
        calls.push([method, params]);
        if (method === 'Runtime.evaluate') {
          if (options.detachDuringFetch) {
            for (const callback of [...detaches]) callback({tabId: 7}, 'canceled_by_user');
          }
          return {result: {value: captured}};
        }
        if (method === 'Page.getFrameTree') return {frameTree: {frame: {id: 'top'}}};
        if (method === 'Fetch.fulfillRequest') {
          if (options.fulfillFails) throw new Error('PRIVATE_ERROR');
          if (options.duplicate) emit('Fetch.requestPaused', {...request, requestId: 'duplicate'});
          emit('Page.frameNavigated', {frame: {id: 'top', url: options.commitUrl || URL}});
        }
        return {};
      },
    },
    cookies: {getAll: async () => [{name: 'fixture', value: 'private'}]},
    tabs: {
      sendMessage: async (...args) => {
        calls.push(['submit', ...args]);
        if (options.submitted === false) return {submitted: false};
        emit('Fetch.requestPaused', {...request, ...options.request});
        return {submitted: true};
      },
      remove: async () => {
        calls.push('close');
        if (options.closeFails) throw new Error('close failed');
        if (options.removalDetaches) {
          for (const callback of [...detaches]) callback({tabId: 7}, 'target_closed');
        }
      },
    },
  };
  const context = vm.createContext({chrome, BRIDGE: 'http://127.0.0.1:1234',
    ICP_RUNNER: options.python ? {directApi: true, pythonApi: true} : undefined,
    URL: global.URL, AbortSignal, setTimeout, clearTimeout, TextEncoder, Uint8Array,
    fetch: async (url, config) => {
      const path = url.split('/').at(-1);
      const payload = config?.body && JSON.parse(config.body);
      bridge.push({path, payload});
      if (path === 'health') return {ok: true, json: async () => ({token: 'secret'})};
      if (path === 'api-attempt') return {ok: true, json: async () => ({granted: options.granted !== false})};
      if (path === 'api-native') {
        const outcome = options.pythonOutcome || 'possible_slots';
        const possibleSlots = outcome === 'possible_slots';
        return {ok: true, json: async () => {
          if (options.pythonDelay) await new Promise(resolve => setTimeout(resolve, options.pythonDelay));
          return {outcome, possibleSlots, ...(options.pythonSupportId ? {supportId: options.pythonSupportId} : {}),
            transportError: !!options.transportError, ...(possibleSlots ? {response: captured} : {})};
        }};
      }
      if (path === 'api-result') return {ok: !options.bridgeFails, json: async () => options.result || {outcome: 'possible_slots', possibleSlots: true}};
      if (path === 'api-state') return {ok: true, json: async () => options.savedResult || {possibleSlots: !!options.savedPossible}};
      throw new Error('Unexpected bridge path');
    },
  });
  vm.runInContext(source, context);
  const run = () => context.submitDirectAvailability({id: 7}, {province: 'Madrid', menuDocumentId: 'menu', pendingAt: 1});
  return {run, calls, bridge, events, detaches};
}

for (const outcome of ['no_slots', 'clave_only']) {
  test(`${outcome} completes after validation without native navigation`, async () => {
    const f = fixture({result: {outcome, possibleSlots: false}});
    const completed = await f.run();
    assert.equal(completed.submitted, true);
    assert.equal(completed.outcome, outcome);
    const commands = f.calls.filter(Array.isArray).map(call => call[0]);
    assert.equal(commands.filter(name => name === 'Runtime.evaluate').length, 1);
    assert.equal(commands.some(name => ['Page.enable', 'Fetch.enable', 'Fetch.fulfillRequest', 'submit'].includes(name)), false);
    assert.equal(f.calls.includes('close'), false);
    assert.equal(f.events.size + f.detaches.size, 0);
  });
}

test('Python transport captures one native POST and aborts a validated negative navigation', async () => {
  const f = fixture({python: true, pythonOutcome: 'no_slots'});
  const completed = await f.run();
  assert.equal(completed.submitted, true);
  assert.equal(completed.outcome, 'no_slots');
  assert.deepEqual(f.bridge.map(row => row.path), ['health', 'api-attempt', 'api-native']);
  assert.equal(f.bridge[2].payload.cookies.length, 1);
  assert.equal(f.calls.some(row => row[0] === 'Runtime.evaluate'), false);
  assert.equal(f.calls.filter(row => row[0] === 'Fetch.failRequest').length, 1);
  assert.equal(f.calls.some(row => row[0] === 'Fetch.fulfillRequest'), false);
  assert.equal(f.calls.includes('close'), false);
});

test('Python transport waits for a valid response beyond five seconds', async () => {
  const f = fixture({python: true, pythonOutcome: 'no_slots', pythonDelay: 5300});
  const completed = await f.run();
  assert.equal(completed.outcome, 'no_slots');
  assert.equal(f.calls.includes('close'), false);
  assert.equal(f.calls.filter(row => row[0] === 'Fetch.failRequest').length, 1);
});

test('Python transport fulfills a possible appointment from the captured response', async () => {
  const f = fixture({python: true});
  const completed = await f.run();
  assert.equal(completed.submitted, true);
  assert.equal(completed.outcome, 'possible_slots');
  assert.equal(f.calls.filter(row => row[0] === 'Fetch.fulfillRequest').length, 1);
  assert.equal(f.calls.some(row => row[0] === 'Fetch.failRequest'), false);
  assert.equal(f.calls.includes('close'), false);
});

test('Python transport failure never continues the native request upstream', async () => {
  const f = fixture({python: true, pythonOutcome: 'attention', transportError: true});
  await assert.rejects(f.run(), error => error.failureCategory === 'remote_request');
  assert.equal(f.calls.some(row => row[0] === 'Fetch.fulfillRequest'), false);
  assert.ok(f.calls.some(row => row[0] === 'Fetch.failRequest'));
  assert.equal(f.calls.includes('close'), false);
});

test('one authorized possible-slot fetch is handed to native navigation without an upstream continuation', async () => {
  const f = fixture();
  assert.equal((await f.run()).submitted, true);
  assert.deepEqual(f.bridge.map(row => row.path), ['health', 'api-attempt', 'api-result']);
  assert.deepEqual(Object.keys(f.bridge[2].payload).sort(), ['bodyBase64', 'contentType', 'elapsedMs', 'fieldCount', 'province', 'status', 'url']);
  const commands = f.calls.filter(Array.isArray).map(call => call[0]);
  assert.equal(commands.filter(name => name === 'Runtime.evaluate').length, 1);
  assert.equal(commands.filter(name => name === 'Fetch.fulfillRequest').length, 1);
  assert.equal(commands.some(name => name.includes('continue')), false);
  assert.ok(commands.indexOf('Fetch.enable') < commands.indexOf('submit'));
  const fulfill = f.calls.find(row => row[0] === 'Fetch.fulfillRequest')[1];
  assert.equal(Buffer.from(fulfill.body, 'base64').toString(), 'No hay citas disponibles');
  assert.equal(f.calls.includes('close'), false);
  assert.equal(f.events.size + f.detaches.size, 0);
});

test('denied durable attempt grants issue no availability request or native submission', async () => {
  const f = fixture({granted: false});
  await assert.rejects(f.run(), error => error.failureCategory === 'local_setup');
  assert.equal(f.calls.some(row => row[0] === 'Runtime.evaluate' || row[0] === 'submit'), false);
  assertClosedBeforeDetach(f.calls);
});

for (const outcome of ['attention', 'blocked', 'http_error', 'redirect', 'unknown']) {
  test(`${outcome} server result stops without native fallback`, async () => {
    const f = fixture({result: {outcome, possibleSlots: false}});
    await assert.rejects(f.run(), error => error.failureCategory === 'remote_request');
    assert.equal(f.calls.filter(row => row[0] === 'Runtime.evaluate').length, 1);
    assert.equal(f.calls.some(row => row[0] === 'submit' || row[0] === 'Fetch.fulfillRequest'), false);
    assert.equal(f.events.size + f.detaches.size, 0);
  });
}

for (const request of [
  {frameId: 'other'}, {resourceType: 'XHR'}, {request: {method: 'GET', url: URL}},
  {request: {method: 'POST', url: URL + '?changed=1'}},
]) {
  test(`mismatched navigation is failed and closed: ${JSON.stringify(request)}`, async () => {
    const f = fixture({request});
    await assert.rejects(f.run());
    assert.equal(f.calls.some(row => row[0] === 'Fetch.fulfillRequest'), false);
    assert.ok(f.calls.some(row => row[0] === 'Fetch.failRequest'));
    assertClosedBeforeDetach(f.calls);
    assert.equal(f.events.size + f.detaches.size, 0);
  });
}

test('duplicate paused requests are never fulfilled twice or released upstream', async () => {
  const f = fixture({duplicate: true});
  await assert.rejects(f.run());
  assert.equal(f.calls.filter(row => row[0] === 'Fetch.fulfillRequest').length, 1);
  assert.ok(f.calls.some(row => row[0] === 'Fetch.failRequest' && row[1].requestId === 'duplicate'));
  assertClosedBeforeDetach(f.calls);
});

test('possible-slot handoff failure retains the known possible flag and closes before detach', async () => {
  const f = fixture({fulfillFails: true, result: {outcome: 'possible_slots', possibleSlots: true}});
  await assert.rejects(f.run(), error => error.possibleSlots === true && error.outcome === 'possible_slots' &&
    error.failureCategory === 'local_display' && !error.message.includes('PRIVATE_ERROR'));
  assert.ok(f.calls.some(row => row[0] === 'Fetch.failRequest'));
  assertClosedBeforeDetach(f.calls);
});

test('uncertain tab closure retains the interception guard instead of detaching', async () => {
  const f = fixture({fulfillFails: true, closeFails: true});
  await assert.rejects(f.run());
  assert.equal(f.calls.includes('detach'), false);
  assert.equal(f.events.size, 1);
  await assert.rejects(f.run(), /not authorized/);
});

test('repeated successful operations remove event listeners after every navigation', async () => {
  const f = fixture();
  await f.run();
  await f.run();
  assert.equal(f.events.size + f.detaches.size, 0);
  assert.equal(f.calls.filter(row => row[0] === 'Runtime.evaluate').length, 2);
  assert.equal(f.calls.filter(row => row === 'detach').length, 2);
});

for (const possible of [false, true]) {
  test(`failed success-path detach closes the consumed tab instead of reporting success (possible=${possible})`, async () => {
    const f = fixture({detachFails: true, result: {outcome: possible ? 'possible_slots' : 'no_slots', possibleSlots: possible}});
    await assert.rejects(f.run(), error => !!error.possibleSlots === possible &&
      error.failureCategory === (possible ? 'local_display' : 'remote_request'));
    assert.equal(f.calls.filter(row => row[0] === 'Runtime.evaluate').length, 1);
    assert.equal(f.calls.filter(row => row[0] === 'Fetch.fulfillRequest').length, possible ? 1 : 0);
    assert.equal(f.calls.filter(row => row === 'detach').length, 1);
    assert.ok(f.calls.indexOf('detach') < f.calls.indexOf('close'));
    assert.equal(f.events.size + f.detaches.size, 0);
  });
}

test('bridge failure does not submit a fallback navigation', async () => {
  const f = fixture({bridgeFails: true});
  await assert.rejects(f.run(), error => error.failureCategory === 'local_result');
  assert.equal(f.calls.some(row => row[0] === 'submit'), false);
  assert.equal(f.calls.filter(row => row[0] === 'Runtime.evaluate').length, 1);
});

test('lost result acknowledgement recovers a saved possible slot with one local status read', async () => {
  const f = fixture({bridgeFails: true, savedPossible: true});
  await assert.rejects(f.run(), error => error.possibleSlots === true);
  assert.equal(f.bridge.filter(row => row.path === 'api-state').length, 1);
  assert.equal(f.calls.filter(row => row[0] === 'Runtime.evaluate').length, 1);
  assert.equal(f.calls.some(row => row[0] === 'submit'), false);
});

for (const outcome of ['no_slots', 'clave_only', 'possible_slots']) {
  test(`a valid same-grant saved ${outcome} result restores local handoff without another upstream fetch`, async () => {
    const f = fixture({bridgeFails: true, savedResult: {outcome, possibleSlots: outcome === 'possible_slots'}});
    assert.equal((await f.run()).submitted, true);
    assert.equal(f.bridge.filter(row => row.path === 'api-state').length, 1);
    assert.equal(f.calls.filter(row => row[0] === 'Runtime.evaluate').length, 1);
    assert.equal(f.calls.filter(row => row[0] === 'Fetch.fulfillRequest').length, outcome === 'possible_slots' ? 1 : 0);
    assert.equal(f.calls.includes('close'), false);
  });
}

test('recovered possible-slot state survives a failed local handoff', async () => {
  const f = fixture({bridgeFails: true, savedResult: {outcome: 'possible_slots', possibleSlots: true}, fulfillFails: true});
  await assert.rejects(f.run(), error => error.possibleSlots === true);
  assert.equal(f.calls.filter(row => row[0] === 'Runtime.evaluate').length, 1);
  assertClosedBeforeDetach(f.calls);
});

test('saved attention state cannot restore a native handoff', async () => {
  const f = fixture({bridgeFails: true, savedResult: {outcome: 'attention', possibleSlots: false}});
  await assert.rejects(f.run());
  assert.equal(f.calls.filter(row => row[0] === 'Runtime.evaluate').length, 1);
  assert.equal(f.calls.some(row => row[0] === 'submit'), false);
});

test('decoded-body transport headers are rejected before native rendering', async () => {
  const f = fixture({captured: {responseHeaders: [{name: 'content-encoding', value: 'gzip'}]}});
  await assert.rejects(f.run());
  assert.equal(f.calls.some(row => row[0] === 'submit'), false);
});

test('a non-200 response cannot be rendered as success even with a conflicting acknowledgement', async () => {
  const f = fixture({captured: {status: 500}});
  await assert.rejects(f.run(), error => error.failureCategory === 'remote_request');
  assert.equal(f.calls.some(row => row[0] === 'submit'), false);
});

test('ambiguous page-fetch failure never falls back to a native availability request', async () => {
  const f = fixture({captured: {error: 'fetch_failed', availabilityRequestAttempted: true}});
  await assert.rejects(f.run(), error => error.failureCategory === 'remote_request');
  assert.equal(f.calls.filter(row => row[0] === 'Runtime.evaluate').length, 1);
  assert.equal(f.calls.some(row => row[0] === 'submit'), false);
  assert.equal(f.bridge.some(row => row.path === 'api-result'), false);
});

test('decoded response bodies over two MiB are rejected before handoff', async () => {
  const f = fixture({captured: {bodyBase64: Buffer.alloc(2 * 1024 * 1024 + 1).toString('base64')}});
  await assert.rejects(f.run());
  assert.equal(f.calls.some(row => row[0] === 'submit'), false);
});

test('the page fetch validates the menu, preserves binary bytes, and strips decoded-body headers', async () => {
  const calls = [];
  const form = {method: 'post', enctype: 'application/x-www-form-urlencoded'};
  const headers = new Headers({'Content-Type': 'text/html; charset=iso-8859-1', 'Content-Encoding': 'gzip',
    'Content-Length': '5', 'Connection': 'X-Hop', 'X-Hop': 'remove', 'Content-Security-Policy': "default-src 'self'"});
  const response = {url: URL, redirected: false, status: 200, headers,
    body: {getReader: () => { let done = false; return {read: async () => done ? {done: true} :
      (done = true, {done: false, value: new Uint8Array([0x3c, 0xff, 0x00, 0x3e])})}; }}};
  const window = {}; window.top = window;
  const context = vm.createContext({URL: global.URL, URLSearchParams, TextEncoder, Uint8Array, AbortSignal, performance,
    btoa: value => Buffer.from(value, 'binary').toString('base64'), window, location: {href: URL.replace('acCitar', 'acValidarEntrada')},
    document: {querySelector: () => ({disabled: false, value: 'SOLICITAR CITA', getClientRects: () => [1], closest: () => form})},
    FormData: class { entries() { return [['opaque', 'PRIVATE_VALUE']][Symbol.iterator](); } },
    fetch: async (url, config) => { calls.push({url, config}); return response; },
  });
  vm.runInContext(source, context);
  const result = await context.directAvailabilityInPage('Madrid');
  assert.equal(calls.length, 1);
  assert.equal(calls[0].config.redirect, 'error');
  assert.equal(calls[0].config.credentials, 'same-origin');
  assert.deepEqual([...Buffer.from(result.bodyBase64, 'base64')], [0x3c, 0xff, 0x00, 0x3e]);
  assert.deepEqual(Array.from(result.responseHeaders, row => row.name).sort(), ['content-security-policy', 'content-type']);
  context.location.href = URL;
  assert.equal((await context.directAvailabilityInPage('Madrid')).error, 'unexpected_menu');
  assert.equal(calls.length, 1);
});

test('debugger setup failures do not blame the remote proxy or expose exception text', async () => {
  const f = fixture({attachFails: true});
  await assert.rejects(f.run(), error => error.failureCategory === 'local_setup' &&
    !error.message.includes('PRIVATE_ATTACH_ERROR'));
  assert.equal(f.calls.some(row => row[0] === 'Runtime.evaluate'), false);
});

test('a rejected local menu before fetch is a setup failure', async () => {
  const f = fixture({captured: {error: 'invalid_form', availabilityRequestAttempted: false}});
  await assert.rejects(f.run(), error => error.failureCategory === 'local_setup');
  assert.equal(f.bridge.some(row => row.path === 'api-result'), false);
});

test('a failed display after a verified possible-slot result is local, not a remote request failure', async () => {
  const f = fixture({fulfillFails: true});
  await assert.rejects(f.run(), error => error.failureCategory === 'local_display' &&
    !error.message.includes('PRIVATE_ERROR'));
  assert.equal(f.calls.filter(row => row[0] === 'Runtime.evaluate').length, 1);
});

test('a verified rejection leaves the tab alive until the worker can report the failure', async () => {
  const f = fixture({result: {outcome: 'blocked', possibleSlots: false}, removalDetaches: true});
  await assert.rejects(f.run(), error => error.failureCategory === 'remote_request');
  assert.equal(f.calls.includes('close'), false);
  assert.equal(f.calls.includes('detach'), true);
});

test('blocked availability results carry only the reported support ID on the failure', async () => {
  const browser = fixture({result: {outcome: 'blocked', possibleSlots: false, supportId: '6677429521898476351'}});
  await assert.rejects(browser.run(), error => error.failureCategory === 'remote_request' &&
    error.outcome === 'blocked' && error.supportId === '6677429521898476351');
  const python = fixture({python: true, pythonOutcome: 'blocked', pythonSupportId: '6677429521898476351'});
  await assert.rejects(python.run(), error => error.failureCategory === 'remote_request' &&
    error.outcome === 'blocked' && error.supportId === '6677429521898476351');
});

test('unexpected debugger detachment during fetch is a local recovery failure', async () => {
  const f = fixture({detachDuringFetch: true});
  await assert.rejects(f.run(), error => error.failureCategory === 'local_result');
  assert.equal(f.bridge.some(row => row.path === 'api-result'), false);
});
