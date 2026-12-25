// Applicant details and page contents are never sent back; only fixed categories and ICP's numeric support ID leave the page.
let reported = false;
let menuParked = false;
const phase = IcpMonitor.flowPhase(location.href);
const startedAt = Date.now();
const documentToken = globalThis.crypto?.randomUUID?.() || `${startedAt}-${Math.random()}`;
chrome.runtime.onMessage?.addListener((message, sender, respond) => {
  if (sender.id === chrome.runtime.id && message.type === "current-document") respond({documentToken});
});
const PROCEDURES = 'select[id^="tramiteGrupo"]';
const controls = {province: "#form", procedure: PROCEDURES,
  information: "#btnEntrar", identity: "#txtIdCitado", menu: "#btnEnviar"};
if (phase === "menu") {
  const reportCache = type => {
    chrome.runtime.sendMessage({type}).catch(() => {});
  };
  const ready = () => {
    const button = document.querySelector(controls.menu);
    return !!button && !button.disabled && button.getClientRects().length > 0;
  };
  addEventListener("pagehide", event => {
    if (event.persisted) reportCache("menu-cache");
  });
  addEventListener("pageshow", event => {
    // The worker can park a fresh menu before the initial page show event.
    if (!event.persisted) return;
    menuParked = true;
    if (ready()) reportCache("menu-restored");
  });
  chrome.runtime.onMessage.addListener((message, sender, respond) => {
    if (sender.id !== chrome.runtime.id) return;
    if (message.type === "parked-menu-ready") respond({ready: menuParked && ready()});
    if (message.type === "submit-parked-menu") {
      const canSubmit = menuParked && ready();
      respond({submitted: canSubmit});
      if (canSubmit) {
        menuParked = false;
        document.querySelector(controls.menu).click();
      }
    }
  });
}
function normalizedPage(text) {
  return `${document.title || ''} ${text}`.normalize('NFD').replace(/[\u0300-\u036f]/g, '').toUpperCase();
}
function formFailure(text) {
  const normalized = normalizedPage(text);
  if (/REQUEST REJECTED|REQUESTED URL WAS REJECTED|ACCESS DENIED|ACCESO DENEGADO/.test(normalized)) return 'access_denied';
  if (/ENABLE JAVASCRIPT|ACTIV[AE]R? JAVASCRIPT/.test(normalized)) return 'javascript_required';
  if (/SESSION (?:HAS )?EXPIRED|SESION (?:HA )?(?:CADUCADO|EXPIRADO)/.test(normalized)) return 'session_expired';
  if (/MANTENIMIENTO|MAINTENANCE/.test(normalized)) return 'maintenance';
  if (/SE HA PRODUCIDO UN ERROR|ERROR INTERNO|INTERNAL SERVER ERROR|SERVICE UNAVAILABLE/.test(normalized)) return 'site_error';
  return text.trim() ? 'missing_control' : 'empty_document';
}
function supportId(text) {
  const match = /YOUR SUPPORT ID IS[:\s<]*((?=[0-9A-Z-]*[0-9])[0-9A-Z-]{1,64})(?![0-9A-Z-])/.exec(normalizedPage(text));
  return match ? match[1] : null;
}
function choose(selector, matches) {
  const selects = [...document.querySelectorAll(selector)];
  if (!selects.length) throw new Error("missing_control");
  const options = selects.flatMap(select => [...select.options].filter(matches).map(option => ({select, option})));
  if (!options.length) throw new Error("missing_option");
  if (options.length !== 1) throw new Error("ambiguous_option");
  const {select, option} = options[0];
  select.value = option.value;
  select.dispatchEvent(new Event("change", {bubbles: true}));
}
function fill(selector, value) {
  const field = document.querySelector(selector);
  if (!field) throw new Error("missing_control");
  field.value = value;
  field.dispatchEvent(new Event("input", {bubbles: true}));
  field.dispatchEvent(new Event("change", {bubbles: true}));
}
function verifyOffice() {
  const office = document.querySelector("#sede");
  if (!office || office.disabled) throw new Error("missing_control");
  if (office.selectedOptions[0]?.textContent.trim() !== "Cualquier oficina") throw new Error("unexpected_office");
}
function unavailableByMarkup(element) {
  for (let current = element; current; current = current.parentElement) {
    const style = current.getAttribute?.("style") || current.style?.cssText || "";
    const computed = globalThis.getComputedStyle?.(current);
    if (current.disabled || current.hidden || current.getAttribute?.("aria-hidden")?.toLowerCase() === "true" ||
        /(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*(?:hidden|collapse))\b/i.test(style) ||
        computed?.display === "none" || ["hidden", "collapse"].includes(computed?.visibility)) return true;
  }
  return false;
}
function appointmentDate(label) {
  const match = /^(?:(\d{4})-(\d{2})-(\d{2})|(\d{1,2})\/(\d{1,2})\/(\d{4}))$/.exec(label);
  if (!match) return null;
  const [year, month, day] = (match[1] ? [match[1], match[2], match[3]] : [match[6], match[5], match[4]]).map(Number);
  const date = new Date(0);
  date.setUTCFullYear(year, month - 1, day);
  if (year < 1 || date.getUTCFullYear() !== year || date.getUTCMonth() !== month - 1 || date.getUTCDate() !== day) return null;
  return date.toISOString().slice(0, 10);
}
function offeredOptions(selector) {
  return [...document.querySelectorAll(`${selector}:not([disabled]) option[value]:not([disabled])`)].filter(option =>
    !unavailableByMarkup(option) && !["", "0", "-1"].includes(option.value.trim()) &&
    option.textContent.trim() && !/^(seleccion|select|elija|cualquier)/i.test(option.textContent.trim()));
}
function bookingEvidence() {
  const labels = selector => offeredOptions(selector).map(option => option.textContent.trim());
  const officeCount = Math.min(50, new Set(labels("#idSede").filter(label => /[A-Za-zÀ-ÿ]/.test(label))).size);
  const dates = [...new Set(labels("#txtFecha").map(appointmentDate).filter(Boolean))].sort().slice(0, 50);
  const times = [...new Set(labels("#txtHora").filter(label => /^(?:[01]?\d|2[0-3]):[0-5]\d$/.test(label))
    .map(label => label.padStart(5, "0")))].sort().slice(0, 50);
  return officeCount || dates.length || times.length ? {officeCount, dates, times} : null;
}
async function act(response) {
  if (phase === "menu" && response.park === true) { menuParked = true; return; }
  if (response.action !== phase) return;
  if (response.beforeMs) await new Promise(resolve => setTimeout(resolve, response.beforeMs));
  if (phase === "province") choose("#form", option => option.textContent.trim() === response.province);
  if (phase === "procedure") {
    verifyOffice();
    choose(PROCEDURES, option => /TOMA DE HUELLAS|FINGERPRINTING/i.test(option.textContent));
  }
  if (phase === "identity") {
    const nie = document.querySelector("#rdbTipoDocNie");
    if (!nie || nie.disabled || nie.type !== "radio") throw new Error("missing_control");
    if (!nie.checked) nie.click();
    if (!nie.checked) throw new Error("unexpected_document_type");
    fill("#txtIdCitado", response.applicant.nie);
    fill("#txtDesCitado", response.applicant.name);
    choose("#txtPaisNac", option => option.textContent.trim().toUpperCase() === response.applicant.nationality.toUpperCase());
    const year = document.querySelector("#txtAnnoNac");
    if (year && !year.disabled) {
      const birthYear = response.applicant.birth_year;
      if (!birthYear && (year.required || year.getAttribute("aria-required") === "true")) throw new Error("missing_birth_year");
      if (birthYear) {
        if (year.tagName === "SELECT") choose("#txtAnnoNac", option => option.value === birthYear);
        else fill("#txtAnnoNac", birthYear);
      }
    }
  }
  const button = {province: "#btnAceptar", procedure: "#btnAceptar", information: "#btnEntrar",
    identity: "#btnEnviar", menu: "#btnEnviar"}[phase];
  if (response.delayMs) await new Promise(resolve => setTimeout(resolve, response.delayMs));
  if (phase === "procedure") verifyOffice();
  if (phase === "identity" && !document.querySelector("#rdbTipoDocNie")?.checked) throw new Error("unexpected_document_type");
  if (button) {
    const control = document.querySelector(button);
    if (!control) throw new Error("missing_control");
    control.click();
  }
}
function resultStylesReady() {
  if (document.readyState === "loading" || document.readyState === "interactive") return false;
  return [...document.querySelectorAll('link[rel~="stylesheet" i][href]')].every(link =>
    link.sheet || link.disabled || link.relList.contains("alternate"));
}
async function inspect() {
  if (reported) return;
  const text = document.body?.innerText || "";
  const ready = phase === "result" ? resultStylesReady() : controls[phase] && document.querySelector(controls[phase]);
  const blocked = phase !== "result" && /REQUEST REJECTED|REQUESTED URL WAS REJECTED|INTRUSION PREVENTION/i.test(text);
  if (!blocked && !ready && Date.now() - startedAt < 20000) return;
  const evidence = phase === "result" && ready ? bookingEvidence() : null;
  const bookingStep = evidence && typeof IcpBooking !== "undefined" ? IcpBooking.stage() : null;
  const kind = blocked ? "blocked" : !ready ? "attention" : phase === "result" ? IcpMonitor.classify({url: location.href, text,
    identityForm: !!document.querySelector("#txtIdCitado"),
    procedureForm: !!document.querySelector(PROCEDURES),
    bookingControls: !!evidence,
  }) : "form";
  if (kind === "attention" && Date.now() - startedAt < 20000) return;
  const failureReason = kind === "attention" ? formFailure(text) : null;
  const identifier = kind === "blocked" || failureReason === "access_denied" ? supportId(text) : null;
  reported = true;
  try {
    const response = await chrome.runtime.sendMessage({type: "page", phase, kind, documentToken,
      ...(kind === "possible_slots" ? {bookingEvidence: evidence, bookingStep} : {}),
      ...(failureReason ? {reason: failureReason} : {}),
      ...(identifier ? {supportId: identifier} : {})});
    if (response?.error) throw new Error("Monitor step failed");
    if (response?.booking && bookingStep) {
      await IcpBooking.prepare(bookingStep, response.booking);
      return;
    }
    await act(response || {});
  } catch (error) {
    const reason = ["missing_control", "missing_option", "ambiguous_option", "unexpected_office",
      "unexpected_document_type", "missing_birth_year"].includes(error.message) ? error.message : "form_action_failed";
    try { await chrome.runtime.sendMessage({type: "page", phase, kind: "attention", reason, documentToken}); }
    catch { console.error("ICP monitor could not report a page failure. Reopen its popup."); }
  }
}
let inspectionQueued = false;
function queueInspect() {
  if (inspectionQueued || reported) return;
  inspectionQueued = true;
  Promise.resolve().then(() => { inspectionQueued = false; inspect(); });
}
if (typeof MutationObserver !== "undefined" && document.documentElement) {
  new MutationObserver(queueInspect).observe(document.documentElement, {childList: true, subtree: true,
    attributes: true, attributeFilter: ["disabled", "value", "class", "style", "hidden", "aria-hidden"]});
}
if (!phase && /\/(?:acVerFormulario|acOfertarCita)(?:;|$)/.test(location.pathname)) {
  reported = true;
  const continueBooking = async () => {
    const step = IcpBooking.stage();
    if (!step) return;
    const response = await chrome.runtime.sendMessage({type: "booking-step", step, documentToken});
    if (response?.booking) await IcpBooking.prepare(step, response.booking);
  };
  const run = () => continueBooking().catch(() => console.warn("Continue booking manually in the ICP tab."));
  if (document.readyState === "complete") run();
  else addEventListener("load", run, {once: true});
} else {
  setTimeout(inspect, phase === "result" ? 0 : 100);
}
if (phase === "result" && document.readyState !== "complete") {
  globalThis.addEventListener?.("load", queueInspect, {once: true});
}
setInterval(inspect, 2000);
