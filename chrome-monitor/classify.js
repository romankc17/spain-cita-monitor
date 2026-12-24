(function (scope) {
  function availabilityPath(url) {
    try {
      const parsed = new URL(url);
      return parsed.origin === "https://icp.administracionelectronica.gob.es" &&
        /^\/icpplustie[bm]\/acCitar$/.test(parsed.pathname.split(";")[0]);
    } catch { return false; }
  }

  function classify(snapshot) {
    const text = snapshot.text.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toUpperCase();
    if (/REQUEST REJECTED|REQUESTED URL WAS REJECTED|INTRUSION PREVENTION|ACCESS DENIED|ACCESO DENEGADO/.test(text) ||
        (text.includes("PLEASE ENABLE JAVASCRIPT") && text.includes("YOUR SUPPORT ID IS"))) return "blocked";
    if (!availabilityPath(snapshot.url) || snapshot.identityForm || snapshot.procedureForm) return "attention";
    if (/SESION (?:HA )?(?:CADUCADO|CADUCADA|EXPIRADO|EXPIRADA)|SE HA PRODUCIDO UN ERROR|MANTENIMIENTO|MAINTENANCE|INTERNAL SERVER ERROR|SERVICE UNAVAILABLE/.test(text)) {
      return "attention";
    }
    if (snapshot.bookingControls) return "possible_slots";
    const noSlots = /NO HAY CITAS DISPONIBLES|NO APPOINTMENTS (?:ARE )?AVAILABLE/.test(text);
    if (noSlots) return /SIN CL@VE|WITHOUT (?:A )?CL@VE/.test(text) ? "clave_only" : "no_slots";
    return "attention";
  }

  function flowPhase(url, province) {
    try {
      const parsed = new URL(url);
      if (parsed.origin !== "https://icp.administracionelectronica.gob.es") return null;
      const path = parsed.pathname.split(";")[0];
      if (path === "/icpplus/index.html") return "province";
      const match = path.match(/^\/icpplustie([bm])\/(\w+)$/);
      if (!match || (province && match[1] !== (province === "Madrid" ? "m" : "b"))) return null;
      if (match[2] === "citar") return parsed.searchParams.get("p") === (match[1] === "m" ? "28" : "8") ? "procedure" : null;
      return {acInfo: "information", acEntrada: "identity", acValidarEntrada: "menu", acCitar: "result"}[match[2]] || null;
    } catch { return null; }
  }
  scope.IcpMonitor = {availabilityPath, classify, flowPhase};
  if (typeof module !== "undefined") module.exports = scope.IcpMonitor;
})(globalThis);
