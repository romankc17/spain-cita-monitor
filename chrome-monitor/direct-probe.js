// Loaded only into a temporary diagnostic bundle, never the normal monitor.
async function captureDirectRequest(tab, current) {
  const target = {tabId: tab.id};
  const headers = {"X-ICP-Extension": chrome.runtime.id};
  const health = await fetch(`${BRIDGE}/health`, {headers, signal: AbortSignal.timeout(3000)});
  if (!health.ok) throw new Error("Probe bridge unavailable");
  const {token} = await health.json();
  const sendCapture = async payload => {
    const response = await fetch(`${BRIDGE}/direct-probe`, {method: "POST",
      headers: {...headers, "Content-Type": "application/json", Authorization: `Bearer ${token}`},
      body: JSON.stringify(payload), signal: AbortSignal.timeout(5000)});
    if (!response.ok) throw new Error("Probe capture failed");
  };
  let captured = false;
  chrome.debugger.onEvent.addListener((source, method, params) => {
    if (source.tabId !== tab.id || method !== "Fetch.requestPaused") return;
    (async () => {
      const request = params.request;
      if (captured || request.method !== "POST" || flowPhase(request.url) !== "result") {
        await chrome.debugger.sendCommand(target, "Fetch.failRequest", {
          requestId: params.requestId, errorReason: "BlockedByClient"});
        return;
      }
      captured = true;
      const cookies = await chrome.cookies.getAll({url: request.url});
      await sendCapture({request, cookies, province: current.province});
      // Do not continue or detach: Python closes Chrome before sending the POST.
    })().catch(async () => {
      try { await sendCapture({error: "capture_failed"}); }
      catch { console.error("Direct-request diagnostic capture failed."); }
    });
  });
  await chrome.debugger.attach(target, "1.3");
  await chrome.debugger.sendCommand(target, "Fetch.enable", {
    patterns: [{urlPattern: "*", requestStage: "Request"}]});
  await chrome.alarms.clearAll();
  return chrome.tabs.sendMessage(tab.id, {type: "submit-parked-menu"}, {documentId: current.menuDocumentId});
}
