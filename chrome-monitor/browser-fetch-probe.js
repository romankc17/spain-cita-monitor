// Appended only to a temporary diagnostic worker, never the normal extension.
const browserFetchTabs = new Set();

async function browserFetchInPage(province) {
  const started = performance.now();
  let attempted = false;
  let fieldCount = 0;
  const failure = error => ({province, error, availabilityRequestAttempted: attempted});
  try {
    const route = {Madrid: "m", Barcelona: "b"}[province];
    const current = new URL(location.href);
    if (!route || window.top !== window || current.origin !== "https://icp.administracionelectronica.gob.es" ||
        !new RegExp(`^/icpplustie${route}/acValidarEntrada(?:;jsessionid=[A-Za-z0-9._-]+)?$`).test(current.pathname) ||
        current.search || current.hash) return failure("unexpected_menu");
    const button = document.querySelector("#btnEnviar");
    const form = button?.closest("form");
    const label = (button?.value || button?.textContent || "").trim().toUpperCase();
    if (!button || button.disabled || !button.getClientRects().length || label !== "SOLICITAR CITA" ||
        !form || form.method.toLowerCase() !== "post" ||
        form.enctype.toLowerCase() !== "application/x-www-form-urlencoded") return failure("invalid_form");
    const fields = [...new FormData(form).entries()];
    if (fields.some(([name, value]) => typeof name !== "string" || typeof value !== "string")) return failure("file_field");
    fieldCount = fields.length;
    const body = new URLSearchParams(fields).toString();
    const encodedBody = new TextEncoder().encode(body);
    if (!fieldCount || fieldCount > 512 || encodedBody.length > 1048576) return failure("invalid_form");
    const formFingerprint = Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256", encodedBody)),
      byte => byte.toString(16).padStart(2, "0")).join("");
    const url = new URL("acCitar", current).href;
    attempted = true;
    const response = await fetch(url, {method: "POST", body,
      headers: {"Content-Type": "application/x-www-form-urlencoded"}, credentials: "same-origin",
      redirect: "error", signal: AbortSignal.timeout(45000)});
    if (response.url !== url || response.redirected) return failure("invalid_response");
    const maximum = 2 * 1024 * 1024;
    const declared = response.headers.get("Content-Length");
    if (declared && /^\d+$/.test(declared) && Number(declared) > maximum) {
      await response.body?.cancel();
      return failure("response_too_large");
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
    const bytes = new Uint8Array(total);
    let offset = 0;
    for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.length; }
    const html = new TextDecoder().decode(bytes);
    if (new TextEncoder().encode(html).length > maximum) return failure("response_too_large");
    const responseHeaders = {};
    for (const name of ["Date", "Age", "Cache-Control", "X-Cache", "X-Cache-Status", "CF-Cache-Status"]) {
      const value = response.headers.get(name);
      if (value && value.length <= 1024) responseHeaders[name] = value;
    }
    return {province, url: response.url, status: response.status,
      contentType: response.headers.get("Content-Type") || "", body: html, fieldCount,
      elapsedMs: performance.now() - started, availabilityRequestAttempted: true, responseHeaders, formFingerprint};
  } catch {
    return failure("fetch_failed");
  }
}

async function browserFetchCheck(tab, current) {
  if (browserFetchTabs.has(tab.id)) throw new Error("Browser fetch diagnostic already started");
  browserFetchTabs.add(tab.id);
  const target = {tabId: tab.id};
  const headers = {"X-ICP-Extension": chrome.runtime.id};
  const health = await fetch(`${BRIDGE}/health`, {headers, signal: AbortSignal.timeout(3000)});
  if (!health.ok) throw new Error("Diagnostic bridge unavailable");
  const {token} = await health.json();
  const send = async (path, payload) => {
    const reply = await fetch(`${BRIDGE}/${path}`, {method: "POST",
      headers: {...headers, "Content-Type": "application/json", Authorization: `Bearer ${token}`},
      body: JSON.stringify(payload), signal: AbortSignal.timeout(10000)});
    if (!reply.ok) throw new Error("Diagnostic result rejected");
    return reply.json();
  };
  let attached = false;
  let pageAttempted = false;
  let firstFormFingerprint;
  try {
    await chrome.alarms.clearAll();
    await chrome.debugger.attach(target, "1.3");
    attached = true;
    for (let attempt = 0; attempt < 2; attempt++) {
      pageAttempted = true;
      const evaluated = await chrome.debugger.sendCommand(target, "Runtime.evaluate", {
        expression: `(${browserFetchInPage.toString()})(${JSON.stringify(current.province)})`,
        awaitPromise: true, returnByValue: true, timeout: 50000});
      if (evaluated.exceptionDetails || !evaluated.result?.value) throw new Error("Page fetch failed");
      const payload = evaluated.result.value;
      const formFingerprint = payload.formFingerprint;
      delete payload.formFingerprint;
      if (typeof formFingerprint === "string" && /^[a-f0-9]{64}$/.test(formFingerprint)) {
        if (attempt === 0) firstFormFingerprint = formFingerprint;
        else if (firstFormFingerprint) payload.formValuesSameAsFirst = formFingerprint === firstFormFingerprint;
      }
      if (!payload.error) {
        try {
          const {cookies} = await chrome.debugger.sendCommand(target, "Network.getCookies", {urls: [payload.url]});
          payload.cookies = cookies.map(cookie => ({...cookie, hostOnly: !cookie.domain.startsWith("."),
            expirationDate: cookie.expires >= 0 ? cookie.expires : undefined}));
        } catch { payload.cookies = []; payload.cookiesUnavailable = true; }
      }
      const result = await send("browser-fetch-probe", payload);
      if (attempt !== 0 || ![3000, 300000].includes(result.repeatAfterMs)) break;
      await new Promise(resolve => setTimeout(resolve, result.repeatAfterMs));
      const permission = await send("browser-fetch-repeat", {province: current.province});
      if (!permission.granted) break;
    }
  } catch {
    await send("browser-fetch-probe", {province: current.province, error: "debugger_failed",
      availabilityRequestAttempted: pageAttempted}).catch(() => {});
  } finally {
    if (attached) await chrome.debugger.detach(target).catch(() => {});
  }
  return {submitted: true};
}
