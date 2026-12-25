// Only the preserved ICP tab can receive a plan. The offer page has no auto-submit path.
const IcpBooking = (() => {
  const normalize = text => text.normalize("NFD").replace(/[\u0300-\u036f]/g, "")
    .trim().replace(/\s+/g, " ").toUpperCase();

  function visible(control) {
    return control && !control.matches(":disabled") && !control.readOnly &&
      !unavailableByMarkup(control) && control.getClientRects().length > 0;
  }

  function single(selector) {
    const nodes = [...document.querySelectorAll(selector)].filter(visible);
    return nodes.length === 1 ? nodes[0] : null;
  }

  function stage() {
    const path = location.pathname.split(";")[0].split("/").pop();
    const text = normalize(document.body.innerText);
    if (!text.includes("TOMA DE HUELLAS") || /CITA CONFIRMADA|NO HAY CITAS|SESION CADUCADA|ACCESO DENEGADO|REQUEST REJECTED|MEDIANTE CL@VE/.test(text)) {
      return null;
    }
    if (path === "acCitar" && single("#idSede")) return "office";
    if (path === "acVerFormulario" && single("#txtTelefonoCitado")) return "contact";
    if (["acCitar", "acOfertarCita"].includes(path) &&
        ((single("#txtFecha") && single("#txtHora")) ||
        [...document.querySelectorAll('input[type="radio"]')].some(visible))) return "offer";
    return null;
  }

  function nextButton(form, destination) {
    const next = single("#btnSiguiente");
    if (!form || !next || next.form !== form || normalize(next.value || next.textContent) !== "SIGUIENTE") return null;
    if (form.method !== "post" || next.formTarget || (form.target && form.target !== "_self")) return null;
    if (form.querySelector('input:not([type="hidden"])[id*="captcha" i], #txtCodigoVerificacion, iframe, [type="password"], [autocomplete="one-time-code"]') ||
        /CAPTCHA|CODIGO DE VERIFICACION|CONFIRMAR CITA|RESERVAR CITA/.test(normalize(form.innerText))) return null;
    // ICP's office form can override its default exit action in enviar().
    const handler = next.getAttribute("onclick")?.trim();
    if (handler) {
      if (!/^enviar\(\);?$/.test(handler)) return null;
      const scripts = [...document.scripts].map(script => script.textContent).join("\n");
      const actions = [...scripts.matchAll(/document\.procedimientos\.action\s*=\s*["']([^"']+)["']/g)];
      return form.name === "procedimientos" && actions.length === 1 && actions[0][1] === destination ? next : null;
    }
    if (next.type !== "submit") return null;
    const action = new URL(next.getAttribute("formaction") || form.action, location.href);
    const target = new URL(destination, location.href);
    return action.origin === target.origin && action.pathname.split(";")[0] === target.pathname &&
      !action.search && !action.hash ? next : null;
  }

  function office(plan) {
    const select = single("#idSede");
    const next = nextButton(select?.form, "acVerFormulario");
    if (!next || select.multiple || select.value && !["0", "-1"].includes(select.value)) return false;
    const preferences = plan.offices.split(/\n/).map(normalize).filter(Boolean);
    const options = offeredOptions("#idSede").filter(option => /[A-Za-zÀ-ÿ]/.test(option.textContent));
    let chosen = options[0];
    if (preferences.length) {
      chosen = null;
      for (const name of preferences) {
        const matches = options.filter(option => normalize(option.textContent).includes(name));
        if (matches.length > 1) return false;
        if (matches.length === 1) { chosen = matches[0]; break; }
      }
    }
    if (!chosen || options.filter(option => option.value === chosen.value).length !== 1) return false;
    select.value = chosen.value;
    select.dispatchEvent(new Event("change", {bubbles: true}));
    if (select.selectedOptions[0] !== chosen || nextButton(select.form, "acVerFormulario") !== next) return false;
    next.click();
    return true;
  }

  function contact(plan) {
    const fields = [["#txtTelefonoCitado", plan.phone], ["#emailUNO", plan.email], ["#emailDOS", plan.email]];
    const inputs = fields.map(([selector]) => single(selector));
    const form = inputs[0]?.form;
    const next = nextButton(form, "acOfertarCita");
    if (!next || inputs.some(input => !input || input.form !== form || input.value ||
        !["email", "text", "tel"].includes(input.type))) return false;
    for (const [selector, value] of fields) fill(selector, value);
    if (inputs.some((input, index) => input.value !== fields[index][1]) || !form.checkValidity() ||
        nextButton(form, "acOfertarCita") !== next) return false;
    next.click();
    return true;
  }

  function appointment(radio) {
    let container = radio.parentElement;
    while (container && container.querySelectorAll('input[type="radio"]').length === 1) {
      const text = normalize(container.innerText);
      const dates = text.match(/\b(?:\d{1,2}\/\d{1,2}\/\d{4}|\d{4}-\d{2}-\d{2})\b/g) || [];
      const times = text.match(/\b(?:[01]?\d|2[0-3]):[0-5]\d\b/g) || [];
      if (dates.length > 1 || times.length > 1) return null;
      if (dates.length === 1 && times.length === 1) {
        return {day: appointmentDate(dates[0]), time: times[0].padStart(5, "0"), radio};
      }
      container = container.parentElement;
    }
    return null;
  }

  function earliest(choices, plan) {
    if (choices.some(choice => !choice?.day)) return null;
    const now = new Intl.DateTimeFormat("sv-SE", {timeZone: "Europe/Madrid", dateStyle: "short", timeStyle: "short"}).format(new Date());
    const matches = choices.filter(({day, time}) => day + " " + time > now &&
      (!plan.dateFrom || day >= plan.dateFrom) && (!plan.dateTo || day <= plan.dateTo) &&
      (!plan.timeFrom || time >= plan.timeFrom) && (!plan.timeTo || time <= plan.timeTo));
    matches.sort((a, b) => (a.day + a.time).localeCompare(b.day + b.time));
    if (!matches.length || matches.some((choice, index) => index && choice.day === matches[index-1].day &&
        choice.time === matches[index-1].time)) return null;
    return matches[0];
  }

  function offer(plan) {
    const radios = [...document.querySelectorAll('input[type="radio"]')].filter(visible);
    if (!radios.length) {
      const date = single("#txtFecha"), hour = single("#txtHora");
      if (!date?.form || date.form !== hour?.form || date.multiple || hour.multiple ||
          !["", "0", "-1"].includes(hour.value)) return false;
      // Times may belong to only the currently selected date. Never pair independent lists.
      const selected = date.selectedOptions[0];
      if (!offeredOptions("#txtFecha").includes(selected)) return false;
      const day = appointmentDate(selected.textContent.trim());
      const choices = offeredOptions("#txtHora").map(option => {
        const label = option.textContent.trim();
        return /^(?:[01]?\d|2[0-3]):[0-5]\d$/.test(label) ? {day, time: label.padStart(5, "0"), option} : null;
      });
      const choice = earliest(choices, plan);
      if (!choice || choices.filter(item => item.option.value === choice.option.value).length !== 1) return false;
      hour.value = choice.option.value;
      return hour.selectedOptions[0] === choice.option;
    }
    if (radios.some(radio => radio.checked || !radio.name || radio.name !== radios[0].name)) return false;
    const choice = earliest(radios.map(appointment), plan);
    if (!choice) return false;
    // A checked radio is a local selection. Do not click or dispatch events that can create a hold.
    choice.radio.checked = true;
    return choice.radio.checked;
  }

  async function prepare(step, plan) {
    if (!plan) return;
    let prepared = false;
    try {
      if (step === stage()) prepared = {office, contact, offer}[step](plan);
    } finally {
      if (!prepared || step === "offer") {
        await chrome.runtime.sendMessage({type: "booking-outcome", selected: prepared});
      }
    }
  }

  return {stage, prepare};
})();
