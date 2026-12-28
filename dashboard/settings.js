const byId = id => document.getElementById(id);
const form = byId('email-form');
const fields = form.querySelector('fieldset');
const scheduleForm = byId('schedule-form');
const scheduleFields = scheduleForm.querySelector('fieldset');
let token = '';
let configured = false;
let hasPassword = false;
let original = { sender: '', recipient: '' };
let scheduleSaved = { workers: 5, gapSeconds: 20 };

function feedback(message, error = false) {
  const node = byId('email-feedback');
  node.textContent = message;
  node.hidden = !message;
  node.classList.toggle('error', error);
}

function state(message) {
  byId('save-state').textContent = message;
}

function render(settings) {
  configured = !!settings.configured;
  hasPassword = !!settings.hasPassword;
  original = { sender: settings.sender || '', recipient: settings.recipient || '' };
  form.elements.sender.value = original.sender;
  form.elements.recipient.value = original.recipient;
  form.elements.password.value = '';
  form.elements.password.placeholder = hasPassword
    ? 'Saved — leave blank to keep it'
    : '16-character Google app password';
  form.elements.password.required = !hasPassword;
  byId('email-status').textContent = configured
    ? `Email alerts configured: ${original.sender} → ${original.recipient}`
    : 'Email alerts are not configured yet.';
  byId('test-email').disabled = !configured;
}

async function load() {
  try {
    const status = await fetch('/api/status', { cache: 'no-store', signal: AbortSignal.timeout(10000) });
    if (!status.ok) throw Error();
    token = (await status.json()).controlToken;
    const response = await fetch('/api/email-settings', {
      headers: { 'X-Dashboard-Token': token }, cache: 'no-store', signal: AbortSignal.timeout(10000),
    });
    if (!response.ok) throw Error();
    render(await response.json());
    fields.disabled = false;
    byId('save-email').disabled = false;
    state('');
  } catch {
    feedback('Could not load email settings. Refresh the dashboard and try again.', true);
    state('Offline');
  }
}

async function post(path, payload) {
  const response = await fetch(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-Dashboard-Token': token },
    body: JSON.stringify(payload),
    signal: AbortSignal.timeout(40000),
  });
  let data = {};
  try { data = await response.json(); } catch { /* Keep the fallback message. */ }
  return { ok: response.ok, data };
}

form.addEventListener('submit', async event => {
  event.preventDefault();
  fields.disabled = true;
  feedback('');
  state('Saving…');
  try {
    const { ok, data } = await post('/api/email-settings', {
      sender: form.elements.sender.value,
      recipient: form.elements.recipient.value,
      password: form.elements.password.value,
    });
    if (!ok) {
      feedback(data.message || 'Could not save email settings.', true);
      return;
    }
    render(data.settings);
    feedback(data.message || 'Email settings saved.');
  } catch {
    feedback('Could not confirm the email settings. Check the dashboard connection.', true);
  } finally {
    fields.disabled = false;
    byId('save-email').disabled = false;
    state('');
  }
});

byId('test-email').addEventListener('click', async () => {
  feedback('');
  const button = byId('test-email');
  button.disabled = true;
  state('Sending test email…');
  try {
    const { ok, data } = await post('/api/email-test', {});
    feedback(data.message || (ok ? 'Test email sent.' : 'Could not send the test email.'), !ok);
  } catch {
    feedback('Could not confirm the test email. Check the dashboard connection.', true);
  } finally {
    button.disabled = !configured;
    state('');
  }
});

function scheduleFeedback(message, error = false) {
  const node = byId('schedule-feedback');
  node.textContent = message;
  node.hidden = !message;
  node.classList.toggle('error', error);
}

function renderSchedule(settings) {
  scheduleSaved = { workers: settings.workers, gapSeconds: settings.gapSeconds };
  scheduleForm.elements.workers.value = scheduleSaved.workers;
  scheduleForm.elements.gapSeconds.value = scheduleSaved.gapSeconds;
  byId('schedule-status').textContent =
    `${scheduleSaved.workers} parallel Chrome workers · ${scheduleSaved.gapSeconds}s minimum between slot checks`;
}

async function loadSchedule() {
  try {
    const response = await fetch('/api/schedule-settings', {
      headers: { 'X-Dashboard-Token': token }, cache: 'no-store', signal: AbortSignal.timeout(10000),
    });
    if (!response.ok) throw Error();
    renderSchedule(await response.json());
    scheduleFields.disabled = false;
    byId('save-schedule').disabled = false;
    byId('schedule-state').textContent = '';
  } catch {
    scheduleFeedback('Could not load scheduling settings. Refresh the dashboard and try again.', true);
    byId('schedule-state').textContent = 'Offline';
  }
}

scheduleForm.addEventListener('submit', async event => {
  event.preventDefault();
  scheduleFields.disabled = true;
  scheduleFeedback('');
  byId('schedule-state').textContent = 'Saving…';
  try {
    const { ok, data } = await post('/api/schedule-settings', {
      workers: Number(scheduleForm.elements.workers.value),
      gapSeconds: Number(scheduleForm.elements.gapSeconds.value),
    });
    if (!ok) {
      scheduleFeedback(data.message || 'Could not save scheduling settings.', true);
      return;
    }
    renderSchedule(data.settings);
    scheduleFeedback(data.message || 'Scheduling settings saved.');
  } catch {
    scheduleFeedback('Could not confirm the scheduling settings. Check the dashboard connection.', true);
  } finally {
    scheduleFields.disabled = false;
    byId('save-schedule').disabled = false;
    byId('schedule-state').textContent = '';
  }
});

async function start() {
  await load();
  if (token) await loadSchedule();
}
start();
