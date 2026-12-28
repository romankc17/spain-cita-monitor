// Only the preserved ICP tab can receive a plan. The offer page still requires the user's CAPTCHA.
const IcpBooking = (() => {
  const normalize = text => text.normalize("NFD").replace(/[\u0300-\u036f]/g, "")
    .trim().replace(/\s+/g, " ").toUpperCase();
  const CONFIRM_BOXES = ["chkTotal", "enviarCorreo", "aceptaRgpd"];

  function visible(control) {
    return control && !control.matches(":disabled") && !control.readOnly &&
      !unavailableByMarkup(control) && control.getClientRects().length > 0;
  }

  function single(selector) {
    const nodes = [...document.querySelectorAll(selector)].filter(visible);
    return nodes.length === 1 ? nodes[0] : null;
  }

  function pagePath() {
    return location.pathname.split(";")[0].split("/").pop();
  }

  function officeSelect() {
    const nodes = [...document.querySelectorAll('#idSede, select[name="idSede"]')].filter(visible);
    return nodes.length === 1 ? nodes[0] : null;
  }

  function stage() {
    const path = pagePath();
    const text = normalize(document.body.innerText);
    if (/REQUEST REJECTED|REQUESTED URL WAS REJECTED|ACCESO DENEGADO/.test(text)) return null;
    if (/\bCITA\s+CONFIRMADA\b/.test(text) && appointmentReference()) return "receipt";
    if (!text.includes("TOMA DE HUELLAS") || /NO HAY CITAS|SESION CADUCADA|MEDIANTE CL@VE/.test(text)) {
      return null;
    }
    if (path === "acCitar" && officeSelect()) return "office";
    if (single("#txtTelefonoCitado") && single("#emailUNO") && single("#emailDOS")) return "contact";
    if (["acCitar", "acOfertarCita", "acVerificarCita"].includes(path) &&
        ((single("#txtFecha") && single("#txtHora")) || offerRadios().length || bookingCalendarSlots().length)) return "offer";
    if (path === "acVerificarCita") {
      if (confirmationForm(true)) return "sms";
      return confirmationForm() ? "confirm" : null;
    }
    return null;
  }

  function confirmationForm(sms = false) {
    const form = single('form[name="procedimientos"]');
    const button = single("#btnConfirmar");
    const code = single("#txtCodigoVerificacion");
    if (!form || !button || button.closest("form") && button.closest("form") !== form ||
        normalize(button.value || button.textContent) !== "CONFIRMAR" || button.formTarget || button.hasAttribute("formaction") ||
        form.method !== "post" || (form.target && form.target !== "_self")) return null;
    const action = new URL(form.getAttribute("action") || form.action, location.href);
    const target = new URL("acGrabarCita", location.href);
    if (action.origin !== target.origin || action.pathname.split(";")[0] !== target.pathname ||
        action.search || action.hash) return null;
    if (sms) {
      if (!code || code.form !== form || !["text", "tel", "number", "search"].includes(code.type)) return null;
    } else if (code || form.querySelector('[autocomplete="one-time-code"]') ||
        /CODIGO DE VERIFICACION|CODIGO SMS|VERIFICACION VIA SMS/.test(normalize(form.innerText))) {
      return null;
    }
    const inputs = [...form.querySelectorAll("input, select, textarea")].filter(visible)
      .filter(input => !(input.tagName === "INPUT" && ["button", "submit", "reset", "image"].includes(input.type)));
    if (inputs.some(input => input !== code && (input.tagName !== "INPUT" || input.type !== "checkbox"))) return null;
    const boxes = CONFIRM_BOXES.map(id => single("#" + id)).filter(Boolean);
    if (!boxes.some(box => box.id === "chkTotal") || boxes.some(box => box.type !== "checkbox" || box.form !== form) ||
        inputs.some(input => input !== code && !boxes.includes(input))) return null;
    return {form, button, boxes, code: code || null};
  }

  function reviewField(form, pattern) {
    const fields = [...form.querySelectorAll(".fld")].filter(field =>
      pattern.test(normalize(field.querySelector(".label")?.textContent || "")));
    if (fields.length !== 1) return "";
    return normalize((fields[0].querySelector(".mf-psdinput") || fields[0].querySelector(".label + *"))?.textContent || "")
      .replace(/\s+/g, "");
  }

  function reviewAppointment(form) {
    const dayText = reviewField(form, /^DIA\s+DE\s+LA\s+CITA\s*:?$/);
    const timeText = reviewField(form, /^HORA\s+CITA\s*:?$/);
    const day = dayText ? appointmentDate(dayText) : null;
    const time = /^(?:[01]?\d|2[0-3]):[0-5]\d$/.test(timeText) ? timeText.padStart(5, "0") : null;
    return day && time ? {day, time} : null;
  }

  function appointmentReference() {
    const candidates = [normalize(document.querySelector("#justificanteFinal")?.textContent || "")];
    const text = normalize(document.body.innerText);
    const match = /\bN\s*(?:[º°O]\s*\.?|\.\s*[º°O]?)\s*DE\s+JUSTIFICANTE\s+DE\s+(?:LA\s+)?CITA\s*:?\s*([A-Z0-9-]{5,64})(?![A-Z0-9-])/.exec(text) ||
      /\bN\W{0,3}DE\s+JUSTIFICANTE\s+DE\s+(?:LA\s+)?CITA\s*:?\s*([A-Z0-9-]{5,64})(?![A-Z0-9-])/.exec(text);
    if (match) candidates.push(match[1]);
    return candidates.find(value => /^(?=[A-Z0-9-]{5,64}$)(?=.*[0-9])[A-Z0-9]+(?:-[A-Z0-9]+)*$/.test(value)) || null;
  }

  function validSelection(selected) {
    return selected && /^\d{4}-\d{2}-\d{2}$/.test(selected.day) &&
      /^(?:[01]\d|2[0-3]):[0-5]\d$/.test(selected.time);
  }

  function completeConfirmation(controls, selected) {
    if (!validSelection(selected)) return false;
    const review = reviewAppointment(controls.form);
    if (!review || review.day !== selected.day || review.time !== selected.time) return false;
    for (const box of controls.boxes) {
      if (!box.checked) box.click();
      if (!box.checked) return false;
    }
    if (!controls.form.checkValidity() || !confirmationForm(!!controls.code) ||
        single("#btnConfirmar") !== controls.button) return false;
    controls.button.click();
    return true;
  }

  function confirm(plan) {
    const controls = confirmationForm();
    if (!plan?.confirm || !controls) return false;
    return completeConfirmation(controls, plan.selected);
  }

  async function sms(plan) {
    const controls = confirmationForm(true);
    const code = typeof plan?.smsCode === "string" ? plan.smsCode.trim() : "";
    if (!plan?.confirm || !plan?.sms || !controls || !/^[A-Za-z0-9]{4,12}$/.test(code)) return false;
    if (plan.typeDelayMs && typeof typeLike === "function") await typeLike(controls.code, code, plan.typeDelayMs);
    else {
      controls.code.value = code;
      controls.code.dispatchEvent(new Event("input", {bubbles: true}));
      controls.code.dispatchEvent(new Event("change", {bubbles: true}));
    }
    if (controls.code.value.trim() !== code) return false;
    return completeConfirmation(controls, plan.selected);
  }

  function nextButton(form, destinations, allowChallenge = false) {
    const next = single("#btnSiguiente");
    if (!form || !next || next.form !== form || normalize(next.value || next.textContent) !== "SIGUIENTE") return null;
    if (form.method !== "post" || next.formTarget || (form.target && form.target !== "_self")) return null;
    if (!allowChallenge && (form.querySelector('input:not([type="hidden"])[id*="captcha" i], #txtCodigoVerificacion, iframe, [type="password"], [autocomplete="one-time-code"]') ||
        /CAPTCHA|CODIGO DE VERIFICACION|CONFIRMAR CITA|RESERVAR CITA/.test(normalize(form.innerText)))) return null;
    const allowed = [].concat(destinations);
    const matches = action => {
      const target = new URL(action, location.href);
      const here = new URL(location.href);
      const directory = here.pathname.split(";")[0].replace(/[^/]*$/, "");
      return target.origin === here.origin && !target.search && !target.hash &&
        allowed.some(endpoint => target.pathname.split(";")[0] === directory + endpoint);
    };
    // ICP's office/contact forms can override their default exit action in enviar().
    const handler = next.getAttribute("onclick")?.trim();
    if (handler) {
      if (!/^enviar\(\);?$/.test(handler) || form.name !== "procedimientos") return null;
      const scripts = [...document.scripts].map(script => script.textContent).join("\n");
      const actions = [...scripts.matchAll(/\.action\s*=\s*["']([^"']+)["']/g)].map(match => match[1]);
      if (actions.length) return actions.length === 1 && matches(actions[0]) ? next : null;
      return matches(form.action) ? next : null;
    }
    if (next.type !== "submit") return null;
    return matches(next.getAttribute("formaction") || form.action) ? next : null;
  }

  function office(plan) {
    const select = officeSelect();
    const next = nextButton(select?.form, ["acVerFormulario", "acVerificaSede"]);
    if (!next || select.multiple || select.value && !["0", "-1"].includes(select.value)) return false;
    const preferences = plan.offices.split(/\n/).map(normalize).filter(Boolean);
    const options = offeredOptions(select).filter(option => /[A-Za-zÀ-ÿ]/.test(option.textContent));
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
    if (select.selectedOptions[0] !== chosen || nextButton(select.form, ["acVerFormulario", "acVerificaSede"]) !== next) return false;
    next.click();
    return true;
  }

  async function contact(plan) {
    const fields = [["#txtTelefonoCitado", plan.phone], ["#emailUNO", plan.email], ["#emailDOS", plan.email]];
    const inputs = fields.map(([selector]) => single(selector));
    const form = inputs[0]?.form;
    const next = nextButton(form, "acOfertarCita");
    if (!next || inputs.some(input => !input || input.form !== form || input.value ||
        !["email", "text", "tel"].includes(input.type))) return false;
    if (plan.typeDelayMs && typeof typeLike === "function") {
      for (let index = 0; index < fields.length; index++) {
        await typeLike(inputs[index], fields[index][1], plan.typeDelayMs);
      }
    } else {
      for (const [selector, value] of fields) fill(selector, value);
    }
    if (inputs.some((input, index) => input.value !== fields[index][1] &&
        input.value.toLowerCase() !== fields[index][1].toLowerCase()) || !form.checkValidity() ||
        nextButton(form, "acOfertarCita") !== next) return false;
    next.click();
    return true;
  }

  function offerRadios() {
    const named = [...document.querySelectorAll('input[type="radio"][name="rdbCita" i]')].filter(visible);
    return named.length ? named : [...document.querySelectorAll('input[type="radio"]')].filter(visible);
  }

  function appointment(radio) {
    const labelText = [...(radio.labels || [])].filter(visible).map(label => normalize(label.innerText)).join(" ");
    const read = text => {
      const exact = /\bDIA\s*:?\s*(\d{1,2}\/\d{1,2}\/\d{4})\s+HORA\s*:?\s*((?:[01]?\d|2[0-3]):[0-5]\d)\b/.exec(text);
      if (exact) {
        const day = appointmentDate(exact[1]);
        return day ? {day, time: exact[2].padStart(5, "0"), radio} : null;
      }
      const dates = text.match(/\b(?:\d{1,2}\/\d{1,2}\/\d{4}|\d{4}-\d{2}-\d{2})\b/g) || [];
      const times = text.match(/\b(?:[01]?\d|2[0-3]):[0-5]\d\b/g) || [];
      if (dates.length !== 1 || times.length !== 1) return null;
      const day = appointmentDate(dates[0]);
      return day ? {day, time: times[0].padStart(5, "0"), radio} : null;
    };
    if (labelText) {
      const fromLabel = read(labelText);
      if (fromLabel) return fromLabel;
    }
    let container = radio.parentElement;
    while (container && container.querySelectorAll('input[type="radio"]').length === 1) {
      const extracted = read(normalize(container.innerText));
      if (extracted) return extracted;
      container = container.parentElement;
    }
    return null;
  }

  function earliest(choices) {
    if (choices.some(choice => !choice?.day)) return null;
    const now = new Intl.DateTimeFormat("sv-SE", {timeZone: "Europe/Madrid", dateStyle: "short", timeStyle: "short"}).format(new Date());
    const matches = choices.filter(({day, time}) => day + " " + time > now);
    matches.sort((a, b) => (a.day + a.time).localeCompare(b.day + b.time));
    if (!matches.length || matches.some((choice, index) => index && choice.day === matches[index-1].day &&
        choice.time === matches[index-1].time)) return null;
    return matches[0];
  }

  function captchaField(form) {
    const found = [];
    for (const selector of ['#comp19_captcha input#captcha', 'input#captcha', 'input#captchaAnswer', 'input[name*="captcha" i]']) {
      for (const node of form.querySelectorAll(selector)) if (visible(node) && !found.includes(node)) found.push(node);
    }
    if (found.length === 1) return found[0];
    if (found.length > 1) return null;
    const inputs = [...form.querySelectorAll('input:not([type]), input[type="text"], input[type="search"]')].filter(visible);
    if (inputs.length !== 1 || inputs[0].id === "txtCodigoVerificacion") return null;
    return /CAPTCHA|TEXTO|INTRODUCE EL TEXTO|VERIFICACION/i.test(
      `${inputs[0].id} ${inputs[0].name} ${inputs[0].placeholder || ""}`) ? inputs[0] : null;
  }

  function offerNextButton(form) {
    if (!form || form.name !== "procedimientos" || form.method !== "post" ||
        (form.target && form.target !== "_self")) return null;
    const action = new URL(form.getAttribute("action") || form.action, location.href);
    const target = new URL("acVerificarCita", location.href);
    if (action.origin !== target.origin || action.pathname.split(";")[0] !== target.pathname ||
        action.search || action.hash) return null;
    if ([...form.querySelectorAll("#txtCodigoVerificacion, iframe, [type=\"password\"], [autocomplete=\"one-time-code\"]")].some(visible)) return null;
    const labelled = el => normalize(el.value || el.textContent || "") === "SIGUIENTE";
    const byId = [...form.querySelectorAll("#btnSiguiente")].filter(visible);
    if (byId.length > 1) return null;
    if (byId.length === 1) return labelled(byId[0]) && !byId[0].formTarget ? byId[0] : null;
    const buttons = [...form.querySelectorAll('input[type="button"], input[type="submit"], button')].filter(visible)
      .filter(el => labelled(el) && !el.formTarget);
    return buttons.length === 1 ? buttons[0] : null;
  }

  function visibleDialogs() {
    return [...document.querySelectorAll(".jconfirm-box")].filter(visible).slice(0, 2);
  }

  function dialogButton(dialog, labels = ["SI", "OK", "ACEPTAR"]) {
    const buttons = [...dialog.querySelectorAll(".jconfirm-buttons button, .jconfirm-buttons input[type=\"button\"]")].filter(visible);
    for (const label of labels) {
      const found = buttons.filter(button => normalize(button.value || button.textContent || "") === label);
      if (found.length === 1) return found[0];
      if (found.length > 1) return null;
    }
    return null;
  }

  function clickReserveDialog() {
    const deadline = Date.now() + 4000;
    let clicked = false;
    const tick = () => {
      if (clicked || Date.now() > deadline) return;
      const dialogs = visibleDialogs();
      if (dialogs.length === 1) {
        if (!/RESERVAR\s+LA\s+CITA\s+SELECCIONADA/.test(normalize(dialogs[0].innerText))) return;
        const yes = dialogButton(dialogs[0], ["SI"]);
        if (yes) { clicked = true; yes.click(); }
        return;
      }
      if (!dialogs.length) setTimeout(tick, 150);
    };
    setTimeout(tick, 0);
  }

  function armCaptchaAfterDialogs(form, calendarChoice = null) {
    if (form.dataset?.icpCaptchaState) return;
    if (!captchaField(form)) return;
    if (form.dataset) form.dataset.icpCaptchaState = "waiting";
    const started = Date.now();
    const tick = (clicks = 0, clear = 0) => {
      if (form.dataset?.icpCaptchaState !== "waiting") return;
      if (Date.now() - started > 6000) {
        if (form.dataset) form.dataset.icpCaptchaState = "manual";
        if (calendarChoice) chrome.runtime.sendMessage({type: "booking-outcome", selected: false});
        return;
      }
      const dialogs = visibleDialogs();
      if (!dialogs.length) {
        if (clear + 1 >= 3) {
          if (form.dataset) form.dataset.icpCaptchaState = "armed";
          if (!watchCaptchaSubmit(form, calendarChoice) && calendarChoice) {
            chrome.runtime.sendMessage({type: "booking-outcome", selected: false});
          }
        } else {
          setTimeout(() => tick(clicks, clear + 1), 250);
        }
        return;
      }
      const notice = dialogs.length === 1 && normalize(dialogs[0].innerText);
      const button = notice && clicks < 3 && /CAPTCHA|CODIGO DE LA IMAGEN|CARACTERES ESCRITOS|MINUTOS PARA COMPLETAR/.test(notice)
        ? dialogButton(dialogs[0], ["OK", "ACEPTAR"]) : null;
      if (!button) {
        if (form.dataset) form.dataset.icpCaptchaState = "manual";
        if (calendarChoice) chrome.runtime.sendMessage({type: "booking-outcome", selected: false});
        return;
      }
      button.click();
      setTimeout(() => tick(clicks + 1, 0), 400);
    };
    setTimeout(tick, 0);
  }

  function calendarControl(form, choice) {
    const control = choice?.control;
    if (!visible(control) || control.closest("form") !== form || control.hasAttribute("formaction") ||
        control.hasAttribute("formtarget") || control.hasAttribute("target")) return null;
    const href = control.getAttribute("href");
    if (href && href !== "#") return null;
    const handler = control.getAttribute("onclick")?.trim();
    if (handler && !/^(?:return\s+)?confirmarHueco\s*\([^;]*\)\s*;?$/.test(handler)) return null;
    if (!handler && !/^HUECO\d+$/.test(control.id)) return null;
    const action = new URL(form.action, location.href);
    if (action.origin !== location.origin || action.search || action.hash) return null;
    if (control.type === "submit" && !handler && action.pathname.split(";")[0] !==
        new URL("acVerificarCita", location.href).pathname) return null;
    return control;
  }

  function prepareCalendar(slots) {
    const choice = earliest(slots);
    const form = choice?.control?.closest("form");
    if (!form || form !== single('form[name="procedimientos"]') || form.method !== "post" ||
        (form.target && form.target !== "_self") || !captchaField(form) ||
        form.querySelector('#txtCodigoVerificacion, [autocomplete="one-time-code"]') ||
        !calendarControl(form, choice)) return false;
    // The calendar control can submit the entire form. Mark the choice now and
    // activate it only after the user enters the CAPTCHA in this document.
    choice.control.setAttribute("aria-current", "true");
    choice.control.style.outline = "3px solid #12645c";
    armCaptchaAfterDialogs(form, choice);
    return {day: choice.day, time: choice.time};
  }

  function watchCaptchaSubmit(form, calendarChoice) {
    const captcha = captchaField(form);
    const next = calendarChoice ? calendarControl(form, calendarChoice) : offerNextButton(form);
    if (!captcha || !next || form.dataset?.icpCaptchaArmed === "true") return !!captcha && !!next;
    if (form.dataset) form.dataset.icpCaptchaArmed = "true";
    const rejected = /CARACTERES ESCRITOS NO SON CORRECTOS|INCORRECTAMENTE EL CODIGO|(?:CODIGO|CAPTCHA|TEXTO DE LA IMAGEN)[^.]{0,60}(?:INCORRECTO|ERRONEO|NO (?:ES )?VALIDO|NO COINCIDE)/.test(normalize(document.body.innerText));
    if (rejected && captcha.value) {
      captcha.value = "";
      captcha.dispatchEvent(new Event("input", {bubbles: true}));
    }
    let submitted = false, timer = null;
    const submit = () => {
      if (submitted || !captcha.value.trim() || !form.checkValidity() || visibleDialogs().length) return;
      if (calendarChoice) {
        const current = earliest(bookingCalendarSlots());
        if (!current || current.day !== calendarChoice.day || current.time !== calendarChoice.time ||
            calendarControl(form, current) !== next || captchaField(form) !== captcha) {
          submitted = true;
          chrome.runtime.sendMessage({type: "booking-outcome", selected: false});
          return;
        }
      } else if (offerNextButton(form) !== next) return;
      clearTimeout(timer);
      submitted = true;
      next.click();
      clickReserveDialog();
    };
    const schedule = event => {
      if (!event.isTrusted) return;
      clearTimeout(timer);
      if (submitted || !captcha.value.trim()) return;
      timer = setTimeout(submit, 2000);
    };
    for (const type of ["input", "keyup", "change", "paste"]) captcha.addEventListener(type, schedule);
    captcha.addEventListener("keydown", event => {
      if (event.isTrusted && event.key === "Enter" && !event.isComposing) { event.preventDefault(); submit(); }
    });
    captcha.focus?.();
    return true;
  }

  function offer() {
    const slots = bookingCalendarSlots();
    const radios = offerRadios();
    if (slots.length) return radios.length ? false : prepareCalendar(slots);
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
      const choice = earliest(choices);
      if (!choice || choices.filter(item => item.option.value === choice.option.value).length !== 1) return false;
      hour.value = choice.option.value;
      if (hour.selectedOptions[0] !== choice.option) return false;
      armCaptchaAfterDialogs(date.form);
      return {day: choice.day, time: choice.time};
    }
    const form = radios[0].form;
    if (!form || radios.some(radio => radio.form !== form || !radio.name || radio.name !== radios[0].name)) return false;
    const checked = radios.filter(radio => radio.checked);
    if (checked.length > 1) return false;
    const choice = earliest(radios.map(appointment));
    if (!choice || !choice.radio.value || (checked.length === 1 && checked[0] !== choice.radio)) return false;
    if (!choice.radio.checked) {
      choice.radio.click();
      if (!choice.radio.checked) choice.radio.checked = true;
    }
    if (!choice.radio.checked) return false;
    armCaptchaAfterDialogs(form);
    return {day: choice.day, time: choice.time};
  }

  async function prepare(step, plan) {
    if (!plan || plan.smsWait) return;
    let prepared = false, selection = null, reference = null;
    try {
      if (step === stage()) {
        if (step === "confirm") prepared = confirm(plan);
        else if (step === "sms") prepared = await sms(plan);
        else if (step === "receipt") {
          reference = appointmentReference();
          prepared = !!reference;
        } else {
          prepared = await {office, contact, offer}[step](plan);
          if (step === "offer" && prepared) {
            selection = prepared;
            prepared = true;
          }
        }
      }
    } finally {
      if (step === "offer") {
        await chrome.runtime.sendMessage({type: "booking-outcome", selected: prepared, ...(selection ? {selection} : {})});
      } else if (step === "confirm" || step === "sms") {
        await chrome.runtime.sendMessage({type: "booking-outcome", selected: prepared});
      } else if (step === "receipt") {
        await chrome.runtime.sendMessage({type: "booking-outcome",
          ...(reference ? {booked: true, reference} : {selected: false})});
      } else if (!prepared) {
        await chrome.runtime.sendMessage({type: "booking-outcome", selected: false});
      }
    }
  }

  return {stage, prepare};
})();
