importScripts("classify.js");
const CHECK = "icp-check", TIMEOUT = "icp-timeout";
const PAGE_TIMEOUT = "icp-page-timeout", PAGE_LOAD_LIMIT = 120000;
const HEARTBEAT = "icp-runner-heartbeat";
const RUNNER = typeof ICP_RUNNER === "undefined" ? null : ICP_RUNNER;
const PREPARE_AHEAD = !!RUNNER?.prepareAhead && !RUNNER.manualCheck;
const DIRECT_API = PREPARE_AHEAD && !!RUNNER?.directApi;
const BRIDGE = RUNNER?.bridge || "http://127.0.0.1:8765";
const FLOW_TIMEOUT = RUNNER ? 480000 : 90000;
const BACK_GRACE = 15000;
const MENU_LIFETIME = 600000;
const FORM_STEP_BEFORE_MS = 3000;
const FORM_STEP_DELAY_MS = 3000;
const SHARED_FORM_STEP_BEFORE_MS = 800;
const SHARED_FORM_STEP_DELAY_MS = 800;
const TYPE_DELAY_MS = 95;
const SHARED_TYPE_DELAY_MS = 50;
const SMS_POLL_MS = 3000;
const POST_SUCCESS_SECONDS = 20;
const SHARED_PREPARATION_MS = 2000;
const SHARED_MENU_SETTLE_MS = 2000;
const SHARED_MENU_FRESH_MS = 60000;
const SHARED_SITE_RETRY_MS = 60000;
const SHARED_FAILURE_RETRY_MS = 30000;
const ROOT = "https://icp.administracionelectronica.gob.es/icpplus/index.html";
const PROCEDURE_URLS = {
  Barcelona: "https://icp.administracionelectronica.gob.es/icpplustieb/citar?p=8&locale=es",
  Madrid: "https://icp.administracionelectronica.gob.es/icpplustiem/citar?p=28&locale=es",
};
let PROVINCE = RUNNER?.province || "Barcelona";
let checkTimer = null;
const pointer = {x: 180, y: 220, tabs: new Set()};
async function readyDebugger(tabId) {
  if (!chrome.debugger || !RUNNER?.sharedBrowser || !Number.isInteger(tabId)) return false;
  if (pointer.tabs.has(tabId)) return true;
  try {
    await chrome.debugger.attach({tabId}, "1.3");
  } catch (error) {
    if (!/already attached/i.test(String(error?.message || error))) return false;
  }
  pointer.tabs.add(tabId);
  return true;
}
async function trustedPointer(sender, message) {
  const tabId = sender?.tab?.id;
  const x = Number(message.x), y = Number(message.y);
  if (!Number.isFinite(x) || !Number.isFinite(y) || !(await readyDebugger(tabId))) return {done: false};
  const target = chrome.debugger.sendCommand.bind(chrome.debugger);
  const send = params => target({tabId}, "Input.dispatchMouseEvent", params);
  const distance = Math.hypot(x - pointer.x, y - pointer.y);
  const steps = Math.max(5, Math.min(18, Math.round(distance / 35) + 5));
  const bend = () => (Math.random() - 0.5) * Math.min(70, distance / 4);
  const cx = (pointer.x + x) / 2 + bend(), cy = (pointer.y + y) / 2 + bend();
  for (let step = 1; step <= steps; step++) {
    const t = step / steps;
    const u = 1 - t;
    const px = u * u * pointer.x + 2 * u * t * cx + t * t * x;
    const py = u * u * pointer.y + 2 * u * t * cy + t * t * y;
    await send({type: "mouseMoved", x: Math.round(px), y: Math.round(py), button: "none", buttons: 0});
    await new Promise(resolve => setTimeout(resolve, 12 + Math.floor(Math.random() * 16)));
  }
  if (message.click === true) {
    await send({type: "mousePressed", x: Math.round(x), y: Math.round(y), button: "left", buttons: 1, clickCount: 1});
    await new Promise(resolve => setTimeout(resolve, 45 + Math.floor(Math.random() * 45)));
    await send({type: "mouseReleased", x: Math.round(x), y: Math.round(y), button: "left", buttons: 0, clickCount: 1});
  }
  pointer.x = x; pointer.y = y;
  return {done: true};
}
const flowPhase = url => IcpMonitor.flowPhase(url, PROVINCE);
let queue = Promise.resolve();
function serial(task) {
  const result = queue.then(task);
  queue = result.catch(() => {});
  return result;
}
async function state() { return (await chrome.storage.local.get("monitor")).monitor || {}; }
const busy = current => current.pendingAt || current.preparingAt;
async function minimizeRunnerWindow(tab) {
  if (!RUNNER?.minimizeOnStart) return;
  try {
    const active = tab ?? (await chrome.tabs.query({active: true, currentWindow: true}))[0];
    if (active) await chrome.windows.update(active.windowId, {state: "minimized"});
  } catch {
    console.warn("ICP runner could not minimize its browser window.");
  }
}

async function revealTab(tabId) {
  await restoreStaticResources();
  const tab = await chrome.tabs.update(tabId, {active: true});
  const window = await chrome.windows.get(tab.windowId);
  if (window.state === "minimized") await chrome.windows.update(tab.windowId, {state: "normal"});
  await chrome.windows.update(tab.windowId, {focused: true});
}

async function restoreStaticResources() {
  await setStaticResourceFilter(false);
}

async function setStaticResourceFilter(enabled) {
  if (chrome.declarativeNetRequest) {
    try {
      const action = enabled ? 'enableRulesetIds' : 'disableRulesetIds';
      await chrome.declarativeNetRequest.updateEnabledRulesets({[action]: ['monitor_static_resources']});
      return true;
    } catch {
      console.warn('ICP monitor could not update the optional static resource filter.');
    }
  }
  return false;
}

let bookingProbe = null;
async function bookingTabReady(current) {
  if (current.kind !== "possible_slots" || !Number.isInteger(current.tabId) || !current.documentId ||
      !current.documentToken || current.province !== PROVINCE) return false;
  try {
    const tab = await chrome.tabs.get(current.tabId);
    if (tab.status !== "complete" || tab.pendingUrl ||
        !["acCitar", "acVerFormulario", "acVerificaSede", "acOfertarCita", "acVerificarCita", "acGrabarCita"].includes(bookingPath(tab.url))) return false;
    const page = await chrome.tabs.sendMessage(current.tabId, {type: "current-document"}, {documentId: current.documentId});
    return page?.documentToken === current.documentToken;
  } catch { return false; }
}

function scheduleBookingProbe(value) {
  if (value.kind !== "possible_slots" || bookingProbe || typeof setTimeout !== "function") return;
  bookingProbe = setTimeout(() => {
    bookingProbe = null;
    serial(async () => {
      const current = await state();
      if (current.kind === "possible_slots") await save(current);
    }).catch(() => console.warn("Could not verify the booking tab."));
  }, 2000);
}

async function save(value) {
  const previous = RUNNER ? await state() : {};
  if (RUNNER) value = {...value, browserOpenedAt: Math.max(value.browserOpenedAt || 0, previous.browserOpenedAt || 0)};
  if (RUNNER && value.kind === "possible_slots") {
    value = {...value, bookingTabOpen: await bookingTabReady(value), bookingTabCheckedAt: Date.now()};
    scheduleBookingProbe(value);
  }
  await chrome.storage.local.set({monitor: value});
  if (!RUNNER) return;
  try {
    const headers = {"X-ICP-Extension": chrome.runtime.id};
    const health = await fetch(`${BRIDGE}/health`, {headers, signal: AbortSignal.timeout(3000)});
    if (!health.ok) throw new Error("Runner unavailable");
    const {token} = await health.json();
    const status = Object.fromEntries(["running", "pendingAt", "preparingAt", "kind", "checks", "lastCheck", "message", "failures", "retryAt", "emailError", "phase", "province", "warmUntil", "resetAppliedAt", "browserOpenedAt", "renderedEvidence", "staticResourceFilter", "bookingStage", "bookingReference"]
      .filter(key => value[key] !== undefined && (key !== "bookingReference" || value.bookingStage === "booked"))
      .map(key => [key, value[key]]));
    if (value.kind === "possible_slots") {
      status.bookingTabOpen = value.bookingTabOpen;
      status.bookingTabCheckedAt = value.bookingTabCheckedAt;
    }
    status.nextCheckAt = value.running ? (await chrome.alarms.get(CHECK))?.scheduledTime || null : null;
    const response = await fetch(`${BRIDGE}/status`, {method: "POST", headers: {...headers,
      "Content-Type": "application/json", Authorization: `Bearer ${token}`},
      body: JSON.stringify(status), signal: AbortSignal.timeout(3000)});
    if (!response.ok) throw new Error("Runner rejected status");
    const {requestedCheckAt, countdownReset, openBrowserRequestedAt, sitePauseUntil} = await response.json();
    if (Number.isSafeInteger(openBrowserRequestedAt) && openBrowserRequestedAt > 0 &&
        openBrowserRequestedAt > (value.browserOpenedAt || 0)) {
      try {
        const booking = value.kind === "possible_slots";
        if (booking && (!value.bookingTabOpen || !await bookingTabReady(value))) return sitePauseUntil;
        const tabId = booking ? value.tabId : value.tabId ?? (await chrome.tabs.query({active: true, currentWindow: true}))[0]?.id;
        if (Number.isInteger(tabId)) {
          await revealTab(tabId);
          if (booking && !await bookingTabReady(value)) return sitePauseUntil;
          value = {...value, browserOpenedAt: Date.now()};
          await chrome.storage.local.set({monitor: value});
        }
      } catch {
        console.warn("ICP runner could not open the requested window.");
      }
    }
    if (Number.isSafeInteger(countdownReset?.requestedAt) &&
        Number.isSafeInteger(countdownReset?.notBefore) &&
        countdownReset.notBefore >= countdownReset.requestedAt &&
        countdownReset.requestedAt > (value.resetAppliedAt || 0)) {
      value = {...value, resetAppliedAt: countdownReset.requestedAt};
      if (value.running && !busy(value) && !busy(previous) && value.kind !== 'possible_slots') {
        value = {...value, retryAt: null, failures: 0};
        await chrome.alarms.create(CHECK, {when: Math.max(Date.now() + 1000, countdownReset.notBefore), periodInMinutes: 0.5});
      }
      await chrome.storage.local.set({monitor: value});
    }
    if (value.running && !busy(value) && Number.isFinite(requestedCheckAt)) {
      await chrome.alarms.create(CHECK, {when: Math.max(Date.now() + 1000, requestedCheckAt, value.retryAt || 0),
        periodInMinutes: 0.5});
    }
    return sitePauseUntil;
  } catch { console.error("ICP runner could not receive monitor status."); }
}
function clearCheckTimer() {
  if (checkTimer !== null && typeof clearTimeout === "function") clearTimeout(checkTimer);
  checkTimer = null;
}
function scheduleCheckTimer(when) {
  clearCheckTimer();
  if (typeof setTimeout !== "function") return;
  const delay = when - Date.now();
  if (delay <= 0 || delay >= 30000) return;
  // Chrome clamps short alarms; a timer keeps the result-to-next-flow gap exact
  // while the alarm remains as a fallback if the service worker sleeps.
  checkTimer = setTimeout(() => {
    checkTimer = null;
    serial(async () => {
      await chrome.alarms.clear(CHECK);
      await refresh();
    }).catch(reportFailure);
  }, delay);
}
async function clearAlarms() { clearCheckTimer(); await chrome.alarms.clear(CHECK); await chrome.alarms.clear(TIMEOUT); await chrome.alarms.clear(PAGE_TIMEOUT); }
async function armPageTimeout() {
  if (RUNNER) await chrome.alarms.create(PAGE_TIMEOUT, {when: Date.now() + PAGE_LOAD_LIMIT});
}
async function runnerHeartbeat() {
  const current = await state();
  if (!RUNNER || !Object.keys(current).length) return;
  if (current.running && !busy(current) && !(await chrome.alarms.get(CHECK))) {
    const due = Math.max(Date.now() + 1000, current.retryAt || 0,
      PREPARE_AHEAD ? 0 : (current.lastCheck || 0) + RUNNER.interval * 1000);
    await chrome.alarms.create(CHECK, {when: due, periodInMinutes: 0.5});
  }
  if (PREPARE_AHEAD && current.running && !busy(current) && current.parkedMenu &&
      current.warmUntil > Date.now() && !(current.retryAt > Date.now())) {
    const alarm = await chrome.alarms.get(CHECK);
    if (alarm?.scheduledTime > Date.now() + 5000) await waitForTurn(Date.now() + 1000, true);
  }
  await save(current);
}
async function desktop(message) {
  await chrome.notifications.create("icp-monitor", {
    type: "basic", iconUrl: "icon.png", title: "ICP appointment monitor", message,
    priority: 2, requireInteraction: true,
  });
}
async function email(kind) {
  const health = await fetch(`${BRIDGE}/health`, {headers: {"X-ICP-Extension": chrome.runtime.id}, signal: AbortSignal.timeout(3000)});
  if (!health.ok) throw new Error("Email bridge is unavailable");
  const {token} = await health.json();
  const response = await fetch(`${BRIDGE}/alert`, {
    method: "POST", headers: {"Content-Type": "application/json", "X-ICP-Extension": chrome.runtime.id, Authorization: `Bearer ${token}`},
    body: JSON.stringify({kind}), signal: AbortSignal.timeout(35000),
  });
  if (!response.ok) throw new Error("Email delivery failed");
}
function supportIdSuffix(value) {
  return typeof value === "string" && /^(?=[0-9A-Z-]*[0-9])[0-9A-Z-]{1,64}$/.test(value)
    ? ` Support ID: ${value}.` : "";
}
async function pause(message, kind = "attention") {
  const current = await state();
  await clearAlarms();
  if (RUNNER && kind !== "possible_slots") {
    const interval = current.interval || RUNNER.interval;
    const failures = (current.failures || 0) + 1;
    const siteBlock = /^Monitoring paused: (?:ICP rejected access|ICP returned an access-denied page|ICP returned 429)/.test(message);
    const delay = RUNNER.sharedBrowser
      ? (siteBlock ? SHARED_SITE_RETRY_MS : SHARED_FAILURE_RETRY_MS)
      : Math.max(interval * 1000, Math.min(1800000, 300000 * 2 ** Math.min(failures - 1, 3)));
    const retryAt = Date.now() + delay;
    const sitePauseUntil = await save({...current, interval, checks: current.checks || 0, running: !RUNNER.manualCheck, pendingAt: null, preparingAt: null, phase: null,
      kind: "attention", message, failures, retryAt, warmUntil: null, parkedMenu: false});
    await chrome.action.setBadgeText({text: "!"});
    if (!RUNNER.manualCheck) {
      const due = Number.isFinite(sitePauseUntil) ? Math.max(retryAt, sitePauseUntil) : retryAt;
      await waitForTurn(due);
    }
    return;
  }
  await save({...current, running: false, pendingAt: null, preparingAt: null, kind, message, warmUntil: null, parkedMenu: false});
  await chrome.action.setBadgeText({text: "!"});
  await chrome.action.setBadgeBackgroundColor({color: "#b45309"});
  if (kind === "possible_slots") await restoreStaticResources();
  if (kind === "possible_slots" && RUNNER?.minimizeOnStart && await bookingTabReady(current)) {
    try { await revealTab(current.tabId); }
    catch { console.warn("ICP runner could not restore the appointment window."); }
  }
  try { await desktop(message); } catch { /* The badge and popup still show failure. */ }
  if (kind !== "possible_slots" || RUNNER?.manualCheck || RUNNER?.dashboardAlerts) return;
  try { await email("slots"); }
  catch {
    await save({...await state(), emailError: "Email failed; check the local bridge and smtp.json."});
  }
}
function reportFailure() {
  return pause("Monitoring paused after a browser error. Check the ICP tab.")
    .catch(() => console.error("ICP monitor could not save its paused state. Stop it in the popup."));
}
async function parkedMenuReady(current, tab) {
  if (!RUNNER || !current.parkedMenu || !(current.warmUntil > Date.now()) ||
      current.province !== PROVINCE || flowPhase(tab.url) !== "menu" || !current.menuDocumentId) return false;
  try {
    if (current.restoredMenu) {
      const headers = {"X-ICP-Extension": chrome.runtime.id};
      const health = await fetch(`${BRIDGE}/health`, {headers, signal: AbortSignal.timeout(3000)});
      if (!health.ok) return false;
      const {token} = await health.json();
      const reuse = await fetch(`${BRIDGE}/menu-reuse`, {headers: {...headers, Authorization: `Bearer ${token}`},
        signal: AbortSignal.timeout(3000)});
      if (!reuse.ok || !(await reuse.json()).allowed) return false;
    }
    const response = await chrome.tabs.sendMessage(tab.id, {type: "parked-menu-ready"}, {documentId: current.menuDocumentId});
    return response?.ready === true;
  } catch { return false; }
}
async function runnerPermission(path, body = {}) {
  const headers = {"X-ICP-Extension": chrome.runtime.id};
  const health = await fetch(`${BRIDGE}/health`, {headers, signal: AbortSignal.timeout(3000)});
  if (!health.ok) throw new Error("Scheduling bridge unavailable");
  const {token} = await health.json();
  const response = await fetch(`${BRIDGE}/${path}`, {method: "POST", headers: {...headers,
    "Content-Type": "application/json", Authorization: `Bearer ${token}`},
    body: JSON.stringify(body), signal: AbortSignal.timeout(RUNNER?.sharedBrowser || RUNNER?.sharedDatabase ? 12000 : 3000)});
  if (!response.ok) throw new Error("Check scheduling unavailable");
  const permission = await response.json();
  if (path === "booking-step") return permission;
  if (permission.granted !== true && (permission.granted !== false || !Number.isFinite(permission.retryAt))) {
    throw new Error("Invalid check schedule");
  }
  if (permission.province !== undefined && !["Madrid", "Barcelona"].includes(permission.province)) {
    throw new Error("Invalid check location");
  }
  return permission;
}
async function waitForTurn(retryAt, recheckSchedule = false) {
  // A denial is a scheduling snapshot, not a lease on a future turn. Parked
  // browsers poll only localhost so changes elsewhere in the pool wake them.
  const fallback = Date.now() + POST_SUCCESS_SECONDS * 1000;
  const retry = Number.isFinite(retryAt) ? retryAt : fallback;
  const due = recheckSchedule ? Math.min(retry, Date.now() + 5000) : retry;
  const when = Math.max(Date.now() + 1000, due);
  await chrome.alarms.create(CHECK, {when, periodInMinutes: 0.5});
  scheduleCheckTimer(when);
}
async function clearIcpCookies() {
  if (!RUNNER?.sharedBrowser || !chrome.cookies) return;
  try {
    const cookies = await chrome.cookies.getAll({domain: "administracionelectronica.gob.es"});
    for (const cookie of cookies) {
      await chrome.cookies.remove({url: `${cookie.secure ? "https" : "http"}://${cookie.domain.replace(/^\./, "")}${cookie.path || "/"}`,
        name: cookie.name, storeId: cookie.storeId});
    }
  } catch { console.warn("ICP monitor could not clear previous proxy session cookies."); }
}
async function prepareMenu(current) {
  const preparation = await runnerPermission("prepare");
  if (!preparation.granted) { await waitForTurn(preparation.retryAt); return; }
  if (RUNNER.sharedBrowser) {
    // The bridge selects the endpoint before navigation. Keep the tab, but
    // load the selected endpoint's counters rather than carrying over its peer's.
    current = {...current, checks: preparation.checks, lastCheck: preparation.lastCheck,
      failures: preparation.failures, retryAt: null, rotateClients: false};
    // Each shared-browser flow uses a different endpoint. Carry no session or
    // bot-defense cookies from the previous endpoint into the new flow.
    await clearIcpCookies();
  }
  const filterApplied = typeof preparation.filterStaticResources === 'boolean' && await setStaticResourceFilter(preparation.filterStaticResources);
  PROVINCE = preparation.province || PROVINCE;
  await save({...current, province: PROVINCE, preparingAt: Date.now(), pendingAt: null,
    staticResourceFilter: filterApplied ? preparation.filterStaticResources : undefined,
    phase: "procedure", documentId: null, documentToken: null, menuDocumentId: null, menuCacheable: false,
    parkedMenu: false, restoredMenu: false, warmUntil: null, kind: "checking", message: "Preparing the official forms before the next slot check."});
  await chrome.alarms.create(TIMEOUT, {when: Date.now() + FLOW_TIMEOUT});
  await armPageTimeout();
  await chrome.tabs.update(current.tabId, {url: PROCEDURE_URLS[PROVINCE]});
}
async function refreshPrepared(current, tab) {
  // Give a cached POST menu time to restore before navigating through fresh forms.
  if (!current.parkedMenu && current.warmUntil > Date.now()) {
    await waitForTurn(current.warmUntil);
    return;
  }
  if (!(await parkedMenuReady(current, tab))) {
    await prepareMenu(current);
    return;
  }
  if (RUNNER?.sharedBrowser && !DIRECT_API &&
      Date.now() - ((current.warmUntil || 0) - MENU_LIFETIME) > SHARED_MENU_FRESH_MS) {
    // F5's token is short-lived; submit a fresh menu instead of a stale one.
    await save({...current, parkedMenu: false, phase: null, warmUntil: null, menuDocumentId: null,
      menuCacheable: false});
    await prepareMenu(await state());
    return;
  }
  const turn = await runnerPermission("turn", {preparedProvince: current.province});
  if (!turn.granted) {
    if (turn.province && turn.province !== current.province) {
      await prepareMenu(current);
    } else {
      await waitForTurn(turn.retryAt, true);
    }
    return;
  }
  if (turn.province && turn.province !== current.province) throw new Error("Prepared check location changed");
  await save({...current, pendingAt: Date.now(), preparingAt: null, phase: "result",
    documentId: current.menuDocumentId, warmUntil: null, parkedMenu: false, menuCacheable: false,
    kind: "checking", message: DIRECT_API ? "Checking slots with a direct availability request." : "Checking slots from the prepared appointment menu."});
  await chrome.alarms.create(TIMEOUT, {when: Date.now() + FLOW_TIMEOUT});
  await armPageTimeout();
  try {
    const response = DIRECT_API ? await submitDirectAvailability(tab, current) :
      await chrome.tabs.sendMessage(tab.id, {type: "submit-parked-menu",
        trustedInput: !!(RUNNER?.sharedBrowser && chrome.debugger)}, {documentId: current.menuDocumentId});
    if (response?.submitted === true) {
      if (DIRECT_API && ["no_slots", "clave_only"].includes(response.outcome)) {
        await chrome.alarms.clear(TIMEOUT);
        await chrome.alarms.clear(PAGE_TIMEOUT);
        const completed = await state();
        await save({...completed, pendingAt: null, preparingAt: null, documentId: null, menuDocumentId: null,
          lastCheck: Date.now(), checks: (completed.checks || 0) + 1, phase: null, failures: 0, retryAt: null,
          kind: response.outcome, message: response.outcome === "clave_only" ?
            "No slots without Cl@ve; Cl@ve slots are offered." : "No appointments available.",
          menuCacheable: false, parkedMenu: false, warmUntil: null});
        await refresh();
      }
      return;
    }
  } catch (error) {
    if (DIRECT_API && error.possibleSlots === true) {
      const found = await state();
      await save({...found, checks: (found.checks || 0) + 1, lastCheck: Date.now(), kind: "possible_slots"});
      await pause("Possible appointment found. The API response was saved, but its browser display failed; review the preserved result. Nothing has been booked.", "possible_slots");
      return;
    }
    if (DIRECT_API && error.outcome === "blocked") {
      await pause(`Monitoring paused: ICP rejected the direct availability request.${supportIdSuffix(error.supportId)} Recovery is scheduled.`);
      return;
    }
    const localFailures = {
      local_setup: "Monitoring paused: local direct-check setup failed. Recovery is scheduled.",
      local_result: "Monitoring paused: local API result handling failed. Recovery is scheduled.",
      local_display: "Monitoring paused: local result display failed after a verified API response. Recovery is scheduled.",
    };
    if (DIRECT_API && Object.hasOwn(localFailures, error.failureCategory)) {
      await pause(localFailures[error.failureCategory]);
      return;
    }
    // An attempted or unconfirmed request must never fall back to another POST.
  }
  await pause(DIRECT_API ? "Monitoring paused: the direct availability request or its browser display failed. A fresh session is required." :
    "Monitoring paused: ICP did not confirm the prepared menu action.");
}
async function refresh() {
  let current = await state();
  if (!current.running || busy(current)) return;
  if (current.retryAt && Date.now() < current.retryAt) return;
  if (RUNNER && !Number.isInteger(current.tabId)) {
    const [active] = await chrome.tabs.query({active: true, currentWindow: true});
    const tab = active || await chrome.tabs.create({url: "about:blank"});
    current = {...current, tabId: tab.id};
  }
  let tab;
  try { tab = await chrome.tabs.get(current.tabId); }
  catch {
    if (!RUNNER) { await pause("Monitoring paused: the ICP tab was closed."); return; }
    tab = await chrome.tabs.create({url: "about:blank"});
    current = {...current, tabId: tab.id};
  }
  if (!flowPhase(tab.url) && !RUNNER) {
    await pause("Monitoring paused: return to an official ICP form, then start again."); return;
  }
  if (PREPARE_AHEAD) { await refreshPrepared(current, tab); return; }
  if (RUNNER) {
    const turn = await runnerPermission("turn");
    if (turn.granted !== true) {
      if (turn.granted !== false || !Number.isFinite(turn.retryAt)) throw new Error("Invalid check schedule");
      await chrome.alarms.create(CHECK, {when: Math.max(Date.now() + 1000, turn.retryAt), periodInMinutes: RUNNER ? 0.5 : current.interval / 60});
      return;
    }
    if (turn.province !== undefined && !["Madrid", "Barcelona"].includes(turn.province)) throw new Error("Invalid check location");
    PROVINCE = turn.province || PROVINCE;
  }
  const reuseMenu = await parkedMenuReady(current, tab);
  if (!reuseMenu && current.warmUntil && !current.parkedMenu) {
    const previousTab = tab.id;
    tab = await chrome.tabs.create({url: "about:blank", active: false});
    current = {...current, tabId: tab.id};
    chrome.tabs.remove(previousTab).catch(() => {});
  }
  const check = {...current, province: PROVINCE, pendingAt: Date.now(), phase: "province", documentId: null, documentToken: null,
    warmUntil: null, parkedMenu: false, menuCacheable: false, kind: "checking", message: "Starting a fresh official form check."};
  await save(reuseMenu ? {...check, phase: "result", documentId: current.menuDocumentId,
    message: "Checking from the restored appointment menu."} : {...check, menuDocumentId: null});
  await chrome.alarms.create(TIMEOUT, {when: Date.now() + FLOW_TIMEOUT});
  await armPageTimeout();
  if (reuseMenu) {
    let response;
    try {
      response = await chrome.tabs.sendMessage(tab.id, {type: "submit-parked-menu",
        trustedInput: !!(RUNNER?.sharedBrowser && chrome.debugger)}, {documentId: current.menuDocumentId});
    } catch {
      await pause("Monitoring paused: ICP did not confirm the restored menu action.");
      return;
    }
    if (response?.submitted !== false) return;
    await save({...check, menuDocumentId: null});
  }
  // POST result pages require a native resubmission prompt; restart through normal forms.
  await chrome.tabs.update(current.tabId, {url: ROOT});
}
function validBookingSelection(selection) {
  return selection && typeof selection === "object" && Object.keys(selection).sort().join(",") === "day,time" &&
    typeof selection.day === "string" && /^\d{4}-\d{2}-\d{2}$/.test(selection.day) &&
    typeof selection.time === "string" && /^(?:[01]\d|2[0-3]):[0-5]\d$/.test(selection.time);
}

function validBookingReference(reference) {
  return typeof reference === "string" && /^(?=[A-Z0-9-]{5,64}$)(?=.*[0-9])[A-Z0-9]+(?:-[A-Z0-9]+)*$/.test(reference);
}

function bookingPath(url) {
  if (!url) return null;
  try {
    const parsed = new URL(url);
    const root = PROVINCE === "Madrid" ? "/icpplustiem/" : "/icpplustieb/";
    if (parsed.origin !== "https://icp.administracionelectronica.gob.es" || parsed.search || parsed.hash) return null;
    const path = parsed.pathname.split(";")[0];
    return path.startsWith(root) ? path.slice(root.length) : null;
  } catch { return null; }
}

async function fetchSmsCode() {
  try {
    const headers = {"X-ICP-Extension": chrome.runtime.id};
    const health = await fetch(`${BRIDGE}/health`, {headers, signal: AbortSignal.timeout(3000)});
    if (!health.ok) return null;
    const {token} = await health.json();
    if (typeof token !== "string" || !token) return null;
    const response = await fetch(`${BRIDGE}/sms-code`, {headers: {...headers, Authorization: `Bearer ${token}`},
      signal: AbortSignal.timeout(5000)});
    if (!response.ok) return null;
    const {code} = await response.json();
    return typeof code === "string" && /^[A-Za-z0-9]{4,12}$/.test(code) ? code : null;
  } catch { return null; }
}

async function bookingStep(current, sender, {step, documentToken}) {
  if (!RUNNER?.sharedDatabase || RUNNER.inspectionOnly || current.running ||
      current.kind !== "possible_slots" || current.tabId !== sender.tab?.id ||
      sender.frameId !== 0 || !sender.documentId || !sender.url || current.province !== PROVINCE) return {};
  const path = bookingPath(sender.url);
  const initial = current.documentId === sender.documentId && !current.bookingStage;
  const valid = initial
    ? path === "acCitar" && ["office", "offer"].includes(step)
    : (step === "contact" && current.bookingStage === "office" &&
        ["acVerFormulario", "acVerificaSede"].includes(path)) ||
      (step === "offer" && ["contact", "selected"].includes(current.bookingStage) &&
        ["acCitar", "acOfertarCita", "acVerificarCita"].includes(path)) ||
      (step === "confirm" && current.bookingStage === "selected" && validBookingSelection(current.bookingSelection) &&
        path === "acVerificarCita") ||
      (step === "sms" && ["selected", "sms", "confirming"].includes(current.bookingStage) &&
        validBookingSelection(current.bookingSelection) && path === "acVerificarCita") ||
      (step === "receipt" && current.bookingStage === "confirming" && path === "acGrabarCita");
  if (!valid) return {};
  try {
    if (!initial) {
      const active = await chrome.tabs.sendMessage(current.tabId, {type: "current-document"}, {frameId: 0});
      if (!active?.documentToken || active.documentToken !== documentToken) return {};
    }
    const permission = await runnerPermission("booking-step", {step, lastCheck: current.lastCheck, province: PROVINCE});
    if (step === "sms") {
      if (permission?.confirm !== true || permission?.sms !== true) {
        if (!initial) await save({...current, bookingStage: "manual"});
        return {};
      }
      const saved = {...current, documentId: sender.documentId,
        documentToken: initial ? current.documentToken : documentToken};
      const code = await fetchSmsCode();
      if (!code) {
        await save({...saved, bookingStage: "sms"});
        return {booking: {smsWait: true, retryAfterMs: SMS_POLL_MS}};
      }
      await save({...saved, bookingStage: "confirming"});
      return {booking: {confirm: true, sms: true, smsCode: code, selected: current.bookingSelection, typeDelayMs: TYPE_DELAY_MS}};
    }
    let plan = step === "confirm" ? (permission?.confirm === true ? {confirm: true, selected: current.bookingSelection} : null) :
      step === "receipt" ? (permission?.receipt === true ? {receipt: true} : null) : permission;
    if (!plan || !Object.keys(plan).length) {
      if (!initial) await save({...current, bookingStage: "manual"});
      return {};
    }
    if (step === "contact") plan = {...plan, typeDelayMs: TYPE_DELAY_MS};
    await save({...current, bookingStage: step === "confirm" ? "confirming" : step,
      documentId: sender.documentId, documentToken: initial ? current.documentToken : documentToken});
    return {booking: plan};
  } catch {
    await save({...current, bookingStage: "manual"});
    return {};
  }
}

async function command(message, sender) {
  if (message.type === "pointer") return trustedPointer(sender, message);
  if (message.type === "state") return {...await state(), province: PROVINCE, runner: !!RUNNER};
  if (message.type === "start") {
    if (RUNNER?.inspectionOnly) return await state();
    if (RUNNER && (await state()).running) return await state();
    let [tab] = await chrome.tabs.query({active: true, currentWindow: true});
    if (RUNNER && !tab) tab = await chrome.tabs.create({url: "about:blank"});
    if (!tab || (!RUNNER && !flowPhase(tab.url))) throw new Error("Open an official ICP form tab first.");
    if (RUNNER?.manualCheck) await chrome.windows.update(tab.windowId, {focused: true}).catch(() => {});
    else await minimizeRunnerWindow(tab);
    const interval = Number(RUNNER ? RUNNER.interval : message.interval);
    if (RUNNER ? !Number.isInteger(interval) || interval < 30 : ![60, 120, 300].includes(interval)) throw new Error("Choose a supported interval.");
    const health = await fetch(`${BRIDGE}/health`, {headers: {"X-ICP-Extension": chrome.runtime.id}, signal: AbortSignal.timeout(3000)});
    if (!health.ok) throw new Error("Start the local email bridge first.");
    if (!(await health.json()).applicantEnabled) throw new Error("Enable saved-applicant access in the local bridge first.");
    if (await chrome.notifications.getPermissionLevel() !== "granted") throw new Error("Enable Chrome notifications before starting.");
    await clearAlarms();
    await save({running: true, tabId: tab.id, interval, checks: RUNNER?.initialChecks || 0,
      lastCheck: RUNNER?.initialLastCheck, kind: "checking", message: "Starting the first check.",
      ...(RUNNER ? {startupId: RUNNER.startupId, retryAt: RUNNER.startupRetryAt || null} : {})});
    await chrome.action.setBadgeText({text: "ON"});
    await chrome.action.setBadgeBackgroundColor({color: "#0f766e"});
    await chrome.alarms.create(CHECK, {delayInMinutes: interval / 60, periodInMinutes: RUNNER ? 0.5 : interval / 60});
    await refresh();
    return await state();
  }
  if (message.type === "stop") {
    await clearAlarms();
    await save({...await state(), bookingStage: undefined, bookingSelection: undefined, bookingReference: undefined, running: false, pendingAt: null, preparingAt: null, warmUntil: null,
      parkedMenu: false, kind: "stopped", message: "Stopped."});
    await chrome.action.setBadgeText({text: ""});
    return await state();
  }
  if (message.type === "test") {
    await desktop("Test alert. No appointment was detected or booked.");
    await email("test");
    return {message: "Desktop and email test sent."};
  }
  if (RUNNER && ["menu-cache", "menu-restored"].includes(message.type)) {
    if (DIRECT_API || RUNNER.freshForms) return {};
    const current = await state();
    const sameMenu = current.menuDocumentId && sender.documentId === current.menuDocumentId &&
      sender.tab?.id === current.tabId && sender.frameId === 0 &&
      IcpMonitor.flowPhase(sender.url, current.province) === "menu";
    if (!current.running || !sameMenu) return {};
    if (message.type === "menu-cache" && current.pendingAt && current.phase === "result") {
      await chrome.storage.local.set({monitor: {...current, menuCacheable: true}});
    }
    if (message.type === "menu-restored" && !busy(current) && current.warmUntil > Date.now()) {
      await save({...current, parkedMenu: true, restoredMenu: true, warmUntil: current.lastCheck + MENU_LIFETIME,
        ...(PREPARE_AHEAD ? {phase: "menu", message: "Appointment menu ready; waiting for the scheduled slot check."} : {})});
      if (PREPARE_AHEAD) await waitForTurn(Date.now() + 1000);
    }
    return {};
  }
  if (message.type === "booking-step") {
    const current = await state();
    if (!current.bookingStage || (sender.documentId === current.documentId &&
        !(message.step === "sms" && current.bookingStage === "sms"))) return {};
    return bookingStep(current, sender, message);
  }
  if (message.type === "booking-outcome") {
    const current = await state();
    if (current.kind !== "possible_slots" || !current.bookingStage || sender.frameId !== 0 ||
        sender.tab?.id !== current.tabId) return {};
    if (sender.documentId === current.documentId) {
      if (current.bookingStage === "offer") {
        const selection = validBookingSelection(message.selection) ? message.selection : null;
        await save({...current, bookingStage: message.selected === true && selection ? "selected" : "manual",
          ...(selection ? {bookingSelection: selection} : {})});
      } else if (current.bookingStage === "receipt" && message.booked === true) {
        if (validBookingReference(message.reference)) {
          await save({...current, bookingStage: "booked", bookingReference: message.reference});
        } else {
          await save({...current, bookingStage: "manual"});
        }
      } else if (message.booked === false || message.selected === false) {
        await save({...current, bookingStage: "manual"});
      }
      return {};
    }
    const path = bookingPath(sender.url);
    if (message.selected === false &&
        ["office", "contact", "offer", "selected", "confirming", "receipt"].includes(current.bookingStage) &&
        ["acVerificaSede", "acVerificarCita", "acGrabarCita"].includes(path)) {
      const active = await chrome.tabs.sendMessage(current.tabId, {type: "current-document"},
        {documentId: sender.documentId}).catch(() => null);
      if (active?.documentToken && active.documentToken === message.documentToken) {
        await save({...current, bookingStage: "manual", documentId: sender.documentId, documentToken: message.documentToken});
      }
    }
    return {};
  }
  if (message.type === "page") {
    const current = await state();
    if (RUNNER && !Object.keys(current).length && sender.frameId === 0 && flowPhase(sender.url)) {
      await command({type: "start", interval: RUNNER.interval}, {});
      return {};
    }
    if (!current.running || !busy(current) || sender.tab?.id !== current.tabId || sender.frameId !== 0 ||
        !flowPhase(sender.url)) return {};
    const phase = flowPhase(sender.url);
    const next = {province: "procedure", procedure: "information", information: "identity", identity: "menu", menu: "result"};
    const actionFailure = current.documentId === sender.documentId && next[phase] === current.phase;
    const resultMessage = ["no_slots", "clave_only", "possible_slots"].includes(message.kind);
    const pageFailure = message.kind === "blocked" || message.kind === "attention";
    // ICP can show the appointment result on the same form URL after its
    // POST, so accept a genuine result while the current page is still the
    // expected form step instead of waiting for a URL that never changes.
    const resultOnFormPage = resultMessage && current.documentId !== sender.documentId &&
      (phase === current.phase || next[phase] === current.phase);
    if (!(pageFailure && actionFailure) && !resultOnFormPage &&
        (phase !== current.phase || phase !== message.phase || current.documentId === sender.documentId)) return {};
    if (pageFailure || phase === "result" || resultOnFormPage) {
      try {
        const active = await chrome.tabs.sendMessage(current.tabId, {type: "current-document"}, {frameId: 0});
        if (active?.documentToken !== message.documentToken) return {};
      } catch { return {}; }
    }
    if (pageFailure) {
      const reasons = {missing_control: "An expected form control is missing", missing_option: "The requested form option is missing",
        unexpected_office: "ICP selected an office other than Cualquier oficina",
        unexpected_document_type: "The NIE document type is not selected",
        missing_birth_year: "ICP requires a birth year for the saved applicant",
        ambiguous_option: "More than one form option matches", form_action_failed: "A form action failed",
        rate_limited: "ICP returned 429 Too Many Requests",
        access_denied: "ICP returned an access-denied page", javascript_required: "ICP returned a JavaScript-required page",
        session_expired: "ICP reported an expired session", maintenance: "ICP reported maintenance",
        site_error: "ICP reported an internal or unavailable-service error", empty_document: "ICP returned an empty document"};
      const detail = message.kind === "blocked" ? "ICP rejected access" : reasons[message.reason] || "ICP returned an unfamiliar form";
      await pause(`Monitoring paused: ${detail} on the ${phase} page.${supportIdSuffix(message.supportId)} Check the tab.`);
      return {};
    }
    if (PREPARE_AHEAD && phase === "menu" && current.preparingAt && !resultOnFormPage) {
      await chrome.alarms.clear(TIMEOUT);
      await chrome.alarms.clear(PAGE_TIMEOUT);
      const parked = {...current, preparingAt: null, pendingAt: null, phase: "menu", documentId: sender.documentId,
        documentToken: message.documentToken,
        menuDocumentId: sender.documentId, menuCacheable: false, parkedMenu: true, warmUntil: Date.now() + MENU_LIFETIME,
        message: "Appointment menu ready; waiting for the scheduled slot check."};
      if (!RUNNER?.sharedBrowser || DIRECT_API) {
        await waitForTurn(Date.now() + 1000);
        await save(parked);
        return {park: true};
      }
      await save(parked);
      const turn = await runnerPermission("turn", {preparedProvince: PROVINCE});
      if (turn.granted === true && (!turn.province || turn.province === PROVINCE)) {
        await save({...await state(), pendingAt: Date.now(), preparingAt: null, phase: "result",
          documentId: sender.documentId, warmUntil: null, parkedMenu: false, menuCacheable: false,
          kind: "checking", message: "Checking slots from the prepared appointment menu."});
        await chrome.alarms.create(TIMEOUT, {when: Date.now() + FLOW_TIMEOUT});
        await armPageTimeout();
        return {action: "menu", park: false, ...(RUNNER?.sharedBrowser ? {trustedInput: !!chrome.debugger} : {}),
          ...(RUNNER ? {beforeMs: RUNNER.sharedBrowser ? SHARED_FORM_STEP_BEFORE_MS : FORM_STEP_BEFORE_MS,
            delayMs: RUNNER.sharedBrowser ? SHARED_MENU_SETTLE_MS : FORM_STEP_DELAY_MS} : {})};
      }
      await waitForTurn(Number.isFinite(turn.retryAt) ? turn.retryAt : Date.now() + 1000, true);
      return {park: true};
    }
    if (phase !== "result" && !resultOnFormPage) {
      let applicant;
      if (phase === "identity") {
        const headers = {"X-ICP-Extension": chrome.runtime.id};
        let token;
        try {
          const health = await fetch(`${BRIDGE}/health`, {headers, signal: AbortSignal.timeout(3000)});
          if (health.ok) ({token} = await health.json());
        } catch { /* The bridge may be unavailable before the form is filled. */ }
        if (!token) { await pause("Monitoring paused: the local applicant bridge is unavailable."); return {}; }
        try {
          // A shared roster may require both a read and a separate rotation transaction.
          const response = await fetch(`${BRIDGE}/applicant`, {
            headers: {...headers, Authorization: `Bearer ${token}`},
            signal: AbortSignal.timeout(RUNNER?.sharedDatabase ? 15000 : 3000),
          });
          if (response.ok) applicant = await response.json();
        } catch (error) {
          if (error.name === "TimeoutError") {
            await pause("Monitoring paused: saved applicant access timed out.");
            return {};
          }
        }
        if (!applicant) { await pause("Monitoring paused: saved applicant access failed."); return {}; }
        if (!["nie", "name", "nationality"].every(key => typeof applicant[key] === "string" && applicant[key].trim())) {
          await pause("Monitoring paused: the saved applicant is incomplete."); return {};
        }
      }
      const sitePauseUntil = await save({...current, phase: next[phase], documentId: sender.documentId, documentToken: message.documentToken,
        ...(applicant ? {rotateClients: applicant.rotate === true} : {}),
        ...(phase === "menu" ? {menuDocumentId: sender.documentId, menuCacheable: false} : {}),
        message: `${current.preparingAt ? "Preparing" : "Checking"} through the official ${phase} form.`});
      if (RUNNER && !RUNNER.manualCheck && Number.isFinite(sitePauseUntil) && sitePauseUntil > Date.now()) {
        await clearAlarms();
        await save({...await state(), pendingAt: null, preparingAt: null, phase: null,
          warmUntil: null, parkedMenu: false, kind: 'checking', message: 'Waiting for ICP site cooldown.'});
        await waitForTurn(sitePauseUntil);
        return {};
      }
      await armPageTimeout();
      return {action: phase, province: PROVINCE,
        ...(RUNNER?.sharedBrowser ? {trustedInput: !!chrome.debugger} : {}),
        ...(RUNNER ? {beforeMs: RUNNER.sharedBrowser ? SHARED_FORM_STEP_BEFORE_MS : FORM_STEP_BEFORE_MS,
          delayMs: RUNNER.sharedBrowser ? (phase === "menu" ? SHARED_MENU_SETTLE_MS : SHARED_FORM_STEP_DELAY_MS) : FORM_STEP_DELAY_MS} : {}),
        ...(RUNNER && phase === "identity" ? {typeDelayMs: RUNNER.sharedBrowser ? SHARED_TYPE_DELAY_MS : TYPE_DELAY_MS} : {}),
        ...(applicant ? {applicant} : {})};
    }
    if (!["no_slots", "clave_only", "possible_slots"].includes(message.kind)) return {};
    await chrome.alarms.clear(TIMEOUT);
    await chrome.alarms.clear(PAGE_TIMEOUT);
    const labels = {no_slots: "No appointments available.", clave_only: "No slots without Cl@ve; Cl@ve slots are offered."};
    const tryBack = !current.rotateClients && RUNNER && !RUNNER.manualCheck && !DIRECT_API && Object.hasOwn(labels, message.kind) && current.menuCacheable;
    const manualFinished = RUNNER?.manualCheck && Object.hasOwn(labels, message.kind);
    if (manualFinished) await clearAlarms();
    const completedAt = Date.now();
    if (RUNNER?.sharedBrowser && Object.hasOwn(labels, message.kind)) {
      // Start the next proxy's form preparation during the check cooldown.
      // The bridge still grants the final slot check only after the minimum
      // SHARED_POST_SUCCESS_SECONDS gap from this result.
      await waitForTurn(completedAt + SHARED_PREPARATION_MS);
    }
    await save({...current, pendingAt: null, preparingAt: null, documentId: sender.documentId, documentToken: message.documentToken, lastCheck: completedAt,
      checks: current.checks + 1, phase: null, failures: 0, retryAt: null,
      kind: message.kind, message: labels[message.kind] || "Needs attention.",
      renderedEvidence: DIRECT_API && message.kind === "possible_slots" ? message.bookingEvidence : undefined,
      ...(manualFinished ? {running: false} : {}),
      menuCacheable: false, parkedMenu: false, warmUntil: tryBack ? Date.now() + BACK_GRACE : null});
    if (tryBack) {
      if (PREPARE_AHEAD) await waitForTurn(Date.now() + BACK_GRACE);
      try { await chrome.tabs.goBack(current.tabId); }
      catch {
        if (PREPARE_AHEAD) await save({...await state(), warmUntil: null});
      }
    }
    if (message.kind === "possible_slots") {
      await pause(`Possible appointment found. ${PROVINCE}: open the ICP tab now; nothing has been booked.`, "possible_slots");
      if (message.bookingStep) return bookingStep(await state(), sender, {step: message.bookingStep});
    }
    else if (RUNNER?.sharedBrowser) {
      await chrome.tabs.update(current.tabId, {url: "about:blank"});
    }
    else if (PREPARE_AHEAD) await refresh();
    return {};
  }
  return {};
}
chrome.runtime.onMessage.addListener((message, sender, respond) => {
  serial(() => command(message, sender)).then(respond, error => respond({error: error.message}));
  return true;
});
chrome.alarms.onAlarm.addListener(alarm => {
  serial(async () => {
    if (RUNNER && alarm.name === HEARTBEAT) { await runnerHeartbeat(); return; }
    const current = await state();
    if (!current.running) return;
    if (RUNNER && alarm.name === PAGE_TIMEOUT && busy(current)) {
      // Ignore an old alarm queued before a newer page advanced the flow.
      const nextAlarm = await chrome.alarms.get(PAGE_TIMEOUT);
      if (nextAlarm && nextAlarm.scheduledTime > Date.now()) return;
      await pause(`Monitoring paused: ICP page did not load within ${PAGE_LOAD_LIMIT / 1000} seconds on the ${current.phase} page; this proxy attempt ended.`);
    }
    else if (alarm.name === TIMEOUT && busy(current)) {
      const nextAlarm = await chrome.alarms.get(TIMEOUT);
      if (nextAlarm && nextAlarm.scheduledTime > Date.now()) return;
      await pause(`Monitoring paused: the ${current.preparingAt ? "form preparation" : "availability check"} did not finish within ${FLOW_TIMEOUT / 1000} seconds.`);
    }
    else if (alarm.name === CHECK) { clearCheckTimer(); await refresh(); }
  }).catch(reportFailure);
});
chrome.tabs.onRemoved.addListener(tabId => {
  serial(async () => {
    const current = await state();
    if (current.tabId !== tabId) return;
    if (current.kind === "possible_slots") await save({...current, tabId: null});
    else if (current.running) await pause("Monitoring paused: the ICP tab was closed.");
  }).catch(reportFailure);
});
chrome.tabs.onUpdated.addListener((tabId, change, tab) => {
  if (change.status !== "complete") return;
  serial(async () => {
    const current = await state();
    if (RUNNER && !Object.keys(current).length && flowPhase(tab.url)) {
      await command({type: "start", interval: RUNNER.interval}, {});
      return;
    }
    if (current.running && busy(current) && current.tabId === tabId && !flowPhase(tab.url)) {
      // Navigation events can be queued behind a refresh; verify the tab's current URL.
      const latest = await chrome.tabs.get(tabId);
      if (latest.status === "complete" && !flowPhase(latest.pendingUrl || latest.url)) {
        await pause("Monitoring paused: ICP left the expected form flow. Check the tab.");
      }
    } else if (RUNNER && chrome.webNavigation && current.running && busy(current) &&
               current.tabId === tabId && flowPhase(tab.url) === current.phase) {
      // A committed error page cannot run the content script. Confirm it is
      // still the expected main-frame navigation before ending this attempt.
      const latest = await chrome.tabs.get(tabId);
      if (latest.status !== "complete" || latest.pendingUrl || latest.url !== tab.url) return;
      const frame = await chrome.webNavigation.getFrame({tabId, frameId: 0}).catch(() => null);
      if (frame?.errorOccurred && frame.url === latest.url) {
        await pause(`Monitoring paused: browser navigation failed on the ${current.phase} page. Check the tab.`);
      }
    }
  }).catch(reportFailure);
});
chrome.notifications.onClicked.addListener(async () => {
  const current = await state();
  try {
    if (current.kind === "possible_slots" && !await bookingTabReady(current)) return;
    await revealTab(current.tabId);
  } catch { /* A closed tab is already reported as paused. */ }
});
serial(async () => {
  if (RUNNER) await chrome.alarms.create(HEARTBEAT, {periodInMinutes: 0.5});
  let current = await state();
  if (RUNNER?.inspectionOnly) {
    const [tab] = await chrome.tabs.query({active: true, currentWindow: true});
    await save({running: false, checks: 0, kind: "stopped", tabId: tab?.id, message: "Browser open for inspection."});
    return;
  }
  if (["Madrid", "Barcelona"].includes(current.province)) PROVINCE = current.province;
  if (RUNNER?.startupId && !Object.keys(current).length) {
    await command({type: "start", interval: RUNNER.interval}, {});
    return;
  }
  if (!current.running) {
    if (RUNNER?.startupId && current.startupId !== RUNNER.startupId) {
      await save({...current, startupId: RUNNER.startupId, tabId: null});
    } else if (RUNNER) await runnerHeartbeat();
    return;
  }
  if (RUNNER?.startupId && current.startupId !== RUNNER.startupId) {
    await minimizeRunnerWindow();
    if (RUNNER.sharedBrowser) {
      current = {...current, checks: RUNNER.initialChecks, lastCheck: RUNNER.initialLastCheck,
        failures: 0, retryAt: null};
    }
    if (RUNNER.startupRetryAt > (current.retryAt || 0)) current = {...current, retryAt: RUNNER.startupRetryAt};
    current = {...current, startupId: RUNNER.startupId, tabId: null, pendingAt: null, preparingAt: null,
      phase: null, documentId: null, documentToken: null, menuDocumentId: null, menuCacheable: false, parkedMenu: false, warmUntil: null};
    if (current.kind === "attention") {
      current = {...current, kind: "checking", message: "Browser restarted; waiting for the next scheduled check."};
    }
    await clearAlarms();
    await save(current);
    current = await state();
    const due = Math.max(current.retryAt || 0, PREPARE_AHEAD ? 0 : (current.lastCheck || 0) + RUNNER.interval * 1000);
    await chrome.alarms.create(CHECK, {when: Math.max(Date.now() + 1000, due), periodInMinutes: 0.5});
  }
  if (RUNNER && current.interval !== RUNNER.interval) {
    current = {...current, interval: RUNNER.interval};
    await save(current);
    await chrome.alarms.clear(CHECK);
  }
  if (RUNNER) { await save(current); current = await state(); }
  if (!(await chrome.alarms.get(CHECK))) await chrome.alarms.create(CHECK, RUNNER && current.retryAt ?
    {when: Math.max(Date.now() + 1000, current.retryAt), periodInMinutes: RUNNER ? 0.5 : current.interval / 60} :
    {delayInMinutes: 1, periodInMinutes: RUNNER ? 0.5 : current.interval / 60});
  if (busy(current) && !(await chrome.alarms.get(TIMEOUT))) await chrome.alarms.create(TIMEOUT, {when: Math.max(Date.now() + 1000, busy(current) + FLOW_TIMEOUT)});
  if (RUNNER && busy(current) && !(await chrome.alarms.get(PAGE_TIMEOUT))) await armPageTimeout();
}).catch(() => pause("Monitoring paused: browser state could not be restored."));
