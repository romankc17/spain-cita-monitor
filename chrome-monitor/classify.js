(function (scope) {
  function availabilityPath(url) {
    try {
      const parsed = new URL(url);
      return parsed.origin === "https://icp.administracionelectronica.gob.es" &&
        /^\/icpplustie[bm]\/acCitarB?$/.test(parsed.pathname.split(";")[0]);
    } catch { return false; }
  }

  const NO_SLOTS = /\bNO (?:HAY|EXISTEN|QUEDAN) (?:CITAS|HUECOS) DISPONIBLES\b|\bNO APPOINTMENTS (?:ARE )?AVAILABLE\b/;
  function hasNoSlotsResult(text) {
    return NO_SLOTS.test(String(text || "").replace(/\s+/g, " "));
  }

  function forbiddenPage(title, body) {
    return /^(?:403\s+)?FORBIDDEN$/i.test(title.trim()) ||
      /^(?:403\s+)?FORBIDDEN(?:\s|$)/i.test(body.trim()) &&
        /YOU DON'T HAVE PERMISSION TO ACCESS THIS RESOURCE/i.test(body);
  }

  function classify(snapshot) {
    const text = snapshot.text.normalize("NFD").replace(/[\u0300-\u036f]/g, "").replace(/\s+/g, " ").toUpperCase();
    if (forbiddenPage(snapshot.title || "", text) ||
        /REQUEST REJECTED|REQUESTED URL WAS REJECTED|INTRUSION PREVENTION|ACCESS DENIED|ACCESO DENEGADO/.test(text) ||
        (text.includes("PLEASE ENABLE JAVASCRIPT") && text.includes("YOUR SUPPORT ID IS"))) return "blocked";
    if (!availabilityPath(snapshot.url) && snapshot.missingControls !== true) return "attention";
    if (snapshot.identityForm || snapshot.procedureForm) return "attention";
    if (/SESION (?:HA )?(?:CADUCADO|CADUCADA|EXPIRADO|EXPIRADA)|SE HA PRODUCIDO UN ERROR|MANTENIMIENTO|MAINTENANCE|INTERNAL SERVER ERROR|SERVICE UNAVAILABLE/.test(text)) {
      return "attention";
    }
    if (availabilityPath(snapshot.url) && snapshot.bookingControls) return "possible_slots";
    if (NO_SLOTS.test(text)) return /SIN CL@VE|WITHOUT (?:A )?CL@VE/.test(text) ? "clave_only" : "no_slots";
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
      return {acInfo: "information", acEntrada: "identity", acValidarEntrada: "menu",
        acCitar: "result", acCitarB: "result"}[match[2]] || null;
    } catch { return null; }
  }
  scope.IcpMonitor = {availabilityPath, classify, flowPhase, hasNoSlotsResult, forbiddenPage};
  if (typeof module !== "undefined") module.exports = scope.IcpMonitor;
})(globalThis);
