const byId = id => document.getElementById(id);
const form = byId('client-form');
const fields = form.querySelector('fieldset');
const list = byId('clients');
let headers;
let roster;
let original = null;

function feedback(message, error = false) {
  byId('feedback').textContent = message;
  byId('feedback').classList.toggle('error', error);
}

function edit(client) {
  original = client?.nie ?? null;
  form.reset();
  if (client) {
    for (const key of ['name', 'nie', 'birth_year', 'nationality', 'phone', 'email']) {
      form.elements[key].value = client[key] ?? '';
    }
    form.elements.enabled.checked = client.enabled;
  }
  byId('editor-title').textContent = client ? 'Edit client' : 'Add client';
  byId('cancel').hidden = !client;
  byId('remove').hidden = !client;
  feedback('');
  for (const row of list.children) {
    row.toggleAttribute('aria-current', row.dataset.nie === original);
  }
  form.elements.name.focus();
}

function render(data) {
  roster = data;
  byId('storage').textContent = data.shared ? 'Saved in the local database' : 'Saved on this computer';
  const enabled = data.clients.filter(client => client.enabled).length;
  byId('count').textContent = enabled + ' of ' + data.clients.length + ' enabled';
  byId('empty').hidden = data.clients.length > 0;
  list.replaceChildren();
  for (const client of data.clients) {
    const row = document.createElement('li');
    row.dataset.nie = client.nie;
    const details = document.createElement('div');
    const name = document.createElement('h3');
    name.textContent = client.name;
    const summary = document.createElement('p');
    summary.textContent = ['•••••' + client.nie.slice(-4), client.nationality, client.birth_year, client.phone, client.email].filter(Boolean).join(' · ');
    details.append(name, summary);
    const status = document.createElement('span');
    status.className = 'session-status' + (client.enabled ? ' ready' : '');
    status.textContent = client.enabled ? 'Enabled' : 'Paused';
    const button = document.createElement('button');
    button.textContent = 'Edit';
    button.setAttribute('aria-label', 'Edit ' + client.name);
    button.onclick = () => edit(client);
    row.append(details, status, button);
    list.append(row);
  }
}

async function save(client) {
  fields.disabled = true;
  byId('add').disabled = true;
  list.inert = true;
  feedback('Saving…');
  try {
    const response = await fetch('/api/clients', {
      method: 'POST', headers,
      body: JSON.stringify({original, client, revision: roster.revision})
    });
    const data = await response.json();
    if (!response.ok) {
      feedback(data.message, true);
      return;
    }
    render(data);
    edit(null);
    feedback(client ? 'Client saved.' : 'Client removed.');
  } catch {
    feedback('Could not confirm the change. Reload to check the list.', true);
  } finally {
    list.inert = false;
    fields.disabled = false;
    byId('add').disabled = false;
  }
}

byId('add').onclick = byId('cancel').onclick = () => edit(null);
byId('remove').onclick = () => {
  if (confirm('Remove ' + form.elements.name.value + ' from the client list?')) save(null);
};
form.onsubmit = event => {
  event.preventDefault();
  save({...Object.fromEntries(new FormData(form)), enabled: form.elements.enabled.checked});
};

async function load() {
  try {
    const status = await fetch('/api/status');
    if (!status.ok) throw new Error();
    headers = {'Content-Type': 'application/json', 'X-Dashboard-Token': (await status.json()).controlToken};
    const response = await fetch('/api/clients', {headers});
    if (!response.ok) throw new Error();
    render(await response.json());
    fields.disabled = false;
    byId('add').disabled = false;
  } catch {
    byId('count').textContent = 'Could not load clients. Reload to try again.';
  }
}
load();
