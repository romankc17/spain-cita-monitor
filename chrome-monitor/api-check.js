// One authorized availability request, with a local native handoff when interaction is required.
const directAvailabilityTabs = new Set();
const PYTHON_API = typeof ICP_RUNNER !== "undefined" && ICP_RUNNER?.directApi && ICP_RUNNER?.pythonApi;

async function directAvailabilityInPage(province) {
  let attempted = false;
  const failure = error => ({error, availabilityRequestAttempted: attempted});
  const started = performance.now();
  try {
    const route = {Madrid: "m", Barcelona: "b"}[province];
    const current = new URL(location.href);
    if (!route || window.top !== window || current.origin !== "https://icp.administracionelectronica.gob.es" ||
        !new RegExp(`^/icpplustie${route}/acValidarEntrada(?:;jsessionid=[A-Za-z0-9._-]+)?$`).test(current.pathname) ||
        current.search || current.hash) return failure("unexpected_menu");
    const button = document.querySelector("#btnEnviar"), form = button?.closest("form");
    if (!button || button.disabled || !button.getClientRects().length ||
        (button.value || button.textContent || "").trim().toUpperCase() !== "SOLICITAR CITA" ||
        !form || form.method.toLowerCase() !== "post" ||
        form.enctype.toLowerCase() !== "application/x-www-form-urlencoded") return failure("invalid_form");
    const fields = [...new FormData(form).entries()];
    if (!fields.length || fields.length > 512 || fields.some(([name, value]) =>
      typeof name !== "string" || typeof value !== "string")) return failure("invalid_form");
    const body = new URLSearchParams(fields).toString();
    if (new TextEncoder().encode(body).length > 1048576) return failure("invalid_form");
    const url = new URL("acCitar", current).href;
    attempted = true;
    const response = await fetch(url, {method: "POST", body,
      headers: {"Content-Type": "application/x-www-form-urlencoded"}, credentials: "same-origin",
      redirect: "error", signal: AbortSignal.timeout(45000)});
    if (response.url !== url || response.redirected) return failure("invalid_response");
    const maximum = 2 * 1024 * 1024;
    const declared = response.headers.get("Content-Length");
    if (declared && /^\d+$/.test(declared) && Number(declared) > maximum) {
      await response.body?.cancel(); return failure("response_too_large");
    }
    const reader = response.body?.getReader();
    if (!reader) return failure("invalid_response");
    const chunks = [];
    let total = 0;
    while (true) {
      const part = await reader.read();
      if (part.done) break;
      total += part.value.length;
      if (total > maximum) { await reader.cancel(); return failure("response_too_large"); }
      chunks.push(part.value);
    }
    // Preserve decoded bytes exactly; do not round-trip HTML through UTF-8.
    let binary = "";
    for (const chunk of chunks) {
      for (let offset = 0; offset < chunk.length; offset += 16384) {
        binary += String.fromCharCode(...chunk.subarray(offset, offset + 16384));
      }
    }
    const stripped = new Set(["content-encoding", "content-length", "transfer-encoding", "connection",
      "proxy-connection", "proxy-authenticate", "proxy-authorization", "keep-alive", "te", "trailer", "upgrade", "set-cookie", "set-cookie2"]);
    for (const name of (response.headers.get("Connection") || "").split(",")) stripped.add(name.trim().toLowerCase());
    const responseHeaders = [];
    for (const [name, value] of response.headers.entries()) {
      if (!stripped.has(name.toLowerCase()) && name.length <= 256 && value.length <= 65536 &&
          !/[\r\n]/.test(name + value)) responseHeaders.push({name, value});
    }
    return {province, url, status: response.status, contentType: response.headers.get("Content-Type") || "",
      bodyBase64: btoa(binary), elapsedMs: performance.now() - started, fieldCount: fields.length, responseHeaders};
  } catch { return failure("fetch_failed"); }
}

async function submitDirectAvailability(tab, current) {
  if (!Number.isInteger(tab?.id) || !current?.menuDocumentId || !["Madrid", "Barcelona"].includes(current.province) ||
      directAvailabilityTabs.has(tab.id)) {
    throw Object.assign(new Error("Direct availability check is not authorized for this document."),
      {failureCategory: "local_setup"});
  }
  directAvailabilityTabs.add(tab.id);
  const target = {tabId: tab.id}, deadline = Date.now() + 57000;
  let attached = false, attachStarted = false, intentionalDetach = false;
  let tabClosed = false, preserveGuard = false;
  let possibleSlots = false, outcome, supportId, failure, accepted = false, fulfilled = false, committed = false, transportFailed = false;
  let failureCategory = "local_setup";
  let onEvent, onDetach, resolveHandoff, rejectHandoff;
  const pending = new Set();
  const handoff = new Promise((resolve, reject) => { resolveHandoff = resolve; rejectHandoff = reject; });
  handoff.catch(() => {});
  const bounded = (promise, limit = 2500, cleanup = false) => new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error("Direct availability operation timed out.")),
      cleanup ? limit : Math.max(1, Math.min(limit, deadline - Date.now())));
    Promise.resolve(promise).then(value => { clearTimeout(timer); resolve(value); },
      () => { clearTimeout(timer); reject(new Error("Direct availability operation failed.")); });
  });
  const command = (method, params = {}, limit) => bounded(chrome.debugger.sendCommand(target, method, params), limit);
  const fail = () => {
    failure = true;
    rejectHandoff(new Error("Direct availability result could not be displayed safely."));
  };
  const failRequest = async requestId => {
    await command("Fetch.failRequest", {requestId, errorReason: "Aborted"});
    pending.delete(requestId);
  };
  const finish = () => { if (fulfilled && committed && !failure) resolveHandoff(); };
  try {
    attachStarted = true;
    await bounded(chrome.debugger.attach(target, "1.3"));
    attached = true;
    onDetach = (source, reason) => {
      if (source.tabId !== tab.id || intentionalDetach) return;
      attached = false;
      if (!failure && failureCategory === "remote_request") failureCategory = "local_result";
      if (reason === "target_closed") tabClosed = true;
      fail();
      if (!tabClosed) chrome.tabs.remove(tab.id).then(() => { tabClosed = true; }, () => {});
      if (tabClosed && preserveGuard) {
        if (onEvent) chrome.debugger.onEvent.removeListener(onEvent);
        chrome.debugger.onDetach.removeListener(onDetach);
        directAvailabilityTabs.delete(tab.id);
      }
    };
    chrome.debugger.onDetach.addListener(onDetach);
    const headers = {"X-ICP-Extension": chrome.runtime.id};
    const health = await bounded(fetch(`${BRIDGE}/health`, {headers, signal: AbortSignal.timeout(2500)}));
    if (!health.ok) throw new Error("Scheduling bridge unavailable.");
    const {token} = await bounded(health.json());
    if (typeof token !== "string" || !token) throw new Error("Scheduling bridge unavailable.");
    const send = async (path, payload) => {
      const limit = path === "api-native" ? 50000 : 3000;
      const response = await bounded(fetch(`${BRIDGE}/${path}`, {method: "POST",
        headers: {...headers, "Content-Type": "application/json", Authorization: `Bearer ${token}`},
        body: JSON.stringify(payload), signal: AbortSignal.timeout(limit)}), limit);
      if (!response.ok) throw new Error("Availability bridge rejected the operation.");
      return bounded(response.json(), limit);
    };
    const grant = await send("api-attempt", {province: current.province});
    if (grant.granted !== true || failure) throw new Error("Availability attempt was not granted.");
    failureCategory = "remote_request";
    const expectedUrl = `https://icp.administracionelectronica.gob.es/icpplustie${current.province === "Madrid" ? "m" : "b"}/acCitar`;
    if (PYTHON_API) {
      let nativeNegative = false;
      const frame = await command("Page.getFrameTree");
      const frameId = frame.frameTree?.frame?.id;
      if (typeof frameId !== "string" || !frameId) throw new Error("Availability page changed.");
      onEvent = (source, method, params) => {
        if (source.tabId !== tab.id || source.sessionId) return;
        if (method === "Page.frameNavigated" && !nativeNegative && params.frame?.id === frameId) {
          if (!accepted || params.frame.url !== expectedUrl) fail();
          else { committed = true; finish(); }
          return;
        }
        if (method !== "Fetch.requestPaused") return;
        const requestId = params.requestId;
        pending.add(requestId);
        const valid = !failure && !accepted && params.frameId === frameId && params.resourceType === "Document" &&
          params.request?.method === "POST" && params.request.url === expectedUrl;
        if (!valid) {
          fail();
          failRequest(requestId).catch(fail);
          return;
        }
        accepted = true;
        (async () => {
          const cookies = await chrome.cookies.getAll({url: expectedUrl});
          const captured = await send("api-native", {province: current.province, request: params.request, cookies});
          if (!captured || typeof captured.possibleSlots !== "boolean" ||
              !["no_slots", "clave_only", "possible_slots", "attention", "blocked", "http_error", "redirect"].includes(captured.outcome)) {
            throw new Error("Invalid Python availability acknowledgement.");
          }
          outcome = captured.outcome;
          supportId = captured.supportId;
          possibleSlots = captured.possibleSlots;
          if (captured.transportError) {
            transportFailed = true;
            throw new Error("Python availability transport failed.");
          }
          if (possibleSlots !== (outcome === "possible_slots")) {
            throw new Error("Python availability acknowledgement was invalid.");
          }
          if (outcome === "no_slots" || outcome === "clave_only") {
            nativeNegative = true;
            await failRequest(requestId);
            resolveHandoff();
            return;
          }
          if (outcome !== "possible_slots" && !(outcome === "attention" && captured.needsRender === true)) {
            throw new Error("Availability response requires attention.");
          }
          const nativeResponse = captured.response;
          if (!nativeResponse || nativeResponse.url !== expectedUrl || nativeResponse.status !== 200 ||
              !["text/html", "application/xhtml+xml"].includes(nativeResponse.contentType?.split(";", 1)[0].trim().toLowerCase()) ||
              typeof nativeResponse.bodyBase64 !== "string" || !nativeResponse.bodyBase64.length ||
              !Array.isArray(nativeResponse.responseHeaders) || nativeResponse.responseHeaders.length > 128) {
            throw new Error("Python availability response was invalid.");
          }
          const stripped = /^(?:content-encoding|content-length|transfer-encoding|connection|proxy-connection|proxy-authenticate|proxy-authorization|keep-alive|te|trailer|upgrade|set-cookie2)$/i;
          if (nativeResponse.responseHeaders.some(header => typeof header?.name !== "string" || typeof header.value !== "string" ||
              !/^[!#$%&'*+.^_`|~0-9A-Za-z-]+$/.test(header.name) || /[\r\n]/.test(header.value) ||
              header.name.length > 256 || header.value.length > 65536 || stripped.test(header.name))) {
            throw new Error("Python availability response headers were invalid.");
          }
          failureCategory = "local_display";
          await command("Fetch.fulfillRequest", {requestId, responseCode: nativeResponse.status,
            responseHeaders: nativeResponse.responseHeaders, body: nativeResponse.bodyBase64});
          pending.delete(requestId);
          fulfilled = true;
          finish();
        })().catch(() => { failRequest(requestId).catch(fail); fail(); });
      };
      chrome.debugger.onEvent.addListener(onEvent);
      await command("Page.enable");
      await command("Fetch.enable", {patterns: [
        {resourceType: "Document", requestStage: "Request"},
        {urlPattern: expectedUrl, requestStage: "Request"},
      ]});
      const submission = await bounded(chrome.tabs.sendMessage(tab.id,
        {type: "submit-parked-menu"}, {documentId: current.menuDocumentId}));
      if (submission?.submitted !== true) throw new Error("Availability request could not be captured.");
      await bounded(handoff, 50000);
      if (failure || pending.size) throw new Error("Availability navigation did not finish safely.");
      await command("Fetch.disable");
      intentionalDetach = true;
      await bounded(chrome.debugger.detach(target), 2500, true);
      attached = false;
      return {submitted: true, outcome};
    }
    const evaluated = await command("Runtime.evaluate", {
      expression: `(${directAvailabilityInPage.toString()})(${JSON.stringify(current.province)})`,
      awaitPromise: true, returnByValue: true, timeout: 46000}, 47000);
    const captured = evaluated.result?.value;
    if (captured?.error && captured.availabilityRequestAttempted === false) failureCategory = "local_setup";
    if (evaluated.exceptionDetails || !captured || captured.error || failure) throw new Error("Availability fetch failed.");
    if (captured.province !== current.province || captured.url !== expectedUrl ||
        !Number.isInteger(captured.status) || captured.status < 200 || captured.status > 599 ||
        typeof captured.bodyBase64 !== "string" || captured.bodyBase64.length > 2796204 ||
        captured.bodyBase64.length % 4 || !/^[A-Za-z0-9+/]*={0,2}$/.test(captured.bodyBase64) ||
        captured.bodyBase64.length / 4 * 3 - (captured.bodyBase64.endsWith("==") ? 2 : captured.bodyBase64.endsWith("=") ? 1 : 0) > 2097152 ||
        typeof captured.contentType !== "string" || captured.contentType.length > 256 ||
        !Number.isFinite(captured.elapsedMs) || captured.elapsedMs < 0 || captured.elapsedMs > 60000 ||
        !Number.isInteger(captured.fieldCount) || captured.fieldCount < 1 || captured.fieldCount > 512 ||
        !Array.isArray(captured.responseHeaders) || captured.responseHeaders.length > 128) {
      throw new Error("Availability response was invalid.");
    }
    const responseHeaders = captured.responseHeaders;
    const stripped = /^(?:content-encoding|content-length|transfer-encoding|connection|proxy-connection|proxy-authenticate|proxy-authorization|keep-alive|te|trailer|upgrade|set-cookie2?)$/i;
    if (responseHeaders.some(header => typeof header?.name !== "string" || typeof header.value !== "string" ||
        !/^[!#$%&'*+.^_`|~0-9A-Za-z-]+$/.test(header.name) || /[\r\n]/.test(header.value) ||
        header.name.length > 256 || header.value.length > 65536 || stripped.test(header.name))) {
      throw new Error("Availability response headers were invalid.");
    }
    const {province, url, status, contentType, bodyBase64, elapsedMs, fieldCount} = captured;
    let result;
    failureCategory = "local_result";
    try {
      result = await send("api-result", {province, url, status, contentType, bodyBase64, elapsedMs, fieldCount});
      if (!result || typeof result.possibleSlots !== "boolean") throw new Error("Invalid availability acknowledgement.");
    } catch {
      // This is only a local status read; never repeat the official request.
      result = null;
      try {
        const saved = await send("api-state", {province});
        if (saved?.possibleSlots === true) { possibleSlots = true; outcome = "possible_slots"; }
        if ((["no_slots", "clave_only", "possible_slots"].includes(saved?.outcome) ||
            (saved?.outcome === "attention" && saved.needsRender === true)) &&
            typeof saved.possibleSlots === "boolean" && saved.possibleSlots === (saved.outcome === "possible_slots")) {
          result = saved;
        }
      } catch { /* The server's durable possible-slot guard still protects the pool. */ }
      if (!result) throw new Error("Availability result acknowledgement failed.");
    }
    possibleSlots = result.possibleSlots === true;
    outcome = ["no_slots", "clave_only", "possible_slots", "attention", "blocked", "http_error", "redirect"].includes(result.outcome)
      ? result.outcome : "attention";
    supportId = outcome === "blocked" ? result.supportId : undefined;
    if (failure) throw new Error("Availability result could not be received safely.");
    failureCategory = "remote_request";
    const needsRender = result.outcome === "attention" && result.needsRender === true;
    if (status !== 200 || !["text/html", "application/xhtml+xml"].includes(contentType.split(";", 1)[0].trim().toLowerCase()) ||
        (!needsRender && !["no_slots", "clave_only", "possible_slots"].includes(result.outcome)) ||
        typeof result.possibleSlots !== "boolean" || possibleSlots !== (result.outcome === "possible_slots") || failure) {
      throw new Error("Availability response requires attention.");
    }
    if (outcome === "no_slots" || outcome === "clave_only") {
      intentionalDetach = true;
      await bounded(chrome.debugger.detach(target), 2500, true);
      attached = false;
      return {submitted: true, outcome};
    }
    failureCategory = "local_display";
    const {frameTree} = await command("Page.getFrameTree");
    const frameId = frameTree?.frame?.id;
    if (typeof frameId !== "string" || !frameId) throw new Error("Availability page changed.");
    onEvent = (source, method, params) => {
      if (source.tabId !== tab.id || source.sessionId) return;
      if (method === "Page.frameNavigated" && params.frame?.id === frameId) {
        if (!accepted || params.frame.url !== expectedUrl) fail();
        else { committed = true; finish(); }
      }
      if (method !== "Fetch.requestPaused") return;
      const requestId = params.requestId;
      pending.add(requestId);
      const valid = !failure && !accepted && params.frameId === frameId && params.resourceType === "Document" &&
        params.request?.method === "POST" && params.request.url === expectedUrl;
      if (!valid) {
        fail();
        failRequest(requestId).catch(fail);
        return;
      }
      accepted = true;
      command("Fetch.fulfillRequest", {requestId, responseCode: status, responseHeaders, body: bodyBase64})
        .then(() => { pending.delete(requestId); fulfilled = true; finish(); }, fail);
    };
    chrome.debugger.onEvent.addListener(onEvent);
    await command("Page.enable");
    // Install the guard before the native click; no paused request is continued.
    await command("Fetch.enable", {patterns: [
      {resourceType: "Document", requestStage: "Request"},
      {urlPattern: expectedUrl, requestStage: "Request"},
    ]});
    if (failure) throw new Error("Availability result could not be displayed.");
    const submission = await bounded(chrome.tabs.sendMessage(tab.id,
      {type: "submit-parked-menu"}, {documentId: current.menuDocumentId}));
    if (submission?.submitted !== true) throw new Error("Availability result could not be displayed.");
    await bounded(handoff, 5000);
    if (failure || pending.size) throw new Error("Availability navigation did not finish safely.");
    await command("Fetch.disable");
    if (failure || pending.size) throw new Error("Availability navigation did not finish safely.");
    // A completed check must not leave a debugger session that blocks the next one.
    intentionalDetach = true;
    await bounded(chrome.debugger.detach(target), 2500, true);
    attached = false;
    return {submitted: true};
  } catch {
    failure = true;
    intentionalDetach = false;
    // Closing before detach prevents a paused or ambiguous native POST escaping.
    await Promise.allSettled([...pending].map(failRequest));
    // Rejections and completed transport failures keep the tab alive long
    // enough for the extension to report them without waiting for the watchdog.
    if (attachStarted && !tabClosed && outcome !== "blocked" && !transportFailed) {
      try {
        await bounded(chrome.tabs.remove(tab.id), 2500, true);
        tabClosed = true;
        attached = false;
      }
      catch {
        // Retain ownership and any interception if closure cannot be confirmed.
        preserveGuard = attached && !tabClosed;
      }
    }
    const error = new Error("Direct availability check could not finish safely.");
    error.failureCategory = failureCategory;
    if (possibleSlots) error.possibleSlots = true;
    if (outcome) error.outcome = outcome;
    if (supportId) error.supportId = supportId;
    throw error;
  } finally {
    if (attached && !preserveGuard) {
      intentionalDetach = true;
      await bounded(chrome.debugger.detach(target), 2500, true).catch(() => {});
    }
    if (!preserveGuard) {
      if (onEvent) chrome.debugger.onEvent.removeListener(onEvent);
      if (onDetach) chrome.debugger.onDetach.removeListener(onDetach);
      directAvailabilityTabs.delete(tab.id);
    }
  }
}
