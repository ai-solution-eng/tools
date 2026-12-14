async function call(method, url, body, isForm) {
  const opts = { method, headers: {} };
  if (body !== undefined) {
    if (isForm) opts.body = body;
    else {
      opts.headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(body);
    }
  }
  const r = await fetch(url, opts);
  let data = null;
  try {
    data = await r.json();
  } catch {
    data = null;
  }
  if (!r.ok) {
    const msg = (data && (typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail))) || `${r.status} ${r.statusText}`;
    throw new Error(msg);
  }
  return data;
}

const base = (a) => `/api/apps/${encodeURIComponent(a.ns)}/${encodeURIComponent(a.name)}`;
const q = (o) => new URLSearchParams(Object.entries(o).filter(([, v]) => v !== undefined && v !== null && v !== '')).toString();

export const api = {
  me: () => call('GET', '/api/me'),
  apps: () => call('GET', '/api/apps'),
  app: (a) => call('GET', base(a)),
  versions: (a) => call('GET', `${base(a)}/versions`),
  plan: (a, body) => call('POST', `${base(a)}/plan`, body),
  analyze: (a, body) => call('POST', `${base(a)}/analyze`, body),
  preflight: (a, target) => call('GET', `${base(a)}/preflight?${q({ target })}`),
  apply: (a, body) => call('POST', `${base(a)}/apply`, body),
  stop: (a) => call('POST', `${base(a)}/stop`, {}),
  verify: (a) => call('POST', `${base(a)}/verify`, {}),
  namespace: (a) => call('GET', `${base(a)}/namespace`),
  podlog: (a, pod, container, previous) => call('GET', `${base(a)}/podlog?${q({ pod, container, previous })}`),
  pins: (a) => call('GET', `${base(a)}/pins`),
  drift: (a) => call('GET', `${base(a)}/drift`),
  prepull: (a, body) => call('POST', `${base(a)}/prepull`, body),
  prepullStatus: (a, tag) => call('GET', `${base(a)}/prepull/${tag}`),
  jobs: (a) => call('GET', `${base(a)}/jobs`),
  log: (pod) => call('GET', `/api/jobs/${encodeURIComponent(pod)}/log`),
  backups: (a) => call('GET', `${base(a)}/backups`),
  restore: (a, id) => call('POST', `${base(a)}/restore`, { id: id ?? null }),
  analysis: (a) => call('GET', `${base(a)}/analysis`),
  dumps: (a) => call('GET', `${base(a)}/dumps`),
  ops: (appName) => call('GET', `/api/ops?${q({ app_name: appName })}`),
  audit: (appName) => call('GET', `/api/audit?${q({ app_name: appName })}`),
  requests: () => call('GET', '/api/requests'),
  decide: (id, decision) => call('POST', `/api/requests/${id}/${decision}`, {}),
  fleet: (refresh) => call('GET', `/api/fleet?${q({ refresh })}`),
  exportPlan: (a, body) => call('POST', `${base(a)}/export`, body),
  explain: (a, question, context) => call('POST', `${base(a)}/explain`, { question, context: context || {} }),
  upload: (file, chart) => {
    const f = new FormData();
    f.append('file', file);
    return call('POST', `/api/charts?chart=${encodeURIComponent(chart || '')}`, f, true);
  },
};
