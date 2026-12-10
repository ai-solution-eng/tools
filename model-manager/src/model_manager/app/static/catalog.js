// ---- Model catalog ----
const catalogTiers = document.getElementById('catalog-tiers');
const catalogMsg = document.getElementById('catalog-msg');
const pushResults = document.getElementById('push-results');
let catalogData = { tiers: {}, tier_labels: {} };

function esc(s) {
  const d = document.createElement('div');
  d.textContent = String(s);
  return d.innerHTML;
}

function extractModelId(e) {
  const uri = e.uri || '';
  const pvc = uri.match(/^pvc:\/\/[^/?]+\/[^/]+\/([^?]+)/);
  if (pvc) return pvc[1].replace(/\/+$/, '');
  const s3 = uri.match(/^s3:\/\/[^/?]+\/(.+)$/);
  if (s3) return s3[1].replace(/\/+$/, '');
  const arg = (e.arguments || []).find(a => /^[A-Za-z0-9_.\-]+\/[A-Za-z0-9_.\-]+$/.test(a));
  return arg || '';
}

async function loadCatalog() {
  try {
    const r = await fetch('/api/catalog');
    catalogData = await r.json();
    renderCatalog();
  } catch (e) {
    console.error('catalog load failed', e);
  }
}

// ---- Hierarchical renderer: lab > model > configuration ----
//
// The catalog is stored flat (one entry per configuration) and grouped
// server-side into catalogData.tree.  The tree renders as nested <details>
// elements so expand/collapse needs no JS state and survives a re-render:
// open state is tracked in openKeys and restored afterwards, so refreshing
// the catalog does not collapse everything the user had opened.
const openKeys = new Set();
// GPU-count window: null on either end means unbounded.  The defaults are per
// GPU class and are rendered onto the class radios by the template from
// catalog.GPU_COUNT_DEFAULTS, so the browser keeps no second copy of them.
const searchState = { query: '', tier: '', minGpu: null, maxGpu: null };

function numberOrNull(value) {
  if (value === null || value === undefined || value === '') return null;
  const n = Number(value);
  return Number.isFinite(n) ? n : null;
}

// GPU counts are non-negative integers.  A typed "2.7" or a hand-crafted
// ?gmin=2.7 must not leave the box and the filter disagreeing.
function gpuCountOrNull(value) {
  const n = numberOrNull(value);
  return n === null ? null : Math.max(0, Math.trunc(n));
}

const gpuClassDefaults = {};
document.querySelectorAll('input[name="gpu-class"]').forEach(radio => {
  gpuClassDefaults[radio.value] = {
    min: numberOrNull(radio.dataset.gpuMin),
    max: numberOrNull(radio.dataset.gpuMax),
  };
});

function gpuDefaultFor(tier) {
  return gpuClassDefaults[tier || ''] || { min: null, max: null };
}

// Human-readable form of the active window, used by the summary line and the
// empty state: "1–4 GPUs", "3+ GPUs", "up to 2 GPUs", "" when unbounded.
function gpuRangeLabel() {
  const lo = searchState.minGpu;
  const hi = searchState.maxGpu;
  if (lo === null && hi === null) return '';
  if (lo !== null && hi !== null) return lo + '\u2013' + hi + ' GPUs';
  if (lo !== null) return lo + '+ GPUs';
  return 'up to ' + hi + ' GPUs';
}

// Configurations ticked for push, keyed by catalog_id.  This is the SOURCE OF
// TRUTH, not the DOM: filtering re-renders the tree and removes rows from the
// document, so reading checked boxes out of the DOM would silently drop any
// selection hidden by the current filter.  Keeping the set here means a
// selection survives filtering, searching, and a catalog refresh.
const selectedIds = new Set();

// Seed the filter from ?q= so a filtered view is a shareable link.  The
// Download page links here from its model picker; bookmarking a filtered
// catalog is a natural thing to want.
(function seedFiltersFromUrl() {
  try {
    const params = new URLSearchParams(window.location.search);
    const q = params.get('q');
    if (q) searchState.query = q;
    const gpu = params.get('gpu');
    // Only accept a class the radios actually offer, so the defaults looked up
    // below are the ones for the class the page will show checked.
    if (gpu && Object.prototype.hasOwnProperty.call(gpuClassDefaults, gpu)) searchState.tier = gpu;
    // Seed the window from the class default, then let an explicit ?gmin /
    // ?gmax override it.  An EMPTY value (?gmax=) means unbounded -- that is
    // how a link reproduces a cleared box instead of falling back to default.
    const dflt = gpuDefaultFor(searchState.tier);
    searchState.minGpu = params.has('gmin') ? gpuCountOrNull(params.get('gmin')) : dflt.min;
    searchState.maxGpu = params.has('gmax') ? gpuCountOrNull(params.get('gmax')) : dflt.max;
  } catch (e) { /* no URL support: fall back to an unfiltered view */ }
})();

// Stable identity for a collapsible node, used to restore open state.
function nodeKey(parts) { return parts.join('\u001f'); }

function captureOpenState() {
  catalogTiers.querySelectorAll('details[data-node-key]').forEach(d => {
    if (d.open) openKeys.add(d.dataset.nodeKey);
    else openKeys.delete(d.dataset.nodeKey);
  });
}

// Match one configuration against the search box.  The blob carries every
// distinguishing dimension, so "nvfp4", "hicache", "rtx" or "sglang" filter
// down to the configurations that actually match.  Multiple terms are ANDed.
function configMatches(cfg, q) {
  // GPU-class filter first: it is an exact match on the configuration's tier,
  // not a text search, so "h200" must not also match a description mentioning
  // H200 on an L40S entry.
  if (searchState.tier) {
    const tier = String((cfg.entry || {}).tier || '');
    if (tier !== searchState.tier) return false;
  }
  // GPU-count window: exact numeric bounds on the GPUs the configuration
  // reserves.  cfg.gpu_count is derived server-side; cfg.gpus is the string
  // fallback for a page cached against a server that predates the field.
  const gpus = cfg.gpu_count === undefined || cfg.gpu_count === null
    ? (numberOrNull(cfg.gpus) || 0)
    : Number(cfg.gpu_count);
  if (searchState.minGpu !== null && gpus < searchState.minGpu) return false;
  if (searchState.maxGpu !== null && gpus > searchState.maxGpu) return false;
  if (!q) return true;
  const e = cfg.entry || {};
  // notes carries the long-form operational detail that no longer fits in the
  // MLIS-facing description; it stays searchable so "mem-fraction", a flag name
  // or a bug number still finds the configuration it belongs to.
  // A caveat is searchable too: "rdma" or "patch-model-mooncake" finds the
  // configuration whose deployment needs the manual step.
  const caveatBlob = (cfg.caveats || []).map(c => [
    c.chip, c.title, c.body, c.hover,
    (c.link && (c.link.label || c.link.url)) || '',
    (c.commands || []).map(cmd => cmd.command).join(' '),
  ].join(' ')).join(' ');
  const blob = [
    cfg.label, cfg.framework, cfg.quant, cfg.publisher, cfg.model_id, caveatBlob,
    e.name, e.image, e.description, e.notes, e.tier, e.model_format,
    (e.metadata && e.metadata.tags) || '',
  ].join(' ').toLowerCase();
  return q.split(/\s+/).filter(Boolean).every(term => blob.includes(term));
}

function renderCatalog() {
  captureOpenState();
  catalogTiers.innerHTML = '';
  const tree = catalogData.tree || [];
  const q = searchState.query.trim().toLowerCase();

  if (tree.length === 0) {
    const empty = document.createElement('p');
    empty.className = 'tier-empty';
    empty.textContent = 'No models. Click "Add Model" to create one.';
    catalogTiers.appendChild(empty);
    syncSelectionToDom();
    updateSelectionCount();
    updateSearchSummary(q, 0, 0);
    return;
  }

  let shownConfigs = 0;
  let totalConfigs = 0;

  for (const lab of tree) {
    // Keep a model only when at least one of its configurations matches.
    const models = lab.models.map(m => ({
      ...m,
      configs: m.configs.filter(c => configMatches(c, q)),
    })).filter(m => m.configs.length > 0);
    totalConfigs += lab.config_count;
    if (models.length === 0) continue;

    const shown = models.reduce((n, m) => n + m.configs.length, 0);
    shownConfigs += shown;

    // A search always expands what it matched; otherwise restore prior state.
    const labKey = nodeKey(['lab', lab.name]);
    const labEl = document.createElement('details');
    labEl.className = 'tree-lab';
    labEl.dataset.nodeKey = labKey;
    labEl.open = q ? true : openKeys.has(labKey);

    const labSummary = document.createElement('summary');
    labSummary.className = 'tree-lab-summary';
    labSummary.innerHTML =
      '<span class="tree-lab-name">' + esc(lab.name) + '</span>' +
      '<span class="tree-count">' + models.length + ' model' + (models.length === 1 ? '' : 's') +
      ' \u00b7 ' + shown + ' config' + (shown === 1 ? '' : 's') + '</span>' +
      '<span class="tree-lab-actions">' +
        '<label class="tree-select" title="Select every configuration in this lab">' +
          '<input type="checkbox" data-select-lab="' + esc(lab.name) + '"> all</label>' +
      '</span>';
    labEl.appendChild(labSummary);

    const labBody = document.createElement('div');
    labBody.className = 'tree-lab-body';

    for (const model of models) {
      const mKey = nodeKey(['model', lab.name, model.key]);
      const modelEl = document.createElement('details');
      modelEl.className = 'tree-model';
      modelEl.dataset.nodeKey = mKey;
      modelEl.open = q ? true : openKeys.has(mKey);

      // MODEL SUPERSEDED: a family the catalog still carries but which nobody
      // should pick for a new deployment.  The chip is a BUTTON inside
      // <summary>, so it has to swallow its own click -- otherwise expanding
      // the note would also toggle the whole model node around it.
      const superseded = model.superseded;
      const supersededPanelId = 'superseded-' + esc(lab.name) + '-' + esc(model.key);
      const modelSummary = document.createElement('summary');
      modelSummary.className = 'tree-model-summary';
      modelSummary.innerHTML =
        '<span class="tree-model-name">' + esc(model.name) + '</span>' +
        (superseded
          ? '<button type="button" class="caveat-btn caveat-btn-info model-superseded-btn"' +
              ' aria-expanded="false" aria-controls="' + supersededPanelId + '"' +
              ' title="' + esc(superseded.hover || superseded.title) + '">' +
              '\u24d8 ' + esc(superseded.chip) +
            '</button>'
          : '') +
        '<span class="tree-count">' + model.configs.length + ' config' +
          (model.configs.length === 1 ? '' : 's') + '</span>';
      modelEl.appendChild(modelSummary);

      if (superseded) {
        const note = buildModelNote(superseded, supersededPanelId);
        modelEl.appendChild(note);
        const chipBtn = modelSummary.querySelector('.model-superseded-btn');
        chipBtn.addEventListener('click', (ev) => {
          ev.preventDefault();
          ev.stopPropagation();
          note.hidden = !note.hidden;
          chipBtn.setAttribute('aria-expanded', note.hidden ? 'false' : 'true');
        });
      }

      const cfgWrap = document.createElement('div');
      cfgWrap.className = 'tree-configs';
      for (const cfg of model.configs) cfgWrap.appendChild(buildConfigRow(cfg));
      modelEl.appendChild(cfgWrap);
      labBody.appendChild(modelEl);
    }

    labEl.appendChild(labBody);
    catalogTiers.appendChild(labEl);
  }

  if (shownConfigs === 0) {
    // Any filter can empty the tree now: the GPU-count window has a default,
    // so a class whose configurations all sit outside it legitimately matches
    // nothing.  Name the filters that are on instead of blaming only the text.
    const none = document.createElement('p');
    none.className = 'tier-empty';
    const bits = [];
    if (searchState.tier) {
      bits.push('GPU class ' + ((catalogData.tier_labels || {})[searchState.tier] || searchState.tier));
    }
    const range = gpuRangeLabel();
    if (range) bits.push(range);
    if (searchState.query.trim()) bits.push('"' + searchState.query.trim() + '"');
    none.textContent = bits.length
      ? 'No configurations match: ' + bits.join(' \u00b7 ') + '.'
      : 'No configurations match the current filters.';
    catalogTiers.appendChild(none);
  }

  wireTreeControls();
  syncSelectionToDom();
  updateSelectionCount();
  updateSearchSummary(q, shownConfigs, totalConfigs);
}

// Render a configuration label, emphasising the segments that deserve a second
// look (HiCache, shared GPU) without repeating them as separate chips -- the
// label already carries every dimension, and duplicating it is just noise.
function configLabelHtml(cfg) {
  const parts = String(cfg.label || '').split(' \u00b7 ');
  return parts.map(part => {
    if (part === 'HiCache') {
      return '<span class="cfg-emph cfg-emph-cache" title="Hierarchical cache enabled in the serving args">' + esc(part) + '</span>';
    }
    if (part === 'Mooncake') {
      return '<span class="cfg-emph cfg-emph-mooncake" title="HiCache L3 tier on the shared Mooncake store -- RDMA needs the setup note on this row">Mooncake</span>';
    }
    if (part === 'Shared') {
      return '<span class="cfg-emph cfg-emph-shared" title="Runs on a shared GPU">Shared GPU</span>';
    }
    return esc(part);
  }).join('<span class="cfg-sep"> \u00b7 </span>');
}

// The note attached to a MODEL node (today only "superseded").  Model-level
// twin of the per-config caveat panel built in buildConfigRow: same markup and
// the same .caveat-title/.caveat-body/.caveat-commands classes, so one styling
// contract covers both and the chip reads the same wherever it appears.
function buildModelNote(marker, panelId) {
  const panel = document.createElement('div');
  panel.className = 'tree-model-note';
  panel.id = panelId;
  panel.hidden = true;
  const commands = (marker.commands || []).map(cmd =>
    '<li><span class="caveat-cmd-label">' + esc(cmd.label) + '</span>' +
    '<code>' + esc(cmd.command) + '</code></li>').join('');
  panel.innerHTML =
    '<p class="caveat-title">' + esc(marker.title) + '</p>' +
    '<p class="caveat-body">' + esc(marker.body) + '</p>' +
    (commands ? '<ul class="caveat-commands">' + commands + '</ul>' : '');
  return panel;
}

// One configuration leaf: select box, label, and the actions that were
// previously table-row buttons (details / download / delete).  A configuration
// whose deployment needs a manual step the catalog cannot express -- Mooncake
// RDMA, host IPC and a writable /cache, huge pages for the Engram host table,
// a CUDA 13 unit -- carries one caveat chip per step, each expanding its own
// note inline: the user must not discover the step only after deploying.
function buildConfigRow(cfg) {
  const e = cfg.entry;
  const caveats = cfg.caveats || [];

  const row = document.createElement('div');
  row.className = 'tree-config';

  // One chip PER caveat.  Two independent manual steps must stay readable as
  // two things ("shm + /cache", "PCAI 1.12.1+") instead of collapsing into
  // "2 caveats": the chip label is the summary, the hover title is the one-line
  // reason, and the click expands that caveat's own panel.
  const caveatPanelId = (caveat, i) =>
    'caveat-' + esc(e.catalog_id) + '-' + esc(caveat.id || i);
  // kind:"info" is a note (an upgrade the deployment could take), not a
  // hazard: it gets the information glyph and the green chip so a page of
  // warnings is not where the user has to look for it.
  const caveatChip = caveats.map((c, i) => {
    const info = c.kind === 'info';
    return '<button type="button" class="caveat-btn' + (info ? ' caveat-btn-info' : '') +
      '" aria-expanded="false"' +
      ' aria-controls="' + caveatPanelId(c, i) + '"' +
      ' title="' + esc(c.hover || c.title || 'Deployment caveat') + '">' +
      (info ? '\u24d8 ' : '\u26a0 ') + esc(c.chip) +
    '</button>';
  }).join('');

  // EVAL: a quantised variant with no eval block is served as equivalent to
  // the bf16 model whether or not it actually is -- the badge makes that gap
  // visible at a glance (bf16/full-precision entries never earn it).
  const unvalidatedBadge = cfg.unvalidated
    ? '<span class="cfg-badge-unvalidated"' +
        ' title="Quantised variant with no eval block recorded -- its quality versus the bf16 original is unmeasured">' +
        'unvalidated' +
      '</span>'
    : '';

  // ENGINE: an unpinned image tag can resolve to a different engine release on
  // the next deploy -- the badge makes that drift risk visible per config.
  const unpinnedBadge = cfg.pinned === false
    ? '<span class="cfg-badge-unpinned"' +
        ' title="Image tag floats (e.g. :latest) -- a redeploy can silently pick up a different inference engine release">' +
        'unpinned' +
      '</span>'
    : '';

  row.innerHTML =
    '<label class="tree-config-select"><input type="checkbox" data-catalog-id="' + esc(e.catalog_id) +
      '" data-tier="' + esc(e.tier || '') + '"></label>' +
    '<span class="tree-config-label">' + configLabelHtml(cfg) + '</span>' +
    caveatChip +
    unvalidatedBadge +
    unpinnedBadge +
    '<span class="tree-config-id">' + esc(cfg.model_id || '') + '</span>' +
    '<span class="tree-config-actions">' +
      '<button type="button" class="action-btn details-btn" data-details="' + esc(e.catalog_id) + '">Config</button>' +
      (cfg.model_id ? '<button type="button" class="action-btn download-btn" data-dl="' + esc(e.catalog_id) + '">Download</button>' : '') +
      '<button type="button" class="action-btn delete-btn" data-del="' + esc(e.catalog_id) + '">Delete</button>' +
    '</span>';

  row.querySelector('[data-details]').addEventListener('click', () => showDetails(e));
  const dlBtn = row.querySelector('[data-dl]');
  if (dlBtn) dlBtn.addEventListener('click', () => {
    window.location.href = '/?model=' + encodeURIComponent(cfg.model_id);
  });
  row.querySelector('[data-del]').addEventListener('click', () => deleteCatalogEntry(e.catalog_id, e.name));
  const box = row.querySelector('input[data-catalog-id]');
  box.addEventListener('change', updateSelectionCount);

  if (caveats.length === 0) return row;

  // The note sits under the whole row, so the row is WRAPPED rather than
  // restyled: the flex row keeps its layout and the panel gets its own line.
  const block = document.createElement('div');
  block.className = 'tree-config-block';

  const panels = caveats.map((c, i) => {
    const panel = document.createElement('div');
    panel.className = 'tree-config-caveat' + (c.kind === 'info' ? ' tree-config-caveat-info' : '');
    panel.id = caveatPanelId(c, i);
    panel.hidden = true;
    const commands = (c.commands || []).map(cmd =>
      '<li><span class="caveat-cmd-label">' + esc(cmd.label) + '</span>' +
      '<code>' + esc(cmd.command) + '</code></li>').join('');
    // A caveat whose whole point is a procedure elsewhere (the huge-pages
    // runbook) has to carry the link; the URL is an operator-facing doc, not
    // anything the catalog stores or pushes.
    const link = c.link && c.link.url
      ? '<p class="caveat-link"><a href="' + esc(c.link.url) + '"' +
        ' target="_blank" rel="noopener noreferrer">' +
        esc(c.link.label || c.link.url) + ' \u2197</a></p>'
      : '';
    panel.innerHTML =
      '<p class="caveat-title">' + esc(c.title) + '</p>' +
      '<p class="caveat-body">' + esc(c.body) + '</p>' +
      link +
      (commands ? '<ul class="caveat-commands">' + commands + '</ul>' : '');
    return panel;
  });

  row.querySelectorAll('.caveat-btn').forEach((chipBtn, i) => {
    const panel = panels[i];
    chipBtn.addEventListener('click', () => {
      panel.hidden = !panel.hidden;
      chipBtn.setAttribute('aria-expanded', panel.hidden ? 'false' : 'true');
    });
  });

  block.appendChild(row);
  panels.forEach(panel => block.appendChild(panel));
  return block;
}

// Lab-level "all" checkbox + per-node open/close bookkeeping.
function wireTreeControls() {
  catalogTiers.querySelectorAll('[data-select-lab]').forEach(cb => {
    cb.addEventListener('change', () => {
      const labEl = cb.closest('details.tree-lab');
      if (!labEl) return;
      // Only the configs currently rendered: with a GPU-class or text filter
      // active, "all" means "all of what I can see", never an invisible
      // selection the user cannot review before pushing.
      labEl.querySelectorAll('input[data-catalog-id]').forEach(box => {
        box.checked = cb.checked;
        if (cb.checked) selectedIds.add(box.dataset.catalogId);
        else selectedIds.delete(box.dataset.catalogId);
      });
      cb.indeterminate = false;
      updateSelectionCount();
      syncSelectionToDom();
    });
  });
  catalogTiers.querySelectorAll('details[data-node-key]').forEach(d => {
    d.addEventListener('toggle', () => {
      if (d.open) openKeys.add(d.dataset.nodeKey);
      else openKeys.delete(d.dataset.nodeKey);
    });
  });
}

function updateSelectionCount() {
  const n = catalogTiers.querySelectorAll('input[data-catalog-id]:checked').length;
  const btn = document.getElementById('push-selected-btn');
  if (btn) btn.textContent = n ? ('Push ' + n + ' Selected to MLIS') : 'Push Selected to MLIS';
}

// Reflect the persistent selection onto the freshly rendered checkboxes, and
// flag a lab's "all" box when every one of its visible configs is ticked.
function syncSelectionToDom() {
  catalogTiers.querySelectorAll('input[data-catalog-id]').forEach(box => {
    box.checked = selectedIds.has(box.dataset.catalogId);
  });
  catalogTiers.querySelectorAll('[data-select-lab]').forEach(cb => {
    const labEl = cb.closest('details.tree-lab');
    if (!labEl) return;
    const boxes = [...labEl.querySelectorAll('input[data-catalog-id]')];
    cb.checked = boxes.length > 0 && boxes.every(b => b.checked);
    cb.indeterminate = !cb.checked && boxes.some(b => b.checked);
  });
}

function updateSearchSummary(q, shown, total) {
  const el = document.getElementById('catalog-search-summary');
  if (!el) return;
  // The count window is part of the summary, not a hidden default: the page
  // opens with one active, so "N of M" must say what narrowed it.
  const range = gpuRangeLabel();
  const filtered = q || searchState.tier || range;
  if (!filtered || total === 0) {
    el.textContent = total + ' configurations in ' + (catalogData.tree || []).length + ' labs';
    return;
  }
  const scope = searchState.tier
    ? ((catalogData.tier_labels || {})[searchState.tier] || searchState.tier)
    : 'all GPU classes';
  el.textContent = shown + ' of ' + total + ' configurations (' + scope +
    (range ? ' \u00b7 ' + range : '') + ')';
}

// ---- Model details modal (full config that will be included) ----

const detailsModal = document.getElementById('details-modal');
const detailsTitle = document.getElementById('details-title');
const detailsBody = document.getElementById('details-body');

function showDetails(e) {
  // No version in the title: the stored version is always 1 (MLIS assigns the
  // real one on push), so printing it would claim the model IS v1.
  detailsTitle.textContent = e.name;
  const copy = {};
  for (const [k, v] of Object.entries(e)) {
    if (k === 'catalog_id' || k === 'tier') continue;
    if (k === 'chat_template_contents') {
      copy.chat_template_contents = '(template body — use the "Chat template preset" dropdown on the Download page)';
      continue;
    }
    copy[k] = v;
  }
  detailsBody.textContent = JSON.stringify(copy, null, 2);
  detailsModal.hidden = false;
}

function closeDetails() {
  detailsModal.hidden = true;
}
detailsModal.querySelector('.modal-close').addEventListener('click', closeDetails);
detailsModal.querySelector('.modal-backdrop').addEventListener('click', closeDetails);
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape' && !detailsModal.hidden) closeDetails();
});

async function deleteCatalogEntry(id, name) {
  if (!confirm('Delete "' + name + '" from the catalog?')) return;
  try {
    const r = await fetch('/api/catalog/' + id, { method: 'DELETE' });
    if (!r.ok) { alert('Error: ' + (await r.json()).detail); return; }
    loadCatalog();
  } catch (e) { alert('Error: ' + e); }
}

// ---- Add model form ----
const addModal = document.getElementById('add-modal');
const addBtn = document.getElementById('add-model-btn');
const addForm = document.getElementById('add-model-form');

addBtn.addEventListener('click', () => { addModal.hidden = false; });
addModal.querySelector('.modal-close').addEventListener('click', () => { addModal.hidden = true; });
addModal.querySelector('.modal-backdrop').addEventListener('click', () => { addModal.hidden = true; });

addForm.addEventListener('submit', async (e) => {
  e.preventDefault();
  const fd = new FormData(addForm);
  const entry = {
    tier: fd.get('tier'),
    name: fd.get('name'),
    // Stored as 1: MLIS assigns the real version at push time.
    version: 1,
    description: fd.get('description') || '',
    uri: fd.get('uri') || '',
    image: fd.get('image'),
    model_format: fd.get('model_format') || 'custom',
    arguments: (fd.get('arguments') || '').split('\n').map(s => s.trim()).filter(Boolean),
    environment: parseKv(fd.get('environment') || ''),
    resource_request_cpu: fd.get('resource_request_cpu') || '',
    resource_request_memory: fd.get('resource_request_memory') || '',
    resource_request_gpu: fd.get('resource_request_gpu') || '',
    resource_limit_cpu: fd.get('resource_limit_cpu') || '',
    resource_limit_memory: fd.get('resource_limit_memory') || '',
    resource_limit_gpu: fd.get('resource_limit_gpu') || '',
    resource_gpu_type: fd.get('resource_gpu_type') || '',
    caching_enabled: fd.get('caching_enabled') === 'on',
    project: fd.get('project') || '',
    chat_template_path: fd.get('chat_template_path') || '',
    chat_template_contents: fd.get('chat_template_contents') || '',
    metadata: parseJsonSafe(fd.get('metadata'), { tags: '', modelCategory: 'other' }),
    registry: null,
  };
  try {
    const r = await fetch('/api/catalog', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(entry),
    });
    if (!r.ok) { alert('Error: ' + (await r.json()).detail); return; }
    addModal.hidden = true;
    addForm.reset();
    loadCatalog();
  } catch (e) { alert('Error: ' + e); }
});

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

function parseJsonSafe(text, fallback) {
  try { return JSON.parse(text); } catch { return fallback; }
}

// ---- Optional project for the push (download page's namespace combobox) ----
//
// The project a packaged model is filed under.  In PCAI a project IS a
// namespace, so this offers the same /api/namespaces list the download page
// uses, fetched lazily on first open; an RBAC denial leaves the field
// free-text.  Empty keeps the historical behaviour: the config's own project
// if it names one, else the chart default (catalog.defaultProject), else blank
// -- which MLIS shows only under "All projects".
const projectInput = document.getElementById('push-project-input');
const projectToggle = document.getElementById('push-project-toggle');
const projectMenu = document.getElementById('push-project-menu');
const projectEffective = document.getElementById('push-project-effective');

// PCAI namespaces are project-<name>, but MLIS files a model by project NAME:
// the server strips the prefix (versioning.strip_project_prefix).  Show the
// value that will actually be pushed so the field cannot surprise anyone.
function updateProjectEffective() {
  if (!projectEffective) return;
  const raw = ((projectInput && projectInput.value) || '').trim();
  const stripped = raw.startsWith('project-') ? raw.slice('project-'.length) : '';
  projectEffective.hidden = !stripped;
  projectEffective.textContent = stripped ? '\u2192 pushes as ' + stripped : '';
}
let knownNamespaces = null;
let namespacesPending = false;

async function fetchNamespaces() {
  if (knownNamespaces !== null) return knownNamespaces;
  if (namespacesPending) return null;
  namespacesPending = true;
  try {
    const r = await fetch('/api/namespaces');
    const data = await r.json();
    if (!r.ok) throw new Error(data.detail || ('HTTP ' + r.status));
    knownNamespaces = data.namespaces || [];
  } catch (e) {
    console.error('namespace list fetch failed', e);
    knownNamespaces = null;
  } finally {
    namespacesPending = false;
  }
  return knownNamespaces;
}

async function showProjectMenu() {
  if (!projectMenu) return;
  if (knownNamespaces === null) {
    projectMenu.innerHTML = '<div class="combo-empty">Loading projects...</div>';
    projectMenu.hidden = false;
    if ((await fetchNamespaces()) === null) { projectMenu.hidden = true; return; }
  }
  const q = (projectInput.value || '').trim().toLowerCase();
  const matches = (knownNamespaces || []).filter(ns => ns.toLowerCase().includes(q)).slice(0, 50);
  projectMenu.innerHTML = '';
  if (!matches.length) {
    projectMenu.innerHTML = '<div class="combo-empty">No project-user-* namespace matches — you can still type one manually.</div>';
  } else {
    for (const ns of matches) {
      const item = document.createElement('button');
      item.type = 'button';
      item.className = 'combo-item';
      item.innerHTML = '<span class="combo-item-id">' + esc(ns) + '</span>';
      item.addEventListener('click', () => {
        projectInput.value = ns;
        projectMenu.hidden = true;
        updateProjectEffective();
      });
      projectMenu.appendChild(item);
    }
  }
  projectMenu.hidden = false;
}

if (projectInput && projectToggle && projectMenu) {
  projectToggle.addEventListener('click', () => {
    if (projectMenu.hidden) showProjectMenu();
    else projectMenu.hidden = true;
  });
  projectInput.addEventListener('focus', () => showProjectMenu());
  projectInput.addEventListener('input', () => {
    updateProjectEffective();
    if (knownNamespaces !== null) showProjectMenu();
  });
  projectInput.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' || e.key === 'Enter') projectMenu.hidden = true;
  });
  document.addEventListener('click', (e) => {
    if (!e.target.closest('.push-project')) projectMenu.hidden = true;
  });
  updateProjectEffective();
}

// The project to send with this push ('' = leave it to the config/chart
// default).  Returns null after alerting on a value the server would reject.
function selectedProject() {
  const value = ((projectInput && projectInput.value) || '').trim();
  if (!value) return '';
  if (!/^[a-z0-9]([-a-z0-9]*[a-z0-9])?$/.test(value)) {
    alert('Project must be a Kubernetes namespace name: lowercase letters, digits and "-", ' +
      'starting and ending with a letter or digit.');
    return null;
  }
  return value;
}

// ---- Push to MLIS ----
document.getElementById('push-selected-btn').addEventListener('click', async () => {
  const ids = new Set([...catalogTiers.querySelectorAll('input[data-catalog-id]:checked')].map(c => c.dataset.catalogId));
  if (ids.size === 0) { alert('Select at least one model to push.'); return; }
  // Read from the tree (the single grouping source) so a push sends exactly
  // the configurations the user sees, in tree order.
  const configs = [];
  for (const lab of catalogData.tree || []) {
    for (const model of lab.models) {
      for (const cfg of model.configs) {
        const e = cfg.entry;
        if (!ids.has(e.catalog_id)) continue;
        const { catalog_id, tier, ...rest } = e;
        configs.push(rest);
      }
    }
  }
  await doPush(configs);
});

// Parse the direct-JSON textarea: accepts a single {MODEL_CONFIGURATION}
// object or a [{MC1}, {MC2}, ...] array.  Returns the normalized array or
// null (after alerting) on invalid input.
function parseDirectJson() {
  const text = document.getElementById('direct-json').value.trim();
  if (!text) { alert('Paste JSON first — a single object or an array.'); return null; }
  let parsed;
  try {
    parsed = JSON.parse(text);
  } catch (e) { alert('Invalid JSON: ' + e.message); return null; }
  if (typeof parsed !== 'object' || parsed === null) {
    alert('Invalid JSON: expected an object or an array.'); return null;
  }
  return Array.isArray(parsed) ? parsed : [parsed];
}

document.getElementById('push-direct-btn').addEventListener('click', async () => {
  const configs = parseDirectJson();
  if (!configs) return;
  await doPush(configs);
});

// A push is a database round-trip, and its per-model table renders at the
// BOTTOM of the page.  Without a status line beside the button (and a scroll to
// the table) a push that worked looked like nothing had happened.
function setPushBusy(busy) {
  for (const id of ['push-selected-btn', 'push-direct-btn']) {
    const btn = document.getElementById(id);
    if (!btn) continue;
    btn.disabled = busy;
    btn.setAttribute('aria-busy', busy ? 'true' : 'false');
  }
}

function pushStatusText(data) {
  const parts = [data.pushed + ' pushed'];
  if (data.skipped) parts.push(data.skipped + ' skipped');
  if (data.errors) parts.push(data.errors + ' errored');
  return 'Push to MLIS: ' + parts.join(', ') + '.';
}

async function doPush(configs) {
  const project = selectedProject();
  if (project === null) return;
  const url = '/api/push' + (project ? '?project=' + encodeURIComponent(project) : '');
  pushResults.innerHTML = '<p class="hint">Pushing ' + configs.length + ' model(s) to MLIS' +
    (project ? ' under <strong>' + esc(project) + '</strong>' : '') + '...</p>';
  setStatus('Pushing ' + configs.length + ' model(s) to MLIS' +
    (project ? ' under ' + project : '') + '...', '');
  setPushBusy(true);
  try {
    const r = await fetch(url, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(configs),
    });
    const data = await r.json();
    if (!r.ok) throw new Error(data.detail || ('HTTP ' + r.status));
    renderPushResults(data, project);
    setStatus(pushStatusText(data), data.errors ? 'error' : 'ok');
    pushResults.scrollIntoView({ behavior: 'smooth', block: 'start' });
  } catch (e) {
    pushResults.innerHTML = '<p class="msg error">Error: ' + esc(e.message || e) + '</p>';
    setStatus('Push to MLIS failed: ' + (e.message || e), 'error');
  } finally {
    setPushBusy(false);
  }
}

function renderPushResults(data, project) {
  const { results, pushed, skipped, errors } = data;
  const bumped = results.filter(r => r.bumped).length;
  // The pushed rows are in MLIS now, so give the user the way there.  The link
  // is absent when the deployment has no catalog.mlisUrl.
  const mlis = document.getElementById('mlis-link');
  let html = '<div class="push-summary">Pushed: <strong>' + pushed + '</strong>' +
    ' | Skipped: <strong>' + skipped + '</strong>' +
    ' | Errors: <strong>' + errors + '</strong>' +
    (project ? ' | Project: <strong>' + esc(project) + '</strong>' : '') +
    (mlis ? ' | <a class="mlis-link-inline" href="' + esc(mlis.href) +
      '" target="_blank" rel="noopener noreferrer">Open MLIS \u2197</a>' : '') +
    '</div>';
  if (bumped) {
    html += '<p class="msg">' + bumped + ' configuration' + (bumped === 1 ? '' : 's') +
      ' landed as a NEW version: MLIS already has that model name with a different configuration. ' +
      'The Version column shows what MLIS assigned.</p>';
  }
  html += '<table class="catalog-table"><thead><tr><th>Name</th><th>Version</th><th>Status</th><th>Detail</th></tr></thead><tbody>';
  for (const r of results) {
    const cls = r.status === 'pushed' ? 'push-ok' : r.status === 'skipped' ? 'push-skip' : 'push-err';
    const version = r.status === 'error'
      ? '\u2014'
      : esc(r.version) + (r.bumped ? ' <em title="MLIS already has this name with a different configuration">new</em>' : '');
    html += '<tr class="' + cls + '"><td>' + esc(r.name) + '</td><td>' + version + '</td><td>' + r.status + '</td><td>' + esc(r.detail) + '</td></tr>';
  }
  html += '</tbody></table>';
  pushResults.innerHTML = html;
}

// "Add to Catalog": add the direct-JSON entries (single object or array) to
// the catalog so they appear in the tiers table above.  Duplicates (same
// catalog_id, or same name + deployment configuration) are skipped
// server-side; the version is always stored as 1 and assigned by MLIS on push.
document.getElementById('add-direct-btn').addEventListener('click', async () => {
  const configs = parseDirectJson();
  if (!configs) return;
  pushResults.innerHTML = '<p class="hint">Adding ' + configs.length + ' entr' +
    (configs.length === 1 ? 'y' : 'ies') + ' to the catalog...</p>';
  try {
    const r = await fetch('/api/catalog/batch', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(configs),
    });
    const data = await r.json();
    if (!r.ok) throw new Error(data.detail || ('HTTP ' + r.status));
    let html = '<div class="push-summary">Added: <strong>' + data.added + '</strong>' +
      ' | Skipped: <strong>' + data.skipped + '</strong></div>';
    html += '<table class="catalog-table"><thead><tr><th>Name</th><th>Status</th><th>Detail</th></tr></thead><tbody>';
    for (const res of data.results) {
      const cls = res.status === 'added' ? 'push-ok' : 'push-skip';
      html += '<tr class="' + cls + '"><td>' + esc(res.name) + '</td><td>' + res.status + '</td><td>' + esc(res.detail) + '</td></tr>';
    }
    html += '</tbody></table>';
    pushResults.innerHTML = html;
    await loadCatalog();
    setStatus('Added ' + data.added + ' entr' + (data.added === 1 ? 'y' : 'ies') +
      ' to the catalog' + (data.skipped ? ', skipped ' + data.skipped : '') + '.', 'ok');
  } catch (e) {
    pushResults.innerHTML = '<p class="msg error">Error: ' + e.message + '</p>';
  }
});

// Inline status next to the buttons (top of the page) — the #catalog-msg
// div sits below the whole table, which made refresh feedback invisible.
const catalogStatus = document.getElementById('catalog-status');
function setStatus(text, kind) {
  if (!catalogStatus) return;
  catalogStatus.textContent = text;
  catalogStatus.className = 'ctl-status' + (kind ? ' ' + kind : '');
  catalogMsg.className = 'msg' + (kind ? ' ' + kind : '');
  catalogMsg.textContent = text;  // keep the bottom-of-page copy in sync
}

const refreshCatalogBtn = document.getElementById('refresh-catalog-btn');
refreshCatalogBtn.addEventListener('click', async () => {
  refreshCatalogBtn.disabled = true;
  setStatus('Reloading catalog...', '');
  try {
    await loadCatalog();
    const n = Object.values(catalogData.tiers || {}).reduce((a, l) => a + l.length, 0);
    setStatus('Catalog reloaded — ' + n + ' entr' + (n === 1 ? 'y' : 'ies') +
      ' · ' + new Date().toLocaleTimeString(), 'ok');
  } catch (e) {
    setStatus('Reload failed: ' + e.message, 'error');
  } finally {
    refreshCatalogBtn.disabled = false;
  }
});

// "Refresh from GitHub": fetch the latest catalog JSON from GitHub via the
// API and merge it in (new entries added, user edits kept, removed entries
// stay removed), then re-render the table.
const refreshGithubBtn = document.getElementById('refresh-github-btn');
if (refreshGithubBtn) {
  refreshGithubBtn.addEventListener('click', async () => {
    refreshGithubBtn.disabled = true;
    setStatus('Refreshing from GitHub...', '');
    try {
      const r = await fetch('/api/catalog/refresh', { method: 'POST' });
      const data = await r.json();
      if (!r.ok) throw new Error(data.detail || ('HTTP ' + r.status));
      if (data.added) {
        setStatus('Refreshed from GitHub: ' + data.added + ' new entr' +
          (data.added === 1 ? 'y' : 'ies') + ' added' +
          (data.skipped ? ', ' + data.skipped + ' already in catalog' : '') +
          (data.removed ? ', ' + data.removed + ' removed entr' + (data.removed === 1 ? 'y' : 'ies') + ' skipped' : '') + '.', 'ok');
      } else {
        setStatus('Up to date with GitHub' +
          (data.skipped ? ' (' + data.skipped + ' entr' + (data.skipped === 1 ? 'y' : 'ies') + ' already present)' : '') +
          (data.removed ? ', ' + data.removed + ' removed entr' + (data.removed === 1 ? 'y' : 'ies') + ' stayed removed' : '') + '.', 'ok');
      }
      await loadCatalog();
    } catch (e) {
      setStatus('Refresh from GitHub failed: ' + e.message, 'error');
    } finally {
      refreshGithubBtn.disabled = false;
    }
  });
}

// ---- Catalog search ----
// Filters the rendered tree live.  Re-rendering (rather than hiding rows) keeps
// the lab/model counts honest: they report what matched, not what was hidden.
const searchInput = document.getElementById('catalog-search-input');
const searchClear = document.getElementById('catalog-search-clear');

// Both filters share one URL writer, so a filtered view (text AND/OR GPU class)
// is always a shareable link.
function syncUrl() {
  try {
    const url = new URL(window.location.href);
    if (searchState.query) url.searchParams.set('q', searchState.query);
    else url.searchParams.delete('q');
    if (searchState.tier) url.searchParams.set('gpu', searchState.tier);
    else url.searchParams.delete('gpu');
    // The count window rides the URL only when it differs from the class
    // default, so ?gpu=l40s stays short and still restores 1-2.  A cleared
    // box is written as an EMPTY value (?gmax=) so the link reproduces it.
    const dflt = gpuDefaultFor(searchState.tier);
    setCountParam(url, 'gmin', searchState.minGpu, dflt.min);
    setCountParam(url, 'gmax', searchState.maxGpu, dflt.max);
    window.history.replaceState(null, '', url);
  } catch (e) { /* non-fatal: the filter still applies */ }
}

function setCountParam(url, name, value, dflt) {
  if (value === dflt) {
    url.searchParams.delete(name);
    return;
  }
  url.searchParams.set(name, value === null ? '' : String(value));
}

function applySearch(value) {
  searchState.query = value;
  if (searchClear) searchClear.hidden = !value;
  syncUrl();
  renderCatalog();
}

function applyTier(value) {
  // The window defaults are per GPU class.  An untouched default follows the
  // class; a range the user typed is theirs and survives the switch.
  const previous = gpuDefaultFor(searchState.tier);
  const untouched = searchState.minGpu === previous.min && searchState.maxGpu === previous.max;
  searchState.tier = value;
  if (untouched) {
    const next = gpuDefaultFor(value);
    searchState.minGpu = next.min;
    searchState.maxGpu = next.max;
  }
  // Re-sync even when a custom range is kept: the "default N-M" hint belongs
  // to the newly selected class, and the boxes must show the range in force.
  syncGpuCountInputs();
  syncUrl();
  renderCatalog();
}

if (searchInput) {
  let debounce = null;
  searchInput.addEventListener('input', () => {
    clearTimeout(debounce);
    // Short debounce keeps typing smooth while the user is still mid-word.
    debounce = setTimeout(() => applySearch(searchInput.value), 120);
  });
  searchInput.addEventListener('keydown', (ev) => {
    if (ev.key === 'Escape') {
      searchInput.value = '';
      applySearch('');
    }
  });
}
if (searchClear) {
  searchClear.addEventListener('click', () => {
    if (searchInput) { searchInput.value = ''; searchInput.focus(); }
    applySearch('');
  });
}

// ---- GPU class filter ----
const gpuRadios = [...document.querySelectorAll('input[name="gpu-class"]')];
if (gpuRadios.length) {
  gpuRadios.forEach(radio => {
    radio.addEventListener('change', () => {
      if (radio.checked) applyTier(radio.value);
    });
  });
  // Restore a ?gpu= deep link onto the matching radio (the template renders
  // "All" checked, so without this the URL and the control would disagree).
  if (searchState.tier) {
    const match = gpuRadios.find(r => r.value === searchState.tier);
    if (match) match.checked = true;
    else searchState.tier = '';
  }
}

// ---- GPU count filter ----
// After load the two inputs are the window's source of truth; the class radios
// re-seed them (applyTier) and Reset restores the selected class's default.
const gpuMinInput = document.getElementById('gpu-count-min');
const gpuMaxInput = document.getElementById('gpu-count-max');
const gpuResetBtn = document.getElementById('gpu-count-reset');
const gpuDefaultHint = document.getElementById('gpu-count-default');

function syncGpuCountInputs() {
  if (gpuMinInput) gpuMinInput.value = searchState.minGpu === null ? '' : String(searchState.minGpu);
  if (gpuMaxInput) gpuMaxInput.value = searchState.maxGpu === null ? '' : String(searchState.maxGpu);
  if (gpuDefaultHint) {
    const dflt = gpuDefaultFor(searchState.tier);
    gpuDefaultHint.textContent = dflt.min === null || dflt.max === null
      ? ''
      : 'default ' + dflt.min + '\u2013' + dflt.max;
  }
}

function applyGpuCount(key, raw) {
  searchState[key] = gpuCountOrNull(raw);
  syncUrl();
  renderCatalog();
}

if (gpuMinInput) {
  gpuMinInput.addEventListener('input', () => applyGpuCount('minGpu', gpuMinInput.value));
  // On commit, reflect the clamped value the filter actually used (typing
  // "-3" or "2.7" must not leave the box disagreeing with the tree).
  gpuMinInput.addEventListener('change', () => {
    applyGpuCount('minGpu', gpuMinInput.value);
    syncGpuCountInputs();
  });
}
if (gpuMaxInput) {
  gpuMaxInput.addEventListener('input', () => applyGpuCount('maxGpu', gpuMaxInput.value));
  gpuMaxInput.addEventListener('change', () => {
    applyGpuCount('maxGpu', gpuMaxInput.value);
    syncGpuCountInputs();
  });
}
if (gpuResetBtn) {
  gpuResetBtn.addEventListener('click', () => {
    const dflt = gpuDefaultFor(searchState.tier);
    searchState.minGpu = dflt.min;
    searchState.maxGpu = dflt.max;
    syncGpuCountInputs();
    syncUrl();
    renderCatalog();
  });
}
// The template renders the All-class defaults; a ?gpu= / ?gmin= / ?gmax= deep
// link must win, so push the seeded state into the inputs before the first
// render.
syncGpuCountInputs();

if (searchInput && searchState.query) {
  searchInput.value = searchState.query;
  if (searchClear) searchClear.hidden = false;
}

loadCatalog();
