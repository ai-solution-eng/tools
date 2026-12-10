// ---- MLIS packaged models ----
//
// A packaged model is the versioned recipe MLIS deploys. Reads come from the
// AIOLI packaged_models table through /api/mlis/packaged-models (the row IS the
// object, and it carries every column the edit dialog needs); edits and deletes
// go through MLIS so its own versioning and cleanup stay authoritative.
//
// Two invariants shape this file:
//
//   * An edit is a NEW VERSION, not a mutation. The PUT re-runs the push
//     planner and lands as v<latest+1>, so every mutation re-reads the list
//     instead of patching the row it touched: a patched row would show the old
//     version's values under the new version's number.
//   * The delete guard is the deployment association, and it is per VERSION
//     (v16 may be free while v14 serves traffic). `deployed: null` means the
//     association could not be read; it is treated exactly like "in use" and
//     is never selectable, because the moment "unknown" renders as "unused"
//     the guard is gone. The server re-checks every id, but a UI that offers
//     the action is already wrong.

const STATUS_URL = '/api/mlis/status';
const MODELS_URL = '/api/mlis/packaged-models';
const BULK_URL = MODELS_URL + '/bulk-delete';
// Server-side cap on one bulk call. The page refuses to build a larger one
// instead of letting a confirmed action die as a 422 afterwards.
const BULK_MAX = 100;
// The Model Catalog is a prefill source for the create dialog only, so it is
// read on that dialog's first open instead of on every page load.
const CATALOG_URL = '/api/catalog';

const bannerEl = document.getElementById('mlis-banner');
const msgEl = document.getElementById('mlis-msg');
const tableBody = document.querySelector('#pm-table tbody');
const refreshBtn = document.getElementById('pm-refresh');
const newBtn = document.getElementById('pm-new-btn');
const ctlStatus = document.getElementById('pm-ctl-status');
const readonlyEl = document.getElementById('mlis-readonly');
const searchInput = document.getElementById('pm-search');
const searchClear = document.getElementById('pm-search-clear');
const searchSummary = document.getElementById('pm-search-summary');
const selectUndeployedBtn = document.getElementById('pm-select-undeployed');
const deleteSelectedBtn = document.getElementById('pm-delete-selected');
const selectionEl = document.getElementById('pm-selection');

// Last /api/mlis/status response (the write gate and the banner's reason) and
// the last packaged-model list (the table, the edit forms and the bulk plan).
let status = null;
let models = [];
// False while the list is unavailable: an empty table then means "we could not
// read it", which must not be spelled the same way as "nothing is pushed yet".
let modelsLoaded = false;
// Selected version ids. The Set is the source of truth; checkboxes are a view
// of it, because the table re-renders on every refresh and search keystroke and
// DOM-only state would silently drop or keep stale selections across renders.
const selectedIds = new Set();

function esc(s) {
  const d = document.createElement('div');
  d.textContent = String(s === null || s === undefined ? '' : s);
  return d.innerHTML;
}

// Every fetch on this page goes through here so the server's {"detail": ...}
// reaches the user verbatim: the writes gate, the 401 token message, the 409
// "still referenced by a deployment" refusal and MLIS's own error text are all
// actionable, while "HTTP 409" is not.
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

// Inline status next to the controls, mirrored into #mlis-msg below the search
// box (same split as deployments.js: the controls sit at the top, the table's
// own message line under them).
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
// Same two shapes as the deployments page (unreachable = red with the reason and
// the value to change, reachable = a quiet line), because this is the same
// feature family and an operator should not have to learn a second banner.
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
    bannerEl.innerHTML = 'MLIS has no API URL (<code>mlis.apiUrl</code> is empty), so packaged models cannot be listed.';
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
  const bits = ['MLIS API <code>' + esc(status.api_url || '(not set)') + '</code>'];
  // Count only what was actually read: the status payload's count is the
  // DEPLOYMENT count, and reusing it here would label this table with a number
  // that describes a different page.
  if (modelsLoaded) {
    if (!models.length) {
      bits.push('no packaged models yet');
    } else {
      const names = groupModels().length;
      bits.push(models.length + ' version' + (models.length === 1 ? '' : 's') +
        ' across ' + names + ' model' + (names === 1 ? '' : 's'));
    }
  }
  bits.push(status.writes_enabled ? 'writes enabled' : 'writes disabled \u2014 read-only');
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

// Why no write action can be offered right now, in the operator's terms. Same
// ladder as deployments.js so the two pages explain an outage identically.
function writeBlockedReason() {
  if (!status) return 'MLIS status is unavailable \u2014 see the banner above';
  if (!status.enabled) return 'MLIS integration is disabled on this deployment (mlis.enabled=false)';
  if (!status.configured) return 'MLIS has no API URL (mlis.apiUrl is empty)';
  if (!status.writes_enabled) return 'MLIS writes are disabled on this deployment (set mlis.writes.enabled=true)';
  if (!status.reachable) return 'MLIS is unreachable right now \u2014 see the status banner above';
  return '';
}

function canWrite() {
  return writeBlockedReason() === '';
}

// The read-only notice is about the write gate only: an unreachable or
// unconfigured MLIS is already explained by the banner, and claiming "writes
// are disabled" there would name the wrong cause.
function applyWriteGate() {
  readonlyEl.hidden = !(status && status.enabled && status.configured && status.reachable) || status.writes_enabled;
  // Creating a model is a write like any other, so the control names the same
  // gate the bulk buttons use instead of repeating the ladder; and a disabled
  // button always carries its reason, never an empty title.
  const blocked = writeBlockedReason();
  newBtn.disabled = blocked !== '';
  newBtn.title = blocked || 'Author a new packaged-model recipe';
  syncBulkUi();
}

// ---- Data ----

// A version's deployment association as one of three states. `deployed` is
// true / false / null (unknown); anything that is not a clean false counts as
// not-deletable so a malformed payload cannot open the delete path.
function deployState(item) {
  if (item && item.deployed === true) return 'deployed';
  if (item && item.deployed === false) return 'undeployed';
  return 'unknown';
}

function versionLabel(item) {
  return item && item.version !== null && item.version !== undefined ? 'v' + item.version : 'v?';
}

// "name vN" is the exact string the delete confirmation asks for and the
// label every message uses, so the operator can match it to the MLIS row.
function versionTitle(item) {
  return (item && (item.name || item.id) ? (item.name || item.id) : '') + ' ' + versionLabel(item);
}

function numOr(value, fallback) {
  const n = Number(value);
  return Number.isFinite(n) ? n : fallback;
}

function versionById(id) {
  return models.find((item) => item && item.id === id) || null;
}

// One entry per model NAME, versions newest first (the dropdown's order and
// the "latest" the edit dialog promises to append to). Names are sorted with
// numeric collation so qwen3.8-27b sorts before qwen3.8-100b and glm-5 before
// glm-53 -- the same comparator the deployments table uses.
function groupModels() {
  const byName = new Map();
  for (const item of models) {
    const name = String((item && item.name) || (item && item.id) || '(unnamed)');
    if (!byName.has(name)) byName.set(name, []);
    byName.get(name).push(item);
  }
  const groups = [];
  for (const [name, versions] of byName) {
    versions.sort((a, b) => numOr(b.version, -1) - numOr(a.version, -1));
    groups.push({ name: name, versions: versions });
  }
  groups.sort((a, b) => a.name.localeCompare(b.name, undefined, { numeric: true, sensitivity: 'base' }));
  return groups;
}

function groupOf(item) {
  return groupModels().find((group) => group.versions.some((v) => v.id === item.id)) || null;
}

function latestVersionOf(item) {
  const group = groupOf(item);
  if (!group) return numOr(item.version, 0);
  return group.versions.reduce((max, v) => Math.max(max, numOr(v.version, 0)), 0);
}

// ---- Table ----

// Small soft sub-line inside a cell (same shape as the deployments rows' notes:
// the deployment names under a status, the image's resource summary under it).
// ---- Column sorting ----
//
// Same contract as the Deployments table: the button in the header is the
// control, aria-sort on the th carries the state for screen readers, and the
// sort is page state so a refresh keeps it.
//
// A row here is a MODEL, not a version, so the version and image keys sort on
// the NEWEST version of each model -- the one the row opens on and the one the
// "latest vN" note names.  Re-sorting on every dropdown change would move rows
// out from under the cursor mid-selection.
const SORT_KEYS = ['model', 'version', 'edited', 'image'];
// Newest edit first: the question this page answers most often is "what changed
// recently", and MLIS itself lists by recency.
let sort = { key: 'edited', dir: 'desc' };

// Timestamps arrive as ISO strings from the AIOLI row.  A naive one (no zone)
// is UTC: Postgres timestamp columns here are written by MLIS in UTC, and
// letting the browser read it as local time would shift every value by the
// client offset -- which matters as soon as the page says "just now".
function parseTimestamp(value) {
  if (!value) return null;
  let text = String(value).trim();
  if (!/[Zz]|[+-]\d{2}:?\d{2}$/.test(text)) text += 'Z';
  const ts = Date.parse(text);
  return Number.isFinite(ts) ? ts : null;
}

function editedAt(item) {
  return parseTimestamp(item.updated_at || item.created_at);
}

// A row is a model, so its "last edited" is the most recent edit across ALL of
// its versions -- a description fix on v14 is still an edit to this model.  The
// value is stable while the operator changes the version dropdown.
function groupEditedAt(group) {
  let newest = null;
  for (const item of group.versions) {
    const ts = editedAt(item);
    if (ts !== null && (newest === null || ts > newest)) newest = ts;
  }
  return newest;
}

function relativeTime(ms) {
  if (ms === null) return '\u2014';
  const diff = Date.now() - ms;
  // A pod and a browser can disagree by seconds; never render a negative age.
  if (diff < 60000) return 'just now';
  const minutes = Math.round(diff / 60000);
  if (minutes < 60) return minutes + ' min ago';
  const hours = Math.round(minutes / 60);
  if (hours < 24) return hours + ' hour' + (hours === 1 ? '' : 's') + ' ago';
  const days = Math.round(hours / 24);
  if (days < 30) return days + ' day' + (days === 1 ? '' : 's') + ' ago';
  return new Date(ms).toLocaleDateString();
}


function sortValue(group, key) {
  const latest = group.versions[0] || {};
  switch (key) {
    case 'version': return [numOr(latest.version, -1)];
    case 'edited': {
      const ts = groupEditedAt(group);
      // No timestamp at all sorts last in both directions rather than first.
      return [ts === null ? -Infinity : ts];
    }
    case 'image': return [String(latest.image || '')];
    case 'model':
    default: return [String(group.name || '')];
  }
}

function compareGroups(a, b) {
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
  // Model name is the tie-break, always ascending: two models can share a
  // version number or an empty image, and the table must not reshuffle between
  // refreshes just because the API order changed.
  return String(a.name || '').localeCompare(String(b.name || ''), undefined, { numeric: true, sensitivity: 'base' });
}

function sortedGroups(groups) {
  return groups.slice().sort(compareGroups);
}

function applySortHeaders() {
  for (const th of document.querySelectorAll('#pm-table th[aria-sort]')) {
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
  for (const btn of document.querySelectorAll('#pm-table .sort-btn')) {
    const key = btn.dataset.sort;
    if (!SORT_KEYS.includes(key)) continue;
    btn.addEventListener('click', () => {
      if (sort.key === key) sort.dir = sort.dir === 'asc' ? 'desc' : 'asc';
      else sort = { key: key, dir: 'asc' };
      applySortHeaders();
      renderTable();
    });
  }
}


function note(text, extraClass) {
  const el = document.createElement('div');
  el.className = 'md-row-note' + (extraClass ? ' ' + extraClass : '');
  el.textContent = text;
  el.title = text;
  return el;
}

function actionButton(label, className, onClick) {
  const btn = document.createElement('button');
  btn.type = 'button';
  btn.className = className;
  btn.textContent = label;
  btn.addEventListener('click', onClick);
  return btn;
}

function copyText(text, btn) {
  navigator.clipboard.writeText(text).then(() => {
    btn.textContent = 'Copied!';
    setTimeout(() => { btn.textContent = 'Copy'; }, 1500);
  });
}

// Request/limit pair as one readable token: equal values collapse ("4", not
// "4/4") because most rows set both, and a request with no limit reads as the
// request alone rather than as "2/undefined".
function pairText(request, limit) {
  const a = String(request === null || request === undefined ? '' : request).trim();
  const b = String(limit === null || limit === undefined ? '' : limit).trim();
  if (!a && !b) return '';
  if (!a) return b;
  if (!b || a === b) return a;
  return a + '/' + b;
}

// The one-line resource summary the contract asks for beside the image.
function resourcesSummary(resources) {
  const res = resources && typeof resources === 'object' ? resources : {};
  const parts = [];
  const cpu = pairText(res.request_cpu, res.limit_cpu);
  if (cpu) parts.push('CPU ' + cpu);
  const memory = pairText(res.request_memory, res.limit_memory);
  if (memory) parts.push('Mem ' + memory);
  const gpu = pairText(res.request_gpu, res.limit_gpu);
  if (gpu) parts.push('GPU ' + gpu + (res.gpu_type ? ' ' + String(res.gpu_type).trim() : ''));
  return parts.join(' \u00b7 ');
}

// Selected version's image, state and resource summary. Rebuilt on every
// dropdown change, so what the row says is always what Edit/Delete would act on.
function renderDetail(td, item) {
  td.innerHTML = '';
  td.className = 'pm-detail';
  const state = deployState(item);
  const badge = document.createElement('span');
  badge.className = 'backend-badge ' +
    (state === 'deployed' ? 'mlis-chip-ok' : state === 'unknown' ? 'mlis-chip-warn' : 'mlis-chip-idle');
  badge.textContent = state === 'deployed' ? 'deployed' : state === 'unknown' ? 'deployment unknown' : 'not deployed';
  if (state === 'deployed') {
    const names = (item.deployments || []).join(', ');
    badge.title = names ? 'Deployed as: ' + names : 'A deployment references this version';
  } else if (state === 'unknown') {
    badge.title = 'The MLIS deployment list could not be read, so this version cannot be proven unused';
  } else {
    badge.title = 'No deployment references this version';
  }
  td.appendChild(badge);
  if (state === 'deployed' && (item.deployments || []).length) {
    td.appendChild(note((item.deployments || []).join(', ')));
  }
  const wrap = document.createElement('div');
  wrap.className = 'pvc-wrap';
  const code = document.createElement('code');
  code.className = 'pvc-url';
  code.textContent = item.image || '(no image)';
  code.title = item.image || '';
  wrap.appendChild(code);
  if (item.image) {
    const copy = document.createElement('button');
    copy.type = 'button';
    copy.className = 'copy-btn';
    copy.textContent = 'Copy';
    copy.addEventListener('click', () => copyText(item.image, copy));
    wrap.appendChild(copy);
  }
  td.appendChild(wrap);
  const resources = resourcesSummary(item.resources);
  if (resources) td.appendChild(note(resources, 'pm-resources'));
  if (item.description) td.appendChild(note(item.description, 'pm-description'));
}

// Why Delete is refused for a version, in the operator's terms; '' means the
// action can be offered. "Association unknown" is deliberately a different
// sentence from "deployed": one is a state, the other is missing evidence.
function deleteBlockedReason(item) {
  const state = deployState(item);
  if (state === 'deployed') return 'A deployment references this version \u2014 delete or repoint the deployment first';
  if (state === 'unknown') return 'Deployment association unknown \u2014 cannot confirm this version is unused';
  return '';
}

function shortDeleteBlock(item) {
  return deployState(item) === 'deployed' ? 'delete blocked: deployed' : 'delete blocked: association unknown';
}

// Actions act on the version currently selected in the row's dropdown. Delete
// is offered only for a version we can prove has no deployment: a deployed
// version would 409, and an UNKNOWN one must not read as safe to delete. A
// blocked button is never silent -- the reason rides on its title, its
// accessible label and a visible note under it.
function renderActions(td, item) {
  td.innerHTML = '';
  if (!canWrite()) {
    td.textContent = '\u2014';
    return;
  }
  const reason = deleteBlockedReason(item);
  const actions = document.createElement('div');
  actions.className = 'mlis-actions';
  actions.appendChild(actionButton('Edit', 'action-btn', () => { openEdit(item); }));
  const del = actionButton('Delete', 'action-btn delete-btn', () => { openDelete(item); });
  if (reason) {
    del.disabled = true;
    del.title = reason;
    del.setAttribute('aria-label', 'Delete ' + versionTitle(item) + ' \u2014 ' + reason);
  }
  actions.appendChild(del);
  td.appendChild(actions);
  if (reason) td.appendChild(note(shortDeleteBlock(item), 'pm-blocked-note'));
}

// One checkbox per VERSION, on a strip under the name row. The dropdown can
// only ever hold one version at a time, so the bulk path needs its own control:
// this is where several versions of the same name can be selected at once.
function buildVersionChip(item) {
  const state = deployState(item);
  const wrap = document.createElement('label');
  wrap.className = 'pm-version-chip pm-chip-' + state;
  const box = document.createElement('input');
  box.type = 'checkbox';
  box.dataset.versionId = item.id;
  box.checked = selectedIds.has(item.id);
  // Only a proven-undeployed version is selectable, and only when the server
  // would accept the delete at all.
  const blocked = state !== 'undeployed' ? chipBlockedReason(state) : writeBlockedReason();
  box.disabled = Boolean(blocked);
  if (blocked) box.title = blocked;
  box.setAttribute('aria-label', 'Select ' + versionTitle(item) + (blocked ? ' \u2014 ' + blocked : ''));
  box.addEventListener('change', () => {
    if (box.checked) selectedIds.add(item.id);
    else selectedIds.delete(item.id);
    syncBulkUi();
  });
  wrap.appendChild(box);
  const version = document.createElement('span');
  version.className = 'pm-chip-version';
  version.textContent = versionLabel(item);
  wrap.appendChild(version);
  if (state !== 'undeployed') {
    const chipState = document.createElement('span');
    chipState.className = 'pm-chip-state';
    chipState.textContent = state === 'deployed' ? 'deployed' : 'unknown';
    wrap.appendChild(chipState);
  }
  return wrap;
}

function chipBlockedReason(state) {
  if (state === 'deployed') return 'A deployment references this version';
  return 'Deployment association unknown \u2014 cannot confirm this version is unused';
}

function buildModelRow(group) {
  const fragment = document.createDocumentFragment();
  const latest = group.versions[0];

  const tr = document.createElement('tr');
  tr.className = 'pm-model-row';

  const tdModel = document.createElement('td');
  const nameEl = document.createElement('strong');
  nameEl.textContent = group.name;
  tdModel.appendChild(nameEl);
  tdModel.appendChild(note('latest ' + versionLabel(latest) + ' \u00b7 ' +
    group.versions.length + ' version' + (group.versions.length === 1 ? '' : 's')));
  // The guard has to be visible where the decision is made, not only in a
  // tooltip on a disabled button.
  if (group.versions.some((item) => deployState(item) === 'unknown')) {
    tdModel.appendChild(note('deployment association unknown \u2014 deletion is disabled for this model', 'pm-unknown-note'));
  }
  tr.appendChild(tdModel);

  // The dropdown lists every version newest first, and marks the ones a
  // deployment references: picking a version to edit is also how the operator
  // learns which version is live.
  const tdVersion = document.createElement('td');
  const select = document.createElement('select');
  select.className = 'pm-version-select';
  select.setAttribute('aria-label', 'Version of ' + group.name);
  for (const item of group.versions) {
    const state = deployState(item);
    const option = document.createElement('option');
    option.value = item.id;
    option.textContent = versionLabel(item) +
      (state === 'deployed' ? ' \u2014 deployed' : state === 'unknown' ? ' \u2014 deployment unknown' : '');
    select.appendChild(option);
  }
  tdVersion.appendChild(select);
  tr.appendChild(tdVersion);

  // Relative for scanning, absolute on hover: "3 days ago" answers "is this
  // current?" at a glance, and the exact instant is one hover away.
  const tdEdited = document.createElement('td');
  tdEdited.className = 'pm-edited';
  const editedMs = groupEditedAt(group);
  tdEdited.textContent = relativeTime(editedMs);
  if (editedMs !== null) tdEdited.title = new Date(editedMs).toLocaleString();
  tr.appendChild(tdEdited);

  const tdDetail = document.createElement('td');
  renderDetail(tdDetail, latest);
  tr.appendChild(tdDetail);

  const tdActions = document.createElement('td');
  renderActions(tdActions, latest);
  tr.appendChild(tdActions);

  // A dropdown change updates only the two cells it owns: re-rendering the
  // whole table would replace the select the operator just used and drop focus.
  select.addEventListener('change', () => {
    const item = group.versions.find((v) => v.id === select.value);
    if (!item) return;
    renderDetail(tdDetail, item);
    renderActions(tdActions, item);
  });
  fragment.appendChild(tr);

  // The per-version strip: the bulk-delete surface, and the reason the model
  // row can stay one line per name.
  const strip = document.createElement('tr');
  strip.className = 'pm-versions-row';
  const tdStrip = document.createElement('td');
  tdStrip.colSpan = 4;
  const label = document.createElement('span');
  label.className = 'pm-versions-label';
  label.textContent = 'Versions';
  tdStrip.appendChild(label);
  for (const item of group.versions) tdStrip.appendChild(buildVersionChip(item));
  strip.appendChild(tdStrip);
  fragment.appendChild(strip);
  return fragment;
}

function renderPlaceholder(text) {
  tableBody.innerHTML = '';
  const tr = document.createElement('tr');
  const td = document.createElement('td');
  td.colSpan = 5;
  td.className = 'mlis-empty';
  td.textContent = text;
  tr.appendChild(td);
  tableBody.appendChild(tr);
}

function searchQuery() {
  return String(searchInput.value || '').trim().toLowerCase();
}

// Name, image, uri and description are the fields an operator greps by when
// looking for the version that serves a model. A model stays visible when ANY
// of its versions matches, so a search never hides the newest version of a
// model whose older version matched.
function groupMatches(group, q) {
  if (!q) return true;
  const hay = [group.name]
    .concat(group.versions.map((item) => [item.image, item.uri, item.description].join(' ')))
    .join(' ')
    .toLowerCase();
  return q.split(/\s+/).filter(Boolean).every((term) => hay.indexOf(term) !== -1);
}

function updateSearchSummary(shown, total) {
  const q = searchQuery();
  searchClear.hidden = !q;
  if (!q) {
    searchSummary.textContent = modelsLoaded
      ? total + ' model' + (total === 1 ? '' : 's') + ' \u00b7 ' + models.length + ' version' + (models.length === 1 ? '' : 's')
      : '';
    return;
  }
  searchSummary.textContent = shown + ' of ' + total + ' model' + (total === 1 ? '' : 's') + ' match "' + q + '"';
}

function renderTable() {
  if (!models.length) {
    renderPlaceholder(modelsLoaded
      ? 'No packaged models in the MLIS database yet \u2014 push one from the Model Catalog.'
      : 'Packaged models could not be loaded \u2014 see the status line above.');
    updateSearchSummary(0, 0);
    syncBulkUi();
    return;
  }
  const groups = groupModels();
  const q = searchQuery();
  const shown = groups.filter((group) => groupMatches(group, q));
  tableBody.innerHTML = '';
  const fragment = document.createDocumentFragment();
  for (const group of sortedGroups(shown)) fragment.appendChild(buildModelRow(group));
  tableBody.appendChild(fragment);
  updateSearchSummary(shown.length, groups.length);
  syncBulkUi();
}

async function loadModels() {
  renderPlaceholder('Loading packaged models...');
  try {
    const data = await apiFetch(MODELS_URL);
    models = Array.isArray(data.models) ? data.models : [];
    modelsLoaded = true;
    pruneSelection();
    renderTable();
    setStatus('Loaded ' + models.length + ' packaged model version' + (models.length === 1 ? '' : 's') +
      ' \u00b7 ' + new Date().toLocaleTimeString(), 'ok');
  } catch (e) {
    models = [];
    modelsLoaded = false;
    selectedIds.clear();
    renderTable();
    setStatus('Could not load packaged models: ' + (e.message || e), 'error');
  }
}

async function refresh() {
  setBusy(true);
  await loadStatus();
  applyWriteGate();
  await loadModels();
  // The banner names the count, so it is re-rendered once the list is in.
  renderBanner();
  setBusy(false);
}

// ---- Selection / bulk delete ----

// A selection can only outlive the data it was made against if the data was
// re-read: drop every id that is gone or no longer provably undeployed, so the
// ticked boxes always equal what the next submit would send.
function pruneSelection() {
  for (const id of Array.from(selectedIds)) {
    const item = versionById(id);
    if (!item || deployState(item) !== 'undeployed') selectedIds.delete(id);
  }
}

function syncBulkUi() {
  const chosen = Array.from(selectedIds).map(versionById).filter(Boolean);
  const blocked = chosen.filter((item) => deployState(item) !== 'undeployed');
  deleteSelectedBtn.disabled = !canWrite() || chosen.length === 0;
  deleteSelectedBtn.textContent = chosen.length
    ? 'Delete ' + chosen.length + ' selected\u2026'
    : 'Delete selected\u2026';
  deleteSelectedBtn.title = canWrite() ? '' : writeBlockedReason();

  const undeployed = models.filter((item) => deployState(item) === 'undeployed');
  const allSelected = undeployed.length > 0 && undeployed.every((item) => selectedIds.has(item.id));
  const gate = writeBlockedReason();
  selectUndeployedBtn.disabled = !canWrite() || undeployed.length === 0;
  selectUndeployedBtn.textContent = allSelected ? 'Clear selection' : 'Select all undeployed';
  // With the gate closed the button must name the gate, not a count of versions
  // it would refuse to select.
  selectUndeployedBtn.title = gate || (allSelected
    ? 'Clear the bulk selection'
    : 'Select every version no deployment references (' + undeployed.length + ')');

  if (!chosen.length) {
    selectionEl.textContent = '';
  } else {
    selectionEl.textContent = chosen.length + ' version' + (chosen.length === 1 ? '' : 's') + ' selected' +
      (blocked.length ? ' \u00b7 ' + blocked.length + ' no longer deletable' : '');
  }
}

// ---- Dialogs ----

const newModal = document.getElementById('pm-new-modal');
const newError = document.getElementById('pm-new-error');
const newGo = document.getElementById('pm-new-go');
const newCatalog = document.getElementById('pm-new-catalog');
const newNameHint = document.getElementById('pm-new-name-hint');
const editModal = document.getElementById('pm-edit-modal');
const editError = document.getElementById('pm-edit-error');
const editGo = document.getElementById('pm-edit-go');
const deleteModal = document.getElementById('pm-delete-modal');
const deleteError = document.getElementById('pm-delete-error');
const deleteConfirm = document.getElementById('pm-delete-confirm');
const deleteGo = document.getElementById('pm-delete-go');
const bulkModal = document.getElementById('pm-bulk-modal');
const bulkError = document.getElementById('pm-bulk-error');
const bulkSummaryEl = document.getElementById('pm-bulk-summary');
const bulkBlockedEl = document.getElementById('pm-bulk-blocked');
const bulkListEl = document.getElementById('pm-bulk-list');
const bulkResultsEl = document.getElementById('pm-bulk-results');
const bulkCountsEl = document.getElementById('pm-bulk-counts');
const bulkResultListEl = document.getElementById('pm-bulk-result-list');
const bulkGo = document.getElementById('pm-bulk-go');
const bulkCancel = document.getElementById('pm-bulk-cancel');
const bulkClose = document.getElementById('pm-bulk-close');

let editTarget = null;
// Snapshot of the form as opened. The PUT is a diff against THIS, not against
// the model object: the dialog shows '' for fields MLIS did not report, and
// "unchanged" has to mean "the operator did not touch it".
let editInitial = null;
let deleteTarget = null;
// The plan the open bulk dialog is showing, so the per-id results can be
// labelled after the deleted versions are gone from the refreshed list.
let bulkTargets = [];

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

const MODALS = [newModal, editModal, deleteModal, bulkModal];
for (const modal of MODALS) {
  modal.querySelector('.modal-close').addEventListener('click', () => closeModal(modal));
  modal.querySelector('.modal-backdrop').addEventListener('click', () => closeModal(modal));
}
document.addEventListener('keydown', (e) => {
  if (e.key !== 'Escape') return;
  for (const modal of MODALS) closeModal(modal);
});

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

function parseKv(text) {
  const obj = {};
  for (const line of String(text || '').split('\n')) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    const idx = trimmed.indexOf('=');
    if (idx === -1) continue;
    obj[trimmed.slice(0, idx).trim()] = trimmed.slice(idx + 1).trim();
  }
  return obj;
}

function sameList(a, b) {
  const left = a || [];
  const right = b || [];
  return left.length === right.length && left.every((item, index) => String(item) === String(right[index]));
}

function sameKv(a, b) {
  const left = a || {};
  const right = b || {};
  const keys = Object.keys(left).sort();
  if (keys.join('\u0000') !== Object.keys(right).sort().join('\u0000')) return false;
  return keys.every((key) => String(left[key]) === String(right[key]));
}

// ---- New packaged model (creates the first version) ----
//
// A create is the push path with no row behind it: the version rule is the same
// plan_push the catalog push and the edit dialog run, so this dialog decides
// nothing about versions. What it does own is the NAME, because a packaged
// model's name is its identity and MLIS spells the versioned object
// "<name>.v<version>" -- hence the local check below.

// Field name -> input id, mirroring EDIT_FIELDS. A table for the same reason:
// the reader, the catalog prefill and the create body cannot drift apart, and
// adding a field is one line here plus one in the template.
const NEW_FIELDS = {
  description: 'pm-new-description',
  image: 'pm-new-image',
  uri: 'pm-new-uri',
  registry: 'pm-new-registry',
  model_format: 'pm-new-format',
  project: 'pm-new-project',
};
const NEW_RESOURCES = {
  request_cpu: 'pm-new-request-cpu',
  request_memory: 'pm-new-request-memory',
  request_gpu: 'pm-new-request-gpu',
  limit_cpu: 'pm-new-limit-cpu',
  limit_memory: 'pm-new-limit-memory',
  limit_gpu: 'pm-new-limit-gpu',
  gpu_type: 'pm-new-gpu-type',
};

// Trimmed on read, like the edit form: a pasted trailing space would otherwise
// be stored in a new recipe. name is read on its own because it is identity,
// not one of the recipe values.
function readNewForm() {
  const fields = {};
  for (const key of Object.keys(NEW_FIELDS)) fields[key] = textOf(document.getElementById(NEW_FIELDS[key]).value);
  const resources = {};
  for (const key of Object.keys(NEW_RESOURCES)) resources[key] = textOf(document.getElementById(NEW_RESOURCES[key]).value);
  return {
    name: textOf(document.getElementById('pm-new-name').value),
    fields: fields,
    resources: resources,
    caching_enabled: document.getElementById('pm-new-caching').checked,
    arguments: linesToList(document.getElementById('pm-new-args').value),
    environment: parseKv(document.getElementById('pm-new-env').value),
  };
}

// The dialog is reused for every create, so it is cleared on open: a leftover
// image or name from the previous attempt would silently join the next recipe.
function resetNewForm() {
  for (const key of Object.keys(NEW_FIELDS)) document.getElementById(NEW_FIELDS[key]).value = '';
  for (const key of Object.keys(NEW_RESOURCES)) document.getElementById(NEW_RESOURCES[key]).value = '';
  document.getElementById('pm-new-name').value = '';
  document.getElementById('pm-new-caching').checked = false;
  document.getElementById('pm-new-args').value = '';
  document.getElementById('pm-new-env').value = '';
  newCatalog.value = '';
  newNameHint.textContent = '';
}

// The server's name rule, in the dialog's own words, so a typo costs no round
// trip. It mirrors main.py: required, at most 63 characters, a Kubernetes label
// value (MLIS builds the label "<name>.v<version>" from it), and no .v<N>
// suffix -- that is MLIS's versioned spelling, and the version is assigned on
// save rather than typed.
function packagedNameProblem(name) {
  const value = textOf(name);
  if (!value) return 'Name is required.';
  if (value.length > 63) return 'Name must be 63 characters or fewer.';
  if (!/^[A-Za-z0-9]([-A-Za-z0-9._]*[A-Za-z0-9])?$/.test(value)) {
    return 'Name must be a Kubernetes label value: letters, digits, "-", "_" and ".", starting and ending with a letter or digit.';
  }
  if (/\.v\d+$/i.test(value)) {
    return 'Name must not end in .v<number> \u2014 the version is assigned on save, never typed.';
  }
  return '';
}

// The point of the hint: the operator sees the version rule BEFORE saving. A
// name already in the table will land as a new version (or be skipped as
// identical), and "it created v17 instead of editing v16" must not be a
// surprise discovered after the fact.
function refreshNewNameHint() {
  const name = textOf(document.getElementById('pm-new-name').value);
  const group = name ? groupModels().find((item) => item.name === name) : null;
  if (!group) {
    newNameHint.textContent = '';
    return;
  }
  const latest = numOr(group.versions[0].version, 0);
  newNameHint.textContent = name + ' already exists (v' + latest + ') \u2014 a different recipe lands as v' +
    (latest + 1) + '; an identical one is skipped.';
}

// The entry is a starting point, not a link: its values are copied once into
// the fields and stay editable, so a create never depends on the catalog being
// readable. The tree is fetched on the dialog's first open and retried on the
// next open after a failure, so a transient catalog error does not poison the
// dialog for the rest of the page's life.
let catalogPicker = null;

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
  newCatalog.innerHTML = '';
  const none = document.createElement('option');
  none.value = '';
  none.textContent = 'No catalog entry \u2014 fill the fields manually';
  newCatalog.appendChild(none);
  for (const group of catalogPicker.groups) {
    const optgroup = document.createElement('optgroup');
    optgroup.label = group.label;
    for (const item of group.options) {
      const option = document.createElement('option');
      option.value = item.id;
      option.textContent = item.label;
      optgroup.appendChild(option);
    }
    newCatalog.appendChild(optgroup);
  }
  newCatalog.disabled = false;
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
    newCatalog.innerHTML = '<option value="">Catalog unavailable \u2014 fill the form manually</option>';
    newCatalog.disabled = true;
    showError(newError, 'Catalog picker unavailable: ' + (e.message || e));
  }
}

// One catalog entry -> the create form. The catalog stores the seven resource
// values as resource_<key>, which is the column mapping main.py applies in the
// other direction.
function prefillNewForm(entry) {
  document.getElementById('pm-new-name').value = textOf(entry.name);
  for (const key of Object.keys(NEW_FIELDS)) document.getElementById(NEW_FIELDS[key]).value = textOf(entry[key]);
  for (const key of Object.keys(NEW_RESOURCES)) {
    document.getElementById(NEW_RESOURCES[key]).value = textOf(entry['resource_' + key]);
  }
  // PCAI files a project as project-<name>; the packaged-model column carries
  // the bare MLIS name (the same canonicalisation main.py applies server-side),
  // so the prefix is stripped before the field is filled -- and a bare project
  // is used as it is, never blanked.
  const project = textOf(entry.project);
  document.getElementById('pm-new-project').value =
    project.indexOf('project-') === 0 ? project.slice('project-'.length) : project;
  document.getElementById('pm-new-args').value = listToLines(entry.arguments);
  document.getElementById('pm-new-env').value = kvToLines(entry.environment);
  document.getElementById('pm-new-caching').checked = Boolean(entry.caching_enabled);
  refreshNewNameHint();
}

async function openNew() {
  resetNewForm();
  hideError(newError);
  // Re-enable: a previous create left the button disabled as a double-submit
  // guard, and the dialog is reused for the next model.
  newGo.disabled = false;
  openModal(newModal);
  // Lazy: most visits to this page never create a model, and the catalog is the
  // one extra call the dialog would otherwise cost on every load.
  await loadCatalogPicker();
}

async function createPackagedModel() {
  const form = readNewForm();
  // The two required fields are checked locally first so an obvious mistake
  // costs no round trip; every other rule stays the server's call.
  const nameProblem = packagedNameProblem(form.name);
  if (nameProblem) {
    showError(newError, nameProblem);
    return;
  }
  if (!form.fields.image) {
    showError(newError, 'Image is required.');
    return;
  }
  const body = {
    name: form.name,
    caching_enabled: form.caching_enabled,
    arguments: form.arguments,
    environment: form.environment,
    resources: form.resources,
  };
  for (const key of Object.keys(NEW_FIELDS)) body[key] = form.fields[key];
  newGo.disabled = true;
  hideError(newError);
  try {
    const data = await apiFetch(MODELS_URL, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    closeModal(newModal);
    await refresh();
    // Two outcomes, because they mean different things: a new version row was
    // written, or this exact recipe already existed under this name and the
    // push was skipped. The server's detail is the sentence that explains
    // which, so it is shown as-is.
    if (data.status === 'skipped') {
      setStatus('Nothing created \u2014 ' + (data.detail || ''), '');
    } else {
      setStatus('Created ' + form.name + ' as v' + data.version + '. ' + (data.detail || ''), 'ok');
    }
  } catch (e) {
    showError(newError, 'Create failed: ' + (e.message || e));
    newGo.disabled = false;
  }
}

// ---- Edit (creates the next version) ----

// Field name -> input id. Kept as one table so the reader, the diff and the
// dialog cannot drift apart: adding a field is one line here plus one in the
// template, and a typo would leave a field silently never sent.
const EDIT_FIELDS = {
  description: 'pm-edit-description',
  image: 'pm-edit-image',
  uri: 'pm-edit-uri',
  registry: 'pm-edit-registry',
  model_format: 'pm-edit-format',
  project: 'pm-edit-project',
};
const EDIT_RESOURCES = {
  request_cpu: 'pm-edit-request-cpu',
  request_memory: 'pm-edit-request-memory',
  request_gpu: 'pm-edit-request-gpu',
  limit_cpu: 'pm-edit-limit-cpu',
  limit_memory: 'pm-edit-limit-memory',
  limit_gpu: 'pm-edit-limit-gpu',
  gpu_type: 'pm-edit-gpu-type',
};

function textOf(value) {
  return String(value === null || value === undefined ? '' : value).trim();
}

// Trimmed on read: a trailing space picked up by a paste would otherwise look
// like a change and create a version that differs only in whitespace.
function readEditForm() {
  const fields = {};
  for (const key of Object.keys(EDIT_FIELDS)) fields[key] = textOf(document.getElementById(EDIT_FIELDS[key]).value);
  const resources = {};
  for (const key of Object.keys(EDIT_RESOURCES)) resources[key] = textOf(document.getElementById(EDIT_RESOURCES[key]).value);
  return {
    fields: fields,
    resources: resources,
    caching_enabled: document.getElementById('pm-edit-caching').checked,
    arguments: linesToList(document.getElementById('pm-edit-args').value),
    environment: parseKv(document.getElementById('pm-edit-env').value),
  };
}

function openEdit(item) {
  editTarget = item;
  const next = latestVersionOf(item) + 1;
  document.getElementById('pm-edit-next').textContent = 'v' + next;
  document.getElementById('pm-edit-name').value = item.name || '';
  document.getElementById('pm-edit-version').value = versionLabel(item);
  for (const key of Object.keys(EDIT_FIELDS)) {
    document.getElementById(EDIT_FIELDS[key]).value = textOf(item[key]);
  }
  const resources = item.resources && typeof item.resources === 'object' ? item.resources : {};
  for (const key of Object.keys(EDIT_RESOURCES)) {
    document.getElementById(EDIT_RESOURCES[key]).value = textOf(resources[key]);
  }
  document.getElementById('pm-edit-caching').checked = Boolean(item.caching_enabled);
  document.getElementById('pm-edit-args').value = listToLines(item.arguments);
  document.getElementById('pm-edit-env').value = kvToLines(item.environment);
  hideError(editError);
  // Re-enable: a previous successful save left the button disabled as a
  // double-submit guard, and the dialog is reused for the next version.
  editGo.disabled = false;
  openModal(editModal);
  // Snapshot AFTER the form is populated: a snapshot taken earlier would make
  // every field look changed and turn a no-op save into a new version.
  editInitial = readEditForm();
}

async function applyEdit() {
  const item = editTarget;
  if (!item || !editInitial) return;
  const form = readEditForm();
  const body = {};
  for (const key of Object.keys(EDIT_FIELDS)) {
    if (form.fields[key] !== editInitial.fields[key]) body[key] = form.fields[key];
  }
  if (form.caching_enabled !== editInitial.caching_enabled) body.caching_enabled = form.caching_enabled;
  if (!sameList(form.arguments, editInitial.arguments)) body.arguments = form.arguments;
  if (!sameKv(form.environment, editInitial.environment)) body.environment = form.environment;
  // Resources are nested, so the partial is per KEY: re-sending an untouched
  // request_gpu would make the merged config differ from the row in a way the
  // operator never asked for.
  const resources = {};
  for (const key of Object.keys(EDIT_RESOURCES)) {
    if (form.resources[key] !== editInitial.resources[key]) resources[key] = form.resources[key];
  }
  if (Object.keys(resources).length) body.resources = resources;
  if (!Object.keys(body).length) {
    showError(editError, 'No changes to save \u2014 no new version would be created.');
    return;
  }
  const label = versionTitle(item);
  editGo.disabled = true;
  hideError(editError);
  try {
    const data = await apiFetch(MODELS_URL + '/' + encodeURIComponent(item.id), {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    closeModal(editModal);
    await refresh();
    // Three distinct outcomes, because they mean different things: a new
    // version (pushed), an in-place change that cannot affect serving
    // (updated, description-only), and nothing to do (skipped). The server's
    // detail is the sentence that explains why, so it is shown as-is.
    if (data.status === 'skipped') {
      setStatus('No changes \u2014 ' + (data.detail || (label + ' is already the latest configuration.')), '');
    } else if (data.status === 'updated') {
      setStatus('Saved ' + label + ' in place (no new version). ' + (data.detail || ''), 'ok');
    } else {
      const created = data.version === null || data.version === undefined ? 'a new version' : 'v' + data.version;
      setStatus('Saved ' + label + ' as ' + created + '. ' + (data.detail || ''), 'ok');
    }
  } catch (e) {
    showError(editError, 'Save failed: ' + (e.message || e));
    editGo.disabled = false;
  }
}

// ---- Delete one version ----
//
// Typed confirmation of the exact "name vN" string: this removes a version from
// MLIS, and the string is what the operator read off the row. A deployment
// still referencing it is refused by the server; that refusal is shown in the
// dialog instead of closing it, because the fix (repoint or delete the
// deployment) is not in this dialog.
function openDelete(item) {
  deleteTarget = item;
  document.getElementById('pm-delete-label').textContent = versionTitle(item);
  deleteConfirm.value = '';
  deleteConfirm.placeholder = 'Type ' + versionTitle(item) + ' (exact) to enable';
  deleteGo.disabled = true;
  hideError(deleteError);
  openModal(deleteModal);
  deleteConfirm.focus();
}

deleteConfirm.addEventListener('input', () => {
  const expected = deleteTarget ? versionTitle(deleteTarget) : '';
  deleteGo.disabled = !expected || deleteConfirm.value !== expected;
});

async function deleteVersion() {
  const item = deleteTarget;
  if (!item) return;
  const label = versionTitle(item);
  deleteGo.disabled = true;
  hideError(deleteError);
  try {
    await apiFetch(MODELS_URL + '/' + encodeURIComponent(item.id), { method: 'DELETE' });
    closeModal(deleteModal);
    await refresh();
    setStatus('Deleted ' + label + '.', 'ok');
  } catch (e) {
    showError(deleteError, 'Delete failed: ' + (e.message || e));
    deleteGo.disabled = false;
  }
}

// ---- Bulk delete ----
//
// The selection can only contain versions that were provably undeployed when
// the table was last read; the server re-checks every id anyway. The dialog
// states the plan (what will be sent, what is already blocked) BEFORE the
// call, then replaces the plan with the per-id outcome, because "4 deleted" is
// not evidence that the right four died.
function openBulk() {
  const chosen = Array.from(selectedIds).map(versionById).filter(Boolean);
  if (!chosen.length) return;
  bulkTargets = chosen.map((item) => ({
    id: item.id,
    label: versionTitle(item),
    state: deployState(item),
  }));
  const allowed = bulkTargets.filter((target) => target.state === 'undeployed');
  const blocked = bulkTargets.filter((target) => target.state !== 'undeployed');
  bulkSummaryEl.hidden = false;
  bulkSummaryEl.textContent = allowed.length + ' of ' + bulkTargets.length + ' selected version' +
    (bulkTargets.length === 1 ? '' : 's') + ' will be sent to MLIS for deletion.';
  bulkBlockedEl.hidden = blocked.length === 0;
  if (blocked.length) {
    bulkBlockedEl.textContent = blocked.length + ' selected version' + (blocked.length === 1 ? ' is' : 's are') +
      ' already blocked and will be refused: ' + blocked.map((target) => target.label).join(', ') + '.';
  }
  bulkListEl.hidden = false;
  bulkListEl.innerHTML = '';
  for (const target of bulkTargets) {
    const li = document.createElement('li');
    const code = document.createElement('code');
    code.textContent = target.label;
    li.appendChild(code);
    const state = document.createElement('span');
    state.className = 'pm-result-text';
    state.textContent = target.state === 'undeployed' ? 'no deployment' : 'blocked';
    li.appendChild(state);
    bulkListEl.appendChild(li);
  }
  bulkResultsEl.hidden = true;
  bulkResultListEl.innerHTML = '';
  bulkCancel.hidden = false;
  bulkCancel.disabled = false;
  bulkGo.hidden = false;
  bulkGo.disabled = allowed.length === 0;
  bulkGo.textContent = 'Delete ' + allowed.length + ' version' + (allowed.length === 1 ? '' : 's');
  bulkClose.hidden = true;
  hideError(bulkError);
  openModal(bulkModal);
}

// Renders the server's per-id outcome. Labels come from the snapshot taken when
// the dialog opened: the deleted versions are gone from the refreshed list, so
// looking them up by id afterwards would print raw uuids.
function renderBulkResults(data) {
  const results = Array.isArray(data.results) ? data.results : [];
  const byId = new Map(bulkTargets.map((target) => [target.id, target]));
  bulkSummaryEl.hidden = true;
  bulkBlockedEl.hidden = true;
  bulkListEl.hidden = true;
  bulkResultListEl.innerHTML = '';
  for (const result of results) {
    const target = byId.get(result.id);
    const li = document.createElement('li');
    li.className = 'pm-result ' + (result.ok ? 'pm-result-ok' : 'pm-result-blocked');
    const code = document.createElement('code');
    code.textContent = target ? target.label : String(result.id || '');
    li.appendChild(code);
    const detail = document.createElement('span');
    detail.className = 'pm-result-text';
    detail.textContent = result.ok ? 'deleted' : (result.detail || 'refused');
    li.appendChild(detail);
    bulkResultListEl.appendChild(li);
  }
  const deleted = Number(data.deleted || 0);
  const blocked = Number(data.blocked || 0);
  const errors = Number(data.errors || 0);
  bulkCountsEl.textContent = deleted + ' deleted \u00b7 ' + blocked + ' blocked \u00b7 ' +
    errors + ' error' + (errors === 1 ? '' : 's') + '.';
  bulkResultsEl.hidden = false;
  bulkCancel.hidden = true;
  bulkGo.hidden = true;
  bulkClose.hidden = false;
  bulkClose.focus();
}

async function runBulk() {
  if (!bulkTargets.length) return;
  if (bulkTargets.length > BULK_MAX) {
    showError(bulkError, 'Select at most ' + BULK_MAX + ' versions per delete.');
    return;
  }
  // Every selected id is sent, blocked ones included: the server owns the
  // guard, and its per-id refusal is the proof of what happened.
  const ids = bulkTargets.map((target) => target.id);
  bulkGo.disabled = true;
  bulkCancel.disabled = true;
  hideError(bulkError);
  try {
    const data = await apiFetch(BULK_URL, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ids: ids }),
    });
    renderBulkResults(data);
    await refresh();
    setStatus(Number(data.deleted || 0) + ' version' + (Number(data.deleted || 0) === 1 ? '' : 's') +
      ' deleted \u00b7 ' + Number(data.blocked || 0) + ' blocked \u00b7 ' + Number(data.errors || 0) + ' error(s).', 'ok');
  } catch (e) {
    showError(bulkError, 'Bulk delete failed: ' + (e.message || e));
    bulkGo.disabled = false;
    bulkCancel.disabled = false;
  }
}

// ---- Wiring ----

selectUndeployedBtn.addEventListener('click', () => {
  const undeployed = models.filter((item) => deployState(item) === 'undeployed');
  const allSelected = undeployed.length > 0 && undeployed.every((item) => selectedIds.has(item.id));
  if (allSelected) {
    selectedIds.clear();
  } else {
    for (const item of undeployed) selectedIds.add(item.id);
  }
  // Re-render so every checkbox reflects the Set; the strip is the only place
  // selection is visible.
  renderTable();
});

deleteSelectedBtn.addEventListener('click', openBulk);
refreshBtn.addEventListener('click', refresh);
newBtn.addEventListener('click', openNew);
newGo.addEventListener('click', createPackagedModel);
newCatalog.addEventListener('change', () => {
  const entry = catalogPicker ? catalogPicker.index.get(newCatalog.value) : null;
  // The "no catalog entry" option must not wipe a form already filled in: the
  // picker is a starting point, not a link.
  if (entry) prefillNewForm(entry);
});
document.getElementById('pm-new-cancel').addEventListener('click', () => closeModal(newModal));
document.getElementById('pm-new-name').addEventListener('input', refreshNewNameHint);
searchInput.addEventListener('input', renderTable);
searchClear.addEventListener('click', () => {
  searchInput.value = '';
  renderTable();
  searchInput.focus();
});
editGo.addEventListener('click', applyEdit);
deleteGo.addEventListener('click', deleteVersion);
bulkGo.addEventListener('click', runBulk);
document.getElementById('pm-edit-cancel').addEventListener('click', () => closeModal(editModal));
document.getElementById('pm-delete-cancel').addEventListener('click', () => closeModal(deleteModal));
bulkCancel.addEventListener('click', () => closeModal(bulkModal));
bulkClose.addEventListener('click', () => closeModal(bulkModal));

wireSortHeaders();
applySortHeaders();
refresh();
