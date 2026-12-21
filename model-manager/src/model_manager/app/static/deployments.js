// ---- MLIS deployments ----
//
// MLIS owns deployment state. This page is a client of /api/mlis/*, so every
// mutation re-reads the list instead of patching the row it touched: a row
// patched optimistically would keep saying "Ready" while MLIS reports
// "Paused", and the status chip is the one thing an operator trusts at a
// glance. The server also decides what is writable (writes_enabled), so the
// actions column follows /api/mlis/status, not a value baked into the page.

const STATUS_URL = '/api/mlis/status';
const DEPLOYMENTS_URL = '/api/mlis/deployments';
const MODELS_URL = '/api/mlis/models';
const PRIORITY_CLASSES_URL = '/api/mlis/priority-classes';
const CATALOG_URL = '/api/catalog';

const bannerEl = document.getElementById('mlis-banner');
const msgEl = document.getElementById('mlis-msg');
const tableBody = document.querySelector('#mlis-table tbody');
const deployBtn = document.getElementById('deploy-btn');
const refreshBtn = document.getElementById('mlis-refresh');
const ctlStatus = document.getElementById('mlis-ctl-status');
const readonlyEl = document.getElementById('mlis-readonly');

// Last /api/mlis/status response and the last deployment list. The status is
// kept as the gate for every write action: it names the writes flag AND the
// reason the API is unusable (unreachable / no token), which a row-level check
// cannot.
let status = null;
let deployments = [];
let priorityClasses = [];
let priorityClassesError = '';
const PRIORITY_PREFIX = 'model-manager-gpu-';
const MLIS_DEFAULT_PRIORITY_CLASS = 'mlis-gpu';

function esc(s) {
  const d = document.createElement('div');
  d.textContent = String(s === null || s === undefined ? '' : s);
  return d.innerHTML;
}

// Every fetch on this page goes through here so the server's {"detail": ...}
// reaches the user verbatim: the writes gate, the 401 token message and MLIS's
// own error text are all actionable, while "HTTP 403" is not.
async function apiFetch(url, options) {
  let response;
  try {
    response = await fetch(url, options);
  } catch (e) {
    throw new Error('Network error: ' + (e && e.message ? e.message : e));
  }
  let data = null;
  try { data = await response.json(); } catch (e) { data = null; }
  if (!response.ok) {
    throw new Error(data && data.detail ? data.detail : 'HTTP ' + response.status);
  }
  return data || {};
}

// Inline status next to the controls, mirrored into #mlis-msg below the table
// (same split as catalog.js: the controls sit at the top, the table's own
// message line at the bottom).
function setStatus(text, kind) {
  ctlStatus.textContent = text;
  ctlStatus.className = 'ctl-status' + (kind ? ' ' + kind : '');
  msgEl.className = 'msg' + (kind ? ' ' + kind : '');
  msgEl.textContent = text;
}

function setBusy(busy) {
  refreshBtn.disabled = busy;
  refreshBtn.setAttribute('aria-busy', busy ? 'true' : 'false');
}

// ---- Status banner ----
//
// Two shapes only, per the contract: unreachable (red, with what went wrong and
// what to change) and reachable (a quiet line naming the API URL, the count and
// the write gate). Disabled/unconfigured are shown as their own red lines so a
// direct visit to /deployments is diagnosable instead of an empty table.
function renderBanner() {
  bannerEl.className = 'mlis-banner';
  if (!status) return;
  if (!status.enabled) {
    bannerEl.classList.add('mlis-banner-error');
    bannerEl.innerHTML = 'MLIS integration is disabled on this deployment (<code>mlis.enabled=false</code>).';
    return;
  }
  if (!status.configured) {
    bannerEl.classList.add('mlis-banner-error');
    bannerEl.innerHTML = 'MLIS has no API URL (<code>mlis.apiUrl</code> is empty), so deployments cannot be listed.';
    return;
  }
  if (!status.reachable) {
    bannerEl.classList.add('mlis-banner-error');
    const parts = ['<strong>MLIS is unreachable.</strong>'];
    if (status.error) parts.push('<span class="mlis-banner-text">' + esc(status.error) + '</span>');
    if (status.hint) parts.push('<span class="mlis-banner-hint">' + esc(status.hint) + '</span>');
    bannerEl.innerHTML = parts.join(' ');
    return;
  }
  bannerEl.classList.add('mlis-banner-ok');
  const count = Number(status.deployment_count || 0);
  const bits = [
    'MLIS API <code>' + esc(status.api_url || '(not set)') + '</code>',
    count + ' deployment' + (count === 1 ? '' : 's'),
    status.writes_enabled ? 'writes enabled' : 'writes disabled \u2014 read-only',
  ];
  bannerEl.innerHTML = bits.join(' <span class="mlis-banner-sep">\u00b7</span> ');
}

async function loadStatus() {
  try {
    status = await apiFetch(STATUS_URL);
  } catch (e) {
    status = null;
    bannerEl.className = 'mlis-banner mlis-banner-error';
    bannerEl.textContent = 'MLIS status is unavailable: ' + (e.message || e);
    return;
  }
  renderBanner();
}

// ---- Priority classes ----
//
// The chart owns the model-manager-gpu-* ladder; the picker also keeps a
// deployment's current class visible when it is not one of ours, so a
// hand-set class can still be kept or cleared. MLIS accepts any class name.
async function loadPriorityClasses() {
  try {
    const data = await apiFetch(PRIORITY_CLASSES_URL);
    priorityClasses = Array.isArray(data.classes) ? data.classes : [];
    priorityClassesError = '';
  } catch (e) {
    priorityClasses = [];
    priorityClassesError = e.message || String(e);
  }
}

function priorityValue(name) {
  const found = priorityClasses.find((item) => item.name === name);
  const value = found ? Number(found.value) : NaN;
  return Number.isFinite(value) ? value : null;
}

function priorityLabel(name) {
  const value = priorityValue(name);
  return name + (value === null ? '' : ' \u2014 ' + value);
}

function defaultPriorityValue() {
  return priorityValue(MLIS_DEFAULT_PRIORITY_CLASS);
}

function defaultPriorityLabel() {
  const value = defaultPriorityValue();
  return value === null
    ? 'Default (no override)'
    : 'Default \u2014 ' + MLIS_DEFAULT_PRIORITY_CLASS + ' ' + value;
}

function priorityOptions(current) {
  const options = [{ value: '', label: defaultPriorityLabel() }];
  const managed = priorityClasses
    .filter((item) => String(item.name || '').startsWith(PRIORITY_PREFIX))
    .slice()
    .sort((a, b) => numOr(a.value, -1) - numOr(b.value, -1) || String(a.name).localeCompare(String(b.name)));
  for (const item of managed) options.push({ value: item.name, label: priorityLabel(item.name) });
  const chosen = String(current || '');
  if (chosen && !options.some((option) => option.value === chosen)) {
    options.push({ value: chosen, label: priorityLabel(chosen) + ' (current)' });
  }
  return options;
}

function fillPrioritySelect(select, current, noteEl) {
  select.innerHTML = '';
  for (const option of priorityOptions(current)) {
    const el = document.createElement('option');
    el.value = option.value;
    el.textContent = option.label;
    select.appendChild(el);
  }
  select.value = String(current || '');
  if (noteEl) {
    const problem = priorityClassesError
      ? 'Priority classes could not be listed; only Default is available (' + priorityClassesError + ').'
      : '';
    noteEl.textContent = problem;
    noteEl.hidden = !problem;
    noteEl.className = 'field-note' + (problem ? ' field-note-error' : '');
  }
}

// Row actions exist only when the server will accept them: with writes off the
// column shows a dash, and the deploy button is disabled with the reason in its
// title (the read-only notice above the table says the same thing in words).
// "Deploy model" additionally needs a reachable API: opening the dialog against
// an unreachable MLIS only fails the packaged-model fetch, so the button stays
// off until the status probe says the API answers.
function deployBlockedReason() {
  if (!status) return 'MLIS status is unavailable \u2014 see the banner above';
  if (!status.enabled) return 'MLIS integration is disabled on this deployment (mlis.enabled=false)';
  if (!status.configured) return 'MLIS has no API URL (mlis.apiUrl is empty)';
  if (!status.writes_enabled) return 'MLIS deployment writes are disabled on this deployment (set mlis.writes.enabled=true)';
  if (!status.reachable) return 'MLIS is unreachable right now \u2014 see the status banner above';
  return '';
}

function applyWriteGate() {
  const reason = deployBlockedReason();
  deployBtn.disabled = reason !== '';
  deployBtn.title = reason || 'Deploy a packaged MLIS model';
  // The notice is about the write gate only: an unreachable/unconfigured MLIS
  // is already explained by the banner, and saying "writes are disabled" there
  // would name the wrong cause.
  readonlyEl.hidden = !(status && status.enabled && status.configured && status.reachable) || status.writes_enabled;
}

// ---- Table ----

// MLIS goal statuses are Ready / Paused / Failed plus transitional values;
// the chip colour follows the meaning, not the exact string, so a new
// transitional status renders neutral instead of being mistaken for Ready.
const STATUS_KINDS = {
  ready: 'ok', running: 'ok', available: 'ok', healthy: 'ok', deployed: 'ok',
  paused: 'warn', pending: 'warn', creating: 'warn', updating: 'warn',
  scaling: 'warn', stopping: 'warn', stopped: 'warn', scaledtozero: 'warn',
  failed: 'err', error: 'err', unavailable: 'err', crashloopbackoff: 'err',
};

function statusKind(raw) {
  return STATUS_KINDS[String(raw || '').toLowerCase()] || 'idle';
}

// The version rides inside MLIS's model string ("qwen3.8-27b.v16"); split it so
// the table shows the name the user recognises and the version it will serve.
function modelParts(model) {
  const match = String(model || '').match(/^(.*)\.v(\d+)$/);
  return match ? { name: match[1], version: 'v' + match[2] } : { name: String(model || ''), version: '' };
}


// The packaged-model name and version to show and sort by. MLIS sends the
// model ID in the deployment object; the server resolves it through the models
// list and returns model_name/model_version, so prefer those and fall back to
// parsing a "<name>.v<N>" string for a deployment whose id is not in that list.
function modelLabel(dep) {
  return String(dep.model_name || modelParts(dep.model).name || '');
}

function modelVersionLabel(dep) {
  if (dep.model_version !== null && dep.model_version !== undefined) return 'v' + dep.model_version;
  return modelParts(dep.model).version;
}

function orDefault(value, fallback) {
  return value === null || value === undefined ? fallback : value;
}

// Same-key comparison for the edit dialog diff: an unchanged map must not be
function sameKv(a, b) {
  const left = a || {};
  const right = b || {};
  const keys = Object.keys(left).sort();
  if (keys.join('\u0000') !== Object.keys(right).sort().join('\u0000')) return false;
  return keys.every((key) => String(left[key]) === String(right[key]));
}

function sameList(a, b) {
  const left = a || [];
  const right = b || [];
  return left.length === right.length && left.every((item, index) => String(item) === String(right[index]));
}

// ---- Endpoint probe ----
//
// The verdicts are kept distinct because they mean different things: a refused
// token is the caller problem, an endpoint that answers is fine, and an
// endpoint we could not reach says nothing at all about the token.  Collapsing
// the third into the second would send people rotating credentials to fix a
// network path.
async function probeDeployment(dep, noteEl, btn) {
  btn.disabled = true;
  noteEl.className = 'md-row-note mlis-probe-note';
  noteEl.textContent = 'Testing\u2026';
  noteEl.title = '';
  try {
    const data = await apiFetch(DEPLOYMENTS_URL + '/' + encodeURIComponent(dep.id) + '/probe', {
      method: 'POST',
    });
    const verdict = String((data && data.verdict) || 'unknown');
    const label = verdict === 'authenticated' ? 'auth ok'
      : verdict === 'rejected' ? 'token rejected'
        : verdict === 'unreachable' ? 'unreachable'
          : 'unknown';
    const attempts = ((data && data.attempts) || [])
      .map((attempt) => attempt.path + ' ' + (attempt.status === null ? 'error' : attempt.status))
      .join(', ');
    noteEl.classList.add('mlis-probe-' + verdict);
    noteEl.textContent = label + (attempts ? ' (' + attempts + ')' : '');
    noteEl.title = ((data && data.detail) || '') + (data && data.url ? '\n' + data.url : '');
  } catch (e) {
    noteEl.classList.add('mlis-probe-unreachable');
    noteEl.textContent = 'probe failed: ' + (e.message || e);
  } finally {
    btn.disabled = false;
  }
}

// ---- Column sorting ----
//
// Client-side on purpose: MLIS returns the list in its own order, the page
// shows a few dozen objects, and sorting here leaves the API surface (and
// every write round trip) unchanged. The sort is page state, so it survives a
// Refresh without re-querying.
//
// Name-ascending is the default because that is the order MLIS already returns:
// the table looks the same on load as it did before sorting existed, and the
// indicator on the Name header teaches the affordance.
const SORT_KEYS = ['name', 'model', 'project', 'status', 'auth', 'endpoint', 'replicas', 'canary', 'priority'];

// Default order: what is serving first, then what is in flight, then what is
// parked, then what is broken. Alphabetical status would put Canceled and
// Failed above every Ready row, which is the opposite of useful on load.
const STATUS_ORDER = ['ready', 'updating', 'deploying', 'paused', 'unknown', 'updatefailed', 'failed', 'canceled', 'deleting'];
let sort = { key: 'status', dir: 'asc' };

function statusRank(raw) {
  const index = STATUS_ORDER.indexOf(String(raw || '').toLowerCase());
  return index === -1 ? STATUS_ORDER.length : index;
}

function numOr(value, fallback) {
  const n = Number(value);
  return Number.isFinite(n) ? n : fallback;
}

// One comparable tuple per row. Strings go through localeCompare with numeric
// collation so "glm-5" sorts before "glm-53" and "v9" before "v16"; numbers
// compare as numbers. Replicas sort on the MAX (how large the deployment may
// get) with the min as the tie-break, because "1 / 1" and "0 / 4" are not the
// same size and the min alone cannot tell them apart.
function sortValue(dep, key) {
  switch (key) {
    case 'model': return [modelLabel(dep), numOr(dep.model_version, 0)];
    case 'project': return [String(dep.project || dep.namespace || '')];
    case 'status': return [statusRank(dep.status)];
    // Required first, then open, then unknown: the rows that need a credential
    // are the ones an operator has to prepare for.
    case 'auth': {
      if (dep.authentication_required === true) return [0];
      if (dep.authentication_required === false) return [1];
      return [2];
    }
    case 'endpoint': return [String(dep.endpoint || '')];
    case 'replicas': return [numOr(dep.max_replicas, -1), numOr(dep.min_replicas, -1)];
    case 'canary': return [numOr(dep.traffic_percentage, -1)];
    case 'priority': {
      const value = dep.priority_class_name
        ? priorityValue(dep.priority_class_name)
        : defaultPriorityValue();
      return [value === null ? -1 : value, String(dep.priority_class_name || '')];
    }
    case 'name':
    default: return [String(dep.name || dep.id || '')];
  }
}

function compareDeployments(a, b) {
  const left = sortValue(a, sort.key);
  const right = sortValue(b, sort.key);
  for (let i = 0; i < Math.max(left.length, right.length); i += 1) {
    const x = left[i];
    const y = right[i];
    const cmp = (typeof x === 'number' && typeof y === 'number')
      ? x - y
      : String(x).localeCompare(String(y), undefined, { numeric: true, sensitivity: 'base' });
    if (cmp !== 0) return sort.dir === 'desc' ? -cmp : cmp;
  }
  // Equal keys still need a readable order: "Ready" and "1 / 1" are the common
  // values, and falling back to whatever order the API returned makes the table
  // reshuffle on every refresh. Model name, then deployment name, ascending --
  // deliberately NOT flipped with the primary direction, so a descending sort
  // still reads A-Z inside each group.
  const byModel = modelLabel(a).localeCompare(modelLabel(b), undefined, { numeric: true, sensitivity: 'base' });
  if (byModel !== 0) return byModel;
  return String(a.name || '').localeCompare(String(b.name || ''), undefined, { numeric: true, sensitivity: 'base' });
}

function sortedDeployments() {
  // slice() first: Array.prototype.sort mutates, and the API order is what a
  // later sort falls back to when the keys tie.
  return deployments.slice().sort(compareDeployments);
}

// aria-sort lives on the th (that is what a screen reader announces); the
// button inside it is the control, so keyboard users get the same affordance
// without a click handler on a non-interactive cell.
function applySortHeaders() {
  for (const th of document.querySelectorAll('#mlis-table th[aria-sort]')) {
    const btn = th.querySelector('.sort-btn');
    const active = Boolean(btn) && btn.dataset.sort === sort.key;
    th.setAttribute('aria-sort', active ? (sort.dir === 'asc' ? 'ascending' : 'descending') : 'none');
    if (!btn) continue;
    btn.classList.toggle('sort-active', active);
    const ind = btn.querySelector('.sort-ind');
    if (ind) ind.textContent = active ? (sort.dir === 'asc' ? '\u25b2' : '\u25bc') : '';
  }
}

function wireSortHeaders() {
  for (const btn of document.querySelectorAll('#mlis-table .sort-btn')) {
    const key = btn.dataset.sort;
    if (!SORT_KEYS.includes(key)) continue;
    btn.addEventListener('click', () => {
      // Same header twice flips direction; a different header starts ascending.
      // There is no third "unsorted" state: the server order means nothing to a
      // reader, so it would only be a way to lose your place.
      if (sort.key === key) sort.dir = sort.dir === 'asc' ? 'desc' : 'asc';
      else sort = { key, dir: 'asc' };
      applySortHeaders();
      renderTable();
    });
  }
}

// Small soft sub-line inside a table cell (same shape as the manual-deletion
// rows' notes: the KServe app name under a deployment, the failure reason under
// a status).
function note(text, extraClass) {
  const el = document.createElement('div');
  el.className = 'md-row-note' + (extraClass ? ' ' + extraClass : '');
  el.textContent = text;
  el.title = text;
  return el;
}

function failureText(info) {
  if (!Array.isArray(info) || !info.length) return '';
  const parts = [];
  for (const item of info) {
    if (item === null || item === undefined) continue;
    if (typeof item === 'string') { parts.push(item); continue; }
    if (typeof item === 'object') {
      const reason = item.reason || item.code || '';
      const message = item.message || '';
      const text = reason && message && reason !== message ? reason + ': ' + message : (reason || message);
      parts.push(text || JSON.stringify(item));
      continue;
    }
    parts.push(String(item));
  }
  return parts.filter(Boolean).join('; ');
}

function copyEndpoint(endpoint, btn) {
  navigator.clipboard.writeText(endpoint).then(() => {
    btn.textContent = 'Copied!';
    setTimeout(() => { btn.textContent = 'Copy'; }, 1500);
  });
}

function actionButton(label, className, onClick) {
  const btn = document.createElement('button');
  btn.type = 'button';
  btn.className = className;
  btn.textContent = label;
  btn.addEventListener('click', onClick);
  return btn;
}

function buildRow(dep) {
  const tr = document.createElement('tr');

  // Name (+ the KServe app name underneath: it is what the user greps for in
  // the project namespace when a deployment misbehaves).
  const tdName = document.createElement('td');
  const nameEl = document.createElement('strong');
  nameEl.textContent = dep.name || dep.id || '(unnamed)';
  tdName.appendChild(nameEl);
  if (dep.native_app_name) tdName.appendChild(note(dep.native_app_name));
  tr.appendChild(tdName);

  const tdModel = document.createElement('td');
  tdModel.appendChild(document.createTextNode(modelLabel(dep) || '\u2014'));
  const version = modelVersionLabel(dep);
  if (version) {
    const versionEl = document.createElement('span');
    versionEl.className = 'mlis-version';
    versionEl.textContent = version;
    tdModel.appendChild(versionEl);
  }
  tr.appendChild(tdModel);

  // Project is the MLIS filing name; the namespace is what kubectl needs, so
  // it stays visible as the sub-line (they differ only by the project- prefix
  // but an operator debugging a pod needs the exact namespace).
  const tdProject = document.createElement('td');
  const project = dep.project || '';
  const namespace = dep.namespace || '';
  tdProject.appendChild(document.createTextNode(project || namespace || '\u2014'));
  if (namespace && namespace !== project) tdProject.appendChild(note(namespace));
  tr.appendChild(tdProject);

  const tdStatus = document.createElement('td');
  const chip = document.createElement('span');
  chip.className = 'backend-badge mlis-chip-' + statusKind(dep.status);
  chip.textContent = dep.status || 'Unknown';
  tdStatus.appendChild(chip);
  const failure = failureText(dep.failure_info);
  if (failure) tdStatus.appendChild(note(failure, 'mlis-failure'));
  tr.appendChild(tdStatus);

  // Auth is a property of the endpoint, not of the model: it comes from the
  // deployment's security.authenticationRequired and decides whether a client
  // needs a token at all.
  const tdAuth = document.createElement('td');
  if (dep.authentication_required === true) {
    const badge = document.createElement('span');
    badge.className = 'backend-badge';
    badge.textContent = 'Required';
    badge.title = 'The endpoint requires a bearer token (Istio RequestAuthentication + ezai-authz)';
    tdAuth.appendChild(badge);
  } else if (dep.authentication_required === false) {
    const badge = document.createElement('span');
    badge.className = 'backend-badge mlis-chip-warn';
    badge.textContent = 'Open';
    badge.title = 'The endpoint accepts unauthenticated requests';
    tdAuth.appendChild(badge);
  } else {
    tdAuth.textContent = '\u2014';
  }
  tr.appendChild(tdAuth);

  const tdEndpoint = document.createElement('td');
  if (dep.endpoint) {
    const wrap = document.createElement('div');
    wrap.className = 'pvc-wrap';
    const code = document.createElement('code');
    code.className = 'pvc-url';
    code.textContent = dep.endpoint;
    wrap.appendChild(code);
    const copy = document.createElement('button');
    copy.type = 'button';
    copy.className = 'copy-btn';
    copy.textContent = 'Copy';
    copy.addEventListener('click', () => copyEndpoint(dep.endpoint, copy));
    wrap.appendChild(copy);
    // The probe answers "will my credential get through?" without minting one:
    // it sends the caller's own token at the endpoint and reports the status.
    const test = document.createElement('button');
    test.type = 'button';
    test.className = 'copy-btn';
    test.textContent = 'Test';
    test.title = 'Call /v1/models and /health with YOUR token and report the status';
    wrap.appendChild(test);
    tdEndpoint.appendChild(wrap);
    const probeNote = document.createElement('div');
    probeNote.className = 'md-row-note mlis-probe-note';
    tdEndpoint.appendChild(probeNote);
    test.addEventListener('click', () => probeDeployment(dep, probeNote, test));
  } else {
    tdEndpoint.textContent = '\u2014';
  }
  tr.appendChild(tdEndpoint);

  const tdReplicas = document.createElement('td');
  const min = dep.min_replicas === null || dep.min_replicas === undefined ? '\u2014' : dep.min_replicas;
  const max = dep.max_replicas === null || dep.max_replicas === undefined ? '\u2014' : dep.max_replicas;
  tdReplicas.textContent = min + ' / ' + max;
  tr.appendChild(tdReplicas);

  const tdCanary = document.createElement('td');
  tdCanary.textContent = dep.traffic_percentage === null || dep.traffic_percentage === undefined
    ? '\u2014'
    : dep.traffic_percentage + '%';
  tr.appendChild(tdCanary);

  const tdPriority = document.createElement('td');
  const priorityName = dep.priority_class_name || '';
  if (priorityName) {
    tdPriority.appendChild(document.createTextNode(priorityName));
    const value = priorityValue(priorityName);
    if (value !== null) tdPriority.appendChild(note(String(value)));
  } else {
    tdPriority.textContent = 'Default';
    const defaultValue = defaultPriorityValue();
    if (defaultValue !== null) tdPriority.appendChild(note(MLIS_DEFAULT_PRIORITY_CLASS + ' ' + defaultValue));
    tdPriority.title = defaultValue === null
      ? 'No priority class override; MLIS applies its default'
      : 'No priority class override; MLIS applies ' + MLIS_DEFAULT_PRIORITY_CLASS;
  }
  tr.appendChild(tdPriority);

  // Actions exist only when the server will accept them. Pause/Resume follows
  // the goal status: MLIS resumes with Ready, not with a separate endpoint.
  const tdActions = document.createElement('td');
  if (status && status.writes_enabled) {
    const actions = document.createElement('div');
    actions.className = 'mlis-actions';
    const paused = String(dep.status || '').toLowerCase() === 'paused';
    actions.appendChild(actionButton(paused ? 'Resume' : 'Pause', 'action-btn progress-btn', () => {
      setGoal(dep, paused ? 'Ready' : 'Paused');
    }));
    actions.appendChild(actionButton('Edit', 'action-btn', () => { openEdit(dep); }));
    actions.appendChild(actionButton('Scale', 'action-btn', () => { openScale(dep); }));
    actions.appendChild(actionButton('Priority', 'action-btn', () => { openPriority(dep); }));
    if (tokenConfig.enabled) {
      actions.appendChild(actionButton('API token', 'action-btn', () => { openTokens(dep); }));
    }
    actions.appendChild(actionButton('Delete', 'action-btn delete-btn', () => { openDelete(dep); }));
    tdActions.appendChild(actions);
  } else {
    tdActions.textContent = '\u2014';
  }
  tr.appendChild(tdActions);
  return tr;
}

function renderPlaceholder(text) {
  tableBody.innerHTML = '';
  const tr = document.createElement('tr');
  const td = document.createElement('td');
  td.colSpan = 10;
  td.className = 'mlis-empty';
  td.textContent = text;
  tr.appendChild(td);
  tableBody.appendChild(tr);
}

function renderTable() {
  if (!deployments.length) {
    renderPlaceholder(status && status.writes_enabled
      ? 'No deployments yet. Use "Deploy model" to create one from a packaged MLIS model.'
      : 'No deployments.');
    return;
  }
  tableBody.innerHTML = '';
  const fragment = document.createDocumentFragment();
  for (const dep of sortedDeployments()) fragment.appendChild(buildRow(dep));
  tableBody.appendChild(fragment);
}

async function loadDeployments() {
  renderPlaceholder('Loading deployments...');
  try {
    const data = await apiFetch(DEPLOYMENTS_URL);
    deployments = Array.isArray(data.deployments) ? data.deployments : [];
    renderTable();
    setStatus('Loaded ' + deployments.length + ' deployment' + (deployments.length === 1 ? '' : 's') +
      ' \u00b7 ' + new Date().toLocaleTimeString(), 'ok');
  } catch (e) {
    deployments = [];
    renderPlaceholder('Deployments could not be loaded.');
    setStatus('Could not load deployments: ' + (e.message || e), 'error');
  }
}

async function refresh() {
  setBusy(true);
  await Promise.all([loadStatus(), loadPriorityClasses()]);
  applyWriteGate();
  await loadDeployments();
  setBusy(false);
}

// ---- Dialogs ----

const deployModal = document.getElementById('deploy-modal');
const deployForm = document.getElementById('deploy-form');
const deployCatalog = document.getElementById('deploy-catalog');
const deployModel = document.getElementById('deploy-model');
const deployName = document.getElementById('deploy-name');
const deployNameHint = document.getElementById('deploy-name-hint');
const deployNamespace = document.getElementById('deploy-namespace');
const deployProject = document.getElementById('deploy-project');
const deployAuth = document.getElementById('deploy-auth');
const deployMin = document.getElementById('deploy-min');
const deployMax = document.getElementById('deploy-max');
const deployMetric = document.getElementById('deploy-metric');
const deployTarget = document.getElementById('deploy-target');
const deployCanary = document.getElementById('deploy-canary');
const deployPipeline = document.getElementById('deploy-pipeline');
const deployPriority = document.getElementById('deploy-priority');
const deployPriorityNote = document.getElementById('deploy-priority-note');
const deployArgs = document.getElementById('deploy-args');
const deployEnv = document.getElementById('deploy-env');
const deployError = document.getElementById('deploy-error');
const deploySubmit = document.getElementById('deploy-submit');

const scaleModal = document.getElementById('scale-modal');
const scaleError = document.getElementById('scale-error');
const scaleGo = document.getElementById('scale-go');

const priorityModal = document.getElementById('priority-modal');
const priorityError = document.getElementById('priority-error');
const priorityGo = document.getElementById('priority-go');
const prioritySelect = document.getElementById('priority-class');

const deleteModal = document.getElementById('delete-modal');
const deleteError = document.getElementById('delete-error');
const deleteConfirm = document.getElementById('delete-confirm');
const deleteGo = document.getElementById('delete-go');

const editModal = document.getElementById('edit-modal');
const editError = document.getElementById('edit-error');
const editModelSelect = document.getElementById('edit-model');
const editGo = document.getElementById('edit-go');

// ---- API tokens ----
//
// The mint is admin-only and the token is shown exactly once: this dialog never
// stores it, and the list is re-read from the server every time it opens. The
// four objects behind it (ServiceAccount, token, EzPolicy, EzPolicyBinding) are
// documented in endpoint_tokens.py.
const TOKENS_URL = '/api/endpoint-tokens';  // nosemgrep: AEGIS-SAST-015  REST route path, not a token
const tokenModal = document.getElementById('token-modal');
const tokenError = document.getElementById('token-error');
const tokenList = document.getElementById('token-list');
const tokenResult = document.getElementById('token-result');
const tokenValue = document.getElementById('token-value');
const tokenMint = document.getElementById('token-mint');
const tokenCopy = document.getElementById('token-copy');
const tokenDays = document.getElementById('token-days');
let tokenTarget = null;
let tokenConfig = { enabled: false, default_days: 30, max_days: 365 };

// ---- Deployment name rules ----
//
// The name becomes the InferenceService name and the endpoint's first label, so
// it must be a DNS-1123 label. Anything else is accepted by MLIS and then fails
// in the controller with nothing in the UI to explain it, so it is enforced here
// while the operator types -- and again on the server, which is the real gate.
const DNS_LABEL = /^[a-z0-9]([-a-z0-9]*[a-z0-9])?$/;

function slugName(raw) {
  return String(raw === null || raw === undefined ? '' : raw)
    .toLowerCase()
    .replace(/[^a-z0-9-]+/g, '-')
    .replace(/-{2,}/g, '-')
    .replace(/^-+/, '')
    .slice(0, 63);
}

function nameProblem(value) {
  if (!value) return '';
  if (value.length > 63) return 'Name must be 63 characters or fewer.';
  if (!DNS_LABEL.test(value)) return 'Name must end with a letter or digit: a trailing dash is not allowed.';
  return '';
}

function refreshNameHint() {
  const problem = nameProblem(deployName.value);
  deployNameHint.textContent = problem
    || 'Lowercase letters, digits and dashes. This becomes the endpoint\'s first label.';
  deployNameHint.className = 'field-note' + (problem ? ' field-note-error' : '');
  // Native validation carries the same sentence, so pressing Enter shows it
  // instead of the browser's generic pattern message.
  deployName.setCustomValidity(problem);
}

deployName.addEventListener('input', () => {
  const atEnd = deployName.selectionStart === deployName.value.length;
  const next = slugName(deployName.value);
  if (next !== deployName.value) {
    deployName.value = next;
    if (atEnd) deployName.setSelectionRange(next.length, next.length);
  }
  refreshNameHint();
});

deployName.addEventListener('blur', () => {
  // A dash is fine inside the name but never at the end, so finish the field
  // rather than flagging it.
  const trimmed = deployName.value.replace(/-+$/, '');
  if (trimmed !== deployName.value) deployName.value = trimmed;
  refreshNameHint();
});

let scaleTarget = null;
let priorityTarget = null;
let deleteTarget = null;
let editTarget = null;
// Snapshot of the form as opened. The PUT is a diff against THIS, not against
// the deployment object: the dialog may show defaults for fields MLIS did not
// report, and "unchanged" has to mean "the operator did not touch it".
let editInitial = null;
let editModels = [];

function openModal(modal) { modal.hidden = false; }
function closeModal(modal) { modal.hidden = true; }

function showError(el, text) {
  el.textContent = text;
  el.hidden = false;
}

function hideError(el) {
  el.hidden = true;
  el.textContent = '';
}

const MODALS = [deployModal, scaleModal, priorityModal, deleteModal, editModal, tokenModal];
for (const modal of MODALS) {
  modal.querySelector('.modal-close').addEventListener('click', () => closeModal(modal));
  modal.querySelector('.modal-backdrop').addEventListener('click', () => closeModal(modal));
}
document.addEventListener('keydown', (e) => {
  if (e.key !== 'Escape') return;
  for (const modal of MODALS) closeModal(modal);
});

function integerOrNull(value) {
  const raw = String(value === null || value === undefined ? '' : value).trim();
  if (raw === '') return null;
  const n = Number(raw);
  return Number.isInteger(n) ? n : null;
}

// ---- Pause / Resume ----
//
// MLIS models pause as a goal status: Paused stops the workload, Ready resumes
// it. There is no separate pause endpoint, and the row is re-read afterwards
// because the transition is asynchronous.
async function setGoal(dep, goal) {
  const verb = goal === 'Paused' ? 'Pause' : 'Resume';
  const label = dep.name || dep.id;
  setStatus(verb + ' ' + label + '...', '');
  try {
    await apiFetch(DEPLOYMENTS_URL + '/' + encodeURIComponent(dep.id), {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ goal_status: goal }),
    });
    await refresh();
    setStatus(verb + ' requested for ' + label + '.', 'ok');
  } catch (e) {
    setStatus(verb + ' failed for ' + label + ': ' + (e.message || e), 'error');
  }
}

// ---- Scale ----
//
// The normalized deployment carries the replica bounds but not the autoscaling
// metric/target MLIS stores, so the dialog shows rps/0 as the values that will
// be sent and says so -- silently re-sending a different metric would change
// more than the operator asked for.
function openScale(dep) {
  scaleTarget = dep;
  document.getElementById('scale-name').textContent = dep.name || dep.id || '';
  document.getElementById('scale-min').value = dep.min_replicas === null || dep.min_replicas === undefined ? '' : dep.min_replicas;
  document.getElementById('scale-max').value = dep.max_replicas === null || dep.max_replicas === undefined ? '' : dep.max_replicas;
  document.getElementById('scale-metric').value = dep.metric || 'rps';
  document.getElementById('scale-target').value = dep.target === null || dep.target === undefined ? 0 : dep.target;
  hideError(scaleError);
  openModal(scaleModal);
}

async function applyScale() {
  const dep = scaleTarget;
  if (!dep) return;
  const min = integerOrNull(document.getElementById('scale-min').value);
  const max = integerOrNull(document.getElementById('scale-max').value);
  const target = integerOrNull(document.getElementById('scale-target').value);
  const metric = document.getElementById('scale-metric').value.trim() || 'rps';
  if (min === null || min < 0) { showError(scaleError, 'Min replicas must be a whole number (0 or more).'); return; }
  if (max === null || max < 0) { showError(scaleError, 'Max replicas must be a whole number (0 or more).'); return; }
  if (max < min) { showError(scaleError, 'Max replicas cannot be smaller than min replicas.'); return; }
  if (target === null) { showError(scaleError, 'Autoscaling target must be a whole number (0 for none).'); return; }
  const label = dep.name || dep.id;
  scaleGo.disabled = true;
  hideError(scaleError);
  try {
    await apiFetch(DEPLOYMENTS_URL + '/' + encodeURIComponent(dep.id), {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        auto_scaling: { min_replicas: min, max_replicas: max, metric: metric, target: target },
      }),
    });
    closeModal(scaleModal);
    await refresh();
    setStatus('Scaled ' + label + ' to ' + min + '-' + max + ' replicas.', 'ok');
  } catch (e) {
    showError(scaleError, 'Scale failed: ' + (e.message || e));
  } finally {
    scaleGo.disabled = false;
  }
}

// ---- Priority ----
//
// A priority change is a pod-template change: MLIS reconciles it into the
// InferenceService and Knative rolls a new pod. The row is re-read afterwards
// because the rollout is asynchronous.
function openPriority(dep) {
  priorityTarget = dep;
  document.getElementById('priority-name').textContent = dep.name || dep.id || '';
  fillPrioritySelect(prioritySelect, dep.priority_class_name || '', document.getElementById('priority-note'));
  hideError(priorityError);
  openModal(priorityModal);
}

async function applyPriority() {
  const dep = priorityTarget;
  if (!dep) return;
  const value = prioritySelect.value || '';
  if (value === (dep.priority_class_name || '')) {
    showError(priorityError, 'No change to apply.');
    return;
  }
  const label = dep.name || dep.id;
  priorityGo.disabled = true;
  hideError(priorityError);
  try {
    await apiFetch(DEPLOYMENTS_URL + '/' + encodeURIComponent(dep.id), {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ priority_class_name: value }),
    });
    closeModal(priorityModal);
    await refresh();
    setStatus('Priority updated for ' + label + '.', 'ok');
  } catch (e) {
    showError(priorityError, 'Priority update failed: ' + (e.message || e));
  } finally {
    priorityGo.disabled = false;
  }
}

// ---- Edit ----
//
// The MLIS PUT is a partial update, so this dialog sends only the fields that
// actually changed. That is not politeness: re-sending the packaged model reads
// as a model change and starts a rollout, and re-sending an untouched
// autoscaling block rewrites a policy the operator never opened.
function linesToList(text) {
  return String(text || '').split('\n').map((line) => line.trim()).filter(Boolean);
}

function listToLines(list) {
  return Array.isArray(list) ? list.join('\n') : '';
}

function kvToLines(map) {
  if (!map || typeof map !== 'object') return '';
  return Object.keys(map).sort().map((key) => key + '=' + map[key]).join('\n');
}

function readEditForm() {
  return {
    model_id: editModelSelect.value,
    authentication_required: document.getElementById('edit-auth').checked,
    canary_traffic_percent: integerOrNull(document.getElementById('edit-canary').value),
    min_replicas: integerOrNull(document.getElementById('edit-min').value),
    max_replicas: integerOrNull(document.getElementById('edit-max').value),
    metric: document.getElementById('edit-metric').value.trim(),
    target: integerOrNull(document.getElementById('edit-target').value),
    arguments: linesToList(document.getElementById('edit-args').value),
    environment: parseKv(document.getElementById('edit-env').value),
  };
}

async function openEdit(dep) {
  editTarget = dep;
  document.getElementById('edit-name').textContent = dep.name || dep.id || '';
  document.getElementById('edit-auth').checked = dep.authentication_required !== false;
  document.getElementById('edit-canary').value = orDefault(dep.canary_traffic_percent, orDefault(dep.traffic_percentage, 100));
  // MLIS always reports the autoscaling block, but a deployment that has not
  // reconciled yet may not: fall back to its fixed-1 defaults so an untouched
  // form is valid and produces no diff.
  document.getElementById('edit-min').value = orDefault(dep.min_replicas, 1);
  document.getElementById('edit-max').value = orDefault(dep.max_replicas, 1);
  document.getElementById('edit-metric').value = dep.metric || 'rps';
  document.getElementById('edit-target').value = orDefault(dep.target, 0);
  document.getElementById('edit-args').value = listToLines(dep.arguments);
  document.getElementById('edit-env').value = kvToLines(dep.environment);
  hideError(editError);
  // Re-enable: a previous successful save left the button disabled as a
  // double-submit guard, and the dialog is reused for the next row.
  editGo.disabled = false;
  editModelSelect.innerHTML = '';
  editModelSelect.disabled = true;
  openModal(editModal);
  await fillEditModels(dep);
  // Snapshot AFTER the picker settles: the select is part of the form, and a
  // snapshot taken before it is populated would make every save look like a
  // model change.
  editInitial = readEditForm();
}

async function fillEditModels(dep) {
  try {
    const data = await apiFetch(MODELS_URL);
    editModels = Array.isArray(data.models) ? data.models : [];
  } catch (e) {
    editModels = [];
  }
  editModelSelect.innerHTML = '';
  // Default is "keep what is deployed": switching the model is the one edit
  // that changes what serves traffic, so it must never be a side effect of
  // opening the dialog and saving a replica count.
  const keep = document.createElement('option');
  keep.value = '';
  keep.textContent = 'Keep current model (' + (modelLabel(dep) || 'unknown') +
    (modelVersionLabel(dep) ? ' ' + modelVersionLabel(dep) : '') + ')';
  editModelSelect.appendChild(keep);
  for (const model of editModels) {
    const option = document.createElement('option');
    option.value = model.id;
    option.textContent = model.name + (model.version ? ' v' + model.version : '') +
      (model.image ? ' - ' + model.image : '');
    editModelSelect.appendChild(option);
  }
  editModelSelect.value = '';
  editModelSelect.disabled = editModels.length === 0;
}

async function applyEdit() {
  const dep = editTarget;
  if (!dep || !editInitial) return;
  const form = readEditForm();
  const canary = form.canary_traffic_percent;
  if (canary === null || canary < 0 || canary > 100) {
    showError(editError, 'Canary traffic must be a whole percentage between 0 and 100.');
    return;
  }
  const min = form.min_replicas;
  const max = form.max_replicas;
  if (min === null || min < 0 || max === null || max < 0) {
    showError(editError, 'Replicas must be whole numbers (0 or more).');
    return;
  }
  if (max < min) {
    showError(editError, 'Max replicas cannot be smaller than min replicas.');
    return;
  }
  if (form.target === null) {
    showError(editError, 'Autoscaling target must be a whole number (0 for none).');
    return;
  }
  const body = {};
  if (form.model_id && form.model_id !== editInitial.model_id) body.model_id = form.model_id;
  if (form.authentication_required !== editInitial.authentication_required) {
    body.authentication_required = form.authentication_required;
  }
  if (canary !== editInitial.canary_traffic_percent) body.canary_traffic_percent = canary;
  const metric = form.metric || 'rps';
  const scalingChanged = min !== editInitial.min_replicas
    || max !== editInitial.max_replicas
    || metric !== (editInitial.metric || 'rps')
    || form.target !== editInitial.target;
  if (scalingChanged) {
    body.auto_scaling = { min_replicas: min, max_replicas: max, metric: metric, target: form.target };
  }
  if (!sameList(form.arguments, editInitial.arguments)) body.arguments = form.arguments;
  if (!sameKv(form.environment, editInitial.environment)) body.environment = form.environment;
  if (!Object.keys(body).length) {
    showError(editError, 'No changes to save.');
    return;
  }
  editGo.disabled = true;
  hideError(editError);
  try {
    await apiFetch(DEPLOYMENTS_URL + '/' + encodeURIComponent(dep.id), {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    closeModal(editModal);
    await refresh();
    setStatus('Saved changes to ' + (dep.name || dep.id) + '.', 'ok');
  } catch (e) {
    showError(editError, 'Save failed: ' + (e.message || e));
    editGo.disabled = false;
  }
}


// ---- Delete ----
//
// Typed confirmation of the exact deployment name: this deletes the workload
// and releases its GPUs, and MLIS refuses while the deployment is still in use
// -- that refusal is shown in the dialog rather than closing it.
function openDelete(dep) {
  deleteTarget = dep;
  document.getElementById('delete-name').textContent = dep.name || dep.id || '';
  deleteConfirm.value = '';
  deleteGo.disabled = true;
  hideError(deleteError);
  openModal(deleteModal);
  deleteConfirm.focus();
}

deleteConfirm.addEventListener('input', () => {
  const expected = deleteTarget ? (deleteTarget.name || deleteTarget.id || '') : '';
  deleteGo.disabled = !expected || deleteConfirm.value !== expected;
});

async function deleteDeployment() {
  const dep = deleteTarget;
  if (!dep) return;
  const label = dep.name || dep.id;
  deleteGo.disabled = true;
  hideError(deleteError);
  try {
    await apiFetch(DEPLOYMENTS_URL + '/' + encodeURIComponent(dep.id), { method: 'DELETE' });
    closeModal(deleteModal);
    await refresh();
    setStatus('Deleted deployment ' + label + '.', 'ok');
  } catch (e) {
    showError(deleteError, 'Delete failed: ' + (e.message || e));
    deleteGo.disabled = false;
  }
}

// ---- Deploy dialog ----
//
// Two sources feed the dialog: /api/catalog supplies the configuration a model
// was pushed with (arguments, environment, project), /api/mlis/models supplies
// the packaged model MLIS will actually serve. They are loaded lazily on first
// open and retried on the next open after a failure, so a transient error does
// not poison the dialog for the rest of the page's life.
let catalogPicker = null;
let packagedModels = null;
let lastModelName = '';

function catalogIndex(tree) {
  const index = new Map();
  const groups = [];
  for (const lab of tree || []) {
    for (const model of lab.models || []) {
      const options = [];
      for (const cfg of model.configs || []) {
        const entry = cfg.entry;
        if (!entry || !entry.catalog_id) continue;
        index.set(entry.catalog_id, entry);
        options.push({ id: entry.catalog_id, label: cfg.label || entry.name });
      }
      if (options.length) groups.push({ label: lab.name + ' \u2014 ' + model.name, options: options });
    }
  }
  return { index: index, groups: groups };
}

function fillCatalogSelect() {
  deployCatalog.innerHTML = '';
  const none = document.createElement('option');
  none.value = '';
  none.textContent = 'No catalog entry \u2014 fill the fields manually';
  deployCatalog.appendChild(none);
  for (const group of catalogPicker.groups) {
    const optgroup = document.createElement('optgroup');
    optgroup.label = group.label;
    for (const item of group.options) {
      const option = document.createElement('option');
      option.value = item.id;
      option.textContent = item.label;
      optgroup.appendChild(option);
    }
    deployCatalog.appendChild(optgroup);
  }
  deployCatalog.disabled = false;
}

async function loadCatalogPicker() {
  if (catalogPicker !== null) {
    fillCatalogSelect();
    return;
  }
  try {
    const data = await apiFetch(CATALOG_URL);
    catalogPicker = catalogIndex(data.tree);
    fillCatalogSelect();
  } catch (e) {
    deployCatalog.innerHTML = '<option value="">Catalog unavailable \u2014 fill the form manually</option>';
    deployCatalog.disabled = true;
    showError(deployError, 'Catalog picker unavailable: ' + (e.message || e));
  }
}

function fillModelSelect() {
  deployModel.innerHTML = '';
  if (!packagedModels.length) {
    const option = document.createElement('option');
    option.value = '';
    option.textContent = 'No packaged models \u2014 push one from the Model Catalog first';
    deployModel.appendChild(option);
    deployModel.disabled = true;
    deploySubmit.disabled = true;
    return;
  }
  const placeholder = document.createElement('option');
  placeholder.value = '';
  placeholder.textContent = 'Select a packaged model...';
  deployModel.appendChild(placeholder);
  for (const model of packagedModels) {
    const option = document.createElement('option');
    option.value = model.id || '';
    const version = model.version === null || model.version === undefined ? '' : ' v' + model.version;
    option.textContent = (model.name || model.id) + version + (model.project ? ' \u00b7 ' + model.project : '');
    deployModel.appendChild(option);
  }
  deployModel.disabled = false;
  deploySubmit.disabled = false;
}

async function loadModelPicker() {
  try {
    const data = await apiFetch(MODELS_URL);
    packagedModels = Array.isArray(data.models) ? data.models : [];
    fillModelSelect();
  } catch (e) {
    deployModel.innerHTML = '<option value="">Packaged models unavailable</option>';
    deployModel.disabled = true;
    deploySubmit.disabled = true;
    showError(deployError, 'Packaged models unavailable: ' + (e.message || e));
  }
}

function selectedModel() {
  if (!packagedModels) return null;
  return packagedModels.find((model) => model.id === deployModel.value) || null;
}

// MLIS names a packaged model "<name>.v<version>"; the create body accepts that
// string as a fallback for model_id, so send both (model_id wins server-side).
function modelString(model) {
  const version = model.version === null || model.version === undefined ? '' : '.v' + model.version;
  return (model.name || '') + version;
}

function parseKv(text) {
  const obj = {};
  for (const line of text.split('\n')) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    const idx = trimmed.indexOf('=');
    if (idx === -1) continue;
    obj[trimmed.slice(0, idx).trim()] = trimmed.slice(idx + 1).trim();
  }
  return obj;
}

function selectModelFor(name) {
  const wanted = String(name || '').toLowerCase();
  let chosen = null;
  for (const model of packagedModels || []) {
    if (String(model.name || '').toLowerCase() === wanted) { chosen = model; break; }
  }
  deployModel.value = chosen ? (chosen.id || '') : '';
  // Remember which model the name came from, so a later manual model change
  // still renames an auto-filled name (a typed name is left alone).
  lastModelName = chosen ? slugName(chosen.name) : '';
}

function prefillFromEntry(entry) {
  // The entry name is a human label ("DeepSeek-V4.1-Flash-sglang"), not a DNS
  // label: slug it so the prefilled name is one MLIS can actually create.
  deployName.value = slugName(entry.name);
  // Arguments and environment are deliberately NOT prefilled from the entry:
  // they already travelled into the packaged model at push time, and the
  // deployment's own fields are ADDITIONS to that recipe (MLIS's Advanced tab
  // appends them to the service command line). Copying the entry here would
  // send every flag twice.
  // PCAI files a project as project-<name>; MLIS wants the bare name. Accept
  // either spelling from the catalog and derive the other, the same rule the
  // catalog push applies server-side.
  const project = String(entry.project || '').trim();
  if (project.indexOf('project-') === 0) {
    deployNamespace.value = project;
    deployProject.value = project.slice('project-'.length);
  } else if (project) {
    deployNamespace.value = 'project-' + project;
    deployProject.value = project;
  }
  selectModelFor(entry.name);
  refreshNameHint();
}

async function openDeploy() {
  deployForm.reset();
  fillPrioritySelect(deployPriority, '', deployPriorityNote);
  deploySubmit.disabled = false;
  deployModel.disabled = true;
  deployCatalog.disabled = true;
  hideError(deployError);
  refreshNameHint();
  openModal(deployModal);
  await Promise.all([loadCatalogPicker(), loadModelPicker()]);
}

deployCatalog.addEventListener('change', () => {
  const entry = catalogPicker ? catalogPicker.index.get(deployCatalog.value) : null;
  if (entry) prefillFromEntry(entry);
});

deployModel.addEventListener('change', () => {
  const model = selectedModel();
  if (!model) return;
  // Follow the model only while the name is empty or still the previous
  // model's name: a name the operator typed is theirs.
  // The packaged-model name is a label, not a DNS label, so slug it on the way
  // in; a name the operator typed is theirs and is left alone.
  const slug = slugName(model.name);
  const current = deployName.value.trim();
  if (!current || current === lastModelName) deployName.value = slug;
  lastModelName = slug;
  refreshNameHint();
});

deployForm.addEventListener('submit', async (e) => {
  e.preventDefault();
  const model = selectedModel();
  if (!model) {
    showError(deployError, 'Pick a packaged model first \u2014 push one from the Model Catalog if the list is empty.');
    return;
  }
  const name = deployName.value.trim();
  if (!name) { showError(deployError, 'Name is required.'); return; }
  // The dialog blocks this natively too; the check stays because the form can
  // be submitted programmatically and because this message names the rule.
  const nameIssue = nameProblem(name);
  if (nameIssue) { showError(deployError, nameIssue); return; }
  const min = integerOrNull(deployMin.value);
  const max = integerOrNull(deployMax.value);
  if (min === null || min < 0 || max === null || max < 0) {
    showError(deployError, 'Replicas must be whole numbers (0 or more).');
    return;
  }
  if (max < min) { showError(deployError, 'Max replicas cannot be smaller than min replicas.'); return; }
  const target = integerOrNull(deployTarget.value);
  if (target === null) { showError(deployError, 'Autoscaling target must be a whole number (0 for none).'); return; }
  const canary = integerOrNull(deployCanary.value);
  if (canary === null || canary < 0 || canary > 100) {
    showError(deployError, 'Canary traffic must be a whole percentage between 0 and 100.');
    return;
  }
  const pipeline = integerOrNull(deployPipeline.value);
  if (pipeline === null || pipeline < 1) {
    showError(deployError, 'Pipeline parallel size must be a whole number (1 or more).');
    return;
  }
  const namespace = deployNamespace.value.trim();
  if (!DNS_LABEL.test(namespace) || namespace.length > 63) {
    showError(deployError, 'Namespace must be lowercase letters, digits and dashes, starting and ending with a letter or digit (max 63 characters).');
    return;
  }
  // Sent verbatim, and normally left empty: MLIS derives the project from the
  // namespace, and PCAI 1.10 rejects an explicit project on create
  // ('assigning a resource to project <name> is not supported'). Deriving it
  // here is what made the dialog fail on 1.10 even after the field was cleared.
  const project = deployProject.value.trim();
  const body = {
    model_id: model.id,
    model: modelString(model),
    name: name,
    namespace: namespace,
    project: project,
    authentication_required: deployAuth.checked,
    auto_scaling: {
      min_replicas: min,
      max_replicas: max,
      metric: deployMetric.value.trim() || 'rps',
      target: target,
    },
    canary_traffic_percent: canary,
    goal_status: 'Ready',
    environment: parseKv(deployEnv.value),
    arguments: deployArgs.value.split('\n').map((line) => line.trim()).filter(Boolean),
    pipeline_parallel_size: pipeline,
    priority_class_name: deployPriority.value || '',
  };
  deploySubmit.disabled = true;
  hideError(deployError);
  try {
    const data = await apiFetch(DEPLOYMENTS_URL, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    const created = (data && data.deployment) || {};
    closeModal(deployModal);
    await refresh();
    const label = created.name || name;
    if (created.id && !deployments.some((dep) => dep.id === created.id)) {
      // MLIS answered 201, so the row exists -- but the list it returns for this
      // token does not contain it, because a token only sees the projects it
      // belongs to. Saying so beats an empty table that reads as "nothing happened".
      setStatus('MLIS created ' + label + ' but does not list it for this token \u2014 the deployment exists; check the project membership or the MLIS database.', 'warn');
    } else {
      setStatus('Deployment ' + label + ' requested \u2014 MLIS will start it as the model image is pulled.', 'ok');
    }
  } catch (err) {
    showError(deployError, 'Deploy failed: ' + (err.message || err));
    deploySubmit.disabled = false;
  }
});

// ---- API token dialog ----

async function loadTokenConfig() {
  // The page must not offer an action this deployment cannot serve, so the
  // gate is read from the server instead of being baked into the template.
  try {
    const data = await apiFetch(TOKENS_URL + '/config');
    tokenConfig = Object.assign({ enabled: false, default_days: 30, max_days: 365 }, data || {});
  } catch (e) {
    tokenConfig = { enabled: false, default_days: 30, max_days: 365 };
  }
  tokenDays.max = String(tokenConfig.max_days || 365);
  tokenDays.value = String(tokenConfig.default_days || 30);
}

function renderTokens(tokens) {
  tokenList.innerHTML = '';
  if (!tokens.length) {
    tokenList.textContent = 'No tokens for this endpoint.';  // nosemgrep: AEGIS-SAST-015  UI copy, not a credential
    return;
  }
  for (const token of tokens) {
    const row = document.createElement('div');
    row.className = 'token-row';
    const label = document.createElement('span');
    label.textContent = token.service_account + ' \u2014 expires ' + (token.expires_at || 'unknown');
    row.appendChild(label);
    row.appendChild(actionButton('Revoke', 'action-btn delete-btn', () => { revokeToken(token.service_account); }));
    tokenList.appendChild(row);
  }
}

async function loadTokens() {
  const dep = tokenTarget;
  if (!dep) return;
  try {
    const data = await apiFetch(TOKENS_URL + '?deployment_id=' + encodeURIComponent(dep.id));
    renderTokens((data && data.tokens) || []);
  } catch (e) {
    tokenList.textContent = 'Could not read the token list: ' + (e.message || e);
  }
}

async function openTokens(dep) {
  tokenTarget = dep;
  document.getElementById('token-endpoint').textContent = dep.name || dep.id || '';
  hideError(tokenError);
  tokenResult.hidden = true;
  tokenValue.textContent = '';
  tokenMint.disabled = false;
  tokenList.textContent = 'Loading\u2026';  // nosemgrep: AEGIS-SAST-015  UI copy, not a credential
  openModal(tokenModal);
  await loadTokens();
}

async function mintToken() {
  const dep = tokenTarget;
  if (!dep) return;
  const days = integerOrNull(tokenDays.value);
  if (days === null || days < 1) {
    showError(tokenError, 'Lifetime must be a whole number of days (1 or more).');
    return;
  }
  tokenMint.disabled = true;
  hideError(tokenError);
  tokenResult.hidden = true;
  try {
    const data = await apiFetch(TOKENS_URL, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ deployment_id: dep.id, days: days }),
    });
    const minted = (data && data.token) || {};
    tokenValue.textContent = minted.token || '';
    tokenResult.hidden = false;
    await loadTokens();
    setStatus('Token minted for ' + (dep.name || dep.id) + ' \u2014 copy it now.', 'ok');
  } catch (e) {
    showError(tokenError, 'Generate failed: ' + (e.message || e));
  } finally {
    tokenMint.disabled = false;
  }
}

async function revokeToken(serviceAccount) {
  hideError(tokenError);
  try {
    await apiFetch(TOKENS_URL + '/' + encodeURIComponent(serviceAccount), { method: 'DELETE' });
    await loadTokens();
    setStatus('Revoked ' + serviceAccount + '.', 'ok');
  } catch (e) {
    showError(tokenError, 'Revoke failed: ' + (e.message || e));
  }
}

tokenMint.addEventListener('click', mintToken);
document.getElementById('token-cancel').addEventListener('click', () => closeModal(tokenModal));
tokenCopy.addEventListener('click', () => {
  const text = tokenValue.textContent || '';
  if (!text) return;
  // The clipboard API needs a secure context; the <pre> stays selectable for
  // the sites that reach this page over plain HTTP.
  navigator.clipboard.writeText(text).then(() => {
    tokenCopy.textContent = 'Copied!';  // nosemgrep: AEGIS-SAST-015  UI copy, not a credential
    setTimeout(() => { tokenCopy.textContent = 'Copy'; }, 1500);
  });
});

// ---- Wiring ----
deployBtn.addEventListener('click', () => {
  if (deployBtn.disabled) return;
  openDeploy();
});
refreshBtn.addEventListener('click', refresh);
scaleGo.addEventListener('click', applyScale);
priorityGo.addEventListener('click', applyPriority);
deleteGo.addEventListener('click', deleteDeployment);
document.getElementById('scale-cancel').addEventListener('click', () => closeModal(scaleModal));
document.getElementById('priority-cancel').addEventListener('click', () => closeModal(priorityModal));
document.getElementById('delete-cancel').addEventListener('click', () => closeModal(deleteModal));
document.getElementById('edit-cancel').addEventListener('click', () => closeModal(editModal));
editGo.addEventListener('click', applyEdit);

wireSortHeaders();
applySortHeaders();
// The token gate comes from the server, so the first render already knows
// whether to offer the action.
loadTokenConfig().then(refresh);
