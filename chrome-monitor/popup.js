const status = document.querySelector("#status");
document.querySelector("#version").textContent = `Installed version: ${chrome.runtime.getManifest().version}`;
let notice = "";
async function send(message) {
  const result = await chrome.runtime.sendMessage(message);
  if (result.error) throw new Error(result.error);
  return result;
}
async function render() {
  try {
    const state = await send({type: "state"});
    document.querySelector("#province").textContent = state.province;
    if (state.runner) {
      const interval = document.querySelector("#interval");
      interval.replaceChildren(new Option(`${state.interval / 60} minutes`, String(state.interval)));
      interval.disabled = true;
      document.querySelector("#connection").textContent = `Uses this browser's configured proxy. Retry interval: ${state.interval / 60} minutes; failures back off automatically. Keep the runner and Chrome open.`;
    }
    status.textContent = state.emailError || notice || state.message || "Open an official ICP form tab, then start.";
    document.querySelector("#last").textContent = state.lastCheck ? `${state.checks} completed checks · Last: ${new Date(state.lastCheck).toLocaleTimeString()}` : "No completed check yet.";
    document.querySelector("#start").disabled = !!state.running;
    document.querySelector("#stop").disabled = !state.running;
  } catch (error) { status.textContent = error.message; }
}
for (const type of ["start", "stop", "test"]) {
  document.querySelector(`#${type}`).addEventListener("click", async () => {
    notice = type === "test" ? "Sending test alerts…" : "";
    status.textContent = notice;
    try {
      const result = await send({type, interval: Number(document.querySelector("#interval").value)});
      await render();
      if (type === "test") { notice = result.message; status.textContent = notice; }
    } catch (error) { notice = error.message; status.textContent = notice; }
  });
}
render();
setInterval(render, 2000);
