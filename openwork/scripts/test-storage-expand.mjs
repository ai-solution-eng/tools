#!/usr/bin/env node
// Regression tests for self-service personal-workspace expansion:
//   router POST /data-manager/api/storage/expand — auth, method, validation,
//   increase-only, max cap, claim resolution from the user's own Deployment,
//   cross-user refusal, platform namespace, sanitized upstream errors;
//   plus DATA_MANAGER_MAX_WORKSPACE_GI / storage.maxWorkspaceGi wiring.
// Loads the RENDERED router server.mjs with a mocked Kubernetes API and calls
// handleHttpRequest() through a minimal fake req/res. Run through
// scripts/test-security-hardening.sh.
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { Readable } from 'node:stream'
import { pathToFileURL } from 'node:url'

const src = process.argv[2]
const overrideSrc = process.argv[3]
const dmSrc = process.argv[4]
if (!src) { console.error('usage: test-storage-expand.mjs <rendered-router-server.mjs> [rendered-router-server-override-max.mjs] [rendered-data-manager.mjs]'); process.exit(2) }

process.env.POD_NAMESPACE = process.env.POD_NAMESPACE || 'openwork-web-helm'
process.env.PLATFORM_INTEGRATION_ENABLED = 'true'
process.env.USER_REGISTRY_SECRET = process.env.USER_REGISTRY_SECRET || 'openwork-web-helm-users'
process.env.SESSION_SECRET = process.env.SESSION_SECRET || 'storage-expand-test-session-secret'

function prepare(srcPath, outName) {
  let s = fs.readFileSync(srcPath, 'utf8')
  const stub = (from, to) => {
    if (!s.includes(from)) throw new Error('router source changed; update test stub: ' + from.slice(0, 80))
    s = s.replace(from, to)
  }
  stub("const serviceAccountToken = fs.readFileSync('/var/run/secrets/kubernetes.io/serviceaccount/token', 'utf8').trim()", "const serviceAccountToken = 'test-token'")
  stub("const serviceAccountCa = fs.readFileSync('/var/run/secrets/kubernetes.io/serviceaccount/ca.crt')", "const serviceAccountCa = Buffer.from('test-ca')")
  const k8sStart = s.indexOf('function k8sRequest(method, path, body) {')
  const k8sEnd = s.indexOf('async function ensureLease(name) {')
  if (k8sStart < 0 || k8sEnd < 0 || k8sEnd <= k8sStart) throw new Error('router source changed; cannot install k8sRequest mock')
  const mock = "function k8sRequest(method, path, body) {\n" +
    "  if (typeof globalThis.__k8sRequest !== 'function') throw new Error('k8sRequest mock not installed')\n" +
    "  return Promise.resolve().then(() => globalThis.__k8sRequest(method, path, body))\n" +
    "}\n\n"
  s = s.slice(0, k8sStart) + mock + s.slice(k8sEnd)
  // Drop the listener and the one-shot startup timers: every route/helper is
  // defined before server.listen(), so cutting there keeps the whole router
  // testable without binding a port or firing background sweeps.
  const listenAt = s.indexOf("server.listen(8080, '0.0.0.0'")
  if (listenAt < 0) throw new Error('router source changed; cannot strip server.listen')
  s = s.slice(0, listenAt)
  s += '\nexport { handleHttpRequest, handleStorageExpand, parseStorageBytes, signSession, namesForSlug, userTemplateVersion, userDeploymentManifest, platformContextCache, namespace, maxWorkspaceGi, storageExpandPath }\n'
  const testable = path.join(path.dirname(srcPath), outName)
  fs.writeFileSync(testable, s)
  return import(pathToFileURL(testable).href)
}

const mod = await prepare(src, 'router-storage-testable.mjs')
const NS = mod.namespace
const REG_SECRET = process.env.USER_REGISTRY_SECRET

const COLLECTION_RES = [
  new RegExp('^/apis/apps/v1/namespaces/[^/]+/deployments$'),
  new RegExp('^/api/v1/namespaces/[^/]+/services$'),
  new RegExp('^/apis/networking.k8s.io/v1/namespaces/[^/]+/networkpolicies$'),
  new RegExp('^/apis/coordination.k8s.io/v1/namespaces/[^/]+/leases$'),
  new RegExp('^/api/v1/namespaces/[^/]+/configmaps$'),
  new RegExp('^/api/v1/namespaces/[^/]+/secrets$'),
  new RegExp('^/api/v1/namespaces/[^/]+/persistentvolumeclaims$'),
  new RegExp('^/api/v1/namespaces/[^/]+/pods$'),
  new RegExp('^/api/v1/namespaces$'),
  new RegExp('^/apis/networking.istio.io/v1/namespaces/[^/]+/virtualservices$'),
  new RegExp('^/apis/batch/v1/namespaces/[^/]+/jobs$'),
]

function createMockK8s() {
  const store = new Map()
  const calls = []
  const patches = []
  const created = []
  const deleted = []
  let failRule = null
  let nullRule = null

  const isCollection = (p) => COLLECTION_RES.some((rx) => rx.test(p))
  const matchesSelector = (item, selector) => {
    if (!selector) return true
    return selector.split(',').every((part) => {
      const idx = part.indexOf('=')
      if (idx < 0) return true
      const k = part.slice(0, idx).trim()
      const v = part.slice(idx + 1).trim()
      const labels = item && item.metadata && item.metadata.labels ? item.metadata.labels : {}
      return labels[k] === v
    })
  }
  const listItems = (p, selector) => {
    if (p === '/api/v1/namespaces') {
      return [...store.entries()]
        .filter(([k]) => new RegExp('^/api/v1/namespaces/[^/]+$').test(k))
        .map(([, v]) => v)
    }
    const prefix = p + '/'
    return [...store.entries()]
      .filter(([k]) => k.startsWith(prefix) && !k.slice(prefix.length).includes('/'))
      .map(([, v]) => v)
      .filter((o) => matchesSelector(o, selector))
  }

  const api = { store, calls, patches, created, deleted }
  api.reset = () => { store.clear(); calls.length = 0; patches.length = 0; created.length = 0; deleted.length = 0; failRule = null; nullRule = null }
  api.fail = (match, statusCode = 500, message = 'injected Kubernetes API failure') => { failRule = { match, statusCode, message } }
  api.clearFail = () => { failRule = null }
  api.nullOnce = (match) => { nullRule = match }
  api.pvcPatches = () => patches.filter((p) => p.path.includes('/persistentvolumeclaims/'))
  api.get = (p) => store.get(p)
  api.has = (p) => store.has(p)
  api.request = async (method, rawPath, body) => {
    calls.push({ method, path: rawPath, body })
    if (failRule) {
      const hit = typeof failRule.match === 'function' ? failRule.match(method, rawPath, body) : String(rawPath).includes(failRule.match)
      if (hit) {
        const e = new Error(failRule.message + ': ' + method + ' ' + rawPath)
        e.statusCode = failRule.statusCode
        throw e
      }
    }
    const qIdx = String(rawPath).indexOf('?')
    const p = qIdx >= 0 ? String(rawPath).slice(0, qIdx) : String(rawPath)
    const query = qIdx >= 0 ? String(rawPath).slice(qIdx + 1) : ''
    if (method === 'GET') {
      if (nullRule && nullRule(method, rawPath)) return null
      if (store.has(p)) return store.get(p)
      if (isCollection(p)) {
        const selector = new URLSearchParams(query).get('labelSelector') || ''
        return { items: listItems(p, selector) }
      }
      return null
    }
    if (method === 'POST') {
      const name = body && body.metadata && body.metadata.name
      if (!name) { const e = new Error('mock POST without metadata.name: ' + p); e.statusCode = 422; throw e }
      const key = p + '/' + name
      if (store.has(key)) { const e = new Error('already exists: ' + key); e.statusCode = 409; throw e }
      const obj = JSON.parse(JSON.stringify(body))
      obj.metadata = { ...(obj.metadata || {}), uid: (obj.metadata && obj.metadata.uid) || ('uid-' + name) }
      store.set(key, obj)
      created.push(key)
      return obj
    }
    if (method === 'PATCH') {
      const existing = store.get(p)
      patches.push({ path: p, body })
      if (!existing) return null
      const merged = { ...existing, ...body }
      merged.metadata = { ...(existing.metadata || {}), ...((body && body.metadata) || {}) }
      if (body && body.metadata && body.metadata.labels) merged.metadata.labels = { ...((existing.metadata && existing.metadata.labels) || {}), ...body.metadata.labels }
      if (body && body.spec) merged.spec = { ...(existing.spec || {}), ...body.spec }
      if (body && body.data) merged.data = { ...(existing.data || {}), ...body.data }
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

function seedRegistry(users) {
  const payload = typeof users === 'string' ? users : JSON.stringify(users)
  k8s.store.set('/api/v1/namespaces/' + NS + '/secrets/' + REG_SECRET, {
    apiVersion: 'v1', kind: 'Secret', metadata: { name: REG_SECRET, namespace: NS },
    data: { users: Buffer.from(payload, 'utf8').toString('base64') },
  })
}
function seedProject(ns, user) {
  k8s.store.set('/api/v1/namespaces/' + ns + '/configmaps/project-info', {
    apiVersion: 'v1', kind: 'ConfigMap', metadata: { name: 'project-info', namespace: ns },
    data: { uid: '10000029', gid: '1001', user, group: user, homedir: '/home/' + user },
  })
}
function seedDeployment(ns, name, slug, opts = {}) {
  const dep = {
    apiVersion: 'apps/v1', kind: 'Deployment',
    metadata: { name, namespace: ns, uid: 'uid-' + name, labels: { 'openwork-user-managed': 'true', 'openwork-user-slug': slug, ...(opts.labels || {}) } },
    spec: {
      replicas: 1,
      strategy: { type: 'Recreate' },
      template: {
        metadata: { annotations: { 'openwork-web-helm/user-template-version': mod.userTemplateVersion, ...(opts.annotations || {}) } },
        spec: { containers: [], volumes: opts.volumes || [] },
      },
    },
  }
  k8s.store.set('/apis/apps/v1/namespaces/' + ns + '/deployments/' + name, dep)
  return dep
}
function seedPvc(ns, name, storage, phase = 'Bound') {
  const spec = {}
  if (storage !== undefined) spec.resources = { requests: { storage } }
  k8s.store.set('/api/v1/namespaces/' + ns + '/persistentvolumeclaims/' + name, {
    apiVersion: 'v1', kind: 'PersistentVolumeClaim',
    metadata: { name, namespace: ns, labels: { 'openwork-user-managed': 'true' } },
    spec, status: { phase },
  })
}
function seedService(ns, name, slug) {
  k8s.store.set('/api/v1/namespaces/' + ns + '/services/' + name, {
    apiVersion: 'v1', kind: 'Service', metadata: { name, namespace: ns, labels: { 'openwork-user-managed': 'true', 'openwork-user-slug': slug } }, spec: {},
  })
}
function seedNetworkPolicy(ns, name, slug) {
  k8s.store.set('/apis/networking.k8s.io/v1/namespaces/' + ns + '/networkpolicies/' + name, {
    apiVersion: 'networking.k8s.io/v1', kind: 'NetworkPolicy', metadata: { name, namespace: ns, labels: { 'openwork-user-managed': 'true', 'openwork-user-slug': slug } }, spec: {},
  })
}
function seedLease(ns, name) {
  k8s.store.set('/apis/coordination.k8s.io/v1/namespaces/' + ns + '/leases/' + name, {
    apiVersion: 'coordination.k8s.io/v1', kind: 'Lease', metadata: { name, namespace: ns, labels: { 'openwork-user-managed': 'true' } }, spec: {},
  })
}

function makeReq(method, url, opts = {}) {
  const payload = opts.body === undefined ? '' : (typeof opts.body === 'string' ? opts.body : JSON.stringify(opts.body))
  const req = Readable.from(payload ? [Buffer.from(payload)] : [])
  req.method = method
  req.url = url
  req.headers = {}
  if (opts.cookie) req.headers.cookie = opts.cookie
  if (opts.headers) for (const k of Object.keys(opts.headers)) req.headers[k.toLowerCase()] = opts.headers[k]
  return req
}

async function httpRequest(target, method, url, opts = {}) {
  const req = makeReq(method, url, opts)
  let resolveDone
  const done = new Promise((resolve) => { resolveDone = resolve })
  const res = {
    statusCode: 0, headers: {}, body: '', headersSent: false,
    writeHead(code, headers) {
      this.statusCode = code
      this.headers = {}
      for (const k of Object.keys(headers || {})) this.headers[k.toLowerCase()] = headers[k]
      this.headersSent = true
      return this
    },
    setHeader(k, v) { this.headers[String(k).toLowerCase()] = v },
    end(chunk) {
      if (chunk !== undefined) this.body += Buffer.isBuffer(chunk) ? chunk.toString('utf8') : String(chunk)
      let json = null
      try { json = JSON.parse(this.body) } catch {}
      resolveDone({ status: this.statusCode, headers: this.headers, body: this.body, json })
    },
  }
  const timer = new Promise((_, reject) => setTimeout(() => reject(new Error('request timed out: ' + method + ' ' + url)), 5000))
  const pending = Promise.resolve().then(() => target.handleHttpRequest(req, res))
  await Promise.race([pending, timer])
  return await Promise.race([done, timer])
}

function cookieFor(target, identity) { return 'oc_sess=' + target.signSession(identity) }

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

const fails = []
function check(cond, msg) { if (!cond) fails.push(msg) }
function eq(a, b, msg) { if (a !== b) fails.push(msg + ': got ' + JSON.stringify(a) + ', want ' + JSON.stringify(b)) }
function reset() {
  k8s.reset()
  if (mod.platformContextCache && mod.platformContextCache.clear) mod.platformContextCache.clear()
}

function testParse() {
  const G = 1024 ** 3
  eq(mod.parseStorageBytes('5Gi'), 5 * G, 'parse 5Gi')
  eq(mod.parseStorageBytes('512Mi'), 512 * 1024 ** 2, 'parse 512Mi')
  eq(mod.parseStorageBytes('5G'), 5 * 1000 ** 3, 'parse 5G')
  eq(mod.parseStorageBytes('500M'), 500 * 1000 ** 2, 'parse 500M')
  eq(mod.parseStorageBytes('1048576'), 1048576, 'parse plain bytes')
  eq(mod.parseStorageBytes('1.5Gi'), 1.5 * G, 'parse decimal 1.5Gi')
  eq(mod.parseStorageBytes('5Ki'), 5 * 1024, 'parse 5Ki')
  eq(mod.parseStorageBytes('2Ti'), 2 * 1024 ** 4, 'parse 2Ti')
  eq(mod.parseStorageBytes('abc'), null, 'parse invalid text')
  eq(mod.parseStorageBytes('5GB'), null, 'parse invalid unit GB')
  eq(mod.parseStorageBytes(''), null, 'parse empty')
  eq(mod.parseStorageBytes(undefined), null, 'parse undefined')
  eq(mod.parseStorageBytes('5Gi '), 5 * G, 'parse trailing whitespace')
}

function testDefaults() {
  eq(mod.maxWorkspaceGi, 50, 'default maxWorkspaceGi from values-g2')
  eq(mod.storageExpandPath, '/data-manager/api/storage/expand', 'storage expand path constant')
  check(mod.userTemplateVersion.endsWith('-r83'), 'userTemplateVersion carries RUNTIME_REV 83, got ' + mod.userTemplateVersion)
  check(mod.userTemplateVersion.includes('openwork-secure'), 'userTemplateVersion keeps the secure marker')
}

async function testMethodAndAuth() {
  reset()
  let out = await httpRequest(mod, 'GET', '/data-manager/api/storage/expand')
  eq(out.status, 405, 'GET on expand path must be 405')
  eq(out.json && out.json.error, 'method not allowed', 'GET 405 body')
  eq(out.headers.allow, 'POST', 'GET 405 Allow: POST')
  check(k8s.calls.length === 0, 'GET 405 must not call the Kubernetes API')
  for (const method of ['PUT', 'PATCH', 'DELETE']) {
    out = await httpRequest(mod, method, '/data-manager/api/storage/expand', { body: { sizeGi: 10 } })
    eq(out.status, 405, method + ' on expand path must be 405')
  }
  out = await httpRequest(mod, 'POST', '/data-manager/api/storage/expand', { body: { sizeGi: 10 } })
  eq(out.status, 401, 'POST without a session must be 401')
  eq(out.json && out.json.error, 'authentication required', 'unauth body')
  check(k8s.calls.length === 0, 'unauth POST must not call the Kubernetes API')
  out = await httpRequest(mod, 'POST', '/data-manager/api/storage/expand', { cookie: 'oc_sess=forged.value', body: { sizeGi: 10 } })
  eq(out.status, 401, 'forged cookie must be 401')
  eq(out.json && out.json.error, 'authentication required', 'forged cookie body')
  check(k8s.calls.length === 0, 'forged cookie must not call the Kubernetes API')
}

async function testValidation() {
  reset()
  seedRegistry({ 'val-user': { salt: 's', hash: 'h' } })
  seedDeployment(NS, mod.namesForSlug('val-user').deployment, 'val-user', { volumes: [{ name: 'personal-workspace', persistentVolumeClaim: { claimName: 'val-ws' } }] })
  seedPvc(NS, 'val-ws', '5Gi')
  const cookie = cookieFor(mod, 'val-user')
  const cases = [
    [{ sizeGi: 5.5 }, 'sizeGi must be a whole number of GiB', 'fractional'],
    [{ sizeGi: '10' }, 'sizeGi must be a whole number of GiB', 'string'],
    [{ sizeGi: 0 }, 'sizeGi must be a whole number of GiB', 'zero'],
    [{ sizeGi: -3 }, 'sizeGi must be a whole number of GiB', 'negative'],
    [{}, 'sizeGi must be a whole number of GiB', 'missing'],
    [{ sizeGi: 51 }, 'sizeGi exceeds the maximum of 50 GiB', 'over max'],
    [{ sizeGi: 1e9 }, 'sizeGi exceeds the maximum of 50 GiB', 'huge'],
  ]
  for (const [body, expected, label] of cases) {
    const out = await capture(() => httpRequest(mod, 'POST', '/data-manager/api/storage/expand', { cookie, body }))
    eq(out.result && out.result.status, 400, 'validation ' + label + ': status')
    eq(out.result && out.result.json && out.result.json.error, expected, 'validation ' + label + ': error')
    check(k8s.pvcPatches().length === 0, 'validation ' + label + ': no PVC patch')
  }
  const out = await capture(() => httpRequest(mod, 'POST', '/data-manager/api/storage/expand', { cookie, body: 'not-json' }))
  eq(out.result && out.result.status, 400, 'invalid JSON: status')
  eq(out.result && out.result.json && out.result.json.error, 'invalid JSON body', 'invalid JSON: error')
  check(k8s.calls.length === 0, 'validation failures must not call the Kubernetes API, calls=' + JSON.stringify(k8s.calls.map((c) => c.method + ' ' + c.path)))
}

async function testClassicExpand() {
  reset()
  const slug = 'alice'
  const names = mod.namesForSlug(slug)
  seedRegistry({ [slug]: { salt: 's', hash: 'h' } })
  const customClaim = 'legacy-alice-ws'
  seedDeployment(NS, names.deployment, slug, { volumes: [
    { name: 'personal-workspace', persistentVolumeClaim: { claimName: customClaim } },
    { name: 'state', persistentVolumeClaim: { claimName: names.stateClaim } },
  ] })
  seedPvc(NS, customClaim, '5Gi')
  seedPvc(NS, names.workspaceClaim, '5Gi')
  seedPvc(NS, 'bob-ws', '5Gi')
  const cookie = cookieFor(mod, slug)
  const patchPath = '/api/v1/namespaces/' + NS + '/persistentvolumeclaims/' + customClaim

  for (const sizeGi of [5, 4, 1]) {
    const out = await capture(() => httpRequest(mod, 'POST', '/data-manager/api/storage/expand', { cookie, body: { sizeGi } }))
    eq(out.result && out.result.status, 400, 'classic expand sizeGi=' + sizeGi + ': status')
    eq(out.result && out.result.json && out.result.json.error, 'storage can only be increased', 'classic expand sizeGi=' + sizeGi + ': error')
  }
  check(k8s.pvcPatches().length === 0, 'increase-only rejections must not PATCH')

  let out = await capture(() => httpRequest(mod, 'POST', '/data-manager/api/storage/expand', {
    cookie,
    body: { sizeGi: 12, claim: 'bob-ws', namespace: 'project-user-bob', user: 'bob', slug: 'bob' },
  }))
  eq(out.result && out.result.status, 200, 'classic expand 5->12: status')
  eq(out.result && out.result.json && out.result.json.ok, true, 'classic expand: ok')
  eq(out.result && out.result.json && out.result.json.previousGi, 5, 'classic expand: previousGi')
  eq(out.result && out.result.json && out.result.json.sizeGi, 12, 'classic expand: sizeGi')
  eq(out.result && out.result.json && out.result.json.maxGi, 50, 'classic expand: maxGi')
  eq(out.result && out.result.json && out.result.json.claim, customClaim, 'classic expand: claim from Deployment')
  eq(out.result && out.result.json && out.result.json.namespace, NS, 'classic expand: namespace')
  eq(k8s.pvcPatches().length, 1, 'classic expand: exactly one PVC patch')
  const patch = k8s.pvcPatches()[0]
  eq(patch.path, patchPath, 'classic expand: PATCH target = own Deployment claim')
  eq(JSON.stringify(patch.body), JSON.stringify({ spec: { resources: { requests: { storage: '12Gi' } } } }), 'classic expand: PATCH body')
  eq(k8s.get(patchPath).spec.resources.requests.storage, '12Gi', 'classic expand: PVC updated')
  eq(k8s.get('/api/v1/namespaces/' + NS + '/persistentvolumeclaims/' + names.workspaceClaim).spec.resources.requests.storage, '5Gi', 'derived-name decoy untouched')
  eq(k8s.get('/api/v1/namespaces/' + NS + '/persistentvolumeclaims/bob-ws').spec.resources.requests.storage, '5Gi', 'other user claim untouched')
  check(out.logs.some((l) => l === '[storage] alice: expanded ' + NS + '/' + customClaim + ' 5Gi -> 12Gi'), 'classic expand: log line, got ' + JSON.stringify(out.logs))

  // After the patch the current request is 12Gi, so 12 is no longer an increase.
  out = await capture(() => httpRequest(mod, 'POST', '/data-manager/api/storage/expand', { cookie, body: { sizeGi: 12 } }))
  eq(out.result && out.result.status, 400, 'classic expand 12 again: status')
  eq(out.result && out.result.json && out.result.json.error, 'storage can only be increased', 'classic expand 12 again: error')
  out = await capture(() => httpRequest(mod, 'POST', '/data-manager/api/storage/expand', { cookie, body: { sizeGi: 14 } }))
  eq(out.result && out.result.status, 200, 'classic expand 12->14: status')
  eq(out.result && out.result.json && out.result.json.previousGi, 12, 'classic expand 12->14: previousGi')
  eq(out.result && out.result.json && out.result.json.sizeGi, 14, 'classic expand 12->14: sizeGi')
  out = await capture(() => httpRequest(mod, 'POST', '/data-manager/api/storage/expand', { cookie, body: { sizeGi: 50 } }))
  eq(out.result && out.result.status, 200, 'classic expand 14->50: status')
  eq(out.result && out.result.json && out.result.json.sizeGi, 50, 'classic expand 14->50: sizeGi')
  out = await capture(() => httpRequest(mod, 'POST', '/data-manager/api/storage/expand', { cookie, body: { sizeGi: 51 } }))
  eq(out.result && out.result.status, 400, 'classic expand 51 after max: status')
  eq(out.result && out.result.json && out.result.json.error, 'sizeGi exceeds the maximum of 50 GiB', 'classic expand 51 after max: error')
  eq(k8s.pvcPatches().length, 3, 'classic expand: three successful PVC patches total')
}

async function testFallbackClaim() {
  reset()
  const slug = 'carol'
  const names = mod.namesForSlug(slug)
  seedRegistry({ [slug]: { salt: 's', hash: 'h' } })
  // No personal-workspace volume entry on the Deployment -> fallback names.workspaceClaim.
  seedDeployment(NS, names.deployment, slug, { volumes: [{ name: 'state', persistentVolumeClaim: { claimName: names.stateClaim } }] })
  seedPvc(NS, names.workspaceClaim, '5Gi')
  const out = await capture(() => httpRequest(mod, 'POST', '/data-manager/api/storage/expand', { cookie: cookieFor(mod, slug), body: { sizeGi: 9 } }))
  eq(out.result && out.result.status, 200, 'fallback claim: status')
  eq(out.result && out.result.json && out.result.json.claim, names.workspaceClaim, 'fallback claim: names.workspaceClaim')
  eq(out.result && out.result.json && out.result.json.namespace, NS, 'fallback claim: namespace')
  const patches = k8s.pvcPatches()
  eq(patches.length, 1, 'fallback claim: one PVC patch')
  eq(patches[0].path, '/api/v1/namespaces/' + NS + '/persistentvolumeclaims/' + names.workspaceClaim, 'fallback claim: PATCH target')
  eq(patches[0].body.spec.resources.requests.storage, '9Gi', 'fallback claim: new size')
}

async function testCrossUser() {
  reset()
  const bobNames = mod.namesForSlug('bob')
  const aliceNames = mod.namesForSlug('alice')
  seedRegistry({ alice: { salt: 's', hash: 'h' }, bob: { salt: 's', hash: 'h' } })
  seedDeployment(NS, aliceNames.deployment, 'alice', { volumes: [{ name: 'personal-workspace', persistentVolumeClaim: { claimName: 'alice-own-ws' } }] })
  seedDeployment(NS, bobNames.deployment, 'bob', { volumes: [{ name: 'personal-workspace', persistentVolumeClaim: { claimName: 'bob-own-ws' } }] })
  seedPvc(NS, 'alice-own-ws', '5Gi')
  seedPvc(NS, 'bob-own-ws', '5Gi')

  // Alice's session names Bob's claim/namespace/user in the body: all ignored.
  let out = await capture(() => httpRequest(mod, 'POST', '/data-manager/api/storage/expand', {
    cookie: cookieFor(mod, 'alice'),
    body: { sizeGi: 7, claim: 'bob-own-ws', namespace: NS, user: 'bob', slug: 'bob' },
  }))
  eq(out.result && out.result.status, 200, 'cross-user alice: status')
  eq(out.result && out.result.json && out.result.json.claim, 'alice-own-ws', 'cross-user alice: own claim')
  eq(out.result && out.result.json && out.result.json.namespace, NS, 'cross-user alice: own namespace')
  let patches = k8s.pvcPatches()
  eq(patches.length, 1, 'cross-user alice: one PVC patch')
  eq(patches[0].path, '/api/v1/namespaces/' + NS + '/persistentvolumeclaims/alice-own-ws', 'cross-user alice: patched own claim only')
  eq(k8s.get('/api/v1/namespaces/' + NS + '/persistentvolumeclaims/bob-own-ws').spec.resources.requests.storage, '5Gi', 'cross-user alice: bob claim untouched')

  // Bob's own session expands Bob's claim, not Alice's.
  patches = []
  out = await capture(() => httpRequest(mod, 'POST', '/data-manager/api/storage/expand', {
    cookie: cookieFor(mod, 'bob'),
    body: { sizeGi: 8, claim: 'alice-own-ws', namespace: 'project-user-alice', user: 'alice' },
  }))
  eq(out.result && out.result.status, 200, 'cross-user bob: status')
  eq(out.result && out.result.json && out.result.json.claim, 'bob-own-ws', 'cross-user bob: own claim')
  eq(k8s.get('/api/v1/namespaces/' + NS + '/persistentvolumeclaims/bob-own-ws').spec.resources.requests.storage, '8Gi', 'cross-user bob: bob claim updated')
  eq(k8s.get('/api/v1/namespaces/' + NS + '/persistentvolumeclaims/alice-own-ws').spec.resources.requests.storage, '7Gi', 'cross-user bob: alice claim untouched')
}

async function testPlatformNamespace() {
  reset()
  const slug = 'bob-sso'
  const pns = 'project-user-bob-sso'
  const names = mod.namesForSlug(slug, pns)
  seedRegistry({ [slug]: { sso: true } })
  seedProject(pns, slug)
  seedDeployment(pns, names.deployment, slug, { volumes: [
    { name: 'personal-workspace', persistentVolumeClaim: { claimName: names.workspaceClaim } },
    { name: 'state', persistentVolumeClaim: { claimName: names.stateClaim } },
  ] })
  seedPvc(pns, names.workspaceClaim, '5Gi')
  seedPvc(NS, 'alice-own-ws', '5Gi')
  const out = await capture(() => httpRequest(mod, 'POST', '/data-manager/api/storage/expand', {
    cookie: cookieFor(mod, slug),
    body: { sizeGi: 20, claim: 'alice-own-ws', namespace: NS, user: 'alice', slug: 'alice' },
  }))
  eq(out.result && out.result.status, 200, 'platform: status')
  eq(out.result && out.result.json && out.result.json.claim, names.workspaceClaim, 'platform: claim from platform Deployment')
  eq(out.result && out.result.json && out.result.json.namespace, pns, 'platform: unit namespace from resolveUserEnvironment')
  eq(out.result && out.result.json && out.result.json.sizeGi, 20, 'platform: sizeGi')
  const pvcPatches = k8s.pvcPatches()
  eq(pvcPatches.length, 1, 'platform: one PVC patch')
  eq(pvcPatches[0].path, '/api/v1/namespaces/' + pns + '/persistentvolumeclaims/' + names.workspaceClaim, 'platform: PATCH in project namespace')
  eq(k8s.get('/api/v1/namespaces/' + pns + '/persistentvolumeclaims/' + names.workspaceClaim).spec.resources.requests.storage, '20Gi', 'platform: platform claim updated')
  check(!pvcPatches.some((p) => p.path.includes('/namespaces/' + NS + '/')), 'platform: no release-namespace PVC patch')
  eq(k8s.get('/api/v1/namespaces/' + NS + '/persistentvolumeclaims/alice-own-ws').spec.resources.requests.storage, '5Gi', 'platform: body claim untouched')
}

async function testUpstreamErrors() {
  const slug = 'dave'
  const names = mod.namesForSlug(slug)
  const claim = 'dave-custom-ws'
  const claimPath = '/api/v1/namespaces/' + NS + '/persistentvolumeclaims/' + claim
  const setup = () => {
    reset()
    seedRegistry({ [slug]: { salt: 's', hash: 'h' } })
    seedDeployment(NS, names.deployment, slug, { volumes: [{ name: 'personal-workspace', persistentVolumeClaim: { claimName: claim } }] })
    seedPvc(NS, claim, '5Gi')
    return cookieFor(mod, slug)
  }

  // 422 (StorageClass does not allow expansion) -> sanitized 422, no raw text leaked.
  let cookie = setup()
  k8s.fail((m, p) => m === 'PATCH' && p === claimPath, 422, 'RAW-INTERNAL-422 only dynamically provisioned pvc')
  let out = await capture(() => httpRequest(mod, 'POST', '/data-manager/api/storage/expand', { cookie, body: { sizeGi: 9 } }))
  eq(out.result && out.result.status, 422, 'upstream 422: status')
  eq(out.result && out.result.json && out.result.json.error, 'the storage class rejected the resize (it may not support volume expansion)', 'upstream 422: sanitized error')
  check(!JSON.stringify(out.result && out.result.json).includes('RAW-INTERNAL-422'), 'upstream 422: raw upstream text must not leak')
  check(out.logs.some((l) => l.includes('RAW-INTERNAL-422')), 'upstream 422: raw detail must be logged server-side')
  eq(k8s.get(claimPath).spec.resources.requests.storage, '5Gi', 'upstream 422: PVC unchanged')

  // 403 -> 502 generic.
  cookie = setup()
  k8s.fail((m, p) => m === 'PATCH' && p === claimPath, 403, 'RAW-INTERNAL-403 forbidden')
  out = await capture(() => httpRequest(mod, 'POST', '/data-manager/api/storage/expand', { cookie, body: { sizeGi: 9 } }))
  eq(out.result && out.result.status, 502, 'upstream 403: status')
  eq(out.result && out.result.json && out.result.json.error, 'storage expansion failed; try again later', 'upstream 403: generic error')
  check(!JSON.stringify(out.result && out.result.json).includes('RAW-INTERNAL-403'), 'upstream 403: raw upstream text must not leak')

  // 500 -> 502 generic.
  cookie = setup()
  k8s.fail((m, p) => m === 'PATCH' && p === claimPath, 500, 'RAW-INTERNAL-500')
  out = await capture(() => httpRequest(mod, 'POST', '/data-manager/api/storage/expand', { cookie, body: { sizeGi: 9 } }))
  eq(out.result && out.result.status, 502, 'upstream 500: status')
  eq(out.result && out.result.json && out.result.json.error, 'storage expansion failed; try again later', 'upstream 500: generic error')
  check(!JSON.stringify(out.result && out.result.json).includes('RAW-INTERNAL-500'), 'upstream 500: raw upstream text must not leak')

  // GET PVC 500 on the handler's read (resolve's own ensure GET passes) -> 502 generic.
  cookie = setup()
  let getCount = 0
  k8s.fail((m, p) => {
    if (m === 'GET' && p === claimPath) { getCount++; return getCount >= 2 }
    return false
  }, 500, 'RAW-INTERNAL-GET-500')
  out = await capture(() => httpRequest(mod, 'POST', '/data-manager/api/storage/expand', { cookie, body: { sizeGi: 9 } }))
  eq(out.result && out.result.status, 502, 'PVC GET 500: status')
  eq(out.result && out.result.json && out.result.json.error, 'storage expansion failed; try again later', 'PVC GET 500: generic error')
  check(!JSON.stringify(out.result && out.result.json).includes('RAW-INTERNAL-GET-500'), 'PVC GET 500: raw upstream text must not leak')
}

async function testMissingClaim() {
  reset()
  const slug = 'erin'
  const names = mod.namesForSlug(slug)
  const claim = 'erin-custom-ws'
  const claimPath = '/api/v1/namespaces/' + NS + '/persistentvolumeclaims/' + claim
  seedRegistry({ [slug]: { salt: 's', hash: 'h' } })
  seedDeployment(NS, names.deployment, slug, { volumes: [{ name: 'personal-workspace', persistentVolumeClaim: { claimName: claim } }] })
  seedPvc(NS, claim, '5Gi')
  // The handler's GET returns null (a 404 from k8sRequest) after resolve's own GET.
  let gets = 0
  k8s.nullOnce((m, p) => {
    if (m === 'GET' && p === claimPath) { gets++; return gets >= 2 }
    return false
  })
  const out = await capture(() => httpRequest(mod, 'POST', '/data-manager/api/storage/expand', { cookie: cookieFor(mod, slug), body: { sizeGi: 9 } }))
  eq(out.result && out.result.status, 404, 'missing claim: status')
  eq(out.result && out.result.json && out.result.json.error, 'personal workspace claim not found', 'missing claim: error')
  eq(k8s.pvcPatches().length, 0, 'missing claim: no PATCH')
}

async function testUnreadableCurrent() {
  for (const [label, storage] of [['missing', undefined], ['bogus', 'not-a-quantity'], ['empty', '']]) {
    reset()
    const slug = 'frank'
    const names = mod.namesForSlug(slug)
    const claim = 'frank-custom-ws'
    seedRegistry({ [slug]: { salt: 's', hash: 'h' } })
    seedDeployment(NS, names.deployment, slug, { volumes: [{ name: 'personal-workspace', persistentVolumeClaim: { claimName: claim } }] })
    seedPvc(NS, claim, storage)
    const out = await capture(() => httpRequest(mod, 'POST', '/data-manager/api/storage/expand', { cookie: cookieFor(mod, slug), body: { sizeGi: 9 } }))
    eq(out.result && out.result.status, 502, 'unreadable current (' + label + '): status')
    eq(out.result && out.result.json && out.result.json.error, 'storage expansion failed; try again later', 'unreadable current (' + label + '): generic error')
    eq(k8s.pvcPatches().length, 0, 'unreadable current (' + label + '): no PATCH')
  }
}

async function testQuantityFormats() {
  reset()
  const slug = 'gina'
  const names = mod.namesForSlug(slug)
  const claim = 'gina-custom-ws'
  seedRegistry({ [slug]: { salt: 's', hash: 'h' } })
  seedDeployment(NS, names.deployment, slug, { volumes: [{ name: 'personal-workspace', persistentVolumeClaim: { claimName: claim } }] })
  seedPvc(NS, claim, '5G')
  const cookie = cookieFor(mod, slug)
  // 4Gi = 4294967296 bytes <= 5G = 5000000000 bytes -> increase-only rejection.
  let out = await capture(() => httpRequest(mod, 'POST', '/data-manager/api/storage/expand', { cookie, body: { sizeGi: 4 } }))
  eq(out.result && out.result.status, 400, '5G current, 4Gi request: status')
  eq(out.result && out.result.json && out.result.json.error, 'storage can only be increased', '5G current, 4Gi request: error')
  // 5Gi = 5368709120 bytes > 5G -> allowed; previousGi reported in GiB (2 decimals).
  out = await capture(() => httpRequest(mod, 'POST', '/data-manager/api/storage/expand', { cookie, body: { sizeGi: 5 } }))
  eq(out.result && out.result.status, 200, '5G current, 5Gi request: status')
  eq(out.result && out.result.json && out.result.json.previousGi, 4.66, '5G current: previousGi rounded to 2 decimals')
  eq(k8s.pvcPatches()[0].body.spec.resources.requests.storage, '5Gi', '5G current: PATCH writes <N>Gi')
  // 512Mi current: 1Gi > 512Mi allowed; previousGi 0.5.
  reset()
  seedRegistry({ [slug]: { salt: 's', hash: 'h' } })
  seedDeployment(NS, names.deployment, slug, { volumes: [{ name: 'personal-workspace', persistentVolumeClaim: { claimName: claim } }] })
  seedPvc(NS, claim, '512Mi')
  out = await capture(() => httpRequest(mod, 'POST', '/data-manager/api/storage/expand', { cookie, body: { sizeGi: 1 } }))
  eq(out.result && out.result.status, 200, '512Mi current, 1Gi request: status')
  eq(out.result && out.result.json && out.result.json.previousGi, 0.5, '512Mi current: previousGi')
}

async function testOverrideMax(overrideMod) {
  eq(overrideMod.maxWorkspaceGi, 30, 'override render: embedded maxWorkspaceGi 30')
  const manifest = await overrideMod.userDeploymentManifest({ name: 'openwork-user-envcheck', workspaceClaim: 'ws', stateClaim: 'st', slug: 'envcheck', ownerRefs: null })
  const web = manifest.spec.template.spec.containers.find((c) => c.name === 'openwork-web')
  const env = Object.fromEntries((web.env || []).map((e) => [e.name, e.value]))
  eq(env.DATA_MANAGER_MAX_WORKSPACE_GI, '30', 'override render: unit env DATA_MANAGER_MAX_WORKSPACE_GI')
  reset()
  const slug = 'maxie'
  const names = overrideMod.namesForSlug(slug)
  seedRegistry({ [slug]: { salt: 's', hash: 'h' } })
  seedDeployment(NS, names.deployment, slug, { volumes: [{ name: 'personal-workspace', persistentVolumeClaim: { claimName: 'maxie-ws' } }] })
  seedPvc(NS, 'maxie-ws', '5Gi')
  let out = await capture(() => httpRequest(overrideMod, 'POST', '/data-manager/api/storage/expand', { cookie: cookieFor(overrideMod, slug), body: { sizeGi: 31 } }))
  eq(out.result && out.result.status, 400, 'override max: 31 rejected')
  eq(out.result && out.result.json && out.result.json.error, 'sizeGi exceeds the maximum of 30 GiB', 'override max: error message')
  out = await capture(() => httpRequest(overrideMod, 'POST', '/data-manager/api/storage/expand', { cookie: cookieFor(overrideMod, slug), body: { sizeGi: 30 } }))
  eq(out.result && out.result.status, 200, 'override max: 30 allowed')
  eq(out.result && out.result.json && out.result.json.maxGi, 30, 'override max: maxGi in response')
}


// --- Data Manager storage payload + ?refresh=1 (runtime, not just static) ---
// The Data Manager is a standalone script (server.listen at the bottom). Load a
// copy with its base-root paths pointed at temp dirs and the listener removed,
// then call handleStorage() directly with a fake res and a patched statfs so
// the 2s cache / ?refresh=1 bypass can be observed from the outside.
async function prepareDataManager(rawPath, outName, tmpRoot) {
  let s = fs.readFileSync(rawPath, 'utf8')
  const swap = (from, to) => {
    if (!s.includes(from)) throw new Error('data-manager source changed; update test stub: ' + from.slice(0, 60))
    s = s.replace(from, to)
  }
  swap("path: '/workspace/personal'", "path: '" + tmpRoot + "/personal'")
  swap("path: '/workspace/shared'", "path: '" + tmpRoot + "/shared'")
  swap("path: '/var/openwork/home/.config'", "path: '" + tmpRoot + "/config'")
  swap("path: '/var/openwork'", "path: '" + tmpRoot + "/state'")
  const listenAt = s.indexOf('server.listen(PORT, HOST, () => {')
  if (listenAt < 0) throw new Error('data-manager source changed; cannot strip server.listen')
  s = s.slice(0, listenAt)
  s += '\nexport { handleStorage, MAX_WORKSPACE_GI }\n'
  const testable = path.join(path.dirname(rawPath), outName)
  fs.writeFileSync(testable, s)
  return import(pathToFileURL(testable).href)
}

function makeDmRes() {
  return {
    statusCode: 0, headers: {}, body: '',
    writeHead(code, headers) { this.statusCode = code; this.headers = headers || {}; return this },
    end(chunk) {
      if (chunk !== undefined) this.body += Buffer.isBuffer(chunk) ? chunk.toString('utf8') : String(chunk)
      let json = null
      try { json = JSON.parse(this.body) } catch {}
      this.done = { status: this.statusCode, json }
    },
  }
}

async function callStorage(dmMod, url) {
  const res = makeDmRes()
  await dmMod.handleStorage({ method: 'GET', url, headers: {} }, res, new URL(url, 'http://internal'))
  return res.done
}

async function testDmStoragePayloadAndRefresh() {
  const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'ow-dm-storage-'))
  for (const d of ['personal', 'shared', 'config', 'state']) fs.mkdirSync(path.join(tmpRoot, d))
  const G = 1024 ** 3
  let blocks = 5
  let statfsCalls = 0
  const realStatfs = fs.promises.statfs
  fs.promises.statfs = async () => {
    statfsCalls++
    return { blocks, bsize: G, bfree: blocks - 2, bavail: blocks - 2, files: 1000, ffree: 900 }
  }
  try {
    delete process.env.DATA_MANAGER_MAX_WORKSPACE_GI
    const dmMod = await prepareDataManager(dmSrc, 'data-manager-testable.mjs', tmpRoot)
    eq(dmMod.MAX_WORKSPACE_GI, 50, 'data manager: default MAX_WORKSPACE_GI from env absent = 50')
    // 1) first GET /api/storage: four roots -> four statfs calls
    let out = await callStorage(dmMod, '/data-manager/api/storage')
    eq(out.status, 200, 'storage payload: status')
    eq(statfsCalls, 4, 'storage payload: four statfs calls on a cold cache')
    check(Array.isArray(out.json), 'storage payload: must stay a bare array')
    const byKey = Object.fromEntries((out.json || []).map((it) => [it.key, it]))
    eq(byKey.personal && byKey.personal.expandable, true, 'storage payload: personal.expandable')
    eq(byKey.personal && byKey.personal.maxGi, 50, 'storage payload: personal.maxGi = env max (default 50)')
    eq(byKey.personal && byKey.personal.total, 5 * G, 'storage payload: personal.total from statfs')
    for (const key of ['shared', 'config', 'state']) {
      check(byKey[key] && !('expandable' in byKey[key]), 'storage payload: ' + key + ' must not be expandable')
      check(byKey[key] && !('maxGi' in byKey[key]), 'storage payload: ' + key + ' must not carry maxGi')
    }
    // 2) cached call within 2s: no statfs, stale total returned
    blocks = 10
    out = await callStorage(dmMod, '/data-manager/api/storage')
    eq(statfsCalls, 4, 'storage cache: second GET within 2s must be served from cache (no statfs)')
    eq(out.json.find((it) => it.key === 'personal').total, 5 * G, 'storage cache: cached total is the old 5 GiB')
    // 3) ?refresh=1 bypasses the cache: recomputes and returns the new size
    out = await callStorage(dmMod, '/data-manager/api/storage?refresh=1')
    eq(statfsCalls, 8, 'storage refresh: ?refresh=1 must recompute (four more statfs calls)')
    eq(out.json.find((it) => it.key === 'personal').total, 10 * G, 'storage refresh: refreshed total is the new 10 GiB')
    eq(out.json.find((it) => it.key === 'personal').maxGi, 50, 'storage refresh: maxGi still present')
    // 4) any other refresh value does not bypass; a later refresh sees the new size
    blocks = 20
    out = await callStorage(dmMod, '/data-manager/api/storage?refresh=0')
    eq(statfsCalls, 8, 'storage cache: refresh=0 must not bypass the cache')
    eq(out.json.find((it) => it.key === 'personal').total, 10 * G, 'storage cache: refresh=0 returns the cached 10 GiB')
    out = await callStorage(dmMod, '/data-manager/api/storage?refresh=1')
    eq(statfsCalls, 12, 'storage refresh: second ?refresh=1 recomputes again')
    eq(out.json.find((it) => it.key === 'personal').total, 20 * G, 'storage refresh: second refresh sees 20 GiB')
    // 5) the same env value drives maxGi when overridden (30); invalid falls back to 50
    process.env.DATA_MANAGER_MAX_WORKSPACE_GI = '30'
    const dm30 = await prepareDataManager(dmSrc, 'data-manager-testable-30.mjs', tmpRoot)
    eq(dm30.MAX_WORKSPACE_GI, 30, 'data manager: DATA_MANAGER_MAX_WORKSPACE_GI=30 honored')
    out = await callStorage(dm30, '/data-manager/api/storage?refresh=1')
    eq(out.json.find((it) => it.key === 'personal').maxGi, 30, 'storage payload: personal.maxGi follows env override (30)')
    process.env.DATA_MANAGER_MAX_WORKSPACE_GI = 'not-a-number'
    const dmBad = await prepareDataManager(dmSrc, 'data-manager-testable-bad.mjs', tmpRoot)
    eq(dmBad.MAX_WORKSPACE_GI, 50, 'data manager: invalid env max falls back to 50')
    delete process.env.DATA_MANAGER_MAX_WORKSPACE_GI
  } finally {
    fs.promises.statfs = realStatfs
    fs.rmSync(tmpRoot, { recursive: true, force: true })
  }
}

async function testBodyCapAndProtectedClaims() {
  // 1 KiB body cap: an oversized JSON body answers 413 before any Kubernetes
  // call (the request is only {"sizeGi":N}); an oversized content-length is
  // rejected up front too.
  reset()
  seedRegistry({ 'cap-user': { salt: 's', hash: 'h' } })
  seedDeployment(NS, mod.namesForSlug('cap-user').deployment, 'cap-user', { volumes: [{ name: 'personal-workspace', persistentVolumeClaim: { claimName: 'cap-ws' } }] })
  seedPvc(NS, 'cap-ws', '5Gi')
  const cookie = cookieFor(mod, 'cap-user')
  let out = await capture(() => httpRequest(mod, 'POST', '/data-manager/api/storage/expand', { cookie, body: { sizeGi: 10, pad: 'x'.repeat(1200) } }))
  eq(out.result && out.result.status, 413, 'body cap: oversized body status')
  eq(out.result && out.result.json && out.result.json.error, 'request body too large', 'body cap: oversized body error')
  eq(k8s.pvcPatches().length, 0, 'body cap: oversized body must not PATCH')
  check(!k8s.calls.some((c) => c.path.includes('/persistentvolumeclaims/')), 'body cap: oversized body rejected before resolving/patching any claim')

  reset()
  out = await capture(() => httpRequest(mod, 'POST', '/data-manager/api/storage/expand', { cookie: cookieFor(mod, 'cap-user'), body: { sizeGi: 10 }, headers: { 'content-length': '4096' } }))
  eq(out.result && out.result.status, 413, 'body cap: oversized content-length status')
  eq(out.result && out.result.json && out.result.json.error, 'request body too large', 'body cap: oversized content-length error')
  check(k8s.calls.length === 0, 'body cap: oversized content-length rejected before any Kubernetes call')

  // Protected-claim rail: even if the caller's own Deployment mapped the
  // 'personal-workspace' volume to a shared/platform claim, the router refuses
  // with 403 and never PATCHes it (a missing rail would PATCH it since 10Gi >
  // the seeded 5Gi).
  for (const protectedClaim of ['kubeflow-shared-pvc', 'user-pvc', 'openwork-web-helm-shared-pvc', 'openwork-web-helm-shared-xns-pvc']) {
    reset()
    const slug = 'guard-user'
    const names = mod.namesForSlug(slug)
    seedRegistry({ [slug]: { salt: 's', hash: 'h' } })
    seedDeployment(NS, names.deployment, slug, { volumes: [{ name: 'personal-workspace', persistentVolumeClaim: { claimName: protectedClaim } }] })
    seedPvc(NS, protectedClaim, '5Gi')
    out = await capture(() => httpRequest(mod, 'POST', '/data-manager/api/storage/expand', { cookie: cookieFor(mod, slug), body: { sizeGi: 10 } }))
    eq(out.result && out.result.status, 403, 'protected claim ' + protectedClaim + ': status')
    eq(out.result && out.result.json && out.result.json.error, 'storage expansion is not permitted for this workspace', 'protected claim ' + protectedClaim + ': error')
    eq(k8s.pvcPatches().length, 0, 'protected claim ' + protectedClaim + ': must not PATCH any PVC')
    check(out.logs.some((l) => l.includes('refusing to expand protected claim')), 'protected claim ' + protectedClaim + ': refusal must be logged')
  }
}
async function main() {
  testParse()
  testDefaults()
  await testMethodAndAuth()
  await testValidation()
  await testClassicExpand()
  await testFallbackClaim()
  await testCrossUser()
  await testPlatformNamespace()
  await testUpstreamErrors()
  await testMissingClaim()
  await testUnreadableCurrent()
  await testQuantityFormats()
  await testBodyCapAndProtectedClaims()
  if (overrideSrc) {
    const overrideMod = await prepare(overrideSrc, 'router-storage-override-testable.mjs')
    await testOverrideMax(overrideMod)
  } else {
    check(false, 'override render (storage.maxWorkspaceGi=30) was not provided; env/max override test skipped')
  }
  if (dmSrc) {
    await testDmStoragePayloadAndRefresh()
  } else {
    check(false, 'rendered data-manager.mjs was not provided; storage payload/refresh test skipped')
  }
  if (fails.length) {
    console.error('FAILURES:')
    for (const f of fails) console.error(' - ' + f)
    process.exit(1)
  }
  console.log('PASS: storage expand endpoint (auth, method, validation, increase-only, max, cross-user refusal, claim-from-deployment, platform ns, sanitized upstream errors, 1 KiB body cap, protected-claim refusal) + env/max override + data-manager personal expandable/maxGi payload + ?refresh=1 cache bypass')
}
main().catch((e) => { console.error(e); process.exit(1) })
