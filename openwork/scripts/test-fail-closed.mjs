#!/usr/bin/env node
// Regression tests for the openwork fail-closed registry + duplicate/orphan
// auto-heal behavior. Loads the RENDERED router server.mjs with a mocked
// Kubernetes API (k8sRequest) and exercises resolveUserEnvironment() and
// sweepLegacyDind() against an in-memory object store. Run through
// scripts/test-security-hardening.sh.
import fs from 'node:fs'
import path from 'node:path'
import { pathToFileURL } from 'node:url'

const src = process.argv[2]
if (!src) { console.error('usage: test-fail-closed.mjs <rendered-router-server.mjs>'); process.exit(2) }

process.env.POD_NAMESPACE = process.env.POD_NAMESPACE || 'openwork-web-helm'
process.env.PLATFORM_INTEGRATION_ENABLED = 'true'
process.env.USER_REGISTRY_SECRET = process.env.USER_REGISTRY_SECRET || 'openwork-web-helm-users'

let s = fs.readFileSync(src, 'utf8')
const stub = (from, to) => {
  if (!s.includes(from)) throw new Error('router source changed; update test stub: ' + from.slice(0, 80))
  s = s.replace(from, to)
}
stub("const serviceAccountToken = fs.readFileSync('/var/run/secrets/kubernetes.io/serviceaccount/token', 'utf8').trim()", "const serviceAccountToken = 'test-token'")
stub("const serviceAccountCa = fs.readFileSync('/var/run/secrets/kubernetes.io/serviceaccount/ca.crt')", "const serviceAccountCa = Buffer.from('test-ca')")

// Replace the real HTTPS Kubernetes client with a delegating mock. Tests
// install their in-memory store on globalThis.__k8sRequest.
const k8sStart = s.indexOf('function k8sRequest(method, path, body) {')
const k8sEnd = s.indexOf('async function ensureLease(name) {')
if (k8sStart < 0 || k8sEnd < 0 || k8sEnd <= k8sStart) throw new Error('router source changed; cannot install k8sRequest mock')
s = s.slice(0, k8sStart) + `function k8sRequest(method, path, body) {
  if (typeof globalThis.__k8sRequest !== 'function') throw new Error('k8sRequest mock not installed')
  return Promise.resolve().then(() => globalThis.__k8sRequest(method, path, body))
}

` + s.slice(k8sEnd)

// Drop the listener + timers; keep the helper functions.
s = s.replace(/server\.listen\(8080, '0\.0\.0\.0', \(\) => \{\n\s*console\.log\('opencode router listening on 0\.0\.0\.0:8080'\)\n\s*\}\)\n/, '')
s = s.replace(/\n\s*setInterval\(sweepStaleClearJobs, 60000\)\n/, '\n')
s = s.replace(/\n\s*setTimeout\(\(\) => \{\n\s*sweepLegacyDind\(\)[\s\S]*?\}, 1500\)\n/, '\n')
s += '\nexport { resolveUserEnvironment, sweepLegacyDind, loadUserRegistry, namesForSlug, unitNetworkPolicyName, platformContextCache, userTemplateVersion, namespace, registrySecretName, ensureUnitNetworkPolicy }\n'

const testable = path.join(path.dirname(src), 'router-failclosed-testable.mjs')
fs.writeFileSync(testable, s)
const mod = await import(pathToFileURL(testable).href)
const NS = mod.namespace
const REG_SECRET = mod.registrySecretName

const fails = []
function check(cond, msg) { if (!cond) fails.push(msg) }
function eq(a, b, msg) { if (a !== b) fails.push(msg + ': got ' + JSON.stringify(a) + ', want ' + JSON.stringify(b)) }

async function capture(fn) {
  const logs = []
  const origLog = console.log
  const origErr = console.error
  console.log = (...args) => { logs.push(args.map((a) => (typeof a === 'string' ? a : (a && a.message) || String(a))).join(' ')) }
  console.error = (...args) => { logs.push(args.map((a) => (typeof a === 'string' ? a : (a && a.message) || String(a))).join(' ')) }
  let result
  let error = null
  try { result = await fn() } catch (e) { error = e } finally { console.log = origLog; console.error = origErr }
  return { result, error, logs }
}

const COLLECTION_RES = [
  /^\/apis\/apps\/v1\/deployments$/,
  /^\/apis\/apps\/v1\/namespaces\/[^/]+\/deployments$/,
  /^\/api\/v1\/namespaces\/[^/]+\/services$/,
  /^\/apis\/networking\.k8s\.io\/v1\/namespaces\/[^/]+\/networkpolicies$/,
  /^\/apis\/coordination\.k8s\.io\/v1\/namespaces\/[^/]+\/leases$/,
  /^\/api\/v1\/namespaces\/[^/]+\/configmaps$/,
  /^\/api\/v1\/namespaces\/[^/]+\/secrets$/,
  /^\/api\/v1\/namespaces\/[^/]+\/persistentvolumeclaims$/,
  /^\/api\/v1\/namespaces\/[^/]+\/pods$/,
  /^\/api\/v1\/namespaces$/,
  /^\/apis\/networking\.istio\.io\/v1\/namespaces\/[^/]+\/virtualservices$/,
  /^\/apis\/batch\/v1\/namespaces\/[^/]+\/jobs$/,
]

function createMockK8s() {
  const store = new Map()
  const calls = []
  const deleted = []
  const created = []
  let failRule = null

  const isCollection = (p) => COLLECTION_RES.some((rx) => rx.test(p))
  const matchesSelector = (item, selector) => {
    if (!selector) return true
    return selector.split(',').every((part) => {
      const idx = part.indexOf('=')
      if (idx < 0) return true
      const k = part.slice(0, idx).trim()
      const v = part.slice(idx + 1).trim()
      const labels = item?.metadata?.labels || {}
      return labels[k] === v
    })
  }
  const listItems = (p, selector) => {
    if (p === '/apis/apps/v1/deployments') {
      return [...store.entries()]
        .filter(([k]) => /^\/apis\/apps\/v1\/namespaces\/[^/]+\/deployments\/[^/]+$/.test(k))
        .map(([, v]) => v)
        .filter((o) => matchesSelector(o, selector))
    }
    if (p === '/api/v1/namespaces') {
      return [...store.entries()]
        .filter(([k]) => /^\/api\/v1\/namespaces\/[^/]+$/.test(k))
        .map(([, v]) => v)
    }
    const prefix = p + '/'
    return [...store.entries()]
      .filter(([k]) => k.startsWith(prefix) && !k.slice(prefix.length).includes('/'))
      .map(([, v]) => v)
      .filter((o) => matchesSelector(o, selector))
  }

  const api = { store, calls, deleted, created }
  api.reset = () => { store.clear(); calls.length = 0; deleted.length = 0; created.length = 0; failRule = null }
  api.fail = (match, statusCode = 500, message = 'injected Kubernetes API failure') => { failRule = { match, statusCode, message } }
  api.clearFail = () => { failRule = null }
  api.has = (p) => store.has(p)
  api.get = (p) => store.get(p)
  api.seedRegistry = (users) => {
    const payload = typeof users === 'string' ? users : JSON.stringify(users)
    store.set(`/api/v1/namespaces/${NS}/secrets/${REG_SECRET}`, {
      apiVersion: 'v1', kind: 'Secret', metadata: { name: REG_SECRET, namespace: NS },
      data: { users: Buffer.from(payload, 'utf8').toString('base64') },
    })
  }
  api.seedProject = (ns, user) => {
    store.set(`/api/v1/namespaces/${ns}/configmaps/project-info`, {
      apiVersion: 'v1', kind: 'ConfigMap', metadata: { name: 'project-info', namespace: ns },
      data: { uid: '10000029', gid: '1001', user, group: user, homedir: `/home/${user}` },
    })
  }
  api.seedDeployment = (ns, name, slug, opts = {}) => {
    const dep = {
      apiVersion: 'apps/v1', kind: 'Deployment',
      metadata: {
        name, namespace: ns,
        labels: { 'openwork-user-managed': 'true', 'openwork-user-slug': slug, ...(opts.labels || {}) },
      },
      spec: {
        replicas: 1,
        strategy: { type: 'Recreate' },
        template: {
          metadata: {
            annotations: {
              'openwork-web-helm/user-template-version': mod.userTemplateVersion,
              ...(opts.annotations || {}),
            },
          },
          spec: { containers: [], volumes: opts.volumes || [] },
        },
      },
    }
    store.set(`/apis/apps/v1/namespaces/${ns}/deployments/${name}`, dep)
    return dep
  }
  api.seedService = (ns, name, slug) => {
    store.set(`/api/v1/namespaces/${ns}/services/${name}`, {
      apiVersion: 'v1', kind: 'Service', metadata: { name, namespace: ns, labels: { 'openwork-user-managed': 'true', 'openwork-user-slug': slug } }, spec: {},
    })
  }
  api.seedNetworkPolicy = (ns, name, slug) => {
    store.set(`/apis/networking.k8s.io/v1/namespaces/${ns}/networkpolicies/${name}`, {
      apiVersion: 'networking.k8s.io/v1', kind: 'NetworkPolicy', metadata: { name, namespace: ns, labels: { 'openwork-user-managed': 'true', 'openwork-user-slug': slug } }, spec: {},
    })
  }
  api.seedLease = (ns, name) => {
    store.set(`/apis/coordination.k8s.io/v1/namespaces/${ns}/leases/${name}`, {
      apiVersion: 'coordination.k8s.io/v1', kind: 'Lease', metadata: { name, namespace: ns, labels: { 'openwork-user-managed': 'true' } }, spec: {},
    })
  }
  api.seedConfigMap = (ns, name, data = {}, labels = {}) => {
    store.set(`/api/v1/namespaces/${ns}/configmaps/${name}`, {
      apiVersion: 'v1', kind: 'ConfigMap', metadata: { name, namespace: ns, labels: { 'openwork-user-managed': 'true', ...labels } }, data,
    })
  }
  api.seedPvc = (ns, name, phase = 'Bound') => {
    store.set(`/api/v1/namespaces/${ns}/persistentvolumeclaims/${name}`, {
      apiVersion: 'v1', kind: 'PersistentVolumeClaim', metadata: { name, namespace: ns, labels: { 'openwork-user-managed': 'true' } }, status: { phase },
    })
  }
  api.request = async (method, rawPath, body) => {
    calls.push({ method, path: rawPath, body })
    if (failRule) {
      const hit = typeof failRule.match === 'function'
        ? failRule.match(method, rawPath, body)
        : (failRule.match instanceof RegExp ? failRule.match.test(`${method} ${rawPath}`) : String(rawPath).includes(failRule.match))
      if (hit) {
        const e = new Error(`${failRule.message}: ${method} ${rawPath}`)
        e.statusCode = failRule.statusCode
        throw e
      }
    }
    const qIdx = String(rawPath).indexOf('?')
    const p = qIdx >= 0 ? String(rawPath).slice(0, qIdx) : String(rawPath)
    const query = qIdx >= 0 ? String(rawPath).slice(qIdx + 1) : ''
    if (method === 'GET') {
      if (store.has(p)) return store.get(p)
      if (isCollection(p)) {
        const selector = new URLSearchParams(query).get('labelSelector') || ''
        return { items: listItems(p, selector) }
      }
      return null
    }
    if (method === 'POST') {
      const name = body?.metadata?.name
      if (!name) { const e = new Error('mock POST without metadata.name: ' + p); e.statusCode = 422; throw e }
      const key = `${p}/${name}`
      if (store.has(key)) { const e = new Error('already exists: ' + key); e.statusCode = 409; throw e }
      store.set(key, body)
      created.push(key)
      return body
    }
    if (method === 'PATCH') {
      const existing = store.get(p)
      if (!existing) return null
      const merged = { ...existing, ...body }
      merged.metadata = { ...(existing.metadata || {}), ...(body?.metadata || {}) }
      if (body?.metadata?.labels) merged.metadata.labels = { ...(existing.metadata?.labels || {}), ...body.metadata.labels }
      if (body?.spec) merged.spec = { ...(existing.spec || {}), ...body.spec }
      if (body?.data) merged.data = { ...(existing.data || {}), ...body.data }
      store.set(p, merged)
      return merged
    }
    if (method === 'PUT') { store.set(p, body); return body }
    if (method === 'DELETE') {
      deleted.push(p)
      if (!store.has(p)) return null
      store.delete(p)
      return { status: 'Success' }
    }
    throw new Error('unexpected method ' + method)
  }
  return api
}

const k8s = createMockK8s()
globalThis.__k8sRequest = k8s.request

function installFresh() {
  k8s.reset()
  mod.platformContextCache.clear()
}

function newTest(name, fn) {
  return (async () => {
    installFresh()
    try { await fn() } catch (error) { fails.push(name + ': threw unexpectedly: ' + (error && error.stack || error)) }
  })()
}

// --- 1. Registry read/API error: fail closed (5xx), never isSsoUser=false ---
async function testRegistryError() {
  for (const status of [500, 403]) {
    installFresh()
    k8s.fail((method, p) => method === 'GET' && p.includes(`/secrets/${REG_SECRET}`), status, 'registry read failed')
    const out = await capture(() => mod.resolveUserEnvironment(`registry-err-${status}`))
    check(!!out.error, `registry error (${status}): resolveUserEnvironment must reject`)
    if (out.error) {
      check(out.error.statusCode >= 500 && out.error.statusCode < 600, `registry error (${status}): expected 5xx, got ${out.error.statusCode}`)
    }
    check(out.logs.some((l) => l.includes('[registry]')), `registry error (${status}): must log registry failure`)
    check(!k8s.created.some((p) => p.includes('/deployments/')), `registry error (${status}): must not create any deployment`)
    check(k8s.deleted.length === 0, `registry error (${status}): must not delete anything`)
  }
}

// --- 2. Corrupt registry: throws (5xx), no classic fallback ---
async function testCorruptRegistry() {
  for (const [label, payload] of [['invalid-json', '{not-json'], ['non-object', '[1,2,3]'], ['null', 'null'], ['empty', '']]) {
    installFresh()
    k8s.seedRegistry(payload)
    const out = await capture(() => mod.resolveUserEnvironment(`corrupt-${label}`))
    check(!!out.error, `corrupt registry (${label}): must reject`)
    if (out.error) {
      check(out.error.statusCode >= 500 && out.error.statusCode < 600, `corrupt registry (${label}): expected 5xx, got ${out.error.statusCode}`)
    }
    check(!k8s.created.some((p) => p.includes('/deployments/')), `corrupt registry (${label}): must not create a classic deployment`)
  }
}

// --- 3. Missing secret => {} => local user provisions classic ---
async function testMissingSecretLocalClassic() {
  installFresh()
  const out = await capture(() => mod.resolveUserEnvironment('carol-local'))
  check(!out.error, 'missing secret/local: resolve should succeed: ' + (out.error && out.error.message))
  if (out.error) return
  eq(out.result.names.namespace, NS, 'missing secret/local: namespace')
  check(k8s.created.includes(`/apis/apps/v1/namespaces/${NS}/deployments/openwork-user-carol-local`), 'missing secret/local: classic deployment created')
  check(!k8s.created.some((p) => p.includes('project-user-')), 'missing secret/local: no platform deployment created')
}

// --- 4. Local non-SSO user with a platform unit present stays classic ---
async function testLocalStaysClassic() {
  installFresh()
  k8s.seedRegistry({ 'henry-local': { salt: 's', hash: 'h' } })
  k8s.seedProject('project-user-henry-local', 'henry-local')
  const classic = k8s.seedDeployment(NS, 'openwork-user-henry-local', 'henry-local')
  k8s.seedDeployment('project-user-henry-local', 'openwork-user-henry-local', 'henry-local')
  const out = await capture(() => mod.resolveUserEnvironment('henry-local'))
  check(!out.error, 'local user: resolve should succeed: ' + (out.error && out.error.message))
  if (!out.error) eq(out.result.names.namespace, NS, 'local user: must stay in release namespace')
  check(k8s.has(`/apis/apps/v1/namespaces/${NS}/deployments/openwork-user-henry-local`), 'local user: classic deployment must not be retired')
  check(k8s.deleted.length === 0, 'local user: must not delete classic resources')
  check(!k8s.created.some((p) => p.startsWith('/apis/apps/v1/namespaces/project-user-henry-local/')), 'local user: must not create platform objects')
  check(!k8s.calls.some((c) => c.path.includes('project-user-')), 'local user: must not probe/adopt a platform namespace')
}

// --- 5. SSO user without a classic unit provisions the platform unit ---
async function testSsoPlatformProvision() {
  installFresh()
  k8s.seedRegistry({ 'dave-sso': { sso: true } })
  k8s.seedProject('project-user-dave-sso', 'dave-sso')
  const out = await capture(() => mod.resolveUserEnvironment('dave-sso'))
  check(!out.error, 'SSO/platform: resolve should succeed: ' + (out.error && out.error.message))
  if (!out.error) eq(out.result.names.namespace, 'project-user-dave-sso', 'SSO/platform: unit namespace')
  check(k8s.created.includes('/apis/apps/v1/namespaces/project-user-dave-sso/deployments/openwork-user-dave-sso'), 'SSO/platform: platform deployment created')
  check(!k8s.created.some((p) => p === `/apis/apps/v1/namespaces/${NS}/deployments/openwork-user-dave-sso`), 'SSO/platform: must not create classic deployment')
  check(!k8s.deleted.some((p) => p.includes('/persistentvolumeclaims/')), 'SSO/platform: must not delete PVCs')
}

// --- 6. SSO user with classic only (no platform unit yet) stays sticky classic ---
async function testSsoStickyClassic() {
  installFresh()
  k8s.seedRegistry({ 'gina-sso': { sso: true } })
  k8s.seedProject('project-user-gina-sso', 'gina-sso')
  k8s.seedDeployment(NS, 'openwork-user-gina-sso', 'gina-sso')
  const out = await capture(() => mod.resolveUserEnvironment('gina-sso'))
  check(!out.error, 'SSO sticky classic: resolve should succeed: ' + (out.error && out.error.message))
  if (!out.error) eq(out.result.names.namespace, NS, 'SSO sticky classic: must stay in release namespace')
  check(k8s.has(`/apis/apps/v1/namespaces/${NS}/deployments/openwork-user-gina-sso`), 'SSO sticky classic: classic deployment kept')
  check(!k8s.created.some((p) => p.includes('/deployments/openwork-user-gina-sso') && p.includes('project-user-gina-sso')), 'SSO sticky classic: must not provision platform deployment')
}

// --- 6b. SSO user with NO platform context (project-info 404) falls back to classic ---
async function testSsoNoPlatformFallback() {
  installFresh()
  k8s.seedRegistry({ 'noplat-sso': { sso: true } })
  const out = await capture(() => mod.resolveUserEnvironment('noplat-sso'))
  check(!out.error, 'SSO no-platform: resolve should succeed: ' + (out.error && out.error.message))
  if (!out.error) eq(out.result.names.namespace, NS, 'SSO no-platform: falls back to release namespace')
  check(k8s.created.includes(`/apis/apps/v1/namespaces/${NS}/deployments/openwork-user-noplat-sso`), 'SSO no-platform: classic deployment created')
  check(!k8s.created.some((p) => p.includes('project-user-')), 'SSO no-platform: must not create platform objects')
}

// --- 7. Platform context / PVC errors fail closed (even with a classic unit) ---
async function testPlatformContextFailClosed() {
  for (const [label, failMatch] of [
    ['project-info-500', (m, p) => m === 'GET' && p.includes('/configmaps/project-info')],
    ['platform-pvc-500', (m, p) => m === 'GET' && p.includes('/persistentvolumeclaims/kubeflow-shared-pvc')],
  ]) {
    installFresh()
    k8s.seedRegistry({ 'frank-sso': { sso: true } })
    k8s.seedProject('project-user-frank-sso', 'frank-sso')
    k8s.seedDeployment(NS, 'openwork-user-frank-sso', 'frank-sso')
    k8s.seedDeployment('project-user-frank-sso', 'openwork-user-frank-sso', 'frank-sso')
    k8s.fail(failMatch, 500, 'injected platform lookup failure')
    const out = await capture(() => mod.resolveUserEnvironment('frank-sso'))
    check(!!out.error, `platform fail-closed (${label}): must reject`)
    if (out.error) check(out.error.statusCode >= 500 && out.error.statusCode < 600, `platform fail-closed (${label}): expected 5xx, got ${out.error.statusCode}`)
    check(k8s.has(`/apis/apps/v1/namespaces/${NS}/deployments/openwork-user-frank-sso`), `platform fail-closed (${label}): classic deployment must stay untouched`)
    check(k8s.deleted.length === 0, `platform fail-closed (${label}): must not retire/delete anything`)
  }
}

// --- 8. Registry error with BOTH deployments must not retire classic or route ---
async function testRegistryErrorWithBothDeployments() {
  installFresh()
  k8s.seedRegistry({ 'iris-sso': { sso: true } })
  k8s.seedProject('project-user-iris-sso', 'iris-sso')
  k8s.seedDeployment(NS, 'openwork-user-iris-sso', 'iris-sso')
  k8s.seedDeployment('project-user-iris-sso', 'openwork-user-iris-sso', 'iris-sso')
  k8s.fail((m, p) => m === 'GET' && p.includes(`/secrets/${REG_SECRET}`), 500, 'registry read failed')
  const out = await capture(() => mod.resolveUserEnvironment('iris-sso'))
  check(!!out.error, 'registry error + both deployments: must reject')
  if (out.error) check(out.error.statusCode >= 500 && out.error.statusCode < 600, 'registry error + both deployments: expected 5xx')
  check(k8s.deleted.length === 0, 'registry error + both deployments: must not delete anything')
  check(k8s.has(`/apis/apps/v1/namespaces/${NS}/deployments/openwork-user-iris-sso`), 'registry error + both deployments: classic deployment untouched')
}

// --- 9. On-resolve classic + platform => retire classic, route platform, keep PVCs ---
async function testOnResolveDedup() {
  installFresh()
  const slug = 'erin-sso'
  const names = mod.namesForSlug(slug)
  const pns = `project-user-${slug}`
  k8s.seedRegistry({ [slug]: { sso: true } })
  k8s.seedProject(pns, slug)
  k8s.seedDeployment(NS, names.deployment, slug, {
    volumes: [
      { name: 'personal-workspace', persistentVolumeClaim: { claimName: names.workspaceClaim } },
      { name: 'state', persistentVolumeClaim: { claimName: names.stateClaim } },
    ],
  })
  k8s.seedService(NS, names.service, slug)
  k8s.seedNetworkPolicy(NS, mod.unitNetworkPolicyName(slug), slug)
  k8s.seedLease(NS, `openwork-user-${slug}`)
  k8s.seedConfigMap(NS, `openwork-anchor-${slug}`, { note: 'stale classic anchor' }, { 'openwork-user-slug': slug })
  k8s.seedPvc(NS, names.workspaceClaim)
  k8s.seedPvc(NS, names.stateClaim)
  k8s.seedPvc(NS, mod.namesForSlug('someone-else').workspaceClaim)
  k8s.seedDeployment(pns, names.deployment, slug)
  const out = await capture(() => mod.resolveUserEnvironment(slug))
  check(!out.error, 'on-resolve dedup: resolve should succeed: ' + (out.error && out.error.message))
  if (!out.error) eq(out.result.names.namespace, pns, 'on-resolve dedup: must route to platform')
  for (const p of [
    `/apis/apps/v1/namespaces/${NS}/deployments/${names.deployment}`,
    `/api/v1/namespaces/${NS}/services/${names.service}`,
    `/apis/networking.k8s.io/v1/namespaces/${NS}/networkpolicies/${mod.unitNetworkPolicyName(slug)}`,
    `/apis/coordination.k8s.io/v1/namespaces/${NS}/leases/openwork-user-${slug}`,
    `/api/v1/namespaces/${NS}/configmaps/openwork-anchor-${slug}`,
  ]) {
    check(k8s.deleted.includes(p), 'on-resolve dedup: expected delete ' + p)
    check(!k8s.has(p), 'on-resolve dedup: expected removed ' + p)
  }
  check(k8s.has(`/apis/apps/v1/namespaces/${pns}/deployments/${names.deployment}`), 'on-resolve dedup: platform deployment must remain')
  check(k8s.has(`/api/v1/namespaces/${NS}/persistentvolumeclaims/${names.workspaceClaim}`), 'on-resolve dedup: workspace PVC kept')
  check(k8s.has(`/api/v1/namespaces/${NS}/persistentvolumeclaims/${names.stateClaim}`), 'on-resolve dedup: state PVC kept')
  check(!k8s.deleted.some((p) => p.includes('/persistentvolumeclaims/')), 'on-resolve dedup: no PVC DELETE')
  check(!k8s.deleted.some((p) => p.includes('someone-else')), 'on-resolve dedup: must not touch other users')
  check(k8s.calls.some((c) => c.method === 'GET' && c.path === `/api/v1/namespaces/${NS}/persistentvolumeclaims`), 'on-resolve dedup: must scan release-ns PVCs to log leftovers')
  check(out.logs.some((l) => l.includes('[unit-heal]') && l.includes('retiring classic release-namespace unit and routing to platform')), 'on-resolve dedup: log line missing')
  check(out.logs.some((l) => l.includes('leftover release-namespace PVCs kept') && l.includes(names.workspaceClaim) && l.includes(names.stateClaim)), 'on-resolve dedup: PVC leftover log missing')
  check(!out.logs.some((l) => l.includes('someone-else')), 'on-resolve dedup: leftover log must not mention other users PVCs')
}

// --- 10. Startup sweep: platform unit + no classic deployment => orphan cleanup ---
async function testSweepOrphanCleanup() {
  installFresh()
  const slug = 'frank-orphan'
  const names = mod.namesForSlug(slug)
  const pns = `project-user-${slug}`
  const guardSlug = 'frank-guard'
  const guardNames = mod.namesForSlug(guardSlug)
  const guardPns = `project-user-${guardSlug}`
  const bystanderSlug = 'local-bystander'
  const bystanderNames = mod.namesForSlug(bystanderSlug)
  k8s.seedDeployment(pns, names.deployment, slug)
  k8s.seedService(NS, names.service, slug)
  k8s.seedNetworkPolicy(NS, mod.unitNetworkPolicyName(slug), slug)
  k8s.seedLease(NS, `openwork-user-${slug}`)
  k8s.seedConfigMap(NS, `openwork-anchor-${slug}`, { note: 'stale classic anchor' }, { 'openwork-user-slug': slug })
  k8s.seedPvc(NS, names.workspaceClaim)
  k8s.seedPvc(NS, names.stateClaim)
  k8s.seedPvc(NS, mod.namesForSlug('someone-else').workspaceClaim)
  // A second platform slug whose release-ns ConfigMap carries ANOTHER user's
  // labels must not have that ConfigMap deleted (label ownership check).
  k8s.seedDeployment(guardPns, guardNames.deployment, guardSlug)
  k8s.seedConfigMap(NS, `openwork-anchor-${guardSlug}`, { note: 'someone else' }, { 'openwork-user-slug': 'someone-else' })
  // A local classic unit has NO platform unit, so the orphan sweep must leave
  // its release-namespace compute/Service alone.
  k8s.seedDeployment(NS, bystanderNames.deployment, bystanderSlug)
  k8s.seedService(NS, bystanderNames.service, bystanderSlug)
  k8s.seedLease(NS, `openwork-user-${bystanderSlug}`)
  const out = await capture(() => mod.sweepLegacyDind())
  check(!out.error, 'sweep orphan: sweep should not throw: ' + (out.error && out.error.message))
  for (const p of [
    `/api/v1/namespaces/${NS}/services/${names.service}`,
    `/apis/networking.k8s.io/v1/namespaces/${NS}/networkpolicies/${mod.unitNetworkPolicyName(slug)}`,
    `/apis/coordination.k8s.io/v1/namespaces/${NS}/leases/openwork-user-${slug}`,
    `/api/v1/namespaces/${NS}/configmaps/openwork-anchor-${slug}`,
  ]) {
    check(k8s.deleted.includes(p), 'sweep orphan: expected delete ' + p)
    check(!k8s.has(p), 'sweep orphan: expected removed ' + p)
  }
  check(!k8s.deleted.some((p) => p.endsWith(`/deployments/${names.deployment}`)), 'sweep orphan: no classic deployment existed to delete')
  check(k8s.has(`/apis/apps/v1/namespaces/${pns}/deployments/${names.deployment}`), 'sweep orphan: platform deployment must remain')
  check(k8s.has(`/apis/apps/v1/namespaces/${guardPns}/deployments/${guardNames.deployment}`), 'sweep orphan: guard platform deployment must remain')
  check(!k8s.deleted.includes(`/api/v1/namespaces/${NS}/configmaps/openwork-anchor-${guardSlug}`), 'sweep orphan: mismatched-label anchor must not be deleted')
  check(k8s.has(`/api/v1/namespaces/${NS}/configmaps/openwork-anchor-${guardSlug}`), 'sweep orphan: mismatched-label anchor kept')
  check(k8s.has(`/apis/apps/v1/namespaces/${NS}/deployments/${bystanderNames.deployment}`), 'sweep orphan: bystander classic deployment must remain')
  check(k8s.has(`/api/v1/namespaces/${NS}/services/${bystanderNames.service}`), 'sweep orphan: bystander classic service must remain')
  check(!k8s.deleted.some((p) => p.includes('local-bystander')), 'sweep orphan: local classic bystander objects must not be deleted')
  check(k8s.has(`/api/v1/namespaces/${NS}/persistentvolumeclaims/${names.workspaceClaim}`), 'sweep orphan: workspace PVC kept')
  check(k8s.has(`/api/v1/namespaces/${NS}/persistentvolumeclaims/${names.stateClaim}`), 'sweep orphan: state PVC kept')
  check(!k8s.deleted.some((p) => p.includes('/persistentvolumeclaims/')), 'sweep orphan: no PVC DELETE')
  check(!k8s.deleted.some((p) => p.includes('project-user-')), 'sweep orphan: must never delete platform-namespace objects')
  check(!k8s.deleted.some((p) => p.includes('someone-else')), 'sweep orphan: must not touch unrelated users objects')
  check(k8s.has(`/apis/networking.k8s.io/v1/namespaces/${pns}/networkpolicies/${mod.unitNetworkPolicyName(slug)}`), 'sweep orphan: platform unit NP ensured')
  check(k8s.calls.some((c) => c.method === 'GET' && c.path === `/api/v1/namespaces/${NS}/persistentvolumeclaims`), 'sweep orphan: must scan release-ns PVCs to log leftovers')
  check(out.logs.some((l) => l.includes('[unit-heal]') && l.includes('cleaning orphaned release-namespace objects')), 'sweep orphan: [unit-heal] log missing')
  check(out.logs.some((l) => l.includes('leftover release-namespace PVCs kept') && l.includes(names.workspaceClaim) && l.includes(names.stateClaim)), 'sweep orphan: PVC leftover log missing')
  check(!out.logs.some((l) => l.includes('someone-else')), 'sweep orphan: leftover log must not mention other users PVCs')
}

// --- 11. Startup sweep: both deployments => retire classic, local user untouched, no PVC delete ---
async function testSweepDedupClassicAndPlatform() {
  installFresh()
  const slug = 'grace-sso'
  const names = mod.namesForSlug(slug)
  const pns = `project-user-${slug}`
  k8s.seedDeployment(pns, names.deployment, slug)
  k8s.seedDeployment(NS, names.deployment, slug, {
    volumes: [
      { name: 'personal-workspace', persistentVolumeClaim: { claimName: names.workspaceClaim } },
      { name: 'state', persistentVolumeClaim: { claimName: names.stateClaim } },
    ],
  })
  k8s.seedService(NS, names.service, slug)
  k8s.seedNetworkPolicy(NS, mod.unitNetworkPolicyName(slug), slug)
  k8s.seedLease(NS, `openwork-user-${slug}`)
  k8s.seedConfigMap(NS, `openwork-anchor-${slug}`, { note: 'stale classic anchor' }, { 'openwork-user-slug': slug })
  k8s.seedPvc(NS, names.workspaceClaim)
  k8s.seedPvc(NS, names.stateClaim)
  // A local-only classic user must not be touched by dedup.
  const localSlug = 'local-keep'
  const localNames = mod.namesForSlug(localSlug)
  k8s.seedDeployment(NS, localNames.deployment, localSlug)
  k8s.seedService(NS, localNames.service, localSlug)
  k8s.seedLease(NS, `openwork-user-${localSlug}`)
  const out = await capture(() => mod.sweepLegacyDind())
  check(!out.error, 'sweep dedup: sweep should not throw: ' + (out.error && out.error.message))
  for (const p of [
    `/apis/apps/v1/namespaces/${NS}/deployments/${names.deployment}`,
    `/api/v1/namespaces/${NS}/services/${names.service}`,
    `/apis/networking.k8s.io/v1/namespaces/${NS}/networkpolicies/${mod.unitNetworkPolicyName(slug)}`,
    `/apis/coordination.k8s.io/v1/namespaces/${NS}/leases/openwork-user-${slug}`,
    `/api/v1/namespaces/${NS}/configmaps/openwork-anchor-${slug}`,
  ]) {
    check(k8s.deleted.includes(p), 'sweep dedup: expected delete ' + p)
  }
  check(k8s.has(`/apis/apps/v1/namespaces/${pns}/deployments/${names.deployment}`), 'sweep dedup: platform deployment must remain')
  check(k8s.has(`/apis/apps/v1/namespaces/${NS}/deployments/${localNames.deployment}`), 'sweep dedup: local classic deployment must remain')
  check(k8s.has(`/api/v1/namespaces/${NS}/services/${localNames.service}`), 'sweep dedup: local classic service must remain')
  check(k8s.has(`/apis/coordination.k8s.io/v1/namespaces/${NS}/leases/openwork-user-${localSlug}`), 'sweep dedup: local classic lease must remain')
  check(!k8s.deleted.some((p) => p.includes('local-keep')), 'sweep dedup: local classic user objects must not be deleted')
  check(k8s.has(`/apis/networking.k8s.io/v1/namespaces/${NS}/networkpolicies/${mod.unitNetworkPolicyName(localSlug)}`), 'sweep dedup: local unit NP ensured')
  check(k8s.has(`/api/v1/namespaces/${NS}/persistentvolumeclaims/${names.workspaceClaim}`), 'sweep dedup: workspace PVC kept')
  check(k8s.has(`/api/v1/namespaces/${NS}/persistentvolumeclaims/${names.stateClaim}`), 'sweep dedup: state PVC kept')
  check(!k8s.deleted.some((p) => p.includes('/persistentvolumeclaims/')), 'sweep dedup: no PVC DELETE')
  check(k8s.calls.some((c) => c.method === 'GET' && c.path === `/api/v1/namespaces/${NS}/persistentvolumeclaims`), 'sweep dedup: must scan release-ns PVCs to log leftovers')
  check(out.logs.some((l) => l.includes('[unit-dedup]') && l.includes('retiring duplicate release-namespace unit')), 'sweep dedup: [unit-dedup] log missing')
  check(out.logs.some((l) => l.includes('leftover release-namespace PVCs kept')), 'sweep dedup: PVC leftover log missing')
}

await newTest('registry-error', testRegistryError)
await newTest('corrupt-registry', testCorruptRegistry)
await newTest('missing-secret-local', testMissingSecretLocalClassic)
await newTest('local-stays-classic', testLocalStaysClassic)
await newTest('sso-platform', testSsoPlatformProvision)
await newTest('sso-sticky-classic', testSsoStickyClassic)
await newTest('sso-no-platform-fallback', testSsoNoPlatformFallback)
await newTest('platform-fail-closed', testPlatformContextFailClosed)
await newTest('registry-error-both', testRegistryErrorWithBothDeployments)
await newTest('on-resolve-dedup', testOnResolveDedup)
await newTest('sweep-orphan', testSweepOrphanCleanup)
await newTest('sweep-dedup', testSweepDedupClassicAndPlatform)

check(!k8s.deleted.some((p) => p.includes('/persistentvolumeclaims/')), 'global: no test ever deleted a PVC')

if (fails.length) {
  console.error('FAILURES:')
  for (const f of fails) console.error(' - ' + f)
  process.exit(1)
}
console.log('PASS: fail-closed registry (API/corrupt -> 5xx, no classic), local->classic, SSO->platform, sticky classic, platform fail-closed, on-resolve classic+platform dedup, startup orphan cleanup, no PVC deletion')
