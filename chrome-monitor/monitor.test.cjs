const assert = require("node:assert/strict");
const test = require("node:test");
const fs = require("node:fs");
const vm = require("node:vm");
const {classify, availabilityPath, flowPhase} = require("./classify.js");
const resultFixtures = require("./result-fixtures.json");
const URL_ICP = "https://icp.administracionelectronica.gob.es/icpplustieb/acCitar";
const ROOT = "https://icp.administracionelectronica.gob.es/icpplus/index.html";
const page = overrides => ({url: URL_ICP, text: "", ...overrides});
const urls = {province: ROOT, procedure: URL_ICP.replace("acCitar", "citar?p=8"), information: URL_ICP.replace("acCitar", "acInfo"), identity: URL_ICP.replace("acCitar", "acEntrada"), menu: URL_ICP.replace("acCitar", "acValidarEntrada"), result: URL_ICP};
const procedureUrls = {Barcelona: `${urls.procedure}&locale=es`,
  Madrid: `${urls.procedure.replace('icpplustieb', 'icpplustiem').replace('p=8', 'p=28')}&locale=es`};
const applicant = {nie: "X0000000T", name: "TEST APPLICANT", nationality: "NEPAL"};

test("only the actual availability page can report no slots", () => {
  assert.equal(classify(page({url: urls.procedure, text: "No hay citas disponibles"})), "attention");
  assert.equal(classify(page({text: "No hay citas disponibles", procedureForm: true})), "attention");
  assert.equal(availabilityPath("https://example.com/icpplustieb/acCitar"), false);
  assert.equal(flowPhase(urls.procedure.replace("p=8", "p=28")), null);
});
test("Cl@ve offers never trigger a slot alert for the route without Cl@ve", () => {
  assert.equal(classify(page({text: "En este momento no hay citas disponibles para la reserva sin cl@ve. SÍ TIENEN CITAS DISPONIBLES MEDIANTE CL@VE."})), "clave_only");
  assert.equal(classify(page({text: "There are currently no appointments available for booking without a Cl@ve PIN. Appointments are available using Cl@ve."})), "clave_only");
});
test("Madrid phases and results are recognized only under their matching province", () => {
  for (const phase of ["procedure", "information", "identity", "menu", "result"]) {
    const url = urls[phase].replace("icpplustieb", "icpplustiem").replace("p=8", "p=28");
    assert.equal(flowPhase(url, "Madrid"), phase);
    assert.equal(flowPhase(url, "Barcelona"), null);
  }
  assert.equal(classify(page({url: URL_ICP.replace("icpplustieb", "icpplustiem"), text: "No hay citas disponibles"})), "no_slots");
});
test("Madrid's acCitarB response needs actual availability evidence", () => {
  const url = URL_ICP.replace('icpplustieb', 'icpplustiem') + 'B';
  assert.equal(flowPhase(url, 'Madrid'), 'result');
  assert.equal(flowPhase(url, 'Barcelona'), null);
  assert.equal(flowPhase(url + 'Other', 'Madrid'), null);
  assert.equal(classify(page({url, text: 'En este momento no hay citas disponibles'})), 'no_slots');
  assert.equal(classify(page({url, text: 'No hay citas disponibles para la reserva sin Cl@ve.'})), 'clave_only');
  assert.equal(classify(page({url, text: ''})), 'attention');
  assert.equal(classify(page({url, text: 'Access denied'})), 'blocked');
});
test("blocks and unfamiliar pages cannot appear healthy", () => {
  assert.equal(classify(page({text: "Request Rejected", bookingControls: true})), "blocked");
  assert.equal(classify(page({text: "Se ha producido un error"})), "attention");
  assert.equal(classify(page({bookingControls: true})), "possible_slots");
});
test("actionable booking evidence wins over conflicting text, while text alone needs review", () => {
  assert.equal(classify(page({text: "No hay citas disponibles", bookingControls: true})), "possible_slots");
  assert.equal(classify(page({text: "Seleccione la fecha", bookingControls: false})), "attention");
  assert.equal(classify(page({text: "No hay citas disponibles", bookingControls: false})), "no_slots");
});
for (const fixture of resultFixtures) {
  test(`shared result fixture: ${fixture.name}`, () => {
    assert.equal(classify(page({text: fixture.text, bookingControls: fixture.bookingControls})), fixture.expected);
  });
}

test("a no-slot result shown on a form URL is classified even without its form controls", () => {
  assert.equal(classify(page({url: urls.identity, text: "En este momento no hay citas disponibles", missingControls: true})), "no_slots");
  assert.equal(classify(page({url: urls.menu,
    text: "En este momento no hay citas disponibles para la reserva sin cl@ve. SÍ TIENEN CITAS DISPONIBLES MEDIANTE CL@VE.",
    missingControls: true})), "clave_only");
  assert.equal(classify(page({url: urls.identity, text: "Seleccione la fecha", missingControls: true})), "attention");
});

test("a no-slot message on a form page without its form is reported as a result", async () => {
  const messages = [];
  const context = vm.createContext({location: {href: urls.identity}, URL, Date,
    setTimeout() {}, setInterval() {},
    document: {title: '', body: {innerText: 'En este momento no hay citas disponibles'}, querySelector: () => null},
    chrome: {runtime: {sendMessage: async message => {messages.push(message); return {};}}}});
  vm.runInContext(fs.readFileSync(`${__dirname}/classify.js`, 'utf8'), context);
  vm.runInContext(fs.readFileSync(`${__dirname}/content.js`, 'utf8'), context);
  await vm.runInContext('inspect()', context);
  assert.equal(messages.length, 1);
  assert.equal(messages[0].phase, 'identity');
  assert.equal(messages[0].kind, 'no_slots');
});

test("the validation page can end the check with a back button instead of an appointment menu", async () => {
  const messages = [];
  const back = {value: "Volver", click() { assert.fail("unexpected navigation"); }};
  const context = vm.createContext({location: {href: urls.menu}, URL, Date,
    setTimeout() {}, setInterval() {}, addEventListener() {},
    document: {body: {innerText: "No hay citas disponibles para la reserva sin Cl@ve."},
      querySelector: selector => selector === "#btnEnviar" ? back : null},
    chrome: {runtime: {onMessage: {addListener() {}}, sendMessage: async message => {
      messages.push(message);
      return {};
    }}}});
  vm.runInContext(fs.readFileSync(`${__dirname}/classify.js`, 'utf8'), context);
  vm.runInContext(fs.readFileSync(`${__dirname}/content.js`, 'utf8'), context);
  await vm.runInContext('inspect()', context);
  assert.deepEqual(messages.map(message => message.kind), ['clave_only']);
});

test("a 403 or the plain Forbidden page stops the flow immediately", async () => {
  const body = "Forbidden\nYou don't have permission to access this resource.";
  for (const [phase, responseStatus, title, innerText] of [
    ['procedure', 403, '', ''],
    ['procedure', 0, '403 Forbidden', body],
    ['procedure', 0, '', body],
    ['result', 403, '', 'No hay citas disponibles'],
  ]) {
    const messages = [];
    const context = vm.createContext({location: {href: urls[phase]}, URL, Date,
      setTimeout() {}, setInterval() {}, performance: {getEntriesByType: () => [{responseStatus}]},
      document: {title, body: {innerText}, querySelector: () => null},
      chrome: {runtime: {sendMessage: async message => {messages.push(message); return {};}}}});
    vm.runInContext(fs.readFileSync(`${__dirname}/classify.js`, 'utf8'), context);
    vm.runInContext(fs.readFileSync(`${__dirname}/content.js`, 'utf8'), context);
    await vm.runInContext('inspect()', context);
    assert.deepEqual(messages.map(m => [m.kind, m.reason]), [['blocked', 'forbidden']]);
  }
  const h = await harness({runner: true, prepareAhead: true, sharedBrowser: true, province: 'Madrid'});
  await h.message({type: 'start', interval: 180});
  await h.page('procedure', 'blocked', 'forbidden', 'Madrid', {reason: 'forbidden'});
  assert.match(h.state().message, /HTTP 403 Forbidden.*procedure page/);
  assert.equal(h.state().checks, 0);
  assert.equal(h.state().preparingAt, null);
  assert.equal(h.applicantRequests.length, 0);
  assert.deepEqual(h.permissions.map(item => item.path), ['prepare']);
});

test("a rate limit on an information or result page is reported immediately", async () => {
  for (const [phase, responseStatus, title] of [
    ['information', 200, '429 Too Many Requests'], ['result', 200, 'Demasiadas solicitudes'],
    ['result', 429, ''],
  ]) {
    const messages = [];
    const context = vm.createContext({location: {href: urls[phase]}, URL, Date,
      setTimeout() {}, setInterval() {}, performance: {getEntriesByType: () => [{responseStatus}]},
      document: {title, body: {innerText: title}, querySelector: () => null},
      chrome: {runtime: {sendMessage: async message => {messages.push(message); return {};}}}});
    vm.runInContext(fs.readFileSync(`${__dirname}/classify.js`, 'utf8'), context);
    vm.runInContext(fs.readFileSync(`${__dirname}/content.js`, 'utf8'), context);
    await vm.runInContext('inspect()', context);
    assert.equal(messages.length, 1);
    assert.equal(messages[0].reason, 'rate_limited');
    assert.equal(messages[0].kind, 'attention');
  }
  const sitePauseUntil = Date.now() + 1800000;
  const h = await harness({runner: true, prepareAhead: true, sharedBrowser: true,
    sitePauseUntil: status => status.kind === 'attention' ? sitePauseUntil : undefined});
  await h.message({type: 'start', interval: 180});
  await h.page('procedure');
  await h.page('information', 'attention', 'rate-limit', 'Barcelona', {reason: 'rate_limited'});
  assert.match(h.state().message, /429 Too Many Requests on the information page/);
  assert.equal(h.alarms.get('icp-check').scheduledTime, sitePauseUntil);
  assert.equal(h.state().checks, 0);
  assert.equal(h.state().preparingAt, null);
});

test("form failures report only a fixed category and never echo page identifiers", async () => {
  const messages = [];
  const context = vm.createContext({location: {href: urls.province}, URL, Date,
    setTimeout() {}, setInterval() {},
    document: {title: 'Error', body: {innerText: 'Se ha producido un error X0000000T TEST APPLICANT'}, querySelector: () => null},
    chrome: {runtime: {sendMessage: async message => {messages.push(message); return {};}}}});
  vm.runInContext(fs.readFileSync(`${__dirname}/classify.js`, 'utf8'), context);
  vm.runInContext(fs.readFileSync(`${__dirname}/content.js`, 'utf8'), context);
  assert.equal(vm.runInContext('formFailure(document.body.innerText)', context), 'site_error');
  context.Date = class extends Date { static now() { return Date.now() + 111000; } };
  await vm.runInContext('inspect()', context);
  assert.equal(messages[0].reason, 'site_error');
  assert.equal(JSON.stringify(messages).includes(applicant.nie), false);
  assert.equal(JSON.stringify(messages).includes(applicant.name), false);
});

test("slow pages are given the full page timeout before reporting an empty document", async () => {
  const messages = [];
  let now = Date.now();
  class Clock extends Date { static now() { return now; } }
  const context = vm.createContext({location: {href: urls.identity}, URL, Date: Clock,
    setTimeout() {}, setInterval() {},
    document: {title: '', body: {innerText: ''}, querySelector: () => null},
    chrome: {runtime: {sendMessage: async message => {messages.push(message); return {};}}}});
  vm.runInContext(fs.readFileSync(`${__dirname}/classify.js`, 'utf8'), context);
  vm.runInContext(fs.readFileSync(`${__dirname}/content.js`, 'utf8'), context);
  now += 109000;
  await vm.runInContext('inspect()', context);
  assert.equal(messages.length, 0);
  now += 2000;
  await vm.runInContext('inspect()', context);
  assert.equal(messages.length, 1);
  assert.equal(messages[0].reason, 'empty_document');
});

test("a loaded blank acCitarB page is an unconfirmed result, not a completed check", async () => {
  const messages = [];
  let now = Date.now();
  class Clock extends Date { static now() { return now; } }
  const context = vm.createContext({location: {href: urls.result + 'B'}, URL, Date: Clock,
    setTimeout() {}, setInterval() {},
    document: {readyState: 'complete', title: '', body: {innerText: ''},
      querySelector: () => null, querySelectorAll: () => []},
    chrome: {runtime: {sendMessage: async message => {messages.push(message); return {};}}}});
  vm.runInContext(fs.readFileSync(`${__dirname}/classify.js`, 'utf8'), context);
  vm.runInContext(fs.readFileSync(`${__dirname}/content.js`, 'utf8'), context);
  await vm.runInContext('inspect()', context);
  assert.equal(messages.length, 0);
  now += 5000;
  await vm.runInContext('inspect()', context);
  assert.deepEqual(messages.map(m => [m.kind, m.reason]), [['attention', 'empty_document']]);
});

test("a visible no-slot message split over lines is reported while deferred scripts are loading", async () => {
  const messages = [];
  const context = vm.createContext({location: {href: urls.result}, URL, Date,
    setTimeout() {}, setInterval() {},
    performance: {getEntriesByType: () => [{domContentLoadedEventStart: 0}]},
    document: {readyState: 'interactive', addEventListener() {},
      body: {innerText: 'En este momento no hay\n citas  disponibles para la reserva sin Cl@ve.'},
      querySelector: () => null, querySelectorAll: () => []},
    chrome: {runtime: {sendMessage: async message => {messages.push(message); return {};}}}});
  vm.runInContext(fs.readFileSync(`${__dirname}/classify.js`, 'utf8'), context);
  vm.runInContext(fs.readFileSync(`${__dirname}/content.js`, 'utf8'), context);
  await vm.runInContext('inspect()', context);
  assert.deepEqual(messages.map(m => m.kind), ['clave_only']);
});

test("a result page is checked even when an external stylesheet has not loaded", async () => {
  const messages = [];
  const context = vm.createContext({location: {href: urls.result}, URL, Date,
    setTimeout() {}, setInterval() {},
    document: {readyState: 'interactive', title: '', body: {innerText: 'En este momento no hay citas disponibles'},
      querySelector: () => null,
      querySelectorAll: selector => selector.includes('link[rel') ?
        [{sheet: null, disabled: false, relList: {contains: () => false}}] : []},
    chrome: {runtime: {sendMessage: async message => {messages.push(message); return {};}}}});
  vm.runInContext(fs.readFileSync(`${__dirname}/classify.js`, 'utf8'), context);
  vm.runInContext(fs.readFileSync(`${__dirname}/content.js`, 'utf8'), context);
  await vm.runInContext('inspect()', context);
  assert.equal(messages.length, 1);
  assert.equal(messages[0].kind, 'no_slots');
});

test("blocked pages send only a numeric ICP support ID and never applicant details", async () => {
  for (const [text, expected] of [
    ['Request Rejected. Your support ID is: <6677429521898476351>. X0000000T TEST APPLICANT', '6677429521898476351'],
    ['Request Rejected. Your support ID is: PRIVATE_APPLICANT', undefined],
    ['Request Rejected. Your support ID is: ' + '1'.repeat(65), undefined],
    ['Request Rejected without an identifier X0000000T TEST APPLICANT', undefined],
  ]) {
    const messages = [];
    const context = vm.createContext({location: {href: urls.province}, URL, Date,
      setTimeout() {}, setInterval() {},
      document: {title: 'Request Rejected', body: {innerText: text}, querySelector: () => null},
      chrome: {runtime: {sendMessage: async message => {messages.push(message); return {};}}}});
    vm.runInContext(fs.readFileSync(`${__dirname}/classify.js`, 'utf8'), context);
    vm.runInContext(fs.readFileSync(`${__dirname}/content.js`, 'utf8'), context);
    await vm.runInContext('inspect()', context);
    assert.equal(messages[0].kind, 'blocked');
    assert.equal(messages[0].supportId, expected);
    assert.equal(JSON.stringify(messages).includes(applicant.nie), false);
    assert.equal(JSON.stringify(messages).includes(applicant.name), false);
    assert.equal(JSON.stringify(messages).includes('PRIVATE'), false);
  }
});

async function harness({initial = {}, health = true, delivery = true, applicantEnabled = true, applicantTimeout = false, runner = false, runnerInterval = 180, province = "Barcelona", startupId, requestedCheckAt, countdownReset, openBrowserRequestedAt, sitePauseUntil, turn = {granted: true}, menuReady = true, manualCheck = false, prepareAhead = false, freshForms = false, sharedBrowser = false, directApi = false, minimizeOnStart = false, apiFailure, apiOutcome, preparation = {granted: true, province}, submitConfirmed = true, smsCode = null, postSuccessSeconds = 20} = {}) {
  let saved = structuredClone(initial);
  let clockOffset = 0;
  let smsCodeValue = smsCode;
  class Clock extends Date { static now() { return Date.now() + clockOffset; } }
  const handlers = {}, alarms = new Map(), timers = [], navigations = [], notifications = [], emails = [], applicantRequests = [], reported = [];
  const back = [], menuMessages = [], focusedWindows = [], permissions = [], createdTabs = [], apiRequests = [], cookieCalls = [];
  const staticResourceUpdates = [];
  let staticResourcesFiltered = true;
  let missingTab = false;
  let windowState = "normal";
  let activeDocumentToken = "initial";
  let mainFrame = null;
  const listen = name => ({addListener: callback => { handlers[name] = callback; }});
  const tab = {id: 7, url: URL_ICP, windowId: 1, status: 'complete'};
  const chrome = {
    runtime: {id: "a".repeat(32), onMessage: listen("message")},
    storage: {local: {get: async () => ({monitor: structuredClone(saved)}), set: async data => { saved = structuredClone(data.monitor); }}},
    alarms: {create: async (name, details) => alarms.set(name, {...details, scheduledTime: details.when || Clock.now() + (details.delayInMinutes || details.periodInMinutes || 1) * 60000}), clear: async name => alarms.delete(name), get: async name => alarms.get(name), onAlarm: listen("alarm")},
    notifications: {create: async (...args) => notifications.push(args), getPermissionLevel: async () => "granted", onClicked: listen("notification")},
    action: {setBadgeText: async () => {}, setBadgeBackgroundColor: async () => {}},
    tabs: {query: async () => [tab], get: async () => { if (missingTab) throw new Error("Tab closed"); return tab; },
      create: async options => { createdTabs.push(options); missingTab = false; tab.id += 1; tab.url = options.url; return tab; },
      remove: async () => {},
      goBack: async id => { back.push(id); },
      sendMessage: async (id, message, options = {}) => {
        if (message.type === 'current-document') return {documentToken: activeDocumentToken};
        menuMessages.push({id, type: message.type, documentId: options.documentId});
        return message.type === 'parked-menu-ready' ? {ready: menuReady} : {submitted: submitConfirmed};
      },
      reload: async () => { throw new Error("POST reload must never be used"); },
      update: async (id, options) => { if (options.url) {navigations.push(options.url); tab.url = options.url;} return tab; },
      onRemoved: listen("removed"), onUpdated: listen("updated")},
    webNavigation: {getFrame: async () => mainFrame},
    cookies: {
      getAll: async () => [
        {domain: '.administracionelectronica.gob.es', secure: true, path: '/', name: 'dtCookie', storeId: '0'},
        {domain: 'icp.administracionelectronica.gob.es', secure: false, path: '/icpplus', name: 'JSESSIONID', storeId: '0'},
      ],
      remove: async details => { cookieCalls.push(details); },
    },
    declarativeNetRequest: {
      updateEnabledRulesets: async options => {
        staticResourceUpdates.push(options);
        if (options.enableRulesetIds) staticResourcesFiltered = true;
        if (options.disableRulesetIds) staticResourcesFiltered = false;
      },
      getEnabledRulesets: async () => staticResourcesFiltered ? ['monitor_static_resources'] : [],
    },
    windows: {
      get: async () => ({state: windowState}),
      update: async (id, options) => {
        if (options.state) windowState = options.state;
        focusedWindows.push({id, ...options});
      },
    },
  };
  const context = vm.createContext({chrome, URL, AbortSignal, console, Date: Clock,
    setTimeout: (callback, milliseconds) => { timers.push({callback, milliseconds}); return timers.length; },
    clearTimeout: () => {},
    ICP_RUNNER: runner ? {sharedDatabase: true, bridge: "http://127.0.0.1:8765", interval: runnerInterval, province, startupId, manualCheck, prepareAhead, freshForms, sharedBrowser, ...(postSuccessSeconds === null ? {} : {postSuccessSeconds}), directApi, minimizeOnStart} : undefined,
    submitDirectAvailability: async (target, current) => {
      apiRequests.push({tabId: target.id, province: current.province, documentId: current.menuDocumentId});
      if (apiFailure) throw apiFailure;
      return {submitted: true, ...(apiOutcome ? {outcome: apiOutcome} : {})};
    },
    fetch: async (url, options = {}) => {
      if (url.endsWith("/health")) return {ok: health, json: async () => ({token: "test-token", applicantEnabled})};
      if (url.endsWith("/applicant")) {
        applicantRequests.push(options);
        if (applicantTimeout) throw new DOMException('Timed out', 'TimeoutError');
        return {ok: true, json: async () => applicant};
      }
      if (url.endsWith("/sms-code")) return {ok: true, json: async () => ({code: smsCodeValue})};
      if (url.endsWith("/menu-reuse")) return {ok: true, json: async () => ({allowed: true})};
      if (url.endsWith("/status")) {
        const status = JSON.parse(options.body);
        reported.push(status);
        const deadline = typeof sitePauseUntil === 'function' ? sitePauseUntil(status) : sitePauseUntil;
        return {ok: true, json: async () => ({requestedCheckAt, countdownReset, openBrowserRequestedAt, sitePauseUntil: deadline})};
      }
      if (url.endsWith("/turn") || url.endsWith('/prepare')) {
        permissions.push({path: url.split('/').at(-1), body: JSON.parse(options.body)});
        return {ok: true, json: async () => url.endsWith('/prepare') ? preparation : turn};
      }
      if (url.endsWith('/booking-step')) {
        const request = JSON.parse(options.body);
        permissions.push({path: 'booking-step', body: request});
        return {ok: true, json: async () => request.step === 'contact' ? {phone: '600000000', email: 'mock@example.org'} :
          request.step === 'confirm' ? {confirm: true} : request.step === 'sms' ? {confirm: true, sms: true} :
          request.step === 'receipt' ? {receipt: true} : {city: 'either', offices: ''}};
      }
      emails.push(JSON.parse(options.body)); return {ok: delivery};
    },
  });
  context.importScripts = name => vm.runInContext(fs.readFileSync(`${__dirname}/${name}`, "utf8"), context);
  vm.runInContext(fs.readFileSync(`${__dirname}/worker.js`, "utf8"), context);
  const flush = () => new Promise(resolve => setImmediate(resolve));
  await flush();
  const h = {alarms, timers, navigations, notifications, emails, applicantRequests, reported, tab, back, menuMessages, focusedWindows, permissions, createdTabs, apiRequests, cookieCalls, staticResourceUpdates, state: () => saved,
    advance: milliseconds => { clockOffset += milliseconds; },
    message: (message, sender = {}) => new Promise(resolve => handlers.message(
      message.type === 'page' ? {...message, documentToken: message.documentToken ?? sender.documentId} : message, sender, resolve)),
    alarm: async name => { handlers.alarm({name}); await flush(); },
    removeTab: async () => { missingTab = true; handlers.removed(tab.id); await flush(); },
    updated: async url => { handlers.updated(tab.id, {status: 'complete'}, {...tab, url}); await flush(); },
    frame: frame => { mainFrame = frame; },
    setToken: token => {activeDocumentToken = token;},
    setSmsCode: code => {smsCodeValue = code;},
  };
  h.page = (phase, kind = "form", documentId = phase, pageProvince = province, extra = {}) => {
    activeDocumentToken = documentId;
    return h.message({type: "page", phase, kind, ...extra}, {tab: {id: tab.id}, frameId: 0,
      url: pageProvince === "Madrid" ? urls[phase].replace("icpplustieb", "icpplustiem").replace("p=8", "p=28") : urls[phase], documentId});
  };
  h.throughMenu = async () => { for (const phase of ["province", "procedure", "information", "identity", "menu"]) await h.page(phase); };
  h.menuSignal = (type, documentId = 'menu') => h.message({type}, {tab: {id: tab.id},
    frameId: 0, url: urls.menu, documentId});
  return h;
}

test("each check repeats normal forms, never reloads POST, and cannot count an old result", async () => {
  const h = await harness();
  await h.message({type: "start", interval: 60});
  await h.alarm("icp-check");
  assert.deepEqual(h.navigations, [ROOT]);
  await h.page("result", "no_slots", "old-page");
  assert.equal(h.state().checks, 0);
  await h.throughMenu();
  await h.page("result", "clave_only", "fresh-page");
  await h.page("result", "clave_only", "fresh-page");
  assert.equal(h.state().checks, 1);
  assert.equal(JSON.stringify(h.state()).includes(applicant.nie), false);
  assert.equal(h.emails.length, 0);
  await h.alarm("icp-check");
  assert.deepEqual(h.navigations, [ROOT, ROOT]);
});
test("applicant details are released only to the expected identity form", async () => {
  const h = await harness();
  await h.message({type: "start", interval: 60});
  assert.equal(Object.keys(await h.page("identity")).length, 0);
  assert.equal(h.applicantRequests.length, 0);
  for (const phase of ["province", "procedure", "information"]) await h.page(phase);
  const response = await h.page("identity");
  assert.equal(response.applicant.nie, applicant.nie);
  assert.equal(h.applicantRequests.length, 1);
  assert.equal(h.applicantRequests[0].headers.Authorization, "Bearer test-token");
  assert.equal(JSON.stringify(h.state()).includes(applicant.nie), false);
});
test("a rejected request pauses monitoring instead of counting a check", async () => {
  const h = await harness();
  await h.message({type: "start", interval: 60});
  await h.page("province", "blocked");
  assert.equal(h.state().running, false);
  assert.equal(h.state().checks, 0);
  assert.equal(h.alarms.size, 0);
  assert.equal(h.notifications.length, 1);
  assert.equal(h.emails.length, 0);
});
test("blocked and unfamiliar result pages do not count as completed checks", async () => {
  for (const kind of ['blocked', 'attention']) {
    const h = await harness({runner: true});
    await h.message({type: "start", interval: 180});
    await h.throughMenu();
    await h.page("result", kind);
    assert.equal(h.state().checks, 0);
    assert.equal(h.state().lastCheck, undefined);
    assert.equal(h.state().failures, 1);
    assert.ok(h.state().retryAt > Date.now());
  }
});
test("a stale document error cannot interrupt a newer page, but an action failure still reports", async () => {
  const h = await harness({runner: true});
  await h.message({type: "start", interval: 180});
  await h.page('province');
  await h.page('procedure');
  await h.message({type: 'page', phase: 'province', kind: 'attention', reason: 'form_action_failed'},
    {tab: {id: h.tab.id}, frameId: 0, url: ROOT, documentId: 'province'});
  assert.equal(h.state().kind, 'checking');
  assert.equal(h.state().phase, 'information');
  await h.page('information');
  await h.message({type: 'page', phase: 'procedure', kind: 'attention', reason: 'form_action_failed'},
    {tab: {id: h.tab.id}, frameId: 0, url: urls.procedure, documentId: 'procedure'});
  assert.equal(h.state().kind, 'checking');
  const current = await harness({runner: true});
  await current.message({type: 'start', interval: 180});
  await current.page('province');
  await current.page('procedure');
  await current.message({type: 'page', phase: 'procedure', kind: 'attention', reason: 'form_action_failed'},
    {tab: {id: current.tab.id}, frameId: 0, url: urls.procedure, documentId: 'procedure'});
  assert.equal(current.state().kind, 'attention');
  assert.equal(current.state().checks, 0);
});
test("an older result document cannot interrupt a later result-phase check", async () => {
  const h = await harness({runner: true, prepareAhead: true, directApi: true});
  await prepareToMenu(h);
  await h.alarm('icp-check');
  await h.message({type: 'page', phase: 'result', kind: 'attention', reason: 'form_action_failed'},
    {tab: {id: h.tab.id}, frameId: 0, url: urls.result, documentId: 'old-result'});
  assert.equal(h.state().kind, 'checking');
  assert.ok(h.state().pendingAt);
  await h.message({type: 'page', phase: 'result', kind: 'no_slots'},
    {tab: {id: h.tab.id}, frameId: 0, url: urls.result, documentId: 'old-result'});
  assert.equal(h.state().checks, 0);
  await h.page('result', 'attention', 'new-result');
  assert.equal(h.state().kind, 'attention');
  assert.ok(h.state().retryAt > Date.now());
});

test("a possible slot stops navigation and keeps a desktop alert if email fails", async () => {
  const h = await harness({delivery: false});
  await h.message({type: "start", interval: 60});
  await h.throughMenu();
  await h.page("result", "possible_slots");
  assert.equal(h.state().kind, "possible_slots");
  assert.equal(h.state().running, false);
  assert.equal(h.notifications.length, 1);
  assert.match(h.state().emailError, /Email failed/);
  await h.alarm("icp-check");
  assert.equal(h.navigations.length, 1);
});
test("a stalled flow produces a desktop alert without email", async () => {
  const h = await harness();
  await h.message({type: "start", interval: 60});
  h.advance(90001);
  await h.alarm("icp-timeout");
  assert.equal(h.state().running, false);
  assert.match(h.state().message, /90 seconds/);
  assert.equal(h.notifications.length, 1);
  assert.equal(h.emails.length, 0);
});

test('a runner ends a page that never loads without counting a completed check', async () => {
  const h = await harness({runner: true});
  await h.message({type: 'start', interval: 180});
  h.advance(120001);
  const beforeTimeout = Date.now();
  await h.alarm('icp-page-timeout');
  assert.equal(h.state().pendingAt, null);
  assert.equal(h.state().kind, 'attention');
  assert.equal(h.state().checks, 0);
  assert.ok(h.state().retryAt >= beforeTimeout + 120001 + 300000);
  assert.match(h.state().message, /page did not load within 120 seconds on the province page/);
  assert.equal(h.alarms.has('icp-timeout'), false);
});

test('shared Chrome releases a timed-out proxy to the next proxy quickly', async () => {
  const h = await harness({runner: true, sharedBrowser: true});
  await h.message({type: 'start', interval: 180});
  h.advance(120001);
  const beforeTimeout = Date.now();
  await h.alarm('icp-page-timeout');
  assert.equal(h.state().kind, 'attention');
  assert.ok(h.state().retryAt >= beforeTimeout + 120001 + 29000);
  assert.ok(h.state().retryAt <= beforeTimeout + 120001 + 31000);
  const scheduled = h.alarms.get('icp-check').scheduledTime;
  assert.ok(scheduled >= beforeTimeout + 120001 + 29000);
  assert.ok(scheduled <= beforeTimeout + 120001 + 31000);
});

test('shared Chrome uses the short server cooldown after an ICP access rejection', async () => {
  const sitePauseUntil = Date.now() + 120000;
  const h = await harness({runner: true, sharedBrowser: true, sitePauseUntil});
  await h.message({type: 'start', interval: 180});
  const before = Date.now();
  await h.page('province', 'blocked', 'province', 'Barcelona', {supportId: '6677429521898476351'});
  assert.match(h.state().message, /ICP rejected access/);
  assert.ok(h.state().retryAt >= before + 59000);
  assert.ok(h.state().retryAt <= before + 61000);
  assert.equal(h.alarms.get('icp-check').scheduledTime, sitePauseUntil);
});

test('a confirmed browser error on the expected page enters cooldown immediately', async () => {
  const h = await harness({runner: true});
  await h.message({type: 'start', interval: 180});
  await h.page('province');
  h.tab.url = urls.procedure;
  h.frame({url: urls.province, errorOccurred: true});
  await h.updated(urls.procedure);
  assert.equal(h.state().kind, 'checking');

  h.frame({url: urls.procedure, errorOccurred: true});
  const beforeFailure = Date.now();
  await h.updated(urls.procedure);
  assert.match(h.state().message, /browser navigation failed on the procedure page/);
  assert.ok(h.state().retryAt >= beforeFailure + 300000);
  assert.equal(h.state().checks, 0);
});

test('a newly reached page gets its own load limit and ignores an older queued timeout', async () => {
  const h = await harness({runner: true});
  await h.message({type: 'start', interval: 180});
  h.advance(40000);
  await h.page('province');
  h.advance(80001);
  await h.alarm('icp-page-timeout');
  assert.equal(h.state().kind, 'checking');
  h.advance(40000);
  await h.alarm('icp-page-timeout');
  assert.equal(h.state().kind, 'attention');
});

test('a page timeout never replaces a completed result or closes a possible-slot flow', async () => {
  for (const kind of ['no_slots', 'possible_slots']) {
    const h = await harness({runner: true});
    await h.message({type: 'start', interval: 180});
    await h.throughMenu();
    await h.page('result', kind);
    h.advance(120001);
    await h.alarm('icp-page-timeout');
    assert.equal(h.state().kind, kind);
    assert.equal(h.state().checks, 1);
    assert.equal(h.alarms.has('icp-page-timeout'), false);
  }
});
test("invalid origins, fast intervals, and disabled applicant access cannot start", async () => {
  const h = await harness();
  assert.ok((await h.message({type: "start", interval: 1})).error);
  h.tab.url = "https://example.com";
  assert.ok((await h.message({type: "start", interval: 60})).error);
  for (const options of [{health: false}, {applicantEnabled: false}]) {
    const offline = await harness(options);
    assert.ok((await offline.message({type: "start", interval: 60})).error);
    assert.equal(offline.navigations.length, 0);
  }
});
test("the service worker restores alarms without repeating a check immediately", async () => {
  const h = await harness({initial: {running: true, tabId: 7, interval: 60, pendingAt: Date.now()}});
  assert.equal(h.alarms.size, 2);
  assert.equal(h.navigations.length, 0);
});

test("a shared applicant timeout ends the flow without blaming the site or retrying the roster transaction", async () => {
  const h = await harness({runner: true, prepareAhead: true, sharedBrowser: true, applicantTimeout: true});
  await h.message({type: 'start', interval: 180});
  for (const phase of ['procedure', 'information', 'identity']) await h.page(phase);
  assert.equal(h.applicantRequests.length, 1);
  assert.equal(h.state().kind, 'attention');
  assert.match(h.state().message, /saved applicant access timed out/);
  assert.equal(h.state().preparingAt, null);
  assert.equal(h.state().checks, 0);
  assert.ok(h.state().retryAt > Date.now());
});

test("proxy runner backs off after rejection without sending failure emails or counting a check", async () => {
  const h = await harness({runner: true});
  await h.message({type: "start", interval: 180});
  await h.page("province", "blocked");
  assert.equal(h.state().checks, 0);
  assert.equal(h.state().running, true);
  assert.ok(h.alarms.get("icp-check").when >= Date.now() + 299000);
  assert.equal(h.emails.length, 0);
  assert.equal(h.notifications.length, 0);
});

test("a rejected page retains a validated support ID in the fixed failure message", async () => {
  const h = await harness();
  await h.message({type: "start", interval: 60});
  await h.page("province");
  await h.page("procedure");
  await h.page("information", "blocked", "information", "Barcelona", {supportId: "6677429521898476351"});
  assert.equal(h.state().message,
    "Monitoring paused: ICP rejected access on the information page. Support ID: 6677429521898476351. Check the tab.");
  const privateText = await harness();
  await privateText.message({type: "start", interval: 60});
  await privateText.page("province");
  await privateText.page("procedure");
  await privateText.page("information", "blocked", "information", "Barcelona", {supportId: "PRIVATE_APPLICANT"});
  assert.equal(privateText.state().message,
    "Monitoring paused: ICP rejected access on the information page. Check the tab.");
  assert.equal(JSON.stringify(privateText.reported).includes("PRIVATE_APPLICANT"), false);
});

test("runner popup cannot shorten the configured proxy interval", async () => {
  const h = await harness({runner: true});
  await h.message({type: "start", interval: 60});
  assert.equal(h.state().interval, 180);
});

test("a busy proxy pool defers navigation without counting a failure or result", async () => {
  const retryAt = Date.now() + 30000;
  const h = await harness({runner: true, turn: {granted: false, retryAt}});
  await h.message({type: "start", interval: 180});
  assert.equal(h.navigations.length, 0);
  assert.equal(h.state().checks, 0);
  assert.equal(h.state().failures || 0, 0);
  assert.equal(h.alarms.get("icp-check").when, retryAt);
});

test("a manual check leaves the result visible and does not schedule another check", async () => {
  const h = await harness({runner: true, manualCheck: true});
  await h.message({type: 'start', interval: 180});
  await h.throughMenu();
  await h.page('result', 'no_slots');
  assert.equal(h.state().checks, 1);
  assert.equal(h.state().running, false);
  assert.equal(h.alarms.has('icp-check'), false);
  assert.deepEqual(h.back, []);
  await h.alarm('icp-check');
  assert.deepEqual(h.navigations, [ROOT]);
});

test("a verified restored menu waits for its next same-city turn before submitting", async () => {
  const turn = {granted: true, province: 'Barcelona'};
  const h = await harness({runner: true, turn});
  await h.message({type: 'start', interval: 180});
  await h.throughMenu();
  await h.menuSignal('menu-cache');
  await h.page('result', 'no_slots');
  assert.deepEqual(h.back, [h.tab.id]);
  assert.equal(h.state().checks, 1);
  await h.menuSignal('menu-restored', 'other-document');
  assert.equal(h.state().parkedMenu, false);
  h.tab.url = urls.menu;
  await h.menuSignal('menu-restored');
  assert.equal(h.state().parkedMenu, true);
  assert.deepEqual(h.menuMessages, []);
  turn.granted = false;
  turn.retryAt = Date.now() + 30000;
  await h.alarm('icp-check');
  assert.deepEqual(h.menuMessages, []);
  turn.granted = true;
  await h.alarm('icp-check');
  assert.deepEqual(h.navigations, [ROOT]);
  assert.deepEqual(h.menuMessages.map(message => message.type), ['parked-menu-ready', 'submit-parked-menu']);
  assert.ok(h.menuMessages.every(message => message.documentId === 'menu'));
  assert.equal(h.state().phase, 'result');
  await h.page('result', 'no_slots', 'next-result');
  assert.equal(h.state().checks, 2);
});

test("an unavailable or different-city menu starts again through the official entry", async () => {
  for (const [nextCity, menuReady] of [['Madrid', true], ['Barcelona', false]]) {
    const turn = {granted: true, province: 'Barcelona'};
    const h = await harness({runner: true, turn, menuReady});
    await h.message({type: 'start', interval: 180});
    await h.throughMenu();
    await h.menuSignal('menu-cache');
    await h.page('result', 'no_slots');
    h.tab.url = urls.menu;
    await h.menuSignal('menu-restored');
    turn.province = nextCity;
    await h.alarm('icp-check');
    assert.deepEqual(h.navigations, [ROOT, ROOT]);
    assert.equal(h.state().phase, 'province');
    assert.ok(h.menuMessages.every(message => message.type === 'parked-menu-ready'));
  }
});

test("the cached form never submits on restore and accepts only one worker action", () => {
  const events = {}, notices = [], replies = [];
  let handleMessage;
  let clicks = 0;
  const control = {value: 'Solicitar Cita', disabled: false, getClientRects: () => [{}], click: () => { clicks++; }};
  const context = vm.createContext({URL, location: {href: urls.menu}, Date, setTimeout() {}, setInterval() {},
    document: {querySelector: () => control},
    addEventListener: (type, handler) => { events[type] = handler; },
    chrome: {runtime: {id: 'test-extension',
      onMessage: {addListener: handler => { handleMessage = handler; }},
      sendMessage: async message => { notices.push(message.type); }}}});
  vm.runInContext(fs.readFileSync(`${__dirname}/classify.js`, 'utf8'), context);
  vm.runInContext(fs.readFileSync(`${__dirname}/content.js`, 'utf8'), context);
  const submit = sender => handleMessage({type: 'submit-parked-menu'}, {id: sender}, reply => replies.push(reply.submitted));
  submit('test-extension');
  events.pagehide({persisted: true});
  events.pageshow({persisted: true});
  submit('other-extension');
  assert.equal(clicks, 0);
  submit('test-extension');
  submit('test-extension');
  assert.equal(clicks, 1);
  assert.deepEqual(notices, ['menu-cache', 'menu-restored']);
  assert.deepEqual(replies, [false, true, false]);
});

test("proxy runner can recover to a real result and never reports applicant details to the controller", async () => {
  const h = await harness({runner: true});
  await h.message({type: "start", interval: 180});
  await h.page("province", "blocked");
  h.advance(h.state().retryAt - Date.now() + 1);
  await h.alarm("icp-check");
  await h.throughMenu();
  await h.page("result", "no_slots");
  assert.equal(h.state().checks, 1);
  assert.equal(h.state().failures, 0);
  assert.equal(h.state().retryAt, null);
  assert.equal(JSON.stringify(h.reported).includes(applicant.nie), false);
  assert.equal(JSON.stringify(h.reported).includes(applicant.name), false);
});

test("proxy runner replaces a closed tab on its next backed-off turn", async () => {
  const h = await harness({runner: true});
  await h.message({type: "start", interval: 180});
  await h.removeTab();
  h.advance(h.state().retryAt - Date.now() + 1);
  await h.alarm("icp-check");
  assert.equal(h.state().tabId, 8);
  assert.equal(h.navigations.at(-1), ROOT);
  assert.equal(h.state().checks, 0);
});

test("proxy runner applies a new interval on restart without erasing completed checks", async () => {
  const h = await harness({runner: true, initial: {running: true, tabId: 7, interval: 60,
    checks: 2, kind: "clave_only", lastCheck: Date.now()}});
  assert.equal(h.state().interval, 180);
  assert.equal(h.state().checks, 2);
  assert.equal(h.alarms.get("icp-check").periodInMinutes, 0.5);
  assert.equal(h.navigations.length, 0);
});
test("Madrid runner selects Madrid and completes its own availability flow", async () => {
  const h = await harness({runner: true, province: "Madrid"});
  h.tab.url = ROOT;
  await h.message({type: "start", interval: 180});
  assert.equal((await h.page("province")).province, "Madrid");
  for (const phase of ["procedure", "information", "identity", "menu"]) await h.page(phase);
  await h.page("result", "no_slots");
  assert.equal(h.state().checks, 1);
  assert.equal(h.state().kind, "no_slots");
});
test("restored runner reports its status even when its interval is unchanged", async () => {
  const h = await harness({runner: true, initial: {running: true, tabId: 7, interval: 180,
    checks: 2, kind: "clave_only", lastCheck: Date.now()}});
  assert.equal(h.reported.at(-1).checks, 2);
  assert.equal(h.navigations.length, 0);
});

test("content follows only the official form controls and never clicks booking controls", async () => {
  for (const phase of Object.keys(urls)) {
    const clicked = [], messages = [];
    const elements = {};
    for (const id of ['#form', '[id="tramiteGrupo[0]"]', '#txtPaisNac']) {
      elements[id] = {value: '', dispatchEvent() {}, options: [{value: '/icpplustieb/citar?p=8&locale=es', textContent: 'Barcelona'},
        {value: '/icpplustiem/citar?p=28&locale=es', textContent: 'Madrid'},
        {value: '4010', textContent: 'POLICÍA-TOMA DE HUELLAS (EXPEDICIÓN DE TARJETA)'},
        {value: '145', textContent: 'NEPAL'}]};
    }
    elements['#sede'] = {selectedOptions: [{textContent: 'Cualquier oficina'}]};
    elements['#rdbTipoDocNie'] = {type: 'radio', checked: false, click() { this.checked = true; }};
    elements['#txtAnnoNac'] = {tagName: 'INPUT', required: true, dispatchEvent() {}};
    for (const id of ['#txtIdCitado', '#txtDesCitado']) elements[id] = {value: '', dispatchEvent() {}};
    for (const id of ['#btnAceptar', '#btnEntrar', '#btnEnviar', '#btnSiguiente']) elements[id] = {click: () => clicked.push(id)};
    elements['#btnEntrar'].textContent = 'Presentación sin Cl@ve';
    elements['#btnEnviar'].value = phase === 'menu' ? 'Solicitar Cita' : 'Aceptar';
    const context = vm.createContext({URL, location: {href: urls[phase]}, Date,
      Event: class {}, setTimeout() {}, setInterval() {}, addEventListener() {},
      document: {body: {innerText: phase === 'result' ? 'Seleccione la fecha' : ''},
        querySelector: selector => phase === 'result' ? (selector.includes('#txtFecha') ? {} : null) : elements[selector === 'select[id^="tramiteGrupo"]' ? '[id="tramiteGrupo[0]"]' : selector],
        querySelectorAll: selector => phase === 'result' ? (selector.startsWith('#txtFecha') ?
          [{value: '1', textContent: '07/12/2026', closest: () => null}] : []) :
          [elements[selector === 'select[id^="tramiteGrupo"]' ? '[id="tramiteGrupo[0]"]' : selector]].filter(Boolean)},
      chrome: {runtime: {onMessage: {addListener() {}}, sendMessage: async message => {messages.push(message); return phase === 'result' ? {} : {action: phase, province: 'Barcelona', applicant: {...applicant, birth_year: '1990'}}; }}},
    });
    vm.runInContext(fs.readFileSync(`${__dirname}/classify.js`, 'utf8'), context);
    vm.runInContext(fs.readFileSync(`${__dirname}/content.js`, 'utf8'), context);
    await vm.runInContext('inspect()', context);
    assert.equal(clicked.includes('#btnSiguiente'), false);
    assert.equal(messages.length, 1);
    assert.equal(JSON.stringify(messages).includes(applicant.nie), false);
    assert.equal(clicked.length, phase === 'result' ? 0 : 1);
    if (phase === 'province') assert.equal(elements['#form'].value, '/icpplustieb/citar?p=8&locale=es');
    if (phase === 'identity') {
      assert.equal(elements['#txtIdCitado'].value, applicant.nie);
      assert.equal(elements['#rdbTipoDocNie'].checked, true);
      assert.equal(elements['#txtAnnoNac'].value, '1990');
    }
    if (phase === 'result') assert.equal(messages[0].kind, 'possible_slots');
  }
});

test("document_end waits for DOMContentLoaded and a usable button, then acts once", async () => {
  let clicked = 0, domReady, changed;
  const messages = [];
  const button = {textContent: 'Presentación sin Cl@ve', disabled: true, click() { clicked++; }};
  const context = vm.createContext({location: {href: urls.information}, URL, Date, Promise,
    setTimeout() {}, setInterval() {},
    performance: {getEntriesByType: () => [{domContentLoadedEventStart: 0}]},
    MutationObserver: class { constructor(callback) { changed = callback; } observe() {} },
    document: {readyState: 'interactive', documentElement: {}, body: {innerText: button.textContent},
      addEventListener(type, cb) { if (type === 'DOMContentLoaded') domReady = cb; },
      querySelector: selector => selector === '#btnEntrar' ? button : null},
    chrome: {runtime: {sendMessage: async message => {
      messages.push(message);
      return {action: 'information', province: 'Barcelona'};
    }}}});
  vm.runInContext(fs.readFileSync(`${__dirname}/classify.js`, 'utf8'), context);
  vm.runInContext(fs.readFileSync(`${__dirname}/content.js`, 'utf8'), context);
  changed();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(messages.length, 0);
  domReady();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(messages.length, 0);
  button.disabled = false;
  changed();
  changed();
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(messages.map(message => message.type), ['page']);
  assert.equal(clicked, 1);
});

test("hidden booking options are not treated as possible appointments", async () => {
  const option = {value: '1', textContent: '07/12/2026', hidden: true, closest: () => null};
  const context = vm.createContext({URL, location: {href: urls.result}, Date,
    setTimeout() {}, setInterval() {},
    document: {body: {innerText: ''}, querySelector: () => null, querySelectorAll: () => [option]},
    chrome: {runtime: {sendMessage: async () => ({})}},
  });
  vm.runInContext(fs.readFileSync(`${__dirname}/classify.js`, 'utf8'), context);
  vm.runInContext(fs.readFileSync(`${__dirname}/content.js`, 'utf8'), context);
  assert.equal(vm.runInContext('!!bookingEvidence()', context), false);
  option.hidden = false;
  assert.equal(vm.runInContext('!!bookingEvidence()', context), true);
  context.getComputedStyle = () => ({display: 'none'});
  assert.equal(vm.runInContext('!!bookingEvidence()', context), false);
  delete context.getComputedStyle;
  option.parentElement = {disabled: true};
  assert.equal(vm.runInContext('!!bookingEvidence()', context), false);
  option.parentElement = null;
  option.textContent = '31/02/2026';
  assert.equal(vm.runInContext('!!bookingEvidence()', context), false);
  option.textContent = '07/12/2026';
  assert.equal(vm.runInContext('!!bookingEvidence()', context), true);
});

test("radio offer pages and calendar free cells are detected as possible appointments", async () => {
  function radio(id, day, time, disabled = false) {
    const label = {innerText: `CITA ${id} Día: ${day} Hora: ${time}`, textContent: `CITA ${id}`, parentElement: null};
    const node = {tagName: 'INPUT', type: 'radio', name: 'rdbCita', value: String(id), disabled,
      labels: [label], parentElement: null, matches: () => disabled, readOnly: false, getClientRects: () => [{}]};
    label.parentElement = node;
    return node;
  }
  const radios = [radio(1, '17/02/2027', '09:50'), radio(2, '18/02/2027', '9:30', true), radio(3, '31/02/2027', '10:00')];
  const messages = [];
  const radioContext = vm.createContext({URL, Date, setTimeout() {}, setInterval() {}, addEventListener() {},
    Event: class {}, location: {href: urls.result}, document: {readyState: 'complete', body: {innerText: 'Selecciona una de las siguientes citas disponibles'},
      querySelector: selector => selector === '#txtFecha' ? {} : null,
      querySelectorAll: selector => selector.includes('radio') ? radios :
        selector.startsWith('#txtFecha') ? [{value: '1', textContent: '17/02/2027', closest: () => null}] : []},
    chrome: {runtime: {sendMessage: async message => { messages.push(message); return {}; }}},
  });
  vm.runInContext(fs.readFileSync(`${__dirname}/classify.js`, 'utf8'), radioContext);
  vm.runInContext(fs.readFileSync(`${__dirname}/content.js`, 'utf8'), radioContext);
  assert.equal(vm.runInContext('JSON.stringify(bookingEvidence())', radioContext),
    JSON.stringify({officeCount: 0, dates: ['2027-02-17'], times: ['09:50']}));
  await vm.runInContext('inspect()', radioContext);
  assert.equal(messages[0].kind, 'possible_slots');
  assert.equal(messages[0].bookingEvidence.dates[0], '2027-02-17');
  assert.equal(messages[0].bookingEvidence.times[0], '09:50');

  const link = {textContent: 'LIBRE', parentElement: null, matches: () => false, getAttribute: () => null};
  const cell = {classList: ['colFecha1'], querySelectorAll: () => [link], parentElement: null, getAttribute: () => null};
  const row = {parentElement: null, querySelector: () => ({textContent: '09:14'}),
    querySelectorAll: selector => selector === ':scope > td' ? [cell] : []};
  cell.parentElement = row;
  const header = {classList: ['colFecha1'], textContent: '13/01/2027', parentElement: null};
  const table = {parentElement: null,
    querySelectorAll: selector => selector === 'thead th' ? [header] : selector === 'tbody > tr' ? [row] : []};
  const calendarContext = vm.createContext({URL, Date, setTimeout() {}, setInterval() {},
    location: {href: urls.result}, document: {body: {innerText: ''}, querySelector: () => table, querySelectorAll: () => []},
    chrome: {runtime: {sendMessage: async () => ({})}},
  });
  vm.runInContext(fs.readFileSync(`${__dirname}/classify.js`, 'utf8'), calendarContext);
  vm.runInContext(fs.readFileSync(`${__dirname}/content.js`, 'utf8'), calendarContext);
  assert.equal(vm.runInContext('JSON.stringify(bookingEvidence())', calendarContext),
    JSON.stringify({officeCount: 0, dates: ['2027-01-13'], times: ['09:14']}));
});

test("content inspects as soon as a mutation exposes the expected control", async () => {
  let observer, ready = false;
  const messages = [];
  const context = vm.createContext({URL, location: {href: urls.procedure}, Date,
    Event: class {}, setTimeout() {}, setInterval() {}, Promise,
    MutationObserver: class { constructor(callback) { observer = callback; } observe() {} },
    document: {documentElement: {}, body: {innerText: ''},
      querySelector: selector => selector === '#sede' ? {selectedOptions: [{}]} : {},
      querySelectorAll: () => [{options: ready ? [{textContent: 'TOMA DE HUELLAS'}] : []}]},
    chrome: {runtime: {sendMessage: async message => { messages.push(message); return {}; }}},
  });
  vm.runInContext(fs.readFileSync(`${__dirname}/classify.js`, 'utf8'), context);
  vm.runInContext(fs.readFileSync(`${__dirname}/content.js`, 'utf8'), context);
  observer();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(messages.length, 0);
  ready = true;
  observer();
  await new Promise(resolve => setImmediate(resolve));
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(messages.length, 1);
  assert.equal(messages[0].kind, 'form');
});

test("Madrid fingerprinting is selected from the second procedure group", async () => {
  const foreignOffice = {value: '0', options: [{value: '0', textContent: 'Seleccione trámite'},
    {value: '10', textContent: 'INFORMACIÓN'}], dispatchEvent() {}};
  const police = {value: '0', options: [{value: '0', textContent: 'Seleccione trámite'},
    {value: '4010', textContent: 'POLICÍA-TOMA DE HUELLAS (EXPEDICIÓN DE TARJETA)'}], dispatchEvent() {}};
  const office = {selectedOptions: [{textContent: 'Cualquier oficina'}]};
  const messages = [], clicks = [];
  const context = vm.createContext({URL, location: {href: urls.procedure.replace('icpplustieb', 'icpplustiem').replace('p=8', 'p=28')}, Date,
    Event: class {}, setTimeout() {}, setInterval() {},
    document: {body: {innerText: ''}, querySelectorAll: () => [foreignOffice, police],
      querySelector: selector => selector === '#sede' ? office :
        selector === '#btnAceptar' ? {click: () => clicks.push('accept')} : foreignOffice},
    chrome: {runtime: {sendMessage: async message => {messages.push(message); return {action: 'procedure'}; }}},
  });
  vm.runInContext(fs.readFileSync(`${__dirname}/classify.js`, 'utf8'), context);
  vm.runInContext(fs.readFileSync(`${__dirname}/content.js`, 'utf8'), context);
  await vm.runInContext('inspect()', context);
  assert.equal(foreignOffice.value, '0');
  assert.equal(police.value, '4010');
  assert.deepEqual(clicks, ['accept']);
  assert.equal(messages.length, 1);
  office.selectedOptions[0].textContent = 'Oficina Centro';
  await assert.rejects(vm.runInContext("act({action: 'procedure'})", context), /unexpected_office/);
  assert.deepEqual(clicks, ['accept']);
});

test("a procedure selection cleared by the page is re-applied before submitting", async () => {
  const foreignOffice = {value: '0', options: [{value: '0', textContent: 'Seleccione trámite'}], dispatchEvent() {}};
  const police = {value: '0', cleared: false, dispatchEvent() {
    if (this.value === '4010' && !this.cleared) { this.cleared = true; this.value = '0'; }
  }};
  police.options = [{value: '0', textContent: 'Seleccione trámite'},
    {value: '4010', textContent: 'POLICÍA-TOMA DE HUELLAS (EXPEDICIÓN DE TARJETA)'}];
  const office = {selectedOptions: [{textContent: 'Cualquier oficina'}]};
  const clicks = [];
  const context = vm.createContext({URL, location: {href: urls.procedure}, Date,
    Event: class {}, setTimeout() {}, setInterval() {},
    document: {body: {innerText: ''}, querySelectorAll: () => [foreignOffice, police],
      querySelector: selector => selector === '#sede' ? office :
        selector === '#btnAceptar' ? {click: () => clicks.push('accept')} : foreignOffice},
    chrome: {runtime: {sendMessage: async () => ({action: 'procedure'})}},
  });
  vm.runInContext(fs.readFileSync(`${__dirname}/classify.js`, 'utf8'), context);
  vm.runInContext(fs.readFileSync(`${__dirname}/content.js`, 'utf8'), context);
  await vm.runInContext('inspect()', context);
  assert.equal(police.cleared, true);
  assert.equal(police.value, '4010');
  assert.deepEqual(clicks, ['accept']);
});

test("missing procedure option is reported as a form error, not an access rejection", async () => {
  const h = await harness({runner: true});
  await h.message({type: 'start', interval: 180});
  await h.page('province');
  await h.page('procedure');
  await h.message({type: 'page', phase: 'procedure', kind: 'attention', reason: 'missing_option'},
    {tab: {id: h.tab.id}, frameId: 0, url: urls.procedure, documentId: 'procedure'});
  assert.match(h.state().message, /requested form option is missing on the procedure page/);
  assert.equal(h.state().checks, 0);
  assert.equal(h.state().message.includes('rejected'), false);
});

test("an older tab-complete event cannot stop a fresh form navigation", async () => {
  const h = await harness({runner: true});
  await h.message({type: 'start', interval: 180});
  await h.updated('chrome://newtab/');
  assert.equal(h.state().kind, 'checking');
  assert.equal(h.state().phase, 'province');
  assert.ok(h.state().pendingAt);
});

test("a pending official navigation survives an old complete event during session restoration", async () => {
  const h = await harness({runner: true});
  await h.message({type: 'start', interval: 180});
  h.tab.url = 'chrome://newtab/';
  h.tab.pendingUrl = ROOT;
  h.tab.status = 'loading';
  await h.updated('chrome://newtab/');
  assert.equal(h.state().kind, 'checking');
  assert.ok(h.state().pendingAt);
  delete h.tab.pendingUrl;
  h.tab.status = 'complete';
  h.tab.url = 'https://example.com/';
  await h.updated(h.tab.url);
  assert.equal(h.state().kind, 'attention');
});

test("browser restart discards stale tab IDs while preserving results and cooldown", async () => {
  const retryAt = Date.now() + 600000;
  const h = await harness({runner: true, startupId: 'new-browser', initial: {
    running: true, startupId: 'old-browser', tabId: 99, interval: 180, checks: 2,
    kind: 'attention', retryAt, pendingAt: Date.now() - 600000, failures: 2}});
  assert.equal(h.state().tabId, null);
  assert.equal(h.state().pendingAt, null);
  assert.equal(h.state().checks, 2);
  assert.equal(h.alarms.get('icp-check').when, retryAt);
  assert.equal(h.navigations.length, 0);
  await h.alarm('icp-check');
  assert.equal(h.navigations.length, 0);
  h.advance(600001);
  await h.alarm('icp-check');
  assert.equal(h.state().tabId, 7);
  assert.equal(h.state().checks, 2);
  assert.deepEqual(h.navigations, [ROOT]);
});

test("a new isolated runner begins one form flow without needing an initial ICP page", async () => {
  const h = await harness({runner: true, startupId: 'first-browser'});
  assert.equal(h.state().running, true);
  assert.equal(h.state().startupId, 'first-browser');
  assert.deepEqual(h.navigations, [ROOT]);
});

test('regular monitoring starts with a thirty-second interval', async () => {
  const h = await harness({runner:true, runnerInterval:30, startupId:'new-browser', prepareAhead:true});
  assert.equal(h.state().running,true);
  assert.equal(h.state().interval,30);
  assert.deepEqual(h.navigations,[procedureUrls.Barcelona]);
});

test('saved five-minute sessions adopt thirty seconds without clearing failure backoff', async () => {
  const retryAt=Date.now()+600000;
  const h=await harness({runner:true,runnerInterval:30,startupId:'new-browser',prepareAhead:true,
    initial:{running:true,startupId:'old-browser',tabId:99,interval:300,checks:4,kind:'attention',retryAt,failures:2}});
  assert.equal(h.state().interval,30);
  assert.equal(h.state().checks,4);
  assert.equal(h.state().retryAt,retryAt);
  assert.equal(h.alarms.get('icp-check').when,retryAt);
  assert.equal(h.navigations.length,0);
});

test("new and relaunched pool windows minimize once and can reopen from the dashboard", async () => {
  const startupId = "new-browser";
  const fresh = await harness({runner: true, startupId, minimizeOnStart: true, openBrowserRequestedAt: Date.now() - 1});
  assert.deepEqual(fresh.focusedWindows, [
    {id: 1, state: "minimized"}, {id: 1, state: "normal"}, {id: 1, focused: true},
  ]);
  await fresh.alarm("icp-runner-heartbeat");
  assert.equal(fresh.focusedWindows.length, 3);
  const restored = await harness({runner: true, startupId, minimizeOnStart: true,
    initial: {running: true, startupId: "old-browser", interval: 180, retryAt: Date.now() + 600000}});
  assert.deepEqual(restored.focusedWindows, [{id: 1, state: "minimized"}]);
});

test('runner heartbeat repairs a missing alarm without making a site request or shortening cooldown', async () => {
  const retryAt = Date.now() + 1800000;
  const h = await harness({runner: true, initial: {running: true, checks: 4, kind: 'attention', interval: 180, retryAt}});
  h.alarms.delete('icp-check');
  await h.alarm('icp-runner-heartbeat');
  assert.equal(h.alarms.get('icp-check').when, retryAt);
  assert.equal(h.reported.at(-1).nextCheckAt, retryAt);
  assert.equal(h.navigations.length, 0);
  assert.equal(h.state().checks, 4);
});

test('runner heartbeat reports stopped and possible-slot states without restarting checks or repeating alerts', async () => {
  for (const kind of ['stopped', 'possible_slots']) {
    const h = await harness({runner: true, initial: {running: false, checks: 2, kind}});
    await h.alarm('icp-runner-heartbeat');
    assert.equal(h.alarms.has('icp-check'), false);
    assert.equal(h.navigations.length, 0);
    assert.equal(h.emails.length, 0);
    assert.equal(h.reported.at(-1).kind, kind);
    assert.equal(h.reported.at(-1).nextCheckAt, null);
  }
});

test('runner heartbeat does not overlap an inflight check', async () => {
  const h = await harness({runner: true, initial: {running: true, checks: 2, kind: 'checking', interval: 180, pendingAt: Date.now(), phase: 'identity'}});
  h.alarms.delete('icp-check');
  await h.alarm('icp-runner-heartbeat');
  assert.equal(h.alarms.has('icp-check'), false);
  assert.equal(h.navigations.length, 0);
  assert.equal(h.reported.at(-1).phase, 'identity');
});


test('dashboard port request arms an eligible check without bypassing the pool gate', async () => {
  const retryAt = Date.now() + 1800000;
  const h = await harness({runner: true, requestedCheckAt: retryAt - 300000,
    initial: {running: true, checks: 2, kind: 'attention', interval: 180, retryAt}});
  await h.alarm('icp-runner-heartbeat');
  assert.equal(h.alarms.get('icp-check').when, retryAt);
  assert.equal(h.navigations.length, 0);
  assert.equal(h.state().checks, 2);
});

test('each scheduler grant pins its city through the complete flow and rejects the other city', async () => {
  const turn={granted:true,province:'Madrid'};
  const h=await harness({runner:true,province:'Madrid',turn});
  await h.message({type:'start',interval:180});
  assert.equal(h.state().province,'Madrid');
  await h.throughMenu();await h.page('result','no_slots','madrid-result');
  turn.province='Barcelona';
  await h.alarm('icp-check');
  assert.equal(h.state().province,'Barcelona');
  await h.page('identity');
  assert.equal(h.applicantRequests.length,1);
  for(const phase of ['province','procedure','information','identity','menu']){
    const response=await h.message({type:'page',phase,kind:'form'},{tab:{id:h.tab.id},frameId:0,url:urls[phase],documentId:`b-${phase}`});
    assert.equal(response.province,'Barcelona');
  }
  await h.page('result', 'no_slots', 'b-result', 'Barcelona');
  assert.equal(h.state().checks,2);
  assert.equal(h.reported.at(-1).province,'Barcelona');
});

test('service worker wake restores the in-progress city instead of the startup default', async () => {
  const h=await harness({runner:true,province:'Madrid',initial:{running:true,province:'Barcelona',checks:1,kind:'checking',interval:180,tabId:7,pendingAt:Date.now(),phase:'province'}});
  const response=await h.page('province');
  assert.equal(response.province,'Barcelona');
});

test('manual round reset clears a waiting worker cooldown without navigating', async () => {
  const reset = {requestedAt: Date.now(), notBefore: Date.now() + 30000};
  const h = await harness({runner: true, countdownReset: reset, initial: {running: true, tabId: 7,
    interval: 180, checks: 8, kind: 'attention', failures: 4, retryAt: Date.now() + 1500000}});
  assert.equal(h.state().failures, 0);
  assert.equal(h.state().retryAt, null);
  assert.equal(h.state().checks, 8);
  assert.equal(h.alarms.get('icp-check').scheduledTime, reset.notBefore);
  assert.equal(h.navigations.length, 0);
});

test('manual round reset leaves active and possible-slot flows intact', async () => {
  const reset = {requestedAt: Date.now(), notBefore: Date.now() + 30000};
  for (const initial of [
    {running: true, pendingAt: Date.now(), kind: 'checking'},
    {running: false, pendingAt: null, kind: 'possible_slots'},
  ]) {
    const h = await harness({runner: true, countdownReset: reset, initial: {...initial, tabId: 7, interval: 180, checks: 2}});
    assert.equal(h.state().pendingAt, initial.pendingAt);
    assert.equal(h.state().kind, initial.kind);
    assert.equal(h.navigations.length, 0);
  }
});

test('an acknowledged reset never clears subsequent failure cooldowns', async () => {
  const reset = {requestedAt: Date.now() - 60000, notBefore: Date.now() - 30000};
  const retryAt = Date.now() + 600000;
  const h = await harness({runner: true, countdownReset: reset, initial: {running: true,
    tabId: 7, interval: 180, checks: 8, kind: 'attention', failures: 2, retryAt,
    resetAppliedAt: reset.requestedAt}});
  await h.alarm('icp-runner-heartbeat');
  assert.equal(h.state().retryAt, retryAt);
  assert.equal(h.state().failures, 2);
  assert.equal(h.navigations.length, 0);
});

test('opening a selected proxy focuses its existing tab once and preserves its cooldown', async () => {
  const retryAt = Date.now() + 600000;
  const h = await harness({runner: true, openBrowserRequestedAt: Date.now() - 100,
    initial: {running: true, tabId: 7, interval: 180, checks: 3, kind: 'attention', retryAt}});
  await h.alarm('icp-runner-heartbeat');
  assert.equal(h.focusedWindows.length, 1);
  assert.equal(h.focusedWindows[0].id, 1);
  assert.equal(JSON.stringify(h.staticResourceUpdates), JSON.stringify([{disableRulesetIds: ['monitor_static_resources']}]));
  assert.equal(h.state().retryAt, retryAt);
  assert.equal(h.navigations.length, 0);
});

test('opening an active proxy preserves its in-progress flow', async () => {
  const pendingAt = Date.now();
  const h = await harness({runner: true, openBrowserRequestedAt: pendingAt - 100,
    initial: {running: true, tabId: 7, interval: 180, checks: 3, kind: 'checking', pendingAt}});
  assert.equal(h.focusedWindows.length, 1);
  assert.equal(h.state().pendingAt, pendingAt);
  assert.equal(h.navigations.length, 0);
});

async function prepareToMenu(h) {
  await h.message({type: 'start', interval: 180});
  for (const phase of ['procedure', 'information', 'identity']) await h.page(phase);
  h.tab.url = urls.menu;
  return h.page('menu');
}

test('runner form actions use human-paced three-second delays', async () => {
  const h = await harness({runner: true});
  await h.message({type: 'start', interval: 180});
  const response = await h.page('province');
  assert.equal(response.beforeMs, 3000);
  assert.equal(response.delayMs, 3000);
});

test('known-city preparation skips province selection and parks without checking slots', async () => {
  for (const province of ['Barcelona', 'Madrid']) {
    const h = await harness({runner: true, prepareAhead: true, province});
    await h.message({type: 'start', interval: 180});
    assert.equal(h.state().phase, 'procedure');
    assert.deepEqual(h.navigations, [procedureUrls[province]]);
    assert.deepEqual(Object.keys(await h.page('province')), []);
    for (const phase of ['procedure', 'information', 'identity']) await h.page(phase);
    const menu = await h.page('menu');
    assert.equal(menu.park, true);
    assert.deepEqual(h.permissions.map(item => item.path), ['prepare']);
    assert.equal(h.state().checks, 0);
    assert.equal(h.applicantRequests.length, 1);
  }
});

test('an active preparation stops before submitting its next form during a site pause', async () => {
  const sitePauseUntil = Date.now() + 300000;
  const h = await harness({runner: true, prepareAhead: true, sitePauseUntil});
  await h.message({type: 'start', interval: 180});
  const response = await h.page('procedure');
  assert.equal(response.action, undefined);
  assert.equal(h.state().preparingAt, null);
  assert.equal(h.state().pendingAt, null);
  assert.equal(h.state().message, 'Waiting for ICP site cooldown.');
  assert.equal(h.alarms.get('icp-check').scheduledTime, sitePauseUntil);
  assert.equal(h.state().checks, 0);
});

test('waiting on a valid menu never navigates or reloads preparation forms', async () => {
  const h = await harness({runner: true, prepareAhead: true,
    turn: {granted: false, retryAt: Date.now() + 30000}});
  await prepareToMenu(h);
  for (let alarm = 0; alarm < 4; alarm++) await h.alarm('icp-check');
  assert.deepEqual(h.navigations, [procedureUrls.Barcelona]);
  assert.equal(h.permissions.filter(item => item.path === 'prepare').length, 1);
  assert.equal(h.menuMessages.filter(item => item.type === 'submit-parked-menu').length, 0);
});

test('preparation stops one click before slots and only a scheduled grant submits', async () => {
  const turn = {granted: false, retryAt: Date.now() + 30000};
  const h = await harness({runner: true, prepareAhead: true, turn});
  const menu = await prepareToMenu(h);
  assert.equal(menu.park, true);
  assert.equal(menu.action, undefined);
  assert.equal(h.state().pendingAt, null);
  assert.equal(h.state().preparingAt, null);
  assert.equal(h.state().phase, 'menu');
  assert.equal(h.state().checks, 0);
  assert.equal(h.alarms.has('icp-page-timeout'), false);
  assert.deepEqual(h.permissions.map(item => item.path), ['prepare']);
  await h.alarm('icp-check');
  assert.ok(h.menuMessages.every(item => item.type !== 'submit-parked-menu'));
  assert.deepEqual(h.permissions.at(-1).body, {preparedProvince: 'Barcelona'});
  turn.granted = true;
  turn.province = 'Barcelona';
  await Promise.all([h.alarm('icp-check'), h.alarm('icp-check')]);
  assert.equal(h.menuMessages.filter(item => item.type === 'submit-parked-menu').length, 1);
  assert.ok(h.state().pendingAt);
  assert.deepEqual(h.navigations, [procedureUrls.Barcelona]);
});

test('a finished check immediately prepares again in the same proxy tab', async () => {
  const h = await harness({runner: true, prepareAhead: true});
  await prepareToMenu(h);
  await h.alarm('icp-check');
  await h.page('result', 'no_slots');
  assert.equal(h.state().checks, 1);
  assert.ok(h.state().preparingAt);
  assert.equal(h.state().pendingAt, null);
  assert.deepEqual(h.navigations, [procedureUrls.Barcelona, procedureUrls.Barcelona]);
  assert.deepEqual(h.permissions.map(item => item.path), ['prepare', 'turn', 'prepare']);
  assert.deepEqual(h.createdTabs, []);
  await h.page('result', 'no_slots', 'duplicate');
  assert.equal(h.state().checks, 1);
});

test('a preparation cooldown causes no navigation or completed check', async () => {
  const retryAt = Date.now() + 30000;
  const h = await harness({runner: true, prepareAhead: true, preparation: {granted: false, retryAt}});
  await h.message({type: 'start', interval: 180});
  assert.deepEqual(h.navigations, []);
  assert.equal(h.alarms.get('icp-check').when, retryAt);
  assert.equal(h.state().checks, 0);
});

test('a parked browser rechecks local scheduling without sleeping through a changed turn', async () => {
  const turn = {granted: false, retryAt: Date.now() + 300000};
  const h = await harness({runner: true, prepareAhead: true, directApi: true, turn});
  await prepareToMenu(h);
  await h.alarm('icp-check');
  assert.ok(h.alarms.get('icp-check').when <= Date.now() + 5100);
  assert.equal(h.apiRequests.length, 0);
  assert.equal(h.state().pendingAt, null);
  assert.deepEqual(h.navigations, [procedureUrls.Barcelona]);
  h.advance(5000);
  turn.granted = true;
  await h.alarm('icp-check');
  assert.equal(h.apiRequests.length, 1);
  await h.alarm('icp-check');
  assert.equal(h.apiRequests.length, 1);
});

test('heartbeat repairs a distant parked menu alarm without sending an availability request', async () => {
  const h = await harness({runner: true, prepareAhead: true, directApi: true});
  await prepareToMenu(h);
  h.alarms.set('icp-check', {when: Date.now() + 180000, scheduledTime: Date.now() + 180000});
  await h.alarm('icp-runner-heartbeat');
  assert.ok(h.alarms.get('icp-check').when <= Date.now() + 5100);
  assert.equal(h.apiRequests.length, 0);
  assert.deepEqual(h.permissions.map(item => item.path), ['prepare']);
});

test('preparing a form cannot overlap with an alarm or repeated popup start', async () => {
  const h = await harness({runner: true, prepareAhead: true});
  await h.message({type: 'start', interval: 180});
  await h.alarm('icp-check');
  await h.message({type: 'start', interval: 180});
  await h.alarm('icp-runner-heartbeat');
  assert.equal(h.permissions.length, 1);
  assert.equal(h.state().pendingAt, null);
  h.advance(120001);
  await h.alarm('icp-page-timeout');
  assert.equal(h.state().preparingAt, null);
  assert.equal(h.state().kind, 'attention');
  assert.equal(h.state().checks, 0);
});

test('a possible slot preserves the result instead of preparing another check', async () => {
  const h = await harness({runner: true, prepareAhead: true});
  await prepareToMenu(h);
  await h.alarm('icp-check');
  await h.page('result', 'possible_slots');
  await h.alarm('icp-check');
  assert.equal(h.state().kind, 'possible_slots');
  assert.equal(h.state().running, false);
  assert.deepEqual(h.navigations, [procedureUrls.Barcelona]);
  assert.deepEqual(h.permissions.map(item => item.path), ['prepare', 'turn']);
});

test('bandwidth comparison applies the granted filter setting and reports it with the result', async () => {
  const preparation = {granted: true, province: 'Barcelona', filterStaticResources: false};
  const h = await harness({runner: true, prepareAhead: true, preparation});
  await prepareToMenu(h);
  assert.equal(JSON.stringify(h.staticResourceUpdates), JSON.stringify([{disableRulesetIds: ['monitor_static_resources']}]));
  await h.alarm('icp-check');
  await h.page('result', 'no_slots');
  assert.ok(h.reported.some(status => status.kind === 'no_slots' && status.staticResourceFilter === false));
});

test('a changed scheduled city rebuilds the forms without submitting the wrong menu', async () => {
  const turn = {granted: false, province: 'Madrid', retryAt: Date.now() + 1000};
  const preparation = {granted: true, province: 'Barcelona'};
  const h = await harness({runner: true, prepareAhead: true, turn, preparation});
  await prepareToMenu(h);
  preparation.province = 'Madrid';
  await h.alarm('icp-check');
  assert.ok(h.menuMessages.every(item => item.type !== 'submit-parked-menu'));
  assert.equal(h.state().province, 'Madrid');
  assert.equal(h.state().phase, 'procedure');
  assert.equal(h.state().pendingAt, null);
  assert.deepEqual(h.navigations, [procedureUrls.Barcelona, procedureUrls.Madrid]);
});

test('expired prepared menus are rebuilt without consuming a slot grant', async () => {
  const h = await harness({runner: true, prepareAhead: true});
  await prepareToMenu(h);
  h.advance(600001);
  await h.alarm('icp-check');
  assert.deepEqual(h.permissions.map(item => item.path), ['prepare', 'prepare']);
  assert.equal(h.menuMessages.length, 0);
});

test('an unconfirmed menu submission backs off instead of submitting twice', async () => {
  const h = await harness({runner: true, prepareAhead: true, submitConfirmed: false});
  await prepareToMenu(h);
  await h.alarm('icp-check');
  await h.alarm('icp-check');
  assert.equal(h.state().kind, 'attention');
  assert.equal(h.menuMessages.filter(item => item.type === 'submit-parked-menu').length, 1);
  assert.equal(h.state().checks, 0);
});

test('shared Chrome clears ICP cookies before preparing each new proxy flow', async () => {
  const preparation = {granted: true, province: 'Barcelona', checks: 3, lastCheck: 1000, failures: 0};
  const h = await harness({runner: true, runnerInterval: 30, prepareAhead: true, freshForms: true,
    sharedBrowser: true, preparation});
  await prepareToMenu(h);
  assert.equal(h.cookieCalls.length, 2);
  assert.equal(h.cookieCalls[0].url, 'https://administracionelectronica.gob.es/');
  assert.equal(h.cookieCalls[0].name, 'dtCookie');
  assert.equal(h.cookieCalls[0].storeId, '0');
  assert.equal(h.cookieCalls[1].url, 'http://icp.administracionelectronica.gob.es/icpplus');
  assert.equal(h.cookieCalls[1].name, 'JSESSIONID');
  h.cookieCalls.length = 0;
  await h.alarm('icp-check');
  await h.menuSignal('menu-cache');
  await h.page('result', 'no_slots');
  h.advance(20001);
  await h.alarm('icp-check');
  assert.equal(h.cookieCalls.length, 2);
});

test('isolated browsers keep their own ICP cookies', async () => {
  const h = await harness({runner: true, prepareAhead: true});
  await prepareToMenu(h);
  assert.equal(h.cookieCalls.length, 0);
});

test('shared Chrome waits between checks and restores the new proxy counters in the same tab', async () => {
  const preparation = {granted: true, province: 'Barcelona', checks: 3, lastCheck: 1000, failures: 0};
  const h = await harness({runner: true, runnerInterval: 30, prepareAhead: true, freshForms: true,
    sharedBrowser: true, preparation});
  await prepareToMenu(h);
  await h.alarm('icp-check');
  await h.menuSignal('menu-cache');
  const before = Date.now();
  await h.page('result', 'no_slots');
  assert.equal(h.state().checks, 4);
  assert.equal(h.tab.url, 'about:blank');
  assert.ok(h.alarms.get('icp-check').scheduledTime >= before + 2000);
  assert.ok(h.alarms.get('icp-check').scheduledTime <= Date.now() + 2500);
  assert.ok(h.timers.at(-1).milliseconds >= 1500);
  assert.ok(h.timers.at(-1).milliseconds <= 2500);
  assert.deepEqual(h.back, []);
  preparation.checks = 9;
  preparation.lastCheck = 2000;
  h.advance(2100);
  await h.alarm('icp-check');
  assert.equal(h.state().checks, 9);
  assert.equal(h.state().lastCheck, 2000);
  assert.deepEqual(h.navigations, [procedureUrls.Barcelona, 'about:blank', procedureUrls.Barcelona]);
  assert.deepEqual(h.createdTabs, []);
});

test('a no-slot result shown on the form URL is recorded instead of waiting for a timeout', async () => {
  const h = await harness({runner: true, prepareAhead: true, freshForms: true, sharedBrowser: true,
    preparation: {granted: true, province: 'Barcelona', checks: 0, lastCheck: null, failures: 0},
    turn: {granted: true, province: 'Barcelona'}});
  await prepareToMenu(h);
  assert.equal(h.state().phase, 'result');
  assert.ok(h.state().pendingAt > 0);
  await h.page('menu', 'no_slots', 'result-document');
  assert.equal(h.state().kind, 'no_slots');
  assert.equal(h.state().checks, 1);
  assert.equal(h.state().phase, null);
});

test('shared Chrome starts preparing the next proxy during the post-result cooldown', async () => {
  const preparation = {granted: true, province: 'Barcelona', checks: 3, lastCheck: 1000, failures: 0};
  const h = await harness({runner: true, runnerInterval: 30, prepareAhead: true, freshForms: true,
    sharedBrowser: true, postSuccessSeconds: null, preparation});
  await prepareToMenu(h);
  await h.alarm('icp-check');
  await h.menuSignal('menu-cache');
  const before = Date.now();
  await h.page('result', 'no_slots');
  const scheduled = h.alarms.get('icp-check').scheduledTime;
  assert.ok(scheduled >= before + 2000);
  assert.ok(scheduled <= Date.now() + 2500);
  h.advance(2100);
  await h.alarm('icp-check');
  assert.equal(h.state().checks, 3);
  assert.equal(h.navigations.at(-1), procedureUrls.Barcelona);
});

test('shared Chrome submits a prepared menu as soon as its turn is granted', async () => {
  const h = await harness({runner: true, prepareAhead: true, freshForms: true, sharedBrowser: true,
    turn: {granted: true, province: 'Barcelona'}});
  const response = await prepareToMenu(h);
  assert.equal(response.action, 'menu');
  assert.equal(response.park, false);
  assert.equal(response.delayMs, undefined);
  assert.equal(response.beforeMs, undefined);
  assert.equal(h.state().phase, 'result');
  assert.ok(h.state().pendingAt > 0);
  assert.equal(h.permissions.filter(item => item.path === 'turn').length, 1);
});

test('shared Chrome parks the menu when its turn is not yet granted', async () => {
  const h = await harness({runner: true, prepareAhead: true, freshForms: true, sharedBrowser: true,
    turn: {granted: false, retryAt: Date.now() + 10000}});
  const response = await prepareToMenu(h);
  assert.equal(response.park, true);
  assert.equal(h.state().parkedMenu, true);
  assert.equal(h.state().pendingAt, null);
});

test('stale shared menus are rebuilt instead of submitting an expired F5 token', async () => {
  const turn = {granted: false, retryAt: Date.now() + 10000};
  const h = await harness({runner: true, prepareAhead: true, freshForms: true, sharedBrowser: true, turn});
  await prepareToMenu(h);
  h.advance(13000);
  turn.granted = true;
  await h.alarm('icp-check');
  assert.deepEqual(h.menuMessages.map(item => item.type), ['parked-menu-ready', 'submit-parked-menu']);
  assert.equal(h.state().phase, 'result');
  const staleTurn = {granted: false, retryAt: Date.now() + 10000};
  const stale = await harness({runner: true, prepareAhead: true, freshForms: true, sharedBrowser: true,
    turn: staleTurn});
  await prepareToMenu(stale);
  stale.advance(61000);
  await stale.alarm('icp-check');
  assert.equal(stale.menuMessages.filter(item => item.type === 'submit-parked-menu').length, 0);
  assert.deepEqual(stale.permissions.map(item => item.path), ['prepare', 'turn', 'prepare']);
  assert.equal(stale.state().parkedMenu, false);
  assert.ok(stale.navigations.includes(procedureUrls.Barcelona));
});

test('shared Chrome acts on ready forms without pointer, typing or timer delays', async () => {
  const h = await harness({runner: true, prepareAhead: true, freshForms: true, sharedBrowser: true});
  await h.message({type: 'start', interval: 180});
  for (const phase of ['procedure', 'information', 'identity', 'menu']) {
    const response = await h.page(phase);
    assert.equal(response.action, phase);
    for (const key of ['beforeMs', 'delayMs', 'typeDelayMs', 'trustedInput']) {
      assert.equal(response[key], undefined);
    }
  }
});

test('a single session prepares fresh forms in the same tab even when Chrome caches the menu', async () => {
  const h = await harness({runner: true, prepareAhead: true, freshForms: true});
  await prepareToMenu(h);
  await h.alarm('icp-check');
  await h.menuSignal('menu-cache');
  await h.page('result', 'no_slots');
  assert.deepEqual(h.back, []);
  assert.deepEqual(h.navigations, [procedureUrls.Barcelona, procedureUrls.Barcelona]);
  assert.deepEqual(h.createdTabs, []);
  assert.equal(h.state().checks, 1);
});

test('a failed cache restore returns through fresh forms in the same tab', async () => {
  const h = await harness({runner: true, prepareAhead: true});
  await prepareToMenu(h);
  await h.alarm('icp-check');
  await h.menuSignal('menu-cache');
  await h.page('result', 'no_slots');
  assert.equal(h.back.length, 1);
  assert.deepEqual(h.navigations, [procedureUrls.Barcelona]);
  h.advance(15001);
  await h.alarm('icp-check');
  assert.deepEqual(h.navigations, [procedureUrls.Barcelona, procedureUrls.Barcelona]);
  assert.deepEqual(h.createdTabs, []);
});

test('fresh menu content parks without clicking and accepts only one scheduled submit', async () => {
  let handleMessage;
  let pageShow;
  let clicks = 0;
  const replies = [];
  const control = {value: 'Solicitar Cita', disabled: false, getClientRects: () => [{}], click: () => { clicks++; }};
  const context = vm.createContext({URL, location: {href: urls.menu}, Date, setTimeout() {}, setInterval() {},
    document: {body: {innerText: 'Solicitar Cita'}, querySelector: () => control},
    addEventListener: (type, handler) => { if (type === 'pageshow') pageShow = handler; },
    chrome: {runtime: {id: 'test-extension', onMessage: {addListener: handler => { handleMessage = handler; }},
      sendMessage: async () => ({park: true})}}});
  vm.runInContext(fs.readFileSync(`${__dirname}/classify.js`, 'utf8'), context);
  vm.runInContext(fs.readFileSync(`${__dirname}/content.js`, 'utf8'), context);
  await vm.runInContext('inspect()', context);
  pageShow({persisted: false});
  assert.equal(clicks, 0);
  control.value = 'Volver';
  handleMessage({type: 'submit-parked-menu'}, {id: 'test-extension'}, response => assert.equal(response.submitted, false));
  assert.equal(clicks, 0);
  control.value = 'Solicitar Cita';
  for (const sender of ['other-extension', 'test-extension', 'test-extension']) {
    handleMessage({type: 'submit-parked-menu'}, {id: sender}, response => replies.push(response.submitted));
  }
  assert.equal(clicks, 1);
  assert.deepEqual(replies, [true, false]);
});

test('restarting a browser preserves its cooldown without reporting the old timeout again', async () => {
  const retryAt = Date.now() + 600000;
  const h = await harness({runner: true, prepareAhead: true, startupId: 'new-browser', initial: {
    startupId: 'old-browser', running: true, interval: 180, checks: 3, kind: 'attention', failures: 1,
    message: 'Monitoring paused: ICP page did not load within 60 seconds on the procedure page.', retryAt}});
  assert.equal(h.state().retryAt, retryAt);
  assert.equal(h.state().checks, 3);
  assert.ok(h.reported.every(status => status.kind !== 'attention'));
});

test('a queued timeout from the finished check cannot abort the next preparation', async () => {
  const h = await harness({runner: true, prepareAhead: true});
  await prepareToMenu(h);
  await h.alarm('icp-check');
  await h.page('result', 'no_slots');
  await h.alarm('icp-timeout');
  assert.ok(h.state().preparingAt);
  assert.equal(h.state().kind, 'checking');
  h.advance(480001);
  await h.alarm('icp-timeout');
  assert.equal(h.state().preparingAt, null);
  assert.equal(h.state().kind, 'attention');
  assert.equal(h.state().checks, 1);
});

test('service worker restart keeps a parked menu and still asks for a scheduled turn', async () => {
  const retryAt = Date.now() + 30000;
  const h = await harness({runner: true, prepareAhead: true, startupId: 'same-browser',
    turn: {granted: false, retryAt}, initial: {running: true, startupId: 'same-browser', tabId: 7,
      interval: 180, checks: 4, kind: 'no_slots', province: 'Barcelona', phase: 'menu',
      parkedMenu: true, warmUntil: Date.now() + 300000, menuDocumentId: 'existing-menu'}});
  h.tab.url = urls.menu;
  await h.alarm('icp-check');
  assert.equal(h.state().checks, 4);
  assert.deepEqual(h.navigations, []);
  assert.deepEqual(h.permissions.map(item => item.path), ['turn']);
  assert.ok(h.menuMessages.every(item => item.type === 'parked-menu-ready'));
});

test('a restarted browser discards prepared documents but can prepare during its check cooldown', async () => {
  const h = await harness({runner: true, prepareAhead: true, startupId: 'new-browser', initial: {
    running: true, startupId: 'old-browser', tabId: 99, interval: 180, checks: 4,
    kind: 'no_slots', lastCheck: Date.now(), province: 'Barcelona', phase: 'menu',
    parkedMenu: true, warmUntil: Date.now() + 300000, menuDocumentId: 'old-document'}});
  assert.equal(h.state().parkedMenu, false);
  assert.equal(h.state().menuDocumentId, null);
  await h.alarm('icp-check');
  assert.deepEqual(h.permissions.map(item => item.path), ['prepare']);
  assert.equal(h.state().checks, 4);
});

test('a recovered proxy parks as checking instead of retaining its old failure status', async () => {
  const h = await harness({runner: true, prepareAhead: true, initial: {
    running: true, tabId: 7, interval: 180, checks: 3, kind: 'attention',
    failures: 1, retryAt: Date.now() - 1, province: 'Barcelona'}});
  await h.alarm('icp-check');
  for (const phase of ['procedure', 'information', 'identity']) await h.page(phase);
  h.tab.url = urls.menu;
  await h.page('menu');
  assert.equal(h.state().kind, 'checking');
  assert.equal(h.state().phase, 'menu');
  assert.equal(h.state().checks, 3);
  assert.equal(h.state().failures, 1);
  assert.equal(h.state().parkedMenu, true);
});

test('regular direct API checks wait for the normal grant and dispatch once', async () => {
  const turn = {granted: false, retryAt: Date.now() + 30000};
  const h = await harness({runner: true, prepareAhead: true, directApi: true, turn});
  await prepareToMenu(h);
  await h.alarm('icp-check');
  assert.equal(h.apiRequests.length, 0);
  turn.granted = true;
  await h.alarm('icp-check');
  await h.alarm('icp-check');
  assert.equal(h.apiRequests.length, 1);
  assert.equal(h.menuMessages.filter(message => message.type === 'submit-parked-menu').length, 0);
  assert.equal(h.state().checks, 0);
  await h.page('result', 'no_slots', 'api-result');
  assert.equal(h.state().checks, 1);
});

for (const apiOutcome of ['no_slots', 'clave_only']) {
  test(`${apiOutcome} is recorded without waiting for native result content`, async () => {
    const h = await harness({runner: true, prepareAhead: true, directApi: true, apiOutcome});
    await prepareToMenu(h);
    await h.alarm('icp-check');
    assert.equal(h.apiRequests.length, 1);
    assert.equal(h.state().checks, 1);
    assert.ok(h.reported.some(row => row.kind === apiOutcome && row.checks === 1));
    assert.equal(h.state().kind, 'checking');
    assert.equal(h.state().pendingAt, null);
    assert.ok(h.state().lastCheck);
    assert.deepEqual(h.navigations, [procedureUrls.Barcelona, procedureUrls.Barcelona]);
  });
}

test('a completed API check prepares a fresh session instead of restoring the consumed menu', async () => {
  const h = await harness({runner: true, prepareAhead: true, directApi: true});
  await prepareToMenu(h);
  await h.alarm('icp-check');
  await h.menuSignal('menu-cache');
  await h.page('result', 'no_slots', 'api-result');
  assert.equal(h.back.length, 0);
  assert.equal(h.state().phase, 'procedure');
  assert.deepEqual(h.navigations, [procedureUrls.Barcelona, procedureUrls.Barcelona]);
});

test('an ambiguous direct request never falls back to a second native submission', async () => {
  const h = await harness({runner: true, prepareAhead: true, directApi: true, apiFailure: new Error('timeout')});
  await prepareToMenu(h);
  await h.alarm('icp-check');
  assert.equal(h.apiRequests.length, 1);
  assert.equal(h.menuMessages.filter(message => message.type === 'submit-parked-menu').length, 0);
  assert.equal(h.state().kind, 'attention');
  assert.equal(h.state().checks, 0);
  assert.ok(h.state().retryAt > Date.now());
});

test('direct API rejection retains only a validated support ID in the fixed failure message', async () => {
  for (const [supportId, suffix] of [['6677429521898476351', ' Support ID: 6677429521898476351.'],
    ['PRIVATE_APPLICANT', ''], [undefined, '']]) {
    const error = Object.assign(new Error('PRIVATE_PROXY_COOKIE_OR_FORM'), {outcome: 'blocked', supportId});
    const h = await harness({runner: true, prepareAhead: true, directApi: true, apiFailure: error});
    await prepareToMenu(h);
    await h.alarm('icp-check');
    assert.equal(h.state().message,
      `Monitoring paused: ICP rejected the direct availability request.${suffix} Recovery is scheduled.`);
    assert.equal(h.state().message.includes('PRIVATE_'), false);
  }
});

test('a saved possible API result still stops and alerts when visible handoff fails', async () => {
  const error = Object.assign(new Error('handoff failed'), {possibleSlots: true});
  const h = await harness({runner: true, prepareAhead: true, directApi: true, apiFailure: error});
  await prepareToMenu(h);
  await h.alarm('icp-check');
  assert.equal(h.state().kind, 'possible_slots');
  assert.equal(h.state().running, false);
  assert.equal(h.state().checks, 1);
  assert.equal(h.emails[0].kind, 'slots');
  assert.equal(h.navigations.length, 1);
});

for (const [failureCategory, phrase] of Object.entries({local_setup: 'local direct-check setup',
  local_result: 'local API result', local_display: 'local result display'})) {
  test(`a ${failureCategory} API failure reports a fixed local category without private exception text`, async () => {
    const error = Object.assign(new Error('PRIVATE_PROXY_COOKIE_OR_FORM'), {failureCategory});
    const h = await harness({runner: true, prepareAhead: true, directApi: true, apiFailure: error});
    await prepareToMenu(h);
    await h.alarm('icp-check');
    assert.ok(h.state().message.includes(phrase));
    assert.equal(h.state().message.includes('PRIVATE_PROXY_COOKIE_OR_FORM'), false);
    assert.equal(h.state().checks, 0);
    assert.ok(h.state().retryAt > Date.now());
    assert.equal(h.menuMessages.some(message => message.type === 'submit-parked-menu'), false);
  });
}

test('remote or unknown API failure categories cannot hide a failed site check as local', async () => {
  for (const failureCategory of ['remote_request', 'PRIVATE_PROXY_COOKIE_OR_FORM']) {
    const h = await harness({runner: true, prepareAhead: true, directApi: true,
      apiFailure: Object.assign(new Error('PRIVATE_PROXY_COOKIE_OR_FORM'), {failureCategory})});
    await prepareToMenu(h);
    await h.alarm('icp-check');
    assert.equal(h.state().message.includes('local '), false);
    assert.equal(h.state().message.includes('PRIVATE_PROXY_COOKIE_OR_FORM'), false);
  }
});

test('confirmation requires the selected date and time, then records one justificante', async () => {
  const h = await harness({runner: true, prepareAhead: true, directApi: true});
  await prepareToMenu(h);
  await h.alarm('icp-check');
  const offerUrl = URL_ICP.replace('acCitar', 'acOfertarCita');
  const verifyUrl = URL_ICP.replace('acCitar', 'acVerificarCita');
  const receiptUrl = URL_ICP.replace('acCitar', 'acGrabarCita');
  const result = await h.page('result', 'possible_slots', 'winner', 'Barcelona', {bookingStep: 'offer'});
  assert.equal(result.booking.city, 'either');
  assert.equal(h.state().bookingStage, 'offer');
  const offerSender = {tab: {id: h.tab.id}, frameId: 0, url: offerUrl, documentId: 'winner'};
  const selected = {day: '2030-01-02', time: '08:30'};
  await h.message({type: 'booking-outcome', selected: true, selection: selected}, offerSender);
  assert.equal(h.state().bookingStage, 'selected');
  assert.deepEqual(h.state().bookingSelection, selected);
  const retrySender = {tab: {id: h.tab.id}, frameId: 0, url: verifyUrl, documentId: 'retry'};
  h.setToken('retry-token');
  const retried = await h.message({type: 'booking-step', step: 'offer', documentToken: 'retry-token'}, retrySender);
  assert.equal(retried.booking.city, 'either');
  assert.equal(h.state().bookingStage, 'offer');
  await h.message({type: 'booking-outcome', selected: true, selection: selected}, retrySender);
  assert.equal(h.state().bookingStage, 'selected');
  h.setToken('verify-token');
  const verifySender = {tab: {id: h.tab.id}, frameId: 0, url: verifyUrl, documentId: 'verify'};
  const confirmed = await h.message({type: 'booking-step', step: 'confirm', documentToken: 'verify-token'}, verifySender);
  assert.equal(confirmed.booking.confirm, true);
  assert.deepEqual(confirmed.booking.selected, selected);
  assert.equal(h.state().bookingStage, 'confirming');
  await h.message({type: 'booking-outcome', selected: true}, verifySender);
  assert.equal(h.state().bookingStage, 'confirming');
  h.setToken('receipt-token');
  const receiptSender = {tab: {id: h.tab.id}, frameId: 0, url: receiptUrl, documentId: 'receipt'};
  const receipt = await h.message({type: 'booking-step', step: 'receipt', documentToken: 'receipt-token'}, receiptSender);
  assert.equal(receipt.booking.receipt, true);
  assert.equal(h.state().bookingStage, 'receipt');
  await h.message({type: 'booking-outcome', booked: true, reference: 'invalid reference'}, receiptSender);
  assert.equal(h.state().bookingStage, 'manual');
  const h2 = await harness({runner: true, prepareAhead: true, directApi: true});
  await prepareToMenu(h2);
  await h2.alarm('icp-check');
  await h2.page('result', 'possible_slots', 'winner', 'Barcelona', {bookingStep: 'offer'});
  await h2.message({type: 'booking-outcome', selected: true, selection: selected},
    {tab: {id: h2.tab.id}, frameId: 0, url: offerUrl, documentId: 'winner'});
  h2.setToken('verify-token');
  await h2.message({type: 'booking-step', step: 'confirm', documentToken: 'verify-token'},
    {tab: {id: h2.tab.id}, frameId: 0, url: verifyUrl, documentId: 'verify'});
  h2.setToken('receipt-token');
  await h2.message({type: 'booking-step', step: 'receipt', documentToken: 'receipt-token'},
    {tab: {id: h2.tab.id}, frameId: 0, url: receiptUrl, documentId: 'receipt'});
  await h2.message({type: 'booking-outcome', booked: true, reference: 'A7K29QX4'},
    {tab: {id: h2.tab.id}, frameId: 0, url: receiptUrl, documentId: 'receipt'});
  assert.equal(h2.state().bookingStage, 'booked');
  assert.equal(h2.state().bookingReference, 'A7K29QX4');
  assert.equal(h2.reported.at(-1).bookingStage, 'booked');
  assert.equal(h2.reported.at(-1).bookingReference, 'A7K29QX4');
  assert.equal(h2.permissions.filter(permission => permission.path === 'booking-step').map(permission => permission.body.step)
    .join(','), 'offer,confirm,receipt');
  assert.equal((await h2.message({type: 'booking-step', step: 'receipt', documentToken: 'receipt-token'},
    {tab: {id: h2.tab.id}, frameId: 0, url: receiptUrl, documentId: 'another'})).booking, undefined);
});

test('office preparation accepts the alternate acVerificaSede contact page', async () => {
  const h = await harness({runner: true, prepareAhead: true, directApi: true});
  await prepareToMenu(h);
  await h.alarm('icp-check');
  const result = await h.page('result', 'possible_slots', 'winner', 'Barcelona', {bookingStep: 'office'});
  assert.equal(result.booking.city, 'either');
  assert.equal(h.state().bookingStage, 'office');
  h.setToken('contact-token');
  const contact = await h.message({type: 'booking-step', step: 'contact', documentToken: 'contact-token'},
    {tab: {id: h.tab.id}, frameId: 0, url: URL_ICP.replace('acCitar', 'acVerificaSede'), documentId: 'contact'});
  assert.equal(contact.booking.phone, '600000000');
  assert.equal(contact.booking.email, 'mock@example.org');
  assert.equal(contact.booking.typeDelayMs, 95);
});

test("the preserved tab must still contain the original ICP document before focus", async () => {
  const initial = {running: false, kind: "possible_slots", province: "Barcelona",
    tabId: 7, documentId: "winner", documentToken: "original", lastCheck: 1000, checks: 1};
  const h = await harness({runner: true, initial, openBrowserRequestedAt: 2000});
  assert.equal(h.reported.at(-1).bookingTabOpen, false);
  assert.equal(h.focusedWindows.length, 0);
  h.setToken("original");
  await h.alarm("icp-runner-heartbeat");
  assert.equal(h.reported.at(-1).bookingTabOpen, true);
  assert.equal(h.focusedWindows.length, 1);
  h.setToken("reloaded");
  await h.alarm("icp-runner-heartbeat");
  assert.equal(h.reported.at(-1).bookingTabOpen, false);
  h.setToken("original");
  h.tab.url = URL_ICP.replace("tieb", "tiem");
  await h.alarm("icp-runner-heartbeat");
  assert.equal(h.reported.at(-1).bookingTabOpen, false);
  await h.removeTab();
  assert.equal(h.reported.at(-1).bookingTabOpen, false);
  assert.equal(h.state().kind, "possible_slots");
  assert.equal(h.state().tabId, null);
  assert.equal(h.navigations.length, 0);
  assert.equal(h.createdTabs.length, 0);
});

test('SMS verification waits for a bridge code and confirms with it', async () => {
  const h = await harness({runner: true, prepareAhead: true, directApi: true});
  await prepareToMenu(h);
  await h.alarm('icp-check');
  const offerUrl = URL_ICP.replace('acCitar', 'acOfertarCita');
  const verifyUrl = URL_ICP.replace('acCitar', 'acVerificarCita');
  const receiptUrl = URL_ICP.replace('acCitar', 'acGrabarCita');
  await h.page('result', 'possible_slots', 'winner', 'Barcelona', {bookingStep: 'offer'});
  const selected = {day: '2030-01-02', time: '08:30'};
  await h.message({type: 'booking-outcome', selected: true, selection: selected},
    {tab: {id: h.tab.id}, frameId: 0, url: offerUrl, documentId: 'winner'});
  h.setToken('verify-token');
  const verifySender = {tab: {id: h.tab.id}, frameId: 0, url: verifyUrl, documentId: 'verify'};
  const waiting = await h.message({type: 'booking-step', step: 'sms', documentToken: 'verify-token'}, verifySender);
  assert.equal(waiting.booking.smsWait, true);
  assert.equal(waiting.booking.retryAfterMs, 3000);
  assert.equal(h.state().bookingStage, 'sms');
  h.setSmsCode('482913');
  const confirmed = await h.message({type: 'booking-step', step: 'sms', documentToken: 'verify-token'}, verifySender);
  assert.equal(confirmed.booking.confirm, true);
  assert.equal(confirmed.booking.sms, true);
  assert.equal(confirmed.booking.smsCode, '482913');
  assert.equal(confirmed.booking.selected.day, '2030-01-02');
  assert.equal(confirmed.booking.selected.time, '08:30');
  assert.equal(confirmed.booking.typeDelayMs, 95);
  assert.equal(h.state().bookingStage, 'confirming');
  h.setToken('receipt-token');
  const receipt = await h.message({type: 'booking-step', step: 'receipt', documentToken: 'receipt-token'},
    {tab: {id: h.tab.id}, frameId: 0, url: receiptUrl, documentId: 'receipt'});
  assert.equal(receipt.booking.receipt, true);
  await h.message({type: 'booking-outcome', booked: true, reference: 'A7K29QX4'},
    {tab: {id: h.tab.id}, frameId: 0, url: receiptUrl, documentId: 'receipt'});
  assert.equal(h.state().bookingStage, 'booked');
  assert.equal(h.reported.at(-1).bookingStage, 'booked');
});
