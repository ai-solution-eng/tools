#!/usr/bin/env node
// Self-service personal-workspace expansion tests for chart 0.4.87 / RUNTIME_REV 85.
//
// Covers, against the DEPLOYED artifacts extracted from the rendered chart:
//   1. router POST /data-manager/api/storage/expand - auth (401), method (405),
//      body validation, increase-only, max cap, cross-user/claim-from-deployment,
//      fallback claim, upstream error mapping (404/422/5xx) and the [storage] log
//   2. runtime unit env: DATA_MANAGER_MAX_WORKSPACE_GI == storage.maxWorkspaceGi
//      (default 50), plus the r83 template version
//   3. data_manager.mjs: /api/storage payload (personal expandable + maxGi, shared
//      and platform rows unchanged), default 50 without env, env override, and
//      ?refresh=1 bypassing the 2s statfs cache
//   4. data_manager.html (real Storage Panel block in a vm + fake DOM): the
//      Personal input/Expand control, default/min/max, POST body, in-flight
//      disable, toast, 4s + 10s loadStorage(true) reloads, client validation and
//      the at-maximum state.
//
// Run through scripts/test-security-hardening.sh. Needs only node + the rendered
// artifacts (no cluster).
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import http from 'node:http'
import net from 'node:net'
import vm from 'node:vm'
import { spawn } from 'node:child_process'
import { pathToFileURL } from 'node:url'

process.env.POD_NAMESPACE = 'dsh-web-helm'
process.env.PLATFORM_INTEGRATION_ENABLED = 'true'
process.env.USER_REGISTRY_SECRET = 'dsh-web-helm-users'
process.env.SESSION_SECRET = 'test-session-secret-storage'

const routerPath = process.argv[2]
const dmPath = process.argv[3]
const htmlPath = process.argv[4]
if (!routerPath || !dmPath || !htmlPath) {
  console.error('usage: test-storage.mjs <router-server.mjs> <data_manager.mjs> <data_manager.html>')
  process.exit(2)
}

const fails = []
function check(cond, msg) { if (!cond) fails.push(msg) }
function eq(a, b, msg) {
  const ja = JSON.stringify(a)
  const jb = JSON.stringify(b)
  if (ja !== jb) fails.push(msg + ': got ' + ja + ', want ' + jb)
}
function has(list, item) { return list.indexOf(item) >= 0 }

const REL = 'dsh-web-helm'
const XNS = 'dsh-web-helm-shared-xns-pvc'
const GIB = 1024 * 1024 * 1024
const EXPAND_PATH = '/data-manager/api/storage/expand'
const MAX_ERROR = 'sizeGi exceeds the maximum of 50 GiB'
const INC_ERROR = 'storage can only be increased'
const INVALID_ERROR = 'sizeGi must be a whole number of GiB'
const NOT_FOUND_ERROR = 'personal workspace claim not found'
const RESIZE_REJECTED_ERROR = 'the storage class rejected the resize (it may not support volume expansion)'
const GENERIC_ERROR = 'storage expansion failed; try again later'

// ===========================================================================
// Router harness: load the real rendered router with a stubbed K8s API and a
// real HTTP listener on an ephemeral port. The startup sweep/restamp timers are
// stripped by stubCommon (same approach as test-user-manifest.mjs).
// ===========================================================================
const src = fs.readFileSync(routerPath, 'utf8')
const outDir = path.dirname(routerPath)
function stub(s, from, to) {
  if (!s.includes(from)) throw new Error('router source changed; update test stub: ' + from.slice(0, 70))
  return s.replace(from, to)
}
function stubCommon(s) {
  s = stub(s, "const serviceAccountToken = fs.readFileSync('/var/run/secrets/kubernetes.io/serviceaccount/token', 'utf8').trim()", "const serviceAccountToken = 'test-token'")
  s = stub(s, "const serviceAccountCa = fs.readFileSync('/var/run/secrets/kubernetes.io/serviceaccount/ca.crt')", "const serviceAccountCa = Buffer.from('test-ca')")
  s = stub(s, 'function k8sRequest(method, path, body) {', 'function k8sRequestReal(method, path, body) {')
  s = s.replace(/\nsetInterval\(sweepStaleClearJobs, 60000\)\n/, '\n')
  s = s.replace(/\n\/\/ Stage B startup convergence[\s\S]*$/, '\n')
  return s
}
const harness = [
  '',
  'const __calls = []',
  'let __routes = []',
  'function __reset(routes) { __calls.length = 0; __routes = routes || [] }',
  'function __getCalls() { return __calls }',
  'function k8sRequest(method, path, body) {',
  '  __calls.push({ method, path, body })',
  '  for (const r of __routes) {',
  '    if (r.method && r.method !== method) continue',
  '    const okPath = typeof r.match === "function" ? r.match(path) : (r.match instanceof RegExp ? r.match.test(path) : path === r.match)',
  '    if (!okPath) continue',
  '    if (r.error) {',
  '      const e = Object.assign(new Error("stub " + r.error), { statusCode: r.error })',
  '      if (r.payload !== undefined) e.payload = r.payload',
  '      return Promise.reject(e)',
  '    }',
  '    const reply = typeof r.reply === "function" ? r.reply(path, body) : r.reply',
  '    return Promise.resolve(reply)',
  '  }',
  '  if (method === "GET") return Promise.resolve(null)',
  '  return Promise.resolve({})',
  '}',
  'export { server, signSession, userTemplateVersion, maxWorkspaceGi, RUNTIME_REV, userDeploymentManifest, parseStorageQuantityBytes, handleStorageExpand, __reset, __getCalls }',
  '',
].join('\n')
let routerSrc = stubCommon(src)
routerSrc = routerSrc.replace(/server\.listen\(8080, '0\.0\.0\.0', \(\) => \{\n\s*console\.log\('dsh router listening on 0\.0\.0\.0:8080'\)\n\s*\}\)\n/, "server.listen(0, '127.0.0.1', () => {})\n")
routerSrc += harness
const testablePath = path.join(outDir, 'router-storage-testable.mjs')
fs.writeFileSync(testablePath, routerSrc)
const mod = await import(pathToFileURL(testablePath).href)
if (!mod.server.listening) await new Promise((resolve) => mod.server.once('listening', resolve))
const routerPort = mod.server.address().port

function request(portNum, method, reqPath, opts) {
  const options = opts || {}
  const headers = Object.assign({}, options.headers || {})
  let body = options.body
  if (body !== undefined) {
    if (typeof body !== 'string') body = JSON.stringify(body)
    if (!headers['content-type']) headers['content-type'] = 'application/json'
    headers['content-length'] = Buffer.byteLength(body)
  }
  return new Promise((resolve, reject) => {
    const req = http.request({ host: '127.0.0.1', port: portNum, path: reqPath, method, headers }, (res) => {
      let out = ''
      res.setEncoding('utf8')
      res.on('data', (chunk) => { out += chunk })
      res.on('end', () => {
        let json = null
        try { json = JSON.parse(out) } catch (e) { json = null }
        resolve({ status: res.statusCode, headers: res.headers, body: out, json })
      })
    })
    req.on('error', reject)
    if (body !== undefined) req.write(body)
    req.end()
  })
}
const httpReq = (method, reqPath, opts) => request(routerPort, method, reqPath, opts)

async function withLogs(fn) {
  const logs = []
  const origLog = console.log
  const origErr = console.error
  console.log = function () { logs.push(Array.prototype.join.call(arguments, ' ')) }
  console.error = function () { logs.push(Array.prototype.join.call(arguments, ' ')) }
  try {
    const value = await fn()
    return { value, logs }
  } finally {
    console.log = origLog
    console.error = origErr
  }
}

const cookieFor = (user) => 'dsh_sess=' + mod.signSession(user)
function postExpand(user, payload, opts) {
  const o = opts || {}
  const headers = Object.assign({}, o.headers || {})
  if (user) headers.cookie = cookieFor(user)
  return httpReq('POST', EXPAND_PATH, { headers, body: typeof payload === 'string' ? payload : JSON.stringify(payload) })
}

// ===========================================================================
// Fixtures: registry, unit Deployments, PVC routes.
// ===========================================================================
const registry = {
  alice: { sso: true, slug: 'alice' },
  bob: { sso: false, slug: 'bob' },
  erin: { sso: false, slug: 'erin' },
  dave: { sso: true, slug: 'dave' },
  frank: { sso: false, slug: 'frank' },
  gina: { sso: false, slug: 'gina' },
}
function regRoute() {
  return {
    method: 'GET',
    match: '/api/v1/namespaces/' + REL + '/secrets/dsh-web-helm-users',
    reply: { data: { users: Buffer.from(JSON.stringify(registry)).toString('base64') } },
  }
}
// A unit Deployment exactly as the router writes it (annotations match
// userTemplateVersion, so resolveUserEnvironment's convergence is a no-op).
// claim is what the pod ACTUALLY mounts; canonical is names.workspaceClaim
// (they differ in the legacy-claim fixtures, which is the point).
function unitDep(o) {
  const volumes = []
  if (o.claim) volumes.push({ name: 'personal-workspace', persistentVolumeClaim: { claimName: o.claim } })
  volumes.push({ name: 'shared-workspace', persistentVolumeClaim: { claimName: XNS } })
  volumes.push({ name: 'state', persistentVolumeClaim: { claimName: o.state } })
  return {
    metadata: { name: 'dsh-user-' + o.slug, namespace: o.ns, labels: { app: 'dsh-user', 'dsh-user-managed': 'true', 'dsh-user-slug': o.slug } },
    spec: {
      strategy: { type: 'Recreate' },
      template: {
        metadata: {
          labels: { app: 'dsh-user', 'dsh-user-managed': 'true', 'dsh-user-role': 'preview', 'dsh-user-slug': o.slug },
          annotations: {
            'sidecar.istio.io/inject': 'false',
            'dsh-web-helm/user-template-version': mod.userTemplateVersion,
            'dsh-web-helm/platform-mounts': o.platform ? 'mounted' : 'off',
            'dsh-web-helm/claims': o.canonical + ',' + o.state + ',' + XNS,
          },
        },
        spec: { containers: [], volumes },
      },
    },
  }
}
function pvcReply(name, namespace, storage) {
  return { metadata: { name, namespace }, spec: { resources: { requests: { storage } } }, status: { phase: 'Bound' } }
}
function pvcGetRoute(name, namespace, storage) {
  return { method: 'GET', match: '/api/v1/namespaces/' + namespace + '/persistentvolumeclaims/' + name, reply: pvcReply(name, namespace, storage) }
}
function aliceRoutes(opts) {
  const o = opts || {}
  const storage = o.storage || '5120Mi'
  const patch = o.patch || { reply: {} }
  const dep = unitDep({ slug: 'alice', ns: 'project-user-alice', claim: 'dsh-v2-ws-alice-custom', canonical: 'dsh-v2-ws-alice', state: 'dsh-v2-st-alice', platform: true })
  return [
    regRoute(),
    { method: 'GET', match: '/api/v1/namespaces/project-user-alice/configmaps/project-info', reply: { data: { uid: '10000029', gid: '1001', user: 'alice', group: 'alice', homedir: '/home/alice' } } },
    { method: 'GET', match: '/api/v1/namespaces/project-user-alice/persistentvolumeclaims/kubeflow-shared-pvc', reply: { status: { phase: 'Bound' } } },
    { method: 'GET', match: '/api/v1/namespaces/project-user-alice/persistentvolumeclaims/user-pvc', reply: { status: { phase: 'Bound' } } },
    { method: 'GET', match: '/api/v1/namespaces/project-user-alice/configmaps/dsh-anchor-alice', reply: { metadata: { name: 'dsh-anchor-alice', namespace: 'project-user-alice', uid: 'anchor-alice-uid' } } },
    { method: 'GET', match: '/apis/apps/v1/namespaces/project-user-alice/deployments/dsh-user-alice', reply: dep },
    pvcGetRoute('dsh-v2-ws-alice-custom', 'project-user-alice', storage),
    Object.assign({ method: 'PATCH', match: '/api/v1/namespaces/project-user-alice/persistentvolumeclaims/dsh-v2-ws-alice-custom' }, patch),
  ]
}
function bobRoutes(opts) {
  const o = opts || {}
  const storage = o.storage || '5Gi'
  const claim = o.claim || 'dsh-v2-ws-bob-legacy'
  const canonical = o.canonical || 'dsh-v2-ws-bob'
  const patch = o.patch || { reply: {} }
  const dep = unitDep({ slug: 'bob', ns: REL, claim, canonical, state: 'dsh-v2-st-bob' })
  const routes = [
    regRoute(),
    { method: 'GET', match: '/apis/apps/v1/namespaces/' + REL + '/deployments/dsh-user-bob', reply: dep },
    Object.assign({ method: 'PATCH', match: '/api/v1/namespaces/' + REL + '/persistentvolumeclaims/' + claim }, patch),
  ]
  if (o.includePvc !== false) routes.push(pvcGetRoute(claim, REL, storage))
  return routes
}
function erinRoutes() {
  const dep = unitDep({ slug: 'erin', ns: REL, claim: null, canonical: 'dsh-v2-ws-erin', state: 'dsh-v2-st-erin' })
  return [
    regRoute(),
    { method: 'GET', match: '/apis/apps/v1/namespaces/' + REL + '/deployments/dsh-user-erin', reply: dep },
    pvcGetRoute('dsh-v2-ws-erin', REL, '10Gi'),
  ]
}
function daveRoutes() {
  return [
    regRoute(),
    { method: 'GET', match: '/api/v1/namespaces/project-user-dave/configmaps/project-info', error: 500, payload: { message: 'apiserver down for dave' } },
  ]
}
function ginaRoutes(protectedClaim) {
  // A misconfigured Deployment mounts a shared/platform claim under the
  // personal-workspace volume name: the endpoint must refuse it (403) and never
  // GET/PATCH that claim.
  const dep = unitDep({ slug: 'gina', ns: REL, claim: protectedClaim, canonical: 'dsh-v2-ws-gina', state: 'dsh-v2-st-gina' })
  return [
    regRoute(),
    { method: 'GET', match: '/apis/apps/v1/namespaces/' + REL + '/deployments/dsh-user-gina', reply: dep },
  ]
}
function frankRoutes() {
  // A Deployment whose personal-workspace claimName is not a valid PVC name:
  // the endpoint must fail closed before building any K8s API path from it.
  const dep = unitDep({ slug: 'frank', ns: REL, claim: '../dsh-v2-ws-bob-legacy', canonical: 'dsh-v2-ws-frank', state: 'dsh-v2-st-frank' })
  return [
    regRoute(),
    { method: 'GET', match: '/apis/apps/v1/namespaces/' + REL + '/deployments/dsh-user-frank', reply: dep },
  ]
}

function callsOf() { return mod.__getCalls() }
function pvcPatches(calls) {
  return calls.filter((c) => c.method === 'PATCH' && c.path.indexOf('/persistentvolumeclaims/') >= 0)
}

// ===========================================================================
// 1. Storage quantity parser + chart/wiring invariants
// ===========================================================================
eq(mod.RUNTIME_REV, '85', 'RUNTIME_REV must be 85')
eq(mod.userTemplateVersion, 'dsh-web-v85-0.3.0-rc.4-0.3.0-rc.4-r2', 'userTemplateVersion must be the r85 / -r2 template')
eq(mod.maxWorkspaceGi, 50, 'router maxWorkspaceGi must default to 50 from values-g2 storage.maxWorkspaceGi')

const parse = mod.parseStorageQuantityBytes
eq(parse('5Gi'), 5 * GIB, 'parse 5Gi')
eq(parse('5120Mi'), 5 * GIB, 'parse 5120Mi')
eq(parse('5G'), 5000000000, 'parse 5G (decimal)')
eq(parse('5000M'), 5000000000, 'parse 5000M')
eq(parse('5368709120'), 5 * GIB, 'parse plain bytes')
eq(parse('1.5Gi'), Math.round(1.5 * GIB), 'parse decimal 1.5Gi')
eq(parse('1Ki'), 1024, 'parse 1Ki')
eq(parse('1Ti'), 1024 * GIB, 'parse 1Ti')
check(parse('5G') < parse('5Gi'), '5G (decimal) must compare smaller than 5Gi (binary) - byte comparison')
for (const bad of [undefined, null, '', 'abc', '5GiB', '5 Gi', '0Gi', '-5Gi', 'Gi', 5, {}, '1e3Gi']) {
  eq(parse(bad), null, 'parse must reject ' + JSON.stringify(bad))
}

for (const [label, manifest] of [
  ['classic', mod.userDeploymentManifest({ name: 'dsh-user-bob', workspaceClaim: 'dsh-v2-ws-bob', stateClaim: 'dsh-v2-st-bob', slug: 'bob' })],
  ['platform', mod.userDeploymentManifest({ name: 'dsh-user-alice', workspaceClaim: 'dsh-v2-ws-alice', stateClaim: 'dsh-v2-st-alice', slug: 'alice', unitNs: 'project-user-alice', platform: { identity: { uid: '10000029', gid: '1001', user: 'alice', group: 'alice', homedir: '/home/alice' }, volumesMounted: true } })],
]) {
  const web = manifest.spec.template.spec.containers.find((c) => c.name === 'dsh-web')
  const envOf = (n) => { const e = web.env.find((x) => x.name === n); return e ? e.value : undefined }
  eq(envOf('DATA_MANAGER_MAX_WORKSPACE_GI'), '50', label + ': dsh-web DATA_MANAGER_MAX_WORKSPACE_GI must be 50 from storage.maxWorkspaceGi')
  eq(envOf('DATA_MANAGER_MAX_UPLOAD_MB'), '2048', label + ': DATA_MANAGER_MAX_UPLOAD_MB preserved')
}

// ===========================================================================
// 2. Router endpoint: auth + method
// ===========================================================================
{
  mod.__reset([])
  const r = await httpReq('POST', EXPAND_PATH, { body: { sizeGi: 10 } })
  eq(r.status, 401, 'no session -> 401')
  eq(r.json && r.json.error, 'authentication required', 'no session -> JSON authentication required')
  eq(callsOf().length, 0, 'no session must not touch the K8s API')
}
{
  mod.__reset([])
  const r = await httpReq('GET', EXPAND_PATH, { headers: { cookie: cookieFor('alice') } })
  eq(r.status, 405, 'non-POST on expand path -> 405')
  eq(r.headers.allow, 'POST', '405 must carry Allow: POST')
  eq(r.json && r.json.error, 'method not allowed', '405 JSON error')
  eq(callsOf().length, 0, '405 must not touch the K8s API')
}
{
  // A valid session reaches the endpoint (not the proxy): malformed JSON is
  // answered by the router with its own 400 JSON, not a pod error page.
  mod.__reset([])
  const r = await httpReq('POST', EXPAND_PATH, { headers: { cookie: cookieFor('alice') }, body: '{' })
  eq(r.status, 400, 'malformed JSON with a valid session -> 400 (endpoint reached, not proxied)')
  eq(r.json && r.json.error, 'invalid JSON body', 'malformed JSON error text')
}

// ===========================================================================
// 3. Router endpoint: body validation + max cap (no K8s calls for stateless 4xx)
// ===========================================================================
{
  const cases = [
    ['{}', INVALID_ERROR, 'missing sizeGi'],
    ['{"sizeGi":"10"}', INVALID_ERROR, 'string sizeGi'],
    ['{"sizeGi":5.5}', INVALID_ERROR, 'fractional sizeGi'],
    ['{"sizeGi":0}', INVALID_ERROR, 'zero sizeGi'],
    ['{"sizeGi":-1}', INVALID_ERROR, 'negative sizeGi'],
    ['{"sizeGi":true}', INVALID_ERROR, 'boolean sizeGi'],
    ['{"sizeGi":null}', INVALID_ERROR, 'null sizeGi'],
    ['[]', INVALID_ERROR, 'array body'],
    ['null', INVALID_ERROR, 'null body'],
    ['', INVALID_ERROR, 'empty body'],
    ['{"sizeGi":51}', MAX_ERROR, 'over max by 1'],
    ['{"sizeGi":1000}', MAX_ERROR, 'far over max'],
  ]
  for (const [raw, expected, label] of cases) {
    mod.__reset([])
    const r = await httpReq('POST', EXPAND_PATH, { headers: { cookie: cookieFor('bob'), 'content-type': 'application/json' }, body: raw })
    eq(r.status, 400, label + ': status 400')
    eq(r.json && r.json.error, expected, label + ': error text')
    eq(callsOf().length, 0, label + ': must be rejected before any K8s call')
  }
  // Oversized body: the 1 KiB bounded reader refuses instead of buffering.
  mod.__reset([])
  const huge = JSON.stringify({ sizeGi: 10, pad: 'x'.repeat(20000) })
  const r = await httpReq('POST', EXPAND_PATH, { headers: { cookie: cookieFor('bob'), 'content-type': 'application/json' }, body: huge })
  eq(r.status, 413, 'oversized body -> 413')
  eq(r.json && r.json.error, 'request body too large', 'oversized body error text')
  eq(callsOf().length, 0, 'oversized body must not touch the K8s API')
}

// ===========================================================================
// 4. Router endpoint: increase-only, claim from own Deployment, max boundary
// ===========================================================================
{
  // Current 5Gi; asking for 5 or less must be refused with the exact phrase.
  for (const sizeGi of [5, 3, 1]) {
    mod.__reset(bobRoutes())
    const r = await postExpand('bob', { sizeGi })
    eq(r.status, 400, 'increase-only sizeGi=' + sizeGi + ': status 400')
    eq(r.json && r.json.error, INC_ERROR, 'increase-only sizeGi=' + sizeGi + ': exact error text')
    eq(pvcPatches(callsOf()).length, 0, 'increase-only sizeGi=' + sizeGi + ': no PVC PATCH')
    check(callsOf().some((c) => c.method === 'GET' && c.path === '/api/v1/namespaces/' + REL + '/persistentvolumeclaims/dsh-v2-ws-bob-legacy'), 'increase-only: current size read from the deployment-mounted claim (dsh-v2-ws-bob-legacy), not the canonical name')
  }
}
{
  // Valid increase: 5Gi -> 10Gi. The patched claim comes from the pod template
  // (dsh-v2-ws-bob-legacy), NOT from names.workspaceClaim (dsh-v2-ws-bob).
  mod.__reset(bobRoutes())
  const { value: r, logs } = await withLogs(() => postExpand('bob', { sizeGi: 10 }))
  eq(r.status, 200, 'bob 5Gi -> 10Gi: status 200')
  eq(r.json, { ok: true, previousGi: 5, sizeGi: 10, maxGi: 50, claim: 'dsh-v2-ws-bob-legacy', namespace: REL }, 'bob 5Gi -> 10Gi: response payload')
  const patches = pvcPatches(callsOf())
  eq(patches.length, 1, 'bob 5Gi -> 10Gi: exactly one PVC PATCH')
  if (patches.length === 1) {
    eq(patches[0].path, '/api/v1/namespaces/' + REL + '/persistentvolumeclaims/dsh-v2-ws-bob-legacy', 'bob: PATCH targets the claim mounted by the user own Deployment')
    eq(patches[0].body, { spec: { resources: { requests: { storage: '10Gi' } } } }, 'bob: PATCH body is a minimal merge patch of spec.resources.requests.storage')
  }
  check(!patches.some((p) => p.path.endsWith('/dsh-v2-ws-bob')), 'bob: must not PATCH the canonical claim when the Deployment mounts a different claim (claim-from-deployment)')
  check(logs.some((l) => l === '[storage] bob: expanded ' + REL + '/dsh-v2-ws-bob-legacy 5Gi -> 10Gi'), 'bob: [storage] log line matches contract; got ' + JSON.stringify(logs.filter((l) => l.indexOf('[storage]') >= 0)))
}
{
  // Max boundary is inclusive: 50 is allowed from 5Gi.
  mod.__reset(bobRoutes())
  const { value: r } = await withLogs(() => postExpand('bob', { sizeGi: 50 }))
  eq(r.status, 200, 'bob 5Gi -> 50Gi (max) allowed')
  eq(r.json, { ok: true, previousGi: 5, sizeGi: 50, maxGi: 50, claim: 'dsh-v2-ws-bob-legacy', namespace: REL }, 'bob 50Gi response')
  const patches = pvcPatches(callsOf())
  eq(patches.length, 1, 'bob 50Gi: one PVC PATCH')
  if (patches.length === 1) eq(patches[0].body, { spec: { resources: { requests: { storage: '50Gi' } } } }, 'bob 50Gi: PATCH storage 50Gi')
}

// ===========================================================================
// 5. Router endpoint: platform user, Mi current size, cross-user body ignored
// ===========================================================================
{
  mod.__reset(aliceRoutes({ storage: '5120Mi' }))
  const hostileBody = {
    sizeGi: 12,
    claim: 'dsh-v2-ws-bob-legacy',
    namespace: REL,
    user: 'bob',
    slug: 'bob',
    username: 'bob',
    maxGi: 9999,
    storage: '1Ti',
    request: { claim: 'dsh-v2-ws-bob-legacy', namespace: REL },
  }
  const { value: r, logs } = await withLogs(() => postExpand('alice', hostileBody))
  eq(r.status, 200, 'alice 5120Mi -> 12Gi: status 200')
  eq(r.json, { ok: true, previousGi: 5, sizeGi: 12, maxGi: 50, claim: 'dsh-v2-ws-alice-custom', namespace: 'project-user-alice' }, 'alice: response uses her own claim + platform namespace, ignores body claim/namespace/maxGi')
  const calls = callsOf()
  const patches = pvcPatches(calls)
  eq(patches.length, 1, 'alice: exactly one PVC PATCH')
  if (patches.length === 1) {
    eq(patches[0].path, '/api/v1/namespaces/project-user-alice/persistentvolumeclaims/dsh-v2-ws-alice-custom', 'alice: PATCH targets her deployment-mounted personal-workspace claim in her project namespace')
    eq(patches[0].body, { spec: { resources: { requests: { storage: '12Gi' } } } }, 'alice: PATCH body only uses the validated integer')
  }
  check(!calls.some((c) => c.method === 'PATCH' && c.path.indexOf('/namespaces/' + REL + '/') >= 0), 'cross-user: no PATCH in the release namespace from a platform user request')
  check(!calls.some((c) => c.path.indexOf('dsh-v2-ws-bob') >= 0), 'cross-user: the body-supplied claim is never looked up or patched')
  check(!calls.some((c) => c.path.indexOf('/namespaces/' + REL + '/persistentvolumeclaims/dsh-v2-ws-alice') >= 0), 'cross-user: body namespace cannot redirect the PATCH to the release namespace')
  check(logs.some((l) => l === '[storage] alice: expanded project-user-alice/dsh-v2-ws-alice-custom 5120Mi -> 12Gi'), 'alice: [storage] log line matches contract; got ' + JSON.stringify(logs.filter((l) => l.indexOf('[storage]') >= 0)))
}
{
  // Mi parsing compares bytes: 5120Mi == 5Gi, so sizeGi 5 is NOT an increase.
  for (const sizeGi of [5, 4]) {
    mod.__reset(aliceRoutes({ storage: '5120Mi' }))
    const r = await postExpand('alice', { sizeGi })
    eq(r.status, 400, 'alice 5120Mi, sizeGi=' + sizeGi + ': status 400')
    eq(r.json && r.json.error, INC_ERROR, 'alice 5120Mi, sizeGi=' + sizeGi + ': exact error text')
    eq(pvcPatches(callsOf()).length, 0, 'alice 5120Mi, sizeGi=' + sizeGi + ': no PVC PATCH')
  }
}

// ===========================================================================
// 6. Router endpoint: claim missing, upstream error mapping, fallback, resolve failure
// ===========================================================================
{
  // PVC GET returns null (404) -> clean 404 JSON, no PATCH.
  mod.__reset(bobRoutes({ includePvc: false }))
  const r = await postExpand('bob', { sizeGi: 10 })
  eq(r.status, 404, 'missing PVC -> 404')
  eq(r.json && r.json.error, NOT_FOUND_ERROR, 'missing PVC -> JSON not found')
  eq(pvcPatches(callsOf()).length, 0, 'missing PVC: no PATCH attempted')
}
{
  // Protected-claim rail: a Deployment that mounts a shared or platform claim as
  // personal-workspace must be refused (403) before any PVC GET/PATCH.
  const protectedClaims = ['kubeflow-shared-pvc', 'user-pvc', 'dsh-web-helm-shared-xns-pvc', 'dsh-web-helm-shared-pvc']
  for (const claim of protectedClaims) {
    mod.__reset(ginaRoutes(claim))
    const { value: r, logs } = await withLogs(() => postExpand('gina', { sizeGi: 10 }))
    eq(r.status, 403, 'protected claim ' + claim + ': 403')
    eq(r.json && r.json.error, 'storage expansion is not permitted for this workspace', 'protected claim ' + claim + ': exact 403 error text')
    eq(pvcPatches(callsOf()).length, 0, 'protected claim ' + claim + ': no PVC PATCH')
    if (claim === 'kubeflow-shared-pvc' || claim === 'user-pvc') {
      check(!callsOf().some((c) => c.path.indexOf(claim) >= 0), 'protected claim ' + claim + ': never looked up or patched by the endpoint')
    }
    check(logs.some((l) => l.indexOf('refusing to expand protected shared/platform claim') >= 0 && l.indexOf(claim) >= 0), 'protected claim ' + claim + ': refusal is logged')
    check(r.body.indexOf(claim) < 0, 'protected claim ' + claim + ': raw claim name not echoed in the response')
  }
}
{
  // Malformed claim name in the Deployment: fail closed (502), never interpolate
  // it into a PVC API path, never PATCH.
  mod.__reset(frankRoutes())
  const { value: r, logs } = await withLogs(() => postExpand('frank', { sizeGi: 10 }))
  eq(r.status, 502, 'invalid Deployment claim name -> 502 (fail closed)')
  eq(r.json && r.json.error, GENERIC_ERROR, 'invalid Deployment claim name -> generic JSON error')
  eq(pvcPatches(callsOf()).length, 0, 'invalid Deployment claim name: no PATCH')
  check(!callsOf().some((c) => c.path.indexOf('..') >= 0), 'invalid Deployment claim name: never interpolated into a K8s API path')
  check(logs.some((l) => l.indexOf('refusing an invalid personal-workspace claim name') >= 0), 'invalid Deployment claim name: refusal is logged')
  check(r.body.indexOf('..') < 0, 'invalid Deployment claim name: raw name not echoed')
}
{
  // 422 from the API server (StorageClass cannot resize): dedicated message, raw
  // upstream text only in the logs.
  mod.__reset(bobRoutes({ patch: { error: 422, payload: { message: 'only increase allowed by storage class X' } } }))
  const { value: r, logs } = await withLogs(() => postExpand('bob', { sizeGi: 10 }))
  eq(r.status, 422, 'upstream 422 -> 422')
  eq(r.json && r.json.error, RESIZE_REJECTED_ERROR, 'upstream 422 -> storage-class message')
  check(r.body.indexOf('only increase allowed by storage class X') < 0, 'upstream 422: raw API text must not leak into the response')
  check(logs.some((l) => l.indexOf('only increase allowed by storage class X') >= 0), 'upstream 422: raw API text is logged')
  eq(pvcPatches(callsOf()).length, 1, 'upstream 422: PATCH was attempted')
}
{
  // Kubernetes' PersistentVolumeClaimResize admission rejects with 403 Forbidden
  // when allowVolumeExpansion is false. That specific 403 is recognised by its
  // message and mapped to the same storage-class 422 hint; raw text stays logged.
  mod.__reset(bobRoutes({ patch: { error: 403, payload: { message: 'persistentvolumeclaims "dsh-v2-ws-bob-legacy" is forbidden: only dynamically provisioned pvc can be resized and the storageclass that provisions the pvc must support resize' } } }))
  const { value: r, logs } = await withLogs(() => postExpand('bob', { sizeGi: 10 }))
  eq(r.status, 422, 'upstream 403 resize-admission -> 422 storage-class message')
  eq(r.json && r.json.error, RESIZE_REJECTED_ERROR, 'upstream 403 resize-admission -> exact storage-class message')
  check(r.body.indexOf('only dynamically provisioned pvc') < 0, 'upstream 403 resize-admission: raw API text must not leak into the response')
  check(logs.some((l) => l.indexOf('only dynamically provisioned pvc can be resized') >= 0), 'upstream 403 resize-admission: raw API text is logged')
  eq(pvcPatches(callsOf()).length, 1, 'upstream 403 resize-admission: PATCH was attempted')
}
{
  // A plain RBAC 403 (no resize/expand wording) stays the generic 502 — it is an
  // operator/RBAC problem, not a user error.
  mod.__reset(bobRoutes({ patch: { error: 403, payload: { message: 'persistentvolumeclaims "dsh-v2-ws-bob-legacy" is forbidden: User "system:serviceaccount:dsh-web-helm:dsh-web-helm-router" cannot patch resource "persistentvolumeclaims" in API group "" in the namespace "dsh-web-helm"' } } }))
  const { value: r, logs } = await withLogs(() => postExpand('bob', { sizeGi: 10 }))
  eq(r.status, 502, 'upstream RBAC 403 -> 502 generic')
  eq(r.json && r.json.error, GENERIC_ERROR, 'upstream RBAC 403 -> generic JSON error')
  check(r.body.indexOf('cannot patch resource') < 0, 'upstream RBAC 403: raw API text must not leak into the response')
  check(logs.some((l) => l.indexOf('cannot patch resource') >= 0), 'upstream RBAC 403: raw API text is logged')
}
{
  // 500 from the API server: generic 502, raw text logged only.
  mod.__reset(bobRoutes({ patch: { error: 500, payload: { message: 'boom upstream detail' } } }))
  const { value: r, logs } = await withLogs(() => postExpand('bob', { sizeGi: 10 }))
  eq(r.status, 502, 'upstream 500 -> 502')
  eq(r.json && r.json.error, GENERIC_ERROR, 'upstream 500 -> generic JSON error')
  check(r.body.indexOf('boom upstream detail') < 0, 'upstream 500: raw API text must not leak into the response')
  check(logs.some((l) => l.indexOf('boom upstream detail') >= 0), 'upstream 500: raw API text is logged')
}
{
  // GET PVC fails with 500 -> generic 502, no PATCH.
  const routes = bobRoutes({ includePvc: false })
  routes.push({ method: 'GET', match: '/api/v1/namespaces/' + REL + '/persistentvolumeclaims/dsh-v2-ws-bob-legacy', error: 500, payload: { message: 'etcd timeout reading pvc' } })
  mod.__reset(routes)
  const { value: r, logs } = await withLogs(() => postExpand('bob', { sizeGi: 10 }))
  eq(r.status, 502, 'PVC GET 500 -> 502')
  eq(r.json && r.json.error, GENERIC_ERROR, 'PVC GET 500 -> generic JSON error')
  check(r.body.indexOf('etcd timeout') < 0, 'PVC GET 500: raw API text must not leak into the response')
  check(logs.some((l) => l.indexOf('etcd timeout reading pvc') >= 0), 'PVC GET 500: raw API text is logged')
  eq(pvcPatches(callsOf()).length, 0, 'PVC GET 500: no PATCH')
}
{
  // resolveUserEnvironment failure (project-info 500) -> generic 502, no PATCH.
  mod.__reset(daveRoutes())
  const { value: r, logs } = await withLogs(() => postExpand('dave', { sizeGi: 10 }))
  eq(r.status, 502, 'resolve failure -> 502')
  eq(r.json && r.json.error, GENERIC_ERROR, 'resolve failure -> generic JSON error')
  check(r.body.indexOf('apiserver down for dave') < 0, 'resolve failure: raw API text must not leak into the response')
  check(logs.some((l) => l.indexOf('apiserver down for dave') >= 0), 'resolve failure: raw API text is logged')
  eq(pvcPatches(callsOf()).length, 0, 'resolve failure: no PATCH')
}
{
  // Fallback claim: Deployment has no personal-workspace volume (e.g. a legacy
  // shape) -> names.workspaceClaim (dsh-v2-ws-erin) is used.
  mod.__reset(erinRoutes())
  const r = await postExpand('erin', { sizeGi: 15 })
  eq(r.status, 200, 'fallback claim: status 200')
  eq(r.json, { ok: true, previousGi: 10, sizeGi: 15, maxGi: 50, claim: 'dsh-v2-ws-erin', namespace: REL }, 'fallback claim: names.workspaceClaim used when the Deployment has no personal-workspace volume')
  const patches = pvcPatches(callsOf())
  eq(patches.length, 1, 'fallback claim: one PVC PATCH')
  if (patches.length === 1) {
    eq(patches[0].path, '/api/v1/namespaces/' + REL + '/persistentvolumeclaims/dsh-v2-ws-erin', 'fallback claim: PATCH canonical claim')
    eq(patches[0].body, { spec: { resources: { requests: { storage: '15Gi' } } } }, 'fallback claim: PATCH storage 15Gi')
  }
}

await new Promise((resolve) => mod.server.close(resolve))

// ===========================================================================
// 7. data_manager.mjs: storage payload, maxGi env/default, ?refresh=1 cache bypass
// ===========================================================================
function freePort() {
  return new Promise((resolve, reject) => {
    const srv = net.createServer()
    srv.once('error', reject)
    srv.listen(0, '127.0.0.1', () => {
      const p = srv.address().port
      srv.close(() => resolve(p))
    })
  })
}
async function stopChild(child) {
  if (!child || child.exitCode !== null) return
  child.kill('SIGTERM')
  await new Promise((resolve) => {
    const timer = setTimeout(() => { try { child.kill('SIGKILL') } catch (e) { /* gone */ } resolve() }, 2500)
    child.once('exit', () => { clearTimeout(timer); resolve() })
  })
}
async function runDataManager(dmSource, envOverrides, fn) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'dsh-dm-storage-'))
  const roots = {}
  for (const key of ['personal', 'shared', 'config', 'state']) {
    roots[key] = path.join(dir, key)
    fs.mkdirSync(roots[key], { recursive: true })
  }
  const baseRoots = [
    'const BASE_ROOTS = [',
    "  { key: 'personal', label: 'Personal', path: " + JSON.stringify(roots.personal) + ', navigable: true, shared: false },',
    "  { key: 'shared', label: 'Shared', path: " + JSON.stringify(roots.shared) + ', navigable: true, shared: true },',
    "  { key: 'config', label: 'DSH Home', path: " + JSON.stringify(roots.config) + ', navigable: true, shared: false },',
    "  { key: 'state', label: 'State', path: " + JSON.stringify(roots.state) + ', navigable: false, shared: false },',
    ']',
  ].join('\n')
  const patched = dmSource.replace(/const BASE_ROOTS = \[[\s\S]*?\n\]/, baseRoots)
  if (patched === dmSource) throw new Error('failed to patch BASE_ROOTS in data_manager.mjs')
  fs.writeFileSync(path.join(dir, 'data_manager.mjs'), patched)
  const dmPort = await freePort()
  const env = Object.assign({}, process.env, { DATA_MANAGER_HOST: '127.0.0.1', DATA_MANAGER_PORT: String(dmPort), PREVIEW_USER_SLUG: '' })
  delete env.DATA_MANAGER_MAX_WORKSPACE_GI
  if (envOverrides) Object.assign(env, envOverrides)
  let childOut = ''
  const child = spawn(process.execPath, [path.join(dir, 'data_manager.mjs')], { env, stdio: ['ignore', 'pipe', 'pipe'] })
  child.stdout.on('data', (d) => { childOut += String(d) })
  child.stderr.on('data', (d) => { childOut += String(d) })
  try {
    let healthy = false
    for (let i = 0; i < 80 && !healthy; i++) {
      try {
        const r = await request(dmPort, 'GET', '/data-manager/api/healthz')
        if (r.status === 200) healthy = true
      } catch (e) { /* not listening yet */ }
      if (!healthy) await new Promise((r) => setTimeout(r, 100))
    }
    if (!healthy) throw new Error('data_manager did not become healthy; output: ' + childOut.slice(0, 600))
    await fn({ port: dmPort, roots, dir, health: childOut })
  } finally {
    await stopChild(child)
    try { fs.rmSync(dir, { recursive: true, force: true }) } catch (e) { /* best effort */ }
  }
}
async function dmStorage(dmPort, refresh) {
  const r = await request(dmPort, 'GET', '/data-manager/api/storage' + (refresh ? '?refresh=1' : ''))
  if (r.status !== 200) throw new Error('/api/storage status ' + r.status + ': ' + r.body.slice(0, 200))
  return r.json
}

const dmSource = fs.readFileSync(dmPath, 'utf8')
{
  await runDataManager(dmSource, {}, async ({ port: dmPort, roots }) => {
    const hz = await request(dmPort, 'GET', '/data-manager/api/healthz')
    eq(hz.status, 200, 'data_manager healthz')
    eq(hz.json && hz.json.build, '0.4.87', 'data_manager /api/healthz reports chart 0.4.87')

    const items = await dmStorage(dmPort, true)
    check(Array.isArray(items), '/api/storage returns an array')
    eq(items.length, 4, 'release/classic storage roots: personal, shared, config, state (no platform roots)')
    const byKey = {}
    for (const it of items) byKey[it.key] = it
    const personal = byKey.personal
    const shared = byKey.shared
    const config = byKey.config
    const state = byKey.state
    check(!!personal && !!shared && !!config && !!state, 'all four roots present')
    if (personal) {
      eq(personal.expandable, true, 'personal root: expandable true')
      eq(personal.maxGi, 50, 'personal root: maxGi 50 when DATA_MANAGER_MAX_WORKSPACE_GI is absent')
      check(typeof personal.total === 'number' && personal.total > 0, 'personal root: statfs total still reported')
      check(typeof personal.used === 'number' && typeof personal.percent === 'number', 'personal root: used/percent still reported')
    }
    for (const [label, it] of [['shared', shared], ['config', config], ['state', state]]) {
      if (!it) continue
      eq(it.expandable, false, label + ' root: expandable false (shared/platform behavior unchanged)')
      eq(it.maxGi, undefined, label + ' root: no maxGi (only Personal is expandable)')
      check(typeof it.total === 'number', label + ' root: statfs total still reported')
    }

    // ?refresh=1 bypasses the 2s statfs cache. Populate the cache, remove the
    // shared root, then: a plain GET (and refresh=0) must still return the
    // cached payload; refresh=1 must re-statfs and see the error.
    const cachedItems = await dmStorage(dmPort, false)
    eq(cachedItems.find((i) => i.key === 'shared').error, undefined, 'cache warm-up: shared root healthy')
    fs.rmSync(roots.shared, { recursive: true, force: true })
    const cached = await dmStorage(dmPort, false)
    const cachedShared = cached.find((i) => i.key === 'shared')
    check(!!cachedShared && cachedShared.error === undefined && typeof cachedShared.total === 'number', 'plain /api/storage within the 2s cache returns the cached payload (does not re-statfs)')
    const rZero = await request(dmPort, 'GET', '/data-manager/api/storage?refresh=0')
    eq(rZero.status, 200, 'refresh=0 status 200')
    check(rZero.json && rZero.json.find((i) => i.key === 'shared').error === undefined, 'refresh=0 must NOT bypass the cache')
    const fresh = await dmStorage(dmPort, true)
    const freshShared = fresh.find((i) => i.key === 'shared')
    check(!!freshShared && !!freshShared.error, 'refresh=1 must bypass the cache and re-statfs (removed root reports an error); got ' + JSON.stringify(freshShared).slice(0, 160))
  })
}
{
  await runDataManager(dmSource, { DATA_MANAGER_MAX_WORKSPACE_GI: '37' }, async ({ port: dmPort }) => {
    const items = await dmStorage(dmPort, true)
    const personal = items.find((i) => i.key === 'personal')
    const shared = items.find((i) => i.key === 'shared')
    eq(personal && personal.expandable, true, 'env override: personal expandable true')
    eq(personal && personal.maxGi, 37, 'env override: DATA_MANAGER_MAX_WORKSPACE_GI=37 reaches the storage payload')
    eq(shared && shared.expandable, false, 'env override: shared stays non-expandable')
  })
}

// ===========================================================================
// 8. data_manager.html: Storage Panel UI (real block, vm + fake DOM)
// ===========================================================================
const html = fs.readFileSync(htmlPath, 'utf8')
check(html.includes("const API = '/data-manager/api';"), 'HTML: API base is /data-manager/api (root-relative -> router intercept)')
const blockFrom = html.indexOf('// ─── Storage Panel ─')
const blockTo = html.indexOf('// ─── Upload (files, archives, folders) ─', blockFrom)
check(blockFrom > 0 && blockTo > blockFrom, 'HTML: Storage Panel block present')
const storageBlock = blockFrom > 0 && blockTo > blockFrom ? html.slice(blockFrom, blockTo) : ''
for (const marker of [
  "api('/storage/expand'",
  "method: 'POST'",
  "'Content-Type': 'application/json'",
  'JSON.stringify({ sizeGi })',
  'setTimeout(function () { loadStorage(true); }, 4000)',
  'setTimeout(function () { loadStorage(true); }, 10000)',
  "'/storage' + (refresh ? '?refresh=1' : '')",
  'si-expand-input',
  'si-expand-note',
  'Expand',
  'increase only; up to ',
  'resize may take a few seconds',
]) check(storageBlock.includes(marker), 'Storage Panel block missing marker: ' + marker)

const UI_GIB = 1024 * 1024 * 1024
function makeItems(overrides) {
  const o = overrides || {}
  const p = Object.assign({ key: 'personal', label: 'Personal', path: '/workspace/personal', navigable: true, shared: false, platform: false, total: 5 * UI_GIB, used: 166 * 1024 * 1024, available: 4.8 * UI_GIB, free: 4.8 * UI_GIB, percent: 3, inodesTotal: 100000, inodesUsed: 100, inodesFree: 99900, inodesPercent: 1, expandable: true, maxGi: 50 }, o.personal || {})
  const s = Object.assign({ key: 'shared', label: 'Shared', path: '/workspace/shared', navigable: true, shared: true, platform: false, total: 100 * UI_GIB, used: 2 * UI_GIB, available: 98 * UI_GIB, free: 98 * UI_GIB, percent: 2, inodesTotal: 200000, inodesUsed: 200, inodesFree: 199800, inodesPercent: 0, expandable: false }, o.shared || {})
  return [p, s]
}
function makeEl(tag, id) {
  const el = {
    tagName: String(tag).toUpperCase(),
    id: id || '',
    className: '',
    textContent: '',
    value: '',
    type: '',
    min: '',
    max: '',
    step: '',
    disabled: false,
    onclick: null,
    children: [],
    style: {},
    attributes: {},
    set innerHTML(v) { this.children = [] },
    get innerHTML() { return '' },
    appendChild(c) { this.children.push(c); return c },
    setAttribute(k, v) { this.attributes[k] = String(v) },
    getAttribute(k) { return this.attributes[k] },
    addEventListener() {},
    classList: { add() {}, remove() {}, toggle() {}, contains() { return false } },
  }
  return el
}
function walk(el, out) {
  const list = out || []
  list.push(el)
  for (const c of el.children || []) walk(c, list)
  return list
}
function runUi(opts) {
  const o = opts || {}
  const items = o.items || makeItems()
  const freshItems = o.freshItems || items
  const panel = makeEl('div', 'storage-panel')
  const toggle = makeEl('button', 'btn-toggle-storage')
  const apiCalls = []
  const timers = []
  const toasts = []
  const toastsEl = makeEl('div', 'toasts')
  const fakeApi = async function (p, reqOpts) {
    apiCalls.push({ url: '/data-manager/api' + p, path: p, opts: reqOpts || null })
    if (p.indexOf('/storage/expand') === 0) {
      if (o.expandError) throw new Error(o.expandError)
      return o.expandResult || { ok: true, previousGi: 5, sizeGi: 10, maxGi: 50, claim: 'dsh-v2-ws-alice', namespace: 'project-user-alice' }
    }
    if (p.indexOf('/storage') === 0) return p.indexOf('refresh=1') >= 0 ? freshItems : items
    return {}
  }
  const sandbox = {
    console,
    document: {
      createElement: (tag) => makeEl(tag),
      getElementById: (id) => (id === 'storage-panel' ? panel : id === 'btn-toggle-storage' ? toggle : id === 'toasts' ? toastsEl : makeEl('div', id)),
    },
    toast: (msg, type) => { toasts.push({ msg: String(msg), type: type || 'info' }) },
    fmt: (bytes) => {
      if (!bytes) return '0 B'
      const u = ['B', 'KB', 'MB', 'GB', 'TB']
      const i = Math.floor(Math.log(bytes) / Math.log(1024))
      return (bytes / Math.pow(1024, i)).toFixed(i > 0 ? 1 : 0) + ' ' + u[i]
    },
    setTimeout: (fn, ms) => { timers.push({ fn, ms }); return timers.length },
    api: fakeApi,
    JSON, String, Number, Array, Object, Math, Error, Promise,
  }
  sandbox.globalThis = sandbox
  vm.createContext(sandbox)
  vm.runInContext(storageBlock, sandbox, { filename: 'storage-panel' })
  const load = async (refresh) => {
    const p = vm.runInContext('loadStorage(' + (refresh ? 'true' : 'false') + ')', sandbox)
    await p
    await new Promise((r) => setImmediate(r))
  }
  return { panel, toggle, apiCalls, timers, toasts, load }
}
function targetOf(panel) {
  const personalItem = panel.children[0]
  const sharedItem = panel.children[1]
  const pAll = walk(personalItem)
  return {
    personalItem,
    sharedItem,
    input: pAll.find((e) => e.tagName === 'INPUT'),
    button: pAll.find((e) => e.tagName === 'BUTTON'),
    hint: pAll.find((e) => e.className === 'si-expand-hint'),
    note: pAll.find((e) => e.className === 'si-expand-note'),
  }
}

// 8a. default render: controls on Personal only, default/min/max, hint + note
{
  const ui = runUi()
  await ui.load(false)
  eq(ui.apiCalls.length, 1, 'UI: initial loadStorage() calls /storage once')
  eq(ui.apiCalls[0].url, '/data-manager/api/storage', 'UI: loadStorage() hits /data-manager/api/storage')
  eq(ui.panel.children.length, 2, 'UI: both storage rows render')
  const t = targetOf(ui.panel)
  check(!!t.input && !!t.button, 'UI: Personal row renders a number input + Expand button')
  if (t.input && t.button) {
    eq(t.input.type, 'number', 'UI: expand input is type=number')
    eq(t.input.value, '10', 'UI: default value is min(maxGi, currentGi+5) = 10 (current 5 GiB, max 50)')
    eq(t.input.min, '6', 'UI: input min is currentGi+1 = 6')
    eq(t.input.max, '50', 'UI: input max is maxGi = 50')
    eq(t.input.step, '1', 'UI: input step is 1 GiB')
    eq(t.button.textContent, 'Expand', 'UI: button text is Expand')
    eq(t.button.disabled, false, 'UI: Expand enabled when max > current')
    check(!!t.hint && t.hint.textContent.indexOf('Current 5 GiB') >= 0 && t.hint.textContent.indexOf('max 50 GiB') >= 0, 'UI: current/max hint present: ' + (t.hint ? t.hint.textContent : 'missing'))
    check(!!t.note && t.note.textContent.indexOf('increase only; up to 50 GiB; resize may take a few seconds') >= 0, 'UI: increase-only/resize note present: ' + (t.note ? t.note.textContent : 'missing'))
    check(t.input.getAttribute('aria-label') === 'New personal workspace size in GiB', 'UI: input has an aria-label')
  }
  const sharedAll = walk(t.sharedItem)
  check(!sharedAll.some((e) => e.tagName === 'INPUT'), 'UI: Shared row has no expansion input (shared behavior unchanged)')
  check(!sharedAll.some((e) => e.tagName === 'BUTTON'), 'UI: Shared row has no Expand button')
  check(sharedAll.some((e) => e.className === 'si-detail'), 'UI: Shared row still renders its usage detail')
}

// 8b. loadStorage(true) adds ?refresh=1
{
  const ui = runUi()
  await ui.load(false)
  await ui.load(true)
  eq(ui.apiCalls.length, 2, 'UI: loadStorage(true) issues a second call')
  eq(ui.apiCalls[1].url, '/data-manager/api/storage?refresh=1', 'UI: loadStorage(true) calls /storage?refresh=1')
}

// 8c. Expand: POST body, in-flight disable, success toast, 4s + 10s refresh reloads
{
  const ui = runUi({ expandResult: { ok: true, previousGi: 5, sizeGi: 10, maxGi: 50, claim: 'dsh-v2-ws-alice-custom', namespace: 'project-user-alice' } })
  await ui.load(false)
  const t = targetOf(ui.panel)
  check(!!t.input && !!t.button, 'UI expand: controls present')
  if (t.input && t.button) {
    const clickPromise = t.button.onclick()
    eq(t.button.disabled, true, 'UI expand: button disabled while the request is in flight')
    eq(t.input.disabled, true, 'UI expand: input disabled while the request is in flight')
    const expandCalls = ui.apiCalls.filter((c) => c.path === '/storage/expand')
    eq(expandCalls.length, 1, 'UI expand: click POSTs /storage/expand once')
    if (expandCalls.length === 1) {
      const call = expandCalls[0]
      eq(call.url, '/data-manager/api/storage/expand', 'UI expand: root-relative URL is /data-manager/api/storage/expand (router intercept)')
      eq(call.opts && call.opts.method, 'POST', 'UI expand: method POST')
      eq(call.opts && call.opts.headers, { 'Content-Type': 'application/json' }, 'UI expand: JSON content-type header')
      eq(JSON.parse(call.opts.body), { sizeGi: 10 }, 'UI expand: body is exactly {sizeGi: <default>}')
    }
    await clickPromise
    await new Promise((r) => setImmediate(r))
    eq(t.button.disabled, false, 'UI expand: button re-enabled after the request settles')
    eq(t.input.disabled, false, 'UI expand: input re-enabled after the request settles')
    const okToast = ui.toasts.find((x) => x.type === 'success')
    check(!!okToast && okToast.msg.indexOf('expanded to 10 GiB') >= 0, 'UI expand: success toast names the new size; got ' + JSON.stringify(ui.toasts))
    eq(ui.timers.map((x) => x.ms), [4000, 10000], 'UI expand: schedules loadStorage(true) after ~4s and ~10s')
    for (const timer of ui.timers) timer.fn()
    await new Promise((r) => setImmediate(r))
    await new Promise((r) => setImmediate(r))
    const refreshes = ui.apiCalls.filter((c) => c.url === '/data-manager/api/storage?refresh=1')
    eq(refreshes.length, 2, 'UI expand: both timers call loadStorage(true) -> /storage?refresh=1')
    eq(ui.apiCalls.filter((c) => c.path === '/storage/expand').length, 1, 'UI expand: no duplicate expand request from the reloads')
  }
}

// 8d. Client validation: whole GiB > current and <= max; invalid never hits the API
{
  const ui = runUi({ expandResult: { ok: true, previousGi: 5, sizeGi: 50, maxGi: 50, claim: 'c', namespace: 'ns' } })
  await ui.load(false)
  const t = targetOf(ui.panel)
  check(!!t.input && !!t.button, 'UI validation: controls present')
  if (t.input && t.button) {
    for (const bad of ['5', '3', '51', '10.5', '0', '-1', 'abc', '']) {
      const before = ui.apiCalls.filter((c) => c.path === '/storage/expand').length
      t.input.value = bad
      await t.button.onclick()
      await new Promise((r) => setImmediate(r))
      eq(ui.apiCalls.filter((c) => c.path === '/storage/expand').length, before, 'UI validation: value ' + JSON.stringify(bad) + ' must not POST /storage/expand')
      const last = ui.toasts[ui.toasts.length - 1]
      check(!!last && last.type === 'error', 'UI validation: value ' + JSON.stringify(bad) + ' shows an error toast')
      eq(ui.timers.length, 0, 'UI validation: value ' + JSON.stringify(bad) + ' schedules no reload')
    }
    t.input.value = '50'
    await t.button.onclick()
    await new Promise((r) => setImmediate(r))
    const expandCalls = ui.apiCalls.filter((c) => c.path === '/storage/expand')
    eq(expandCalls.length, 1, 'UI validation: the max boundary (50) is accepted')
    if (expandCalls.length === 1) eq(JSON.parse(expandCalls[0].opts.body), { sizeGi: 50 }, 'UI validation: accepted body is {sizeGi: 50}')
    const okToast = ui.toasts.find((x) => x.type === 'success')
    check(!!okToast && okToast.msg.indexOf('expanded to 50 GiB') >= 0, 'UI validation: success toast reports 50 GiB')
  }
}

// 8e. Server-side failure -> error toast, no reload timers, control usable again
{
  const ui = runUi({ expandError: 'sizeGi exceeds the maximum of 50 GiB' })
  await ui.load(false)
  const t = targetOf(ui.panel)
  if (t.input && t.button) {
    await t.button.onclick()
    await new Promise((r) => setImmediate(r))
    const last = ui.toasts[ui.toasts.length - 1]
    check(!!last && last.type === 'error' && last.msg === 'Expand failed: ' + MAX_ERROR, 'UI error: server error is surfaced in an error toast; got ' + JSON.stringify(ui.toasts))
    eq(ui.timers.length, 0, 'UI error: no reload timers scheduled on failure')
    eq(t.button.disabled, false, 'UI error: button re-enabled after failure')
    eq(t.input.disabled, false, 'UI error: input re-enabled after failure')
  }
}

// 8f. At maximum: controls disabled + at-maximum hint
{
  const ui = runUi({ items: makeItems({ personal: { total: 50 * UI_GIB, used: 30 * UI_GIB, percent: 60 } }) })
  await ui.load(false)
  const t = targetOf(ui.panel)
  check(!!t.input && !!t.button, 'UI at-max: controls present')
  if (t.input && t.button) {
    eq(t.input.disabled, true, 'UI at-max: input disabled when current >= maxGi')
    eq(t.button.disabled, true, 'UI at-max: Expand disabled when current >= maxGi')
    check(!!t.hint && t.hint.textContent.indexOf('(at maximum)') >= 0, 'UI at-max: hint says at maximum; got ' + (t.hint ? t.hint.textContent : 'missing'))
  }
}

// 8g. Default clamps to maxGi when currentGi + 5 would exceed it
{
  const ui = runUi({ items: makeItems({ personal: { total: 48 * UI_GIB, used: 10 * UI_GIB, percent: 20 } }) })
  await ui.load(false)
  const t = targetOf(ui.panel)
  if (t.input) {
    eq(t.input.value, '50', 'UI clamp: default = min(maxGi=50, currentGi 48 + 5) = 50')
    eq(t.input.min, '49', 'UI clamp: min = currentGi + 1 = 49')
  }
}

// ===========================================================================
// Summary
// ===========================================================================
if (fails.length) {
  console.error('FAILURES:')
  for (const f of fails) console.error(' - ' + f)
  process.exit(1)
}
console.log('PASS: storage self-service (0.4.87 / RUNTIME_REV 85) - router expand endpoint (401/405/validation/max/increase-only/cross-user/claim-from-deployment/fallback/protected-claim 403/invalid-claim 502/404/422/5xx/log), DATA_MANAGER_MAX_WORKSPACE_GI env+max, data_manager storage payload + ?refresh=1 cache bypass, Data Manager personal Expand UI controls/POST/in-flight disable/toasts/4s+10s reloads/validation/at-max')
