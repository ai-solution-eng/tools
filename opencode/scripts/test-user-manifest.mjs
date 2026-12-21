#!/usr/bin/env node
// Security regression tests for the opencode runtime user manifest, unit
// NetworkPolicy, fail-closed provisioning, legacy DinD sweep and platform
// context resolution. The router generates these in JS (not Helm templates),
// so we load the RENDERED router server, stub its Kubernetes API side effects,
// and call the pure/helper functions directly.
// Run through scripts/test-security-hardening.sh.
import fs from 'node:fs'
import path from 'node:path'
import { pathToFileURL } from 'node:url'
import { EventEmitter } from 'node:events'

const src = process.argv[2]
const uiMode = process.argv[3] || 'openchamber'
if (!src) { console.error('usage: test-user-manifest.mjs <rendered-router-server.mjs> [chamber|opencode]'); process.exit(2) }

let s = fs.readFileSync(src, 'utf8')
const stub = (from, to) => {
  if (!s.includes(from)) throw new Error('router source changed; update test stub: ' + from.slice(0, 80))
  s = s.replace(from, to)
}
stub("const serviceAccountToken = fs.readFileSync('/var/run/secrets/kubernetes.io/serviceaccount/token', 'utf8').trim()", "const serviceAccountToken = 'test-token'")
stub("const serviceAccountCa = fs.readFileSync('/var/run/secrets/kubernetes.io/serviceaccount/ca.crt')", "const serviceAccountCa = Buffer.from('test-ca')")
// Replace k8sRequest with a test-controllable dispatcher; keep the original
// body as a renamed function so the module still parses.
stub('function k8sRequest(method, path, body) {', 'function k8sRequest(method, path, body) { return globalThis.__k8sRequest(method, path, body) }\nfunction __origK8sRequest(method, path, body) {')
// Drop the listener + background timers; keep all pure/helper functions.
s = s.replace(/server\.listen\(8080, '0\.0\.0\.0', \(\) => \{\n\s*console\.log\('opencode router listening on 0\.0\.0\.0:8080'\)\n\s*\}\)\n/, '')
s = s.replace(/\nsetInterval\(sweepStaleClearJobs, 60000\)\n/, '\n')
s = s.replace(/\nsetTimeout\(\(\) => \{\n\s*sweepLegacyDind\(\)[\s\S]*?\}, 1500\)\n/, '\n')
s += '\nexport { userDeploymentManifest, unitNetworkPolicyManifest, unitNetworkPolicyName, userTemplateVersion, namesForSlug, ensureUnitNetworkPolicy, ensureDeployment, serviceSpec, servicePortsMatch, sweepLegacyDind, fetchPlatformContext, platformContextForUser, resolveUserEnvironment, loadUserRegistry, retireClassicReleaseUnit, cleanupOrphanedReleaseObjects, maxWorkspaceGi, handleStorageExpand, handleHttpRequest, parseStorageQuantityBytes, signSession, sessionCookieName }\n'
process.env.SESSION_SECRET = process.env.SESSION_SECRET || 'test-session-secret'
const testable = path.join(path.dirname(src), 'router-testable.mjs')
fs.writeFileSync(testable, s)
const mod = await import(pathToFileURL(testable).href)

const fails = []
function check(cond, msg) { if (!cond) fails.push(msg) }
function eq(a, b, msg) { if (a !== b) fails.push(`${msg}: got ${JSON.stringify(a)}, want ${JSON.stringify(b)}`) }
function has(obj, pathStr, value, msg) {
  let cur = obj
  for (const k of pathStr.split('.')) cur = cur == null ? undefined : cur[k]
  if (cur !== value) fails.push(`${msg}: ${pathStr} = ${JSON.stringify(cur)}, want ${JSON.stringify(value)}`)
}

const platform = { identity: { uid: '10000029', gid: '1001', user: 'francesco-caliva', group: 'francesco-caliva', homedir: '/home/francesco-caliva' }, volumesMounted: true }
const platformManifest = await mod.userDeploymentManifest({ name: 'opencode-user-francesco-caliva', workspaceClaim: 'opencode-v2-ws-francesco-caliva', stateClaim: 'opencode-v2-st-francesco-caliva', slug: 'francesco-caliva', unitNs: 'project-user-francesco-caliva', ownerRefs: null, platform })
const classicManifest = await mod.userDeploymentManifest({ name: 'opencode-user-classic', workspaceClaim: 'opencode-v2-ws-classic', stateClaim: 'opencode-v2-st-classic', slug: 'classic', ownerRefs: null })

for (const [label, m, uid, gid] of [['platform', platformManifest, 10000029, 1001], ['classic', classicManifest, 1000, 1000]]) {
  const p = m.spec.template.spec
  const pod = m.spec.template
  eq(p.automountServiceAccountToken, false, `${label}: automountServiceAccountToken`)
  eq(p.serviceAccountName, 'default', `${label}: serviceAccountName`)
  eq(p.securityContext.seccompProfile.type, 'RuntimeDefault', `${label}: pod seccomp`)
  eq(p.securityContext.fsGroup, 1000, `${label}: fsGroup`)
  check(!('opencode-web-helm/docker' in (pod.metadata.annotations || {})), `${label}: no legacy docker annotation`)
  check(!p.containers.some(c => c.name === 'docker-dind'), `${label}: no DinD sidecar`)
  check(!p.containers.some(c => (c.env || []).some(e => e.name === 'DOCKER_HOST')), `${label}: no DOCKER_HOST`)
  check(!p.volumes.some(v => v.name === 'docker-data'), `${label}: no docker-data volume`)
  const web = p.containers.find(c => c.name === 'opencode-web')
  const auth = p.containers.find(c => c.name === 'opencode-auth')
  const nginx = p.containers.find(c => c.name === 'opencode-preview-proxy')
  check(!!web && !!auth && !!nginx, `${label}: expected opencode-web/auth/preview-proxy containers`)
  for (const [name, c, wantUid, wantGid] of [['opencode-web', web, uid, gid], ['opencode-auth', auth, uid, gid], ['opencode-preview-proxy', nginx, 1000, 1000]]) {
    const sc = c.securityContext || {}
    eq(sc.runAsNonRoot, true, `${label}/${name}: runAsNonRoot`)
    eq(sc.runAsUser, wantUid, `${label}/${name}: runAsUser`)
    eq(sc.runAsGroup, wantGid, `${label}/${name}: runAsGroup`)
    eq(sc.allowPrivilegeEscalation, false, `${label}/${name}: allowPrivilegeEscalation`)
    eq(sc.readOnlyRootFilesystem, true, `${label}/${name}: readOnlyRootFilesystem`)
    eq(JSON.stringify(sc.capabilities), JSON.stringify({ drop: ['ALL'] }), `${label}/${name}: capabilities`)
    eq(sc.seccompProfile?.type, 'RuntimeDefault', `${label}/${name}: seccomp`)
  }
  check(!JSON.stringify(p).includes('SYS_PTRACE'), `${label}: SYS_PTRACE removed`)
  const init = p.initContainers.find(c => c.name === 'init-opencode-storage')
  const isc = init.securityContext
  eq(isc.runAsUser, 0, `${label}: init uid`)
  eq(isc.readOnlyRootFilesystem, true, `${label}: init readOnly rootfs`)
  eq(isc.allowPrivilegeEscalation, false, `${label}: init allowPrivilegeEscalation`)
  check(isc.capabilities.drop.includes('ALL'), `${label}: init drops ALL`)
  for (const bad of ['SYS_ADMIN', 'SYS_MODULE', 'SYS_PTRACE', 'MKNOD', 'NET_ADMIN', 'DAC_READ_SEARCH', 'NET_RAW']) check(!isc.capabilities.add.includes(bad), `${label}: init must not add ${bad}`)
  for (const good of ['CHOWN', 'DAC_OVERRIDE', 'FOWNER', 'SETUID', 'SETGID']) check(isc.capabilities.add.includes(good), `${label}: init needs ${good}`)
  const ca = p.initContainers.find(c => c.name === 'build-ca-bundle')
  if (ca) {
    eq(ca.securityContext.runAsNonRoot, true, `${label}: build-ca non-root`)
    eq(ca.securityContext.runAsUser, 1000, `${label}: build-ca uid`)
    eq(ca.securityContext.readOnlyRootFilesystem, true, `${label}: build-ca RO rootfs`)
  }
  const cmd = init.command[2]
  check(cmd.includes('chmod 1777 /workspace /tmp /init/nginx-cache /init/nginx-logs /init/nginx-tmp'), `${label}: init chmods writable dirs`)
  check(cmd.includes('chown -R "$USER_INFO_UID:$USER_INFO_GID" /var/opencode/bin'), `${label}: init chowns state bin dir`)
  check(!cmd.includes('apt-get'), `${label}: init has no root apt`)
  check(!cmd.includes('useradd') && !cmd.includes('groupadd'), `${label}: init has no root useradd/groupadd`)
  check(cmd.includes('base64 -d > /var/opencode/bin/opencode-startup.sh'), `${label}: startup script written as runtime user`)
  // Decode the generated startup script and verify it is root-free / loopback-only.
  const b64 = cmd.match(/echo ([A-Za-z0-9+/=]+) \| base64 -d > \/var\/opencode\/bin\/opencode-startup\.sh/)
  check(!!b64, `${label}: startup base64 payload present`)
  if (b64) {
    const script = Buffer.from(b64[1], 'base64').toString('utf8')
    check(script.includes('start_services'), `${label}: startup script has start_services`)
    check(script.includes('-i 127.0.0.1'), `${label}: ttyd bound to loopback`)
    check(script.includes('/opt/preview/opencode_supervisor.mjs'), `${label}: startup launches supervisor`)
    for (const banned of ['apt-get', 'setpriv', 'useradd', 'groupadd', '/usr/local/bin']) check(!script.includes(banned), `${label}: startup script must not contain ${banned}`)
  }
  for (const v of ['workspace-root', 'tmp', 'nginx-cache', 'nginx-logs', 'nginx-tmp']) check(p.volumes.some(x => x.name === v), `${label}: volume ${v} present`)
  check(p.volumes.some(v => v.name === 'workspace-root' && v.emptyDir), `${label}: workspace-root emptyDir`)
  check(p.volumes.some(v => v.name === 'tmp' && v.emptyDir), `${label}: tmp emptyDir`)
  check(p.volumes.some(v => v.name === 'nginx-tmp' && v.emptyDir), `${label}: nginx-tmp emptyDir`)
  // Writable mounts: web/init/nginx-tmp on /tmp, init on /workspace and /init/nginx-*
  const initMounts = init.volumeMounts || []
  for (const mp of ['/workspace', '/tmp', '/init/nginx-cache', '/init/nginx-logs', '/init/nginx-tmp']) check(initMounts.some(x => x.mountPath === mp), `${label}: init mounts ${mp}`)
  const webMounts = web.volumeMounts || []
  for (const mp of ['/workspace', '/tmp']) check(webMounts.some(x => x.mountPath === mp), `${label}: web mounts ${mp}`)
  const nginxMounts = nginx.volumeMounts || []
  for (const mp of ['/var/cache/nginx', '/var/log/nginx', '/tmp']) check(nginxMounts.some(x => x.mountPath === mp), `${label}: nginx mounts ${mp}`)
  check((auth.volumeMounts || []).some(x => x.mountPath === '/tmp'), `${label}: auth mounts /tmp`)
  // Identity env is stamped for every unit (classic units are non-root 1000 too).
  eq(p.env ?? undefined, undefined, `${label}: unused`)
  const env = Object.fromEntries((web.env || []).map(e => [e.name, e.value]))
  eq(env.USER_INFO_UID, String(uid), `${label}: USER_INFO_UID env`)
  eq(env.USER_INFO_GID, String(gid), `${label}: USER_INFO_GID env`)
  eq(env.NODE_USE_ENV_PROXY, '1', `${label}: NODE_USE_ENV_PROXY`)
  eq(env.OPENCODE_DISABLE_SHARE, '1', `${label}: OPENCODE_DISABLE_SHARE`)
  eq(env.OPENCODE_CONFIG_PATH, '/var/opencode/home/.config/opencode/opencode.json', `${label}: OPENCODE_CONFIG_PATH`)
  eq(env.OPENCODE_UI_MODE, uiMode === 'opencode' ? 'opencode' : 'openchamber', `${label}: OPENCODE_UI_MODE`)
  eq(env.OPENCHAMBER_PORT, '3000', `${label}: OPENCHAMBER_PORT`)
  eq(env.OPENCODE_SERVER_PORT, '4096', `${label}: OPENCODE_SERVER_PORT`)
  eq(env.DATA_MANAGER_MAX_WORKSPACE_GI, '50', label + ': DATA_MANAGER_MAX_WORKSPACE_GI env')
  check(!JSON.stringify(m).includes('Bearer '), `${label}: no bearer token in manifest`)
  // Ports/probes follow ui.mode: chamber exposes OpenChamber:3000 + server:4096; opencode mode exposes 4096.
  const portNames = web.ports.map(x => x.name)
  if (uiMode === 'opencode') {
    check(portNames.includes('http') && !portNames.includes('server'), `${label}: opencode-mode ports ${JSON.stringify(portNames)}`)
    eq(web.readinessProbe.tcpSocket.port, 4096, `${label}: opencode-mode readiness port`)
  } else {
    check(portNames.includes('http') && portNames.includes('server'), `${label}: chamber-mode ports ${JSON.stringify(portNames)}`)
    eq(web.readinessProbe.tcpSocket.port, 3000, `${label}: chamber-mode readiness port`)
    eq(web.ports.find(p => p.name === 'server').containerPort, 4096, `${label}: chamber server port`)
  }
}

// Platform units mount the platform PVCs and identity; classic units do not.
check(platformManifest.spec.template.spec.volumes.some(v => v.name === 'platform-shared' && v.persistentVolumeClaim?.claimName === 'kubeflow-shared-pvc'), 'platform: shared PVC mounted by reference')
check(platformManifest.spec.template.spec.volumes.some(v => v.name === 'platform-user' && v.persistentVolumeClaim?.claimName === 'user-pvc'), 'platform: user PVC mounted by reference')
check(!classicManifest.spec.template.spec.volumes.some(v => v.name === 'platform-shared'), 'classic: no platform volumes')
check(platformManifest.metadata.namespace === 'project-user-francesco-caliva', 'platform: unit namespace')

// NetworkPolicy: router-only ingress on :8082; exact restricted egress.
const np = mod.unitNetworkPolicyManifest('francesco-caliva', 'project-user-francesco-caliva')
eq(np.spec.policyTypes.join(','), 'Ingress,Egress', 'unit NP policyTypes')
const ing = np.spec.ingress[0]
eq(ing.from.length, 1, 'unit NP ingress source count')
eq(ing.from[0].namespaceSelector.matchLabels['kubernetes.io/metadata.name'], 'opencode-web-helm', 'unit NP ingress namespace')
eq(ing.from[0].podSelector.matchLabels['opencode-role'], 'router', 'unit NP ingress pod selector')
eq(ing.ports.length, 1, 'unit NP ingress port count')
eq(ing.ports[0].port, 8082, 'unit NP ingress port')
const egressBlocks = (np.spec.egress.find(r => r.to && r.to.some(x => x.ipBlock)) || { to: [] }).to.map(x => x.ipBlock.cidr)
for (const svc of [{ns:'kube-system', port:53}, {ns:'pcai-llm', port:9200}, {ns:'searxng-mcp', port:9090}, {ns:'finance-mcp', port:8000}, {ns:'hpe-networking-mcp', port:8000}, {ns:'project-user-andrew-bydlon', port:80}]) {
  const rule = np.spec.egress.find(r => r.ports && r.ports.some(p => p.port === svc.port) && r.to?.some(x => x.namespaceSelector?.matchLabels?.['kubernetes.io/metadata.name'] === svc.ns))
  check(!!rule, `unit NP missing post-DNAT egress rule for ${svc.ns}:${svc.port}`)
}
for (const cidr of ['10.96.0.10/32', '10.96.3.47/32', '10.96.3.231/32', '10.96.0.145/32', '10.96.3.219/32', '10.96.1.24/32', '10.79.90.173/32', '10.78.90.46/32']) check(egressBlocks.includes(cidr), 'unit NP egress missing ' + cidr)
for (const bad of ['10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '0.0.0.0/0', '10.96.1.29/32', '10.96.2.111/32', '172.28.0.0/16', '172.28.1.61/32']) check(!egressBlocks.includes(bad), 'unit NP egress too broad/forbidden: ' + bad)
check(!np.spec.egress.some(r => r.to?.some(x => x.namespaceSelector?.matchLabels?.['kubernetes.io/metadata.name'] === 'k8s-mcp-ops')), 'unit NP must not allow k8s-mcp-ops')
// NP name stays a valid DNS-1123 label; long slugs stay distinct.
const longA = 'a'.repeat(50) + '-one'
const longB = 'a'.repeat(50) + '-two'
check(mod.unitNetworkPolicyName(longA).length <= 63, 'NP name too long for long slug')
check(mod.unitNetworkPolicyName(longA) !== mod.unitNetworkPolicyName(longB), 'NP names collide for long slugs')

// Service must expose only the nginx auth gate; pre-hardening 5-port Services converge.
const svc = mod.serviceSpec()
eq(svc.ports.length, 1, 'user Service port count')
eq(svc.ports[0].port, 8082, 'user Service port')
eq(svc.ports[0].targetPort, 8082, 'user Service targetPort')
const oldPorts = [
  { name: 'http', protocol: 'TCP', port: 8080, targetPort: 4096 },
  { name: 'http-preview', protocol: 'TCP', port: 8082, targetPort: 8082 },
  { name: 'ttyd', protocol: 'TCP', port: 7681, targetPort: 7681 },
  { name: 'data-manager', protocol: 'TCP', port: 7682, targetPort: 7682 },
  { name: 'term-mgr', protocol: 'TCP', port: 7683, targetPort: 7683 },
]
eq(mod.servicePortsMatch(oldPorts, svc.ports), false, 'legacy 5-port Service must be trimmed (exact port count)')
eq(mod.servicePortsMatch(svc.ports, svc.ports), true, 'desired Service ports match')

// --- k8s stub helpers ------------------------------------------------------
function setK8s(handler) {
  const calls = []
  globalThis.__k8sRequest = async (method, path, body) => {
    calls.push({ method, path, body })
    return await handler(method, path, body)
  }
  return calls
}
function httpError(status, msg = 'stub error') { const e = new Error(msg); e.statusCode = status; return e }
const RELEASE_NS = 'opencode-web-helm'
function encodedRegistry(users) {
  return { data: { users: Buffer.from(JSON.stringify(users || {}), 'utf8').toString('base64') } }
}
// Generic k8s mock for resolveUserEnvironment tests. Returns existing PVCs so
// ensurePersistentVolumeClaim takes the fast path (no cross-namespace PV
// cloning); everything else GETs null and writes echo the body.
function resolveMock(options = {}) {
  const calls = []
  const slug = options.slug || 'sso-alice'
  const platformNs = options.platformNs || 'project-user-' + slug
  const secretPath = `/api/v1/namespaces/${RELEASE_NS}/secrets/opencode-web-helm-users`
  globalThis.__k8sRequest = async (method, path, body) => {
    calls.push({ method, path, body })
    const p = path.split('?')[0]
    if (method === 'GET') {
      if (p === secretPath) {
        if (options.registryError) throw httpError(options.registryError, 'registry api down')
        return options.registryValue !== undefined ? options.registryValue : encodedRegistry(options.users || {})
      }
      if (p === `/api/v1/namespaces/${RELEASE_NS}/configmaps/opencode-anchor-${slug}`) return options.releaseAnchor || null
      if (p === `/api/v1/namespaces/${RELEASE_NS}/persistentvolumeclaims`) {
        return { items: (options.pvcs || []).map((name) => ({ metadata: { name, namespace: RELEASE_NS } })) }
      }
      if (/\/persistentvolumeclaims\/[^/]+$/.test(p) && options.existingClaims !== false) {
        return { metadata: { name: p.split('/').pop() }, spec: { volumeName: 'pv-stub' }, status: { phase: 'Bound' } }
      }
      if (p === `/apis/apps/v1/namespaces/${RELEASE_NS}/deployments/opencode-user-${slug}`) return options.classicDeployment || null
      if (p === `/apis/apps/v1/namespaces/${platformNs}/deployments/opencode-user-${slug}`) return options.platformDeployment || null
      if (p === `/api/v1/namespaces/${platformNs}/configmaps/project-info`) {
        if (options.platformContextError) throw httpError(options.platformContextError, 'platform api down')
        return options.platformInfo ? { data: options.platformInfo } : null
      }
      return null
    }
    return body || {}
  }
  return { calls, slug, platformNs }
}

// 1) Fail closed: NetworkPolicy POST failure aborts provisioning; no Deployment is created.
{
  const calls = setK8s(async (method, path) => {
    if (method === 'GET' && path.includes('/networkpolicies/')) return null
    if (method === 'POST' && path.includes('/networkpolicies')) throw httpError(500, 'np boom')
    if (method === 'GET' && path.includes('/deployments/')) return null
    return null
  })
  let threw = false
  try { await mod.ensureDeployment('opencode-user-fail', 'ws', 'st', 'fail', { unitNs: 'ns-x' }) } catch (e) { threw = e.message.includes('np boom') }
  check(threw, 'ensureDeployment must throw when NetworkPolicy cannot be ensured')
  check(!calls.some(c => c.method === 'POST' && c.path.includes('/deployments')), 'no Deployment POST after NetworkPolicy failure')
}

// 2) NP is created BEFORE the Deployment; success path.
{
  const order = []
  setK8s(async (method, path, body) => {
    order.push(`${method} ${path}`)
    if (method === 'GET' && path.includes('/networkpolicies/')) return null
    if (method === 'POST' && path.endsWith('/networkpolicies')) { order.push('NP-CREATED'); return body }
    if (method === 'GET' && path.includes('/deployments/')) return null
    if (method === 'POST' && path.endsWith('/deployments')) { order.push('DEPLOYMENT-CREATED'); return body }
    return null
  })
  await mod.ensureDeployment('opencode-user-ok', 'ws', 'st', 'ok', { unitNs: 'ns-ok' })
  const npIdx = order.indexOf('NP-CREATED')
  const depIdx = order.indexOf('DEPLOYMENT-CREATED')
  check(npIdx >= 0 && depIdx >= 0, 'ensureDeployment success path must create NP and Deployment')
  check(npIdx < depIdx, `NetworkPolicy must be created before Deployment (order: ${order.join(' | ')})`)
}

// 3) Startup sweep: delete legacy brokers, strip legacy in-pod DinD fields,
//    prefer the platform unit when a duplicate classic unit exists, ensure unit NPs.
{
  const releaseNs = 'opencode-web-helm'
  const brokers = {
    deployments: [
      { metadata: { name: 'opencode-dind-francesco-caliva', namespace: releaseNs, labels: { 'opencode-dind-broker': 'true', 'opencode-user-managed': 'true' } } },
      { metadata: { name: 'opencode-dind-early-unlabeled', namespace: releaseNs, labels: { 'opencode-user-managed': 'true' } } },
    ],
    services: [
      { metadata: { name: 'opencode-dind-francesco-caliva-svc', namespace: releaseNs, labels: { 'opencode-dind-broker': 'true', 'opencode-user-managed': 'true' } } },
    ],
    networkpolicies: [
      { metadata: { name: 'opencode-dind-francesco-caliva-netpol', namespace: releaseNs, labels: { 'opencode-dind-broker': 'true', 'opencode-user-managed': 'true' } } },
    ],
  }
  const platformDep = {
    metadata: { name: 'opencode-user-francesco-caliva', namespace: 'project-user-francesco-caliva', labels: { 'opencode-user-slug': 'francesco-caliva', 'opencode-user-managed': 'true' } },
    spec: { template: { metadata: { annotations: {} }, spec: { containers: [{ name: 'opencode-web', env: [] }], volumes: [] } } },
  }
  const classicDup = {
    metadata: { name: 'opencode-user-francesco-caliva', namespace: releaseNs, labels: { 'opencode-user-slug': 'francesco-caliva', 'opencode-user-managed': 'true' } },
    spec: { template: { metadata: { annotations: { 'opencode-web-helm/docker': 'tcp://opencode-dind-francesco-caliva-svc:2375' } }, spec: {
      containers: [
        { name: 'opencode-web', env: [{ name: 'HOME', value: '/var/opencode/home' }, { name: 'DOCKER_HOST', value: 'tcp://opencode-dind-francesco-caliva-svc:2375' }] },
        { name: 'docker-dind', image: 'docker:28-dind', privileged: true },
      ],
      volumes: [{ name: 'state' }, { name: 'docker-data', emptyDir: {} }] } } },
  }
  const legacyUnit = {
    metadata: { name: 'opencode-user-legacy', namespace: releaseNs, labels: { 'opencode-user-slug': 'legacy', 'opencode-user-managed': 'true' } },
    spec: { template: { metadata: { annotations: { 'opencode-web-helm/docker': 'tcp://127.0.0.1:2375' } }, spec: {
      containers: [
        { name: 'opencode-web', env: [{ name: 'DOCKER_HOST', value: 'tcp://127.0.0.1:2375' }, { name: 'HOME', value: '/var/opencode/home' }] },
        { name: 'docker-dind', image: 'docker:28-dind', privileged: true },
      ],
      volumes: [{ name: 'state' }, { name: 'docker-data', emptyDir: {} }] } } },
  }
  const allDeps = [platformDep, classicDup, legacyUnit, ...brokers.deployments]
  const calls = setK8s(async (method, path, body) => {
    if (method === 'GET') {
      const [p, q] = path.split('?')
      const sel = q && q.includes('labelSelector=') ? decodeURIComponent(q.split('labelSelector=')[1]) : ''
      if (p === '/apis/apps/v1/deployments') return { items: allDeps.filter(d => !sel || sel.split(',').every(kv => { const [k, v] = kv.split('='); return d.metadata.labels?.[k] === v })) }
      if (p === `/apis/apps/v1/namespaces/${releaseNs}/deployments`) return { items: allDeps.filter(d => d.metadata.namespace === releaseNs && (!sel || sel.split(',').every(kv => { const [k, v] = kv.split('='); return d.metadata.labels?.[k] === v }))) }
      if (p === `/apis/apps/v1/namespaces/${releaseNs}/services`) return { items: brokers.services }
      if (p === `/apis/networking.k8s.io/v1/namespaces/${releaseNs}/networkpolicies`) return { items: brokers.networkpolicies }
      if (p === '/api/v1/namespaces/' + releaseNs + '/services') return { items: brokers.services }
      if (p === '/apis/networking.k8s.io/v1/namespaces/' + releaseNs + '/networkpolicies') return { items: brokers.networkpolicies }
      if (p.includes('/networkpolicies/')) return null
      return null
    }
    return body || {}
  })
  await mod.sweepLegacyDind()
  const del = calls.filter(c => c.method === 'DELETE').map(c => c.path.split('?')[0])
  check(del.some(p => p.endsWith('/deployments/opencode-dind-francesco-caliva')), 'sweep must delete labeled legacy broker deployment')
  check(del.some(p => p.endsWith('/deployments/opencode-dind-early-unlabeled')), 'sweep must delete early unlabeled opencode-dind-* broker deployment')
  check(del.some(p => p.endsWith('/services/opencode-dind-francesco-caliva-svc')), 'sweep must delete legacy broker service')
  check(del.some(p => p.endsWith('/networkpolicies/opencode-dind-francesco-caliva-netpol')), 'sweep must delete legacy broker NetworkPolicy')
  // Dedup: release-ns duplicate retired, platform unit kept; PVCs never deleted.
  check(del.some(p => p === `/apis/apps/v1/namespaces/${releaseNs}/deployments/opencode-user-francesco-caliva`), 'sweep must retire the duplicate classic unit')
  check(del.some(p => p === `/api/v1/namespaces/${releaseNs}/services/opencode-user-francesco-caliva-svc`), 'sweep must retire the duplicate classic Service')
  check(del.some(p => p === `/apis/networking.k8s.io/v1/namespaces/${releaseNs}/networkpolicies/opencode-np-francesco-caliva`), 'sweep must retire the duplicate classic NetworkPolicy')
  check(del.some(p => p === `/apis/coordination.k8s.io/v1/namespaces/${releaseNs}/leases/opencode-user-francesco-caliva`), 'sweep must retire the duplicate classic Lease')
  check(!del.some(p => p.includes('project-user-francesco-caliva')), 'sweep must keep the platform unit')
  check(!del.some(p => p.includes('/persistentvolumeclaims')), 'sweep must never delete PVCs')
  // Legacy in-pod DinD fields stripped from the surviving unit.
  const strip = calls.find(c => c.method === 'PATCH' && c.path.endsWith('/deployments/opencode-user-legacy'))
  check(!!strip, 'sweep must PATCH legacy in-pod DinD unit')
  if (strip) {
    const spec = strip.body.spec.template.spec
    check(!spec.containers.some(c => c.name === 'docker-dind'), 'strip: docker-dind container removed')
    check(!spec.containers.some(c => (c.env || []).some(e => e.name === 'DOCKER_HOST')), 'strip: DOCKER_HOST env removed')
    check(!spec.volumes.some(v => v.name === 'docker-data'), 'strip: docker-data volume removed')
    eq(strip.body.spec.template.metadata.annotations['opencode-web-helm/docker'], null, 'strip: docker annotation cleared')
  }
  // Per-unit NetworkPolicies ensured for surviving units.
  check(calls.some(c => c.method === 'POST' && c.path.endsWith('/networkpolicies') && c.body?.metadata?.name === 'opencode-np-legacy'), 'sweep must ensure unit NP for legacy unit')
  check(calls.some(c => c.method === 'POST' && c.path.endsWith('/networkpolicies') && c.body?.metadata?.name === 'opencode-np-francesco-caliva'), 'sweep must ensure unit NP for platform unit')
}

// 4) Platform context resolution fails closed on API/RBAC errors (404 = absent only).
{
  // project-info 500 -> throw
  setK8s(async (method, path) => { throw httpError(500, 'api down') })
  let threw = false
  try { await mod.fetchPlatformContext('fail-user-1') } catch (e) { threw = e.statusCode === 500 }
  check(threw, 'fetchPlatformContext must throw on API 500 (not fall back to classic)')
  // project-info 404 -> no platform namespace (null)
  setK8s(async (method, path) => { if (method === 'GET' && path.endsWith('/configmaps/project-info')) throw httpError(404, 'not found'); return null })
  eq(await mod.fetchPlatformContext('missing-user-1'), null, 'fetchPlatformContext: project-info 404 -> null')
  // project-info OK, PVC 500 -> throw (not "volumes not mounted")
  setK8s(async (method, path) => {
    if (method === 'GET' && path.endsWith('/configmaps/project-info')) return { data: { uid: '10000029', gid: '1001', user: 'pvc-fail-user', group: 'pvc-fail-user', homedir: '/home/pvc-fail-user' } }
    if (method === 'GET' && path.includes('/persistentvolumeclaims/')) throw httpError(500, 'pvc api down')
    return null
  })
  threw = false
  try { await mod.fetchPlatformContext('pvc-fail-user') } catch (e) { threw = e.statusCode === 500 }
  check(threw, 'fetchPlatformContext must throw on PVC API 500 (not treat as unbound)')
  // project-info OK, PVCs 404 -> volumesMounted false (valid platform context)
  setK8s(async (method, path) => {
    if (method === 'GET' && path.endsWith('/configmaps/project-info')) return { data: { uid: '10000030', gid: '1002', user: 'pvc-404-user', group: 'pvc-404-user', homedir: '/home/pvc-404-user' } }
    if (method === 'GET' && path.includes('/persistentvolumeclaims/')) throw httpError(404, 'not found')
    return null
  })
  const ctx = await mod.fetchPlatformContext('pvc-404-user')
  check(ctx && ctx.volumesMounted === false, 'fetchPlatformContext: PVC 404 -> volumesMounted false')
  // platformContextForUser must propagate errors instead of returning null.
  setK8s(async (method, path) => {
    if (method === 'GET' && path.endsWith('/configmaps/project-info')) throw httpError(403, 'rbac denied')
    return null
  })
  threw = false
  try { await mod.platformContextForUser('rbac-user-1') } catch (e) { threw = e.statusCode === 403 }
  check(threw, 'platformContextForUser must fail closed on 403 (no silent classic fallback)')
}

// 5) Registry fail-closed: API errors and corrupt registries reject with 5xx
//    and NEVER create a classic release-namespace unit.
{
  // 5xx API failure
  let m = resolveMock({ slug: 'sso-reg-error', registryError: 500 })
  let err = null
  try { await mod.resolveUserEnvironment('sso-reg-error') } catch (e) { err = e }
  check(!!err && err.statusCode >= 500 && err.statusCode < 600, 'registry API 500 -> resolve must reject with 5xx')
  check(!m.calls.some(c => c.method === 'POST' && c.path.includes('/deployments')), 'registry API 500 must not create a classic deployment')
  // non-5xx API failure (e.g. RBAC 403 on the Secret) is still a 5xx server failure
  m = resolveMock({ slug: 'sso-reg-403', registryError: 403 })
  err = null
  try { await mod.resolveUserEnvironment('sso-reg-403') } catch (e) { err = e }
  check(!!err && err.statusCode >= 500 && err.statusCode < 600, 'registry API 403 -> resolve must reject with 5xx')
  check(!m.calls.some(c => c.method === 'POST' && c.path.includes('/deployments')), 'registry API 403 must not create a classic deployment')
  // corrupt JSON
  m = resolveMock({ slug: 'sso-reg-corrupt', registryValue: { data: { users: Buffer.from('{not-json', 'utf8').toString('base64') } } })
  err = null
  try { await mod.resolveUserEnvironment('sso-reg-corrupt') } catch (e) { err = e }
  check(!!err && err.statusCode >= 500 && err.statusCode < 600, 'corrupt registry JSON -> resolve must reject with 5xx')
  check(!m.calls.some(c => c.method === 'POST' && c.path.includes('/deployments')), 'corrupt registry must not create a classic deployment')
  // corrupt shape (non-object JSON)
  m = resolveMock({ slug: 'sso-reg-shape', registryValue: { data: { users: Buffer.from('[1,2,3]', 'utf8').toString('base64') } } })
  let loadThrew = false
  try { await mod.loadUserRegistry() } catch (e) { loadThrew = e.statusCode === 503 }
  check(loadThrew, 'loadUserRegistry must throw 503 for a non-object registry')
  err = null
  try { await mod.resolveUserEnvironment('sso-reg-shape') } catch (e) { err = e }
  check(!!err && err.statusCode >= 500, 'non-object registry -> resolve must reject with 5xx')
  // missing Secret (404/null) is still an empty registry
  m = resolveMock({ slug: 'missing-reg', registryValue: null })
  const emptyRegistry = await mod.loadUserRegistry()
  eq(JSON.stringify(emptyRegistry), '{}', 'loadUserRegistry: missing secret -> {}')
}

// 6) Local (non-SSO) user stays classic even when platform integration is on.
{
  const { calls } = resolveMock({
    slug: 'local-user',
    users: { 'local-user': { salt: 'aa', hash: 'bb', createdAt: '2026-01-01T00:00' } },
  })
  const env = await mod.resolveUserEnvironment('local-user')
  eq(env.names.namespace, RELEASE_NS, 'local user stays in the release namespace')
  check(calls.some(c => c.method === 'POST' && c.path === `/apis/apps/v1/namespaces/${RELEASE_NS}/deployments`), 'local user provisions a classic deployment')
  check(!calls.some(c => c.path.includes('project-user-')), 'local user must not probe/adopt a platform namespace')
}

// 7) SSO user with a platform context provisions inside the project namespace.
{
  const slug = 'sso-platform'
  const platformNs = 'project-user-' + slug
  const { calls } = resolveMock({
    slug,
    users: { [slug]: { sso: true, slug } },
    platformInfo: { uid: '10000029', gid: '1001', user: slug, group: slug, homedir: `/home/${slug}` },
  })
  const env = await mod.resolveUserEnvironment(slug)
  eq(env.names.namespace, platformNs, 'SSO + platform context provisions in the platform namespace')
  check(calls.some(c => c.method === 'POST' && c.path === `/apis/apps/v1/namespaces/${platformNs}/deployments`), 'SSO + platform creates the platform deployment')
  check(!calls.some(c => c.method === 'POST' && c.path === `/apis/apps/v1/namespaces/${RELEASE_NS}/deployments`), 'SSO + platform must not create a classic deployment')
  check(!calls.some(c => c.method === 'POST' && c.path === `/api/v1/namespaces/${RELEASE_NS}/services`), 'SSO + platform must not create a classic Service')
}

// 8) On-resolve auto-heal: SSO user with BOTH a classic release-ns unit and a
//    platform unit routes to the platform unit and retires the classic
//    compute/service/NP/lease (PVCs kept, never deleted).
{
  const slug = 'sso-heal'
  const platformNs = 'project-user-' + slug
  const workspaceClaim = `opencode-v2-ws-${slug}`
  const stateClaim = `opencode-v2-st-${slug}`
  const classicDeployment = {
    metadata: { name: `opencode-user-${slug}`, namespace: RELEASE_NS, labels: { 'opencode-user-slug': slug, 'opencode-user-managed': 'true' } },
    spec: { template: { metadata: { annotations: {} }, spec: {
      containers: [{ name: 'opencode-web', env: [] }],
      volumes: [
        { name: 'personal-workspace', persistentVolumeClaim: { claimName: workspaceClaim } },
        { name: 'state', persistentVolumeClaim: { claimName: stateClaim } },
      ],
    } } },
  }
  const platformDeployment = {
    metadata: { name: `opencode-user-${slug}`, namespace: platformNs, labels: { 'opencode-user-slug': slug, 'opencode-user-managed': 'true' } },
    spec: { template: { metadata: { annotations: {} }, spec: { containers: [{ name: 'opencode-web', env: [] }], volumes: [] } } },
  }
  const { calls } = resolveMock({
    slug,
    users: { [slug]: { sso: true, slug } },
    classicDeployment,
    platformDeployment,
    platformInfo: { uid: '10000029', gid: '1001', user: slug, group: slug, homedir: `/home/${slug}` },
    pvcs: [workspaceClaim, stateClaim, 'opencode-v2-ws-someone-else'],
  })
  const env = await mod.resolveUserEnvironment(slug)
  eq(env.names.namespace, platformNs, 'classic+platform on-resolve routes to the platform namespace')
  const del = calls.filter(c => c.method === 'DELETE').map(c => c.path.split('?')[0])
  check(del.includes(`/apis/apps/v1/namespaces/${RELEASE_NS}/deployments/opencode-user-${slug}`), 'on-resolve heal must retire the classic deployment')
  check(del.includes(`/api/v1/namespaces/${RELEASE_NS}/services/opencode-user-${slug}-svc`), 'on-resolve heal must retire the classic Service')
  check(del.includes(`/apis/networking.k8s.io/v1/namespaces/${RELEASE_NS}/networkpolicies/opencode-np-${slug}`), 'on-resolve heal must retire the classic NetworkPolicy')
  check(del.includes(`/apis/coordination.k8s.io/v1/namespaces/${RELEASE_NS}/leases/opencode-user-${slug}`), 'on-resolve heal must retire the classic Lease')
  check(!del.some(p => p.includes('/persistentvolumeclaims')), 'on-resolve heal must never delete PVCs')
  check(!del.some(p => p.includes('someone-else')), 'on-resolve heal must not touch other users')
  check(!calls.some(c => c.method === 'POST' && c.path === `/apis/apps/v1/namespaces/${RELEASE_NS}/deployments`), 'on-resolve heal must not recreate the classic deployment')
  check(calls.some(c => c.method === 'GET' && c.path === `/api/v1/namespaces/${RELEASE_NS}/persistentvolumeclaims`), 'on-resolve heal must scan release-ns PVCs to log leftovers')
}

// 7b) SSO user with NO platform context (project-info 404) still falls back
//     to a classic release-namespace unit.
{
  const slug = 'sso-noplat'
  const { calls } = resolveMock({ slug, users: { [slug]: { sso: true, slug } } })
  const env = await mod.resolveUserEnvironment(slug)
  eq(env.names.namespace, RELEASE_NS, 'SSO with no platform context stays classic')
  check(calls.some(c => c.method === 'POST' && c.path === `/apis/apps/v1/namespaces/${RELEASE_NS}/deployments`), 'SSO with no platform context provisions a classic deployment')
  check(!calls.some(c => c.method === 'POST' && c.path.includes('project-user-')), 'SSO with no platform context must not create platform resources')
}

// 8b) Classic+platform decision: if platform context lookup errors, fail
//     closed with 5xx and do not touch the classic unit (never land on classic).
{
  const slug = 'sso-heal-err'
  const classicDeployment = {
    metadata: { name: `opencode-user-${slug}`, namespace: RELEASE_NS, labels: { 'opencode-user-slug': slug, 'opencode-user-managed': 'true' } },
    spec: { template: { metadata: { annotations: {} }, spec: { containers: [{ name: 'opencode-web', env: [] }], volumes: [] } } },
  }
  const { calls } = resolveMock({
    slug,
    users: { [slug]: { sso: true, slug } },
    classicDeployment,
    platformContextError: 500,
  })
  let err = null
  try { await mod.resolveUserEnvironment(slug) } catch (e) { err = e }
  check(!!err && err.statusCode >= 500 && err.statusCode < 600, 'classic+platform context error must fail closed with 5xx')
  check(!calls.some(c => c.method === 'DELETE'), 'classic+platform context error must not delete the classic unit')
  check(!calls.some(c => (c.method === 'POST' || c.method === 'PATCH') && c.path.includes('/deployments')), 'classic+platform context error must not create/patch compute')
}

// 8c) Sticky classic: an SSO user with a classic unit and a platform project
//     that has NO platform unit stays on the classic unit (not moved/reset).
{
  const slug = 'sso-sticky'
  const classicDeployment = {
    metadata: { name: `opencode-user-${slug}`, namespace: RELEASE_NS, labels: { 'opencode-user-slug': slug, 'opencode-user-managed': 'true' } },
    spec: { template: { metadata: { annotations: {} }, spec: {
      containers: [{ name: 'opencode-web', env: [] }],
      volumes: [
        { name: 'personal-workspace', persistentVolumeClaim: { claimName: `opencode-v2-ws-${slug}` } },
        { name: 'state', persistentVolumeClaim: { claimName: `opencode-v2-st-${slug}` } },
      ],
    } } },
  }
  const { calls } = resolveMock({
    slug,
    users: { [slug]: { sso: true, slug } },
    classicDeployment,
    platformInfo: { uid: '10000029', gid: '1001', user: slug, group: slug, homedir: `/home/${slug}` },
  })
  const env = await mod.resolveUserEnvironment(slug)
  eq(env.names.namespace, RELEASE_NS, 'sticky classic SSO user without a platform unit stays classic')
  const del = calls.filter(c => c.method === 'DELETE').map(c => c.path.split('?')[0])
  check(!del.some(p => p.includes(`opencode-user-${slug}`)), 'sticky classic user must not be retired')
  check(!calls.some(c => c.method === 'POST' && c.path.includes('project-user-')), 'sticky classic user must not create platform resources')
  check(!calls.some(c => c.method === 'POST' && c.path === `/apis/apps/v1/namespaces/${RELEASE_NS}/deployments`), 'sticky classic user must reconcile the existing classic deployment, not create a duplicate')
}

// 9) Startup orphan sweep: slug has a platform unit and NO classic deployment.
//    Orphaned release-ns Service/NP/Lease/owned anchor are deleted; PVCs are
//    logged and never deleted; another user's/mismatched anchor is untouched.
{
  const releaseNs = RELEASE_NS
  const slug = 'sso-orphan'
  const guardSlug = 'sso-orphan-guard'
  const platformNs = 'project-user-' + slug
  const platformDep = {
    metadata: { name: `opencode-user-${slug}`, namespace: platformNs, labels: { 'opencode-user-slug': slug, 'opencode-user-managed': 'true' } },
    spec: { template: { metadata: { annotations: {} }, spec: { containers: [{ name: 'opencode-web', env: [] }], volumes: [] } } },
  }
  const guardDep = {
    metadata: { name: `opencode-user-${guardSlug}`, namespace: 'project-user-' + guardSlug, labels: { 'opencode-user-slug': guardSlug, 'opencode-user-managed': 'true' } },
    spec: { template: { metadata: { annotations: {} }, spec: { containers: [{ name: 'opencode-web', env: [] }], volumes: [] } } },
  }
  // A local classic unit has NO platform unit, so the orphan sweep must leave
  // its release-namespace compute/Service/NP/lease alone.
  const bystanderDep = {
    metadata: { name: 'opencode-user-local-bystander', namespace: releaseNs, labels: { 'opencode-user-slug': 'local-bystander', 'opencode-user-managed': 'true' } },
    spec: { template: { metadata: { annotations: {} }, spec: { containers: [{ name: 'opencode-web', env: [] }], volumes: [] } } },
  }
  const calls = setK8s(async (method, path, body) => {
    const p = path.split('?')[0]
    if (method === 'GET') {
      if (p === '/apis/apps/v1/deployments') return { items: [platformDep, guardDep, bystanderDep] }
      if (p === `/apis/apps/v1/namespaces/${releaseNs}/deployments`) return path.includes('labelSelector=') ? { items: [] } : { items: [bystanderDep] }
      if (p === `/api/v1/namespaces/${releaseNs}/services` || p === `/apis/networking.k8s.io/v1/namespaces/${releaseNs}/networkpolicies`) return { items: [] }
      if (p === `/api/v1/namespaces/${releaseNs}/persistentvolumeclaims`) {
        return { items: [
          { metadata: { name: `opencode-v2-ws-${slug}`, namespace: releaseNs } },
          { metadata: { name: `opencode-v2-st-${slug}`, namespace: releaseNs } },
          { metadata: { name: `opencode-v2-ws-${guardSlug}`, namespace: releaseNs } },
          { metadata: { name: 'opencode-v2-ws-someone-else', namespace: releaseNs } },
        ] }
      }
      if (p === `/api/v1/namespaces/${releaseNs}/configmaps/opencode-anchor-${slug}`) {
        return { metadata: { name: `opencode-anchor-${slug}`, namespace: releaseNs, labels: { 'opencode-user-slug': slug, 'opencode-user-managed': 'true' } } }
      }
      if (p === `/api/v1/namespaces/${releaseNs}/configmaps/opencode-anchor-${guardSlug}`) {
        return { metadata: { name: `opencode-anchor-${guardSlug}`, namespace: releaseNs, labels: { 'opencode-user-slug': 'someone-else', 'opencode-user-managed': 'true' } } }
      }
      return null
    }
    return body || {}
  })
  await mod.sweepLegacyDind()
  const del = calls.filter(c => c.method === 'DELETE').map(c => c.path.split('?')[0])
  check(del.includes(`/api/v1/namespaces/${releaseNs}/services/opencode-user-${slug}-svc`), 'orphan sweep must delete the orphaned release-ns Service')
  check(del.includes(`/apis/networking.k8s.io/v1/namespaces/${releaseNs}/networkpolicies/opencode-np-${slug}`), 'orphan sweep must delete the orphaned release-ns NetworkPolicy')
  check(del.includes(`/apis/coordination.k8s.io/v1/namespaces/${releaseNs}/leases/opencode-user-${slug}`), 'orphan sweep must delete the orphaned release-ns Lease')
  check(del.includes(`/api/v1/namespaces/${releaseNs}/configmaps/opencode-anchor-${slug}`), 'orphan sweep must delete the owned release-ns anchor ConfigMap')
  check(!del.some(p => p.includes(`/configmaps/opencode-anchor-${guardSlug}`)), 'orphan sweep must not delete an anchor whose labels belong to another user')
  check(!del.some(p => p.includes('opencode-user-local-bystander')), 'orphan sweep must not touch a local classic user with no platform unit')
  check(!del.some(p => p.includes('/persistentvolumeclaims')), 'orphan sweep must never delete PVCs (logged for manual cleanup)')
  check(!del.some(p => p.includes('/deployments/')), 'orphan sweep with no classic deployment must not delete any Deployment')
  check(!del.some(p => p.includes('project-user-')), 'orphan sweep must never delete platform-namespace objects')
  check(!del.some(p => p.includes('someone-else')), 'orphan sweep must not touch unrelated users objects')
}


// --- Storage self-service expansion endpoint ------------------------------
// The Data Manager runs inside the user's unit with no K8s API access, so the
// router intercepts POST /data-manager/api/storage/expand before the session
// passthrough and PATCHes the signed-in user's own personal-workspace PVC.
{
  const EXPECTED_MAX = 50
  check(mod.maxWorkspaceGi === EXPECTED_MAX, 'maxWorkspaceGi must come from storage.maxWorkspaceGi (50)')
  check(mod.userTemplateVersion.endsWith('-r63'), 'userTemplateVersion must carry RUNTIME_REV 63')
  eq(mod.sessionCookieName, 'oc_sess', 'session cookie name')

  function makeReq(options = {}) {
    const req = new EventEmitter()
    req.headers = options.cookie ? { cookie: options.cookie } : {}
    req.method = options.method || 'POST'
    req.url = options.url || '/data-manager/api/storage/expand'
    const payload = options.rawBody !== undefined
      ? options.rawBody
      : (options.body !== undefined ? JSON.stringify(options.body) : '')
    process.nextTick(() => {
      if (payload) req.emit('data', Buffer.from(payload))
      req.emit('end')
    })
    return req
  }
  function makeRes() {
    return {
      statusCode: null,
      headers: null,
      body: '',
      writeHead(code, headers) { this.statusCode = code; this.headers = headers || {} },
      end(chunk) { if (chunk !== undefined) this.body += String(chunk) },
      json() { try { return JSON.parse(this.body || '{}') } catch { return null } },
    }
  }
  function authCookie(userId) {
    return mod.sessionCookieName + '=' + mod.signSession(userId)
  }
  async function callExpand(options = {}) {
    const res = makeRes()
    await mod.handleHttpRequest(makeReq(options), res)
    return res
  }

  // k8s stub for a classic local user whose unit already exists. The caller's
  // Deployment volume is the authority for the claim name (fallback:
  // names.workspaceClaim); the PVC GET returns the current storage request.
  function storageMock(options = {}) {
    const slug = options.slug || 'alice'
    const platformNs = 'project-user-' + slug
    const deploymentNs = options.platform ? platformNs : RELEASE_NS
    const depName = 'opencode-user-' + slug
    const defaultClaim = 'opencode-v2-ws-' + slug
    const stateClaim = 'opencode-v2-st-' + slug
    const claim = options.claim === undefined ? defaultClaim : options.claim
    const deployment = options.deployment !== undefined ? options.deployment : {
      metadata: { name: depName, namespace: deploymentNs, labels: { 'opencode-user-slug': slug, 'opencode-user-managed': 'true' } },
      spec: { template: { metadata: { annotations: {} }, spec: {
        containers: [{ name: 'opencode-web', env: [] }],
        volumes: [
          { name: 'personal-workspace', persistentVolumeClaim: { claimName: claim } },
          { name: 'state', persistentVolumeClaim: { claimName: stateClaim } },
        ],
      } } },
    }
    const registryPath = '/api/v1/namespaces/' + RELEASE_NS + '/secrets/opencode-web-helm-users'
    const calls = []
    globalThis.__k8sRequest = async (method, path, body) => {
      calls.push({ method, path, body })
      const p = path.split('?')[0]
      if (method === 'GET') {
        if (p === registryPath) {
          if (options.resolveError) throw httpError(options.resolveError, 'registry api down (internal)')
          return encodedRegistry(options.users || (options.platform ? { [slug]: { sso: true, slug } } : { [slug]: { salt: 'aa', hash: 'bb' } }))
        }
        if (options.platform && p === '/api/v1/namespaces/' + platformNs + '/configmaps/project-info') {
          return { data: { uid: '10000029', gid: '1001', user: slug, group: slug, homedir: '/home/' + slug } }
        }
        if (p === '/apis/apps/v1/namespaces/' + deploymentNs + '/deployments/' + depName) return deployment
        if (/\/persistentvolumeclaims\/[^/]+$/.test(p)) {
          if (options.pvcMissing) return null
          if (options.pvcGetError) throw httpError(options.pvcGetError, 'pvc get boom (internal)')
          const name = p.split('/').pop()
          const storage = (name === claim || name === defaultClaim)
            ? (options.pvcStorage !== undefined ? options.pvcStorage : '5Gi')
            : '20Gi'
          return { metadata: { name, namespace: RELEASE_NS }, spec: { volumeName: 'pv-stub', resources: { requests: { storage } } }, status: { phase: 'Bound' } }
        }
        if (/\/services\/[^/]+$/.test(p)) {
          return { metadata: { name: p.split('/').pop() }, spec: { selector: { 'opencode-user-slug': slug }, ports: [{ name: 'http-preview', protocol: 'TCP', port: 8082, targetPort: 8082 }] } }
        }
        if (/\/leases\/[^/]+$/.test(p)) return { metadata: { name: p.split('/').pop() }, spec: {} }
        return null
      }
      if (method === 'PATCH' && /\/persistentvolumeclaims\//.test(p)) {
        if (options.patchError) {
          const err = httpError(options.patchError, options.patchErrorMessage || 'patch boom (internal)')
          if (options.patchErrorPayload) err.payload = options.patchErrorPayload
          throw err
        }
        return body || {}
      }
      return body || {}
    }
    return { calls, slug, depName, claim, defaultClaim, stateClaim, deployment }
  }
  function pvcPatches(calls) {
    return calls.filter((c) => c.method === 'PATCH' && c.path.includes('/persistentvolumeclaims/'))
  }

  // a) auth + exact-path interception: no session -> 401 JSON, no K8s call, no
  //    login page; wrong method on the exact path -> 405 JSON with Allow: POST.
  {
    let k8sCalled = false
    globalThis.__k8sRequest = async () => { k8sCalled = true; throw new Error('k8s must not be called for an unauthenticated expand') }
    const res = await callExpand({ body: { sizeGi: 6 } })
    eq(res.statusCode, 401, 'storage expand: unauthenticated -> 401')
    eq(res.json() && res.json().error, 'authentication required', 'storage expand: 401 error text')
    check(!k8sCalled, 'storage expand: unauthenticated request must not reach the K8s API')
    const getRes = await callExpand({ method: 'GET' })
    eq(getRes.statusCode, 405, 'storage expand: GET on the exact path -> 405')
    eq(getRes.json() && getRes.json().error, 'method not allowed', 'storage expand: 405 error text')
    eq(String((getRes.headers && (getRes.headers.allow || getRes.headers.Allow)) || ''), 'POST', 'storage expand: 405 advertises Allow: POST')
    check(!k8sCalled, 'storage expand: non-POST request must not reach the K8s API')
  }

  // b) validation happens before provisioning/K8s: invalid body/JSON, non-integer
  //    or non-positive sizeGi, and > max are all 400 with no K8s API call.
  {
    const cookie = authCookie('alice')
    let k8sCalled = false
    globalThis.__k8sRequest = async () => { k8sCalled = true; throw new Error('k8s must not be called for an invalid expand') }
    const invalidBodies = [
      [{}, 'sizeGi must be a whole number of GiB'],
      [{ sizeGi: 0 }, 'sizeGi must be a whole number of GiB'],
      [{ sizeGi: -3 }, 'sizeGi must be a whole number of GiB'],
      [{ sizeGi: 2.5 }, 'sizeGi must be a whole number of GiB'],
      [{ sizeGi: '6' }, 'sizeGi must be a whole number of GiB'],
      [{ sizeGi: null }, 'sizeGi must be a whole number of GiB'],
      [{ sizeGi: true }, 'sizeGi must be a whole number of GiB'],
      [[6], 'sizeGi must be a whole number of GiB'],
    ]
    for (const [body, wantError] of invalidBodies) {
      const res = await callExpand({ cookie, body })
      eq(res.statusCode, 400, 'storage expand: invalid body ' + JSON.stringify(body) + ' -> 400')
      eq(res.json() && res.json().error, wantError, 'storage expand: invalid body error text')
    }
    const badJson = await callExpand({ cookie, rawBody: '{not-json' })
    eq(badJson.statusCode, 400, 'storage expand: malformed JSON -> 400')
    eq(badJson.json() && badJson.json().error, 'invalid JSON body', 'storage expand: malformed JSON error text')
    const hugeBody = await callExpand({ cookie, rawBody: 'x'.repeat(4096) })
    eq(hugeBody.statusCode, 413, 'storage expand: oversized body -> 413')
    eq(hugeBody.json() && hugeBody.json().error, 'request body too large', 'storage expand: oversized body error text')
    const overMax = await callExpand({ cookie, body: { sizeGi: EXPECTED_MAX + 1 } })
    eq(overMax.statusCode, 400, 'storage expand: sizeGi above cap -> 400')
    eq(overMax.json() && overMax.json().error, 'sizeGi exceeds the maximum of ' + EXPECTED_MAX + ' GiB', 'storage expand: over-cap error text')
    const wayOver = await callExpand({ cookie, body: { sizeGi: 100000 } })
    eq(wayOver.statusCode, 400, 'storage expand: huge sizeGi -> 400')
    // Extreme / hostile numeric payloads must be rejected before any K8s call:
    // huge integers, a number that overflows to Infinity, float, -0, nested
    // values and a prototype-pollution attempt.
    const extremes = [
      ['{"sizeGi":9007199254740991}', 'sizeGi exceeds the maximum of ' + EXPECTED_MAX + ' GiB'],
      ['{"sizeGi":1e15}', 'sizeGi exceeds the maximum of ' + EXPECTED_MAX + ' GiB'],
      ['{"sizeGi":1e309}', 'sizeGi must be a whole number of GiB'],
      ['{"sizeGi":-0}', 'sizeGi must be a whole number of GiB'],
      ['{"sizeGi":6.0000001}', 'sizeGi must be a whole number of GiB'],
      ['{"sizeGi":{"nested":6}}', 'sizeGi must be a whole number of GiB'],
      ['{"sizeGi":[6]}', 'sizeGi must be a whole number of GiB'],
      ['{"__proto__":{"sizeGi":6}}', 'sizeGi must be a whole number of GiB'],
    ]
    for (const [raw, wantError] of extremes) {
      const res = await callExpand({ cookie, rawBody: raw })
      eq(res.statusCode, 400, 'storage expand: extreme body ' + raw + ' -> 400')
      eq(res.json() && res.json().error, wantError, 'storage expand: extreme body error text for ' + raw)
    }
    check(!k8sCalled, 'storage expand: validation/max rejections must not call the K8s API')
  }

  // c) success: claim comes from the user's own Deployment volume (a legacy
  //    name that differs from namesForSlug), patch targets it, response shape
  //    and log line are exact.
  {
    const m = storageMock({ slug: 'alice', claim: 'legacy-custom-ws' })
    const logs = []
    const origLog = console.log
    console.log = (...args) => logs.push(args.join(' '))
    let res
    try {
      res = await callExpand({ cookie: authCookie('alice'), body: { sizeGi: 6 } })
    } finally {
      console.log = origLog
    }
    eq(res.statusCode, 200, 'storage expand: 6 GiB from 5Gi -> 200')
    const body = res.json() || {}
    eq(body.ok, true, 'storage expand: ok:true')
    eq(body.previousGi, 5, 'storage expand: previousGi')
    eq(body.sizeGi, 6, 'storage expand: sizeGi')
    eq(body.maxGi, EXPECTED_MAX, 'storage expand: maxGi')
    eq(body.claim, 'legacy-custom-ws', 'storage expand: claim from the Deployment volume')
    eq(body.namespace, RELEASE_NS, 'storage expand: namespace from the resolved environment')
    const patches = pvcPatches(m.calls)
    eq(patches.length, 1, 'storage expand: exactly one PVC PATCH')
    eq(patches[0] && patches[0].path, '/api/v1/namespaces/' + RELEASE_NS + '/persistentvolumeclaims/legacy-custom-ws', 'storage expand: PATCH targets the Deployment-owned claim')
    eq(JSON.stringify(patches[0] && patches[0].body), JSON.stringify({ spec: { resources: { requests: { storage: '6Gi' } } } }), 'storage expand: PATCH body')
    check(logs.includes('[storage] alice: expanded ' + RELEASE_NS + '/legacy-custom-ws 5Gi -> 6Gi'), 'storage expand: [storage] log line')
  }

  // d) fallback: a Deployment with no 'personal-workspace' volume falls back to
  //    names.workspaceClaim for the signed-in user.
  {
    const depNoVol = {
      metadata: { name: 'opencode-user-fallback', namespace: RELEASE_NS, labels: { 'opencode-user-slug': 'fallback', 'opencode-user-managed': 'true' } },
      spec: { template: { metadata: { annotations: {} }, spec: {
        containers: [{ name: 'opencode-web', env: [] }],
        volumes: [{ name: 'state', persistentVolumeClaim: { claimName: 'opencode-v2-st-fallback' } }],
      } } },
    }
    const m = storageMock({ slug: 'fallback', deployment: depNoVol })
    const res = await callExpand({ cookie: authCookie('fallback'), body: { sizeGi: 7 } })
    eq(res.statusCode, 200, 'storage expand: fallback claim -> 200')
    eq(res.json() && res.json().claim, 'opencode-v2-ws-fallback', 'storage expand: fallback claim is names.workspaceClaim')
    const patches = pvcPatches(m.calls)
    eq(patches.length, 1, 'storage expand: fallback -> one PVC PATCH')
    eq(patches[0] && patches[0].path, '/api/v1/namespaces/' + RELEASE_NS + '/persistentvolumeclaims/opencode-v2-ws-fallback', 'storage expand: fallback PATCH path')
  }

  // e) increase-only and byte-accurate comparison (Gi/Mi/G/M/plain).
  {
    let m = storageMock({ slug: 'alice', pvcStorage: '5Gi' })
    let res = await callExpand({ cookie: authCookie('alice'), body: { sizeGi: 5 } })
    eq(res.statusCode, 400, 'storage expand: same size -> 400')
    eq(res.json() && res.json().error, 'storage can only be increased', 'storage expand: same-size error text')
    eq(pvcPatches(m.calls).length, 0, 'storage expand: same size must not PATCH')
    res = await callExpand({ cookie: authCookie('alice'), body: { sizeGi: 4 } })
    eq(res.statusCode, 400, 'storage expand: smaller size -> 400')
    eq(res.json() && res.json().error, 'storage can only be increased', 'storage expand: decrease error text')
    eq(pvcPatches(m.calls).length, 0, 'storage expand: decrease must not PATCH')

    // 5120Mi == 5Gi by bytes; asking for 6Gi is an increase and previousGi is 5.
    m = storageMock({ slug: 'alice', pvcStorage: '5120Mi' })
    res = await callExpand({ cookie: authCookie('alice'), body: { sizeGi: 6 } })
    eq(res.statusCode, 200, 'storage expand: current 5120Mi, request 6Gi -> 200')
    eq(res.json() && res.json().previousGi, 5, 'storage expand: previousGi from Mi bytes')
    const miPatches = pvcPatches(m.calls)
    check(miPatches.length === 1 && miPatches[0].body.spec.resources.requests.storage === '6Gi', 'storage expand: Mi current patches Gi')

    // 6G (6e9 bytes) < 6Gi (6.44e9 bytes): asking for 6Gi is an increase.
    m = storageMock({ slug: 'alice', pvcStorage: '6G' })
    res = await callExpand({ cookie: authCookie('alice'), body: { sizeGi: 6 } })
    eq(res.statusCode, 200, 'storage expand: current 6G, request 6Gi -> 200 (bytes compared)')

    // 6Gi is not smaller than 6Gi -> rejected ("storage can only be increased").
    m = storageMock({ slug: 'alice', pvcStorage: '6Gi' })
    res = await callExpand({ cookie: authCookie('alice'), body: { sizeGi: 6 } })
    eq(res.statusCode, 400, 'storage expand: current 6Gi, request 6 -> 400')
    eq(res.json() && res.json().error, 'storage can only be increased', 'storage expand: Gi equality error text')

    // The cap itself is allowed ("up to X GiB"); once at the cap nothing equal
    // or larger can be requested, and a cap+1 request never reaches K8s.
    m = storageMock({ slug: 'alice', pvcStorage: '5Gi' })
    res = await callExpand({ cookie: authCookie('alice'), body: { sizeGi: EXPECTED_MAX } })
    eq(res.statusCode, 200, 'storage expand: exactly the cap (50 GiB) -> 200')
    eq(res.json() && res.json().maxGi, EXPECTED_MAX, 'storage expand: cap response maxGi')
    const capPatches = pvcPatches(m.calls)
    check(capPatches.length === 1 && capPatches[0].body.spec.resources.requests.storage === EXPECTED_MAX + 'Gi', 'storage expand: cap request PATCHes 50Gi')
    m = storageMock({ slug: 'alice', pvcStorage: EXPECTED_MAX + 'Gi' })
    res = await callExpand({ cookie: authCookie('alice'), body: { sizeGi: EXPECTED_MAX } })
    eq(res.statusCode, 400, 'storage expand: at the cap, same size -> 400')
    eq(res.json() && res.json().error, 'storage can only be increased', 'storage expand: at-cap same-size error text')
    res = await callExpand({ cookie: authCookie('alice'), body: { sizeGi: EXPECTED_MAX + 1 } })
    eq(res.statusCode, 400, 'storage expand: at the cap, cap+1 -> 400')
    eq(res.json() && res.json().error, 'sizeGi exceeds the maximum of ' + EXPECTED_MAX + ' GiB', 'storage expand: at-cap +1 error text')
    eq(pvcPatches(m.calls).length, 0, 'storage expand: at-cap requests must not PATCH')
  }

  // f) cross-user refusal: a forged body (claim/namespace/user/slug) cannot
  //    redirect the PATCH to another user; only sizeGi is consumed.
  {
    const m = storageMock({ slug: 'alice', claim: 'legacy-custom-ws' })
    const res = await callExpand({
      cookie: authCookie('alice'),
      body: { sizeGi: 8, claim: 'bob-v2-ws-bob', namespace: 'project-user-bob', username: 'bob', slug: 'bob', user: 'bob' },
    })
    eq(res.statusCode, 200, 'storage expand: forged body claim/namespace ignored -> 200')
    const patches = pvcPatches(m.calls)
    eq(patches.length, 1, 'storage expand: forged body -> one PVC PATCH')
    eq(patches[0] && patches[0].path, '/api/v1/namespaces/' + RELEASE_NS + '/persistentvolumeclaims/legacy-custom-ws', 'storage expand: forged claim/namespace cannot redirect the PATCH')
    eq(res.json() && res.json().claim, 'legacy-custom-ws', 'storage expand: response claim is the caller own claim')
    eq(res.json() && res.json().namespace, RELEASE_NS, 'storage expand: response namespace is the caller own namespace')
    check(!m.calls.some((c) => c.path.includes('bob') || c.path.includes('project-user-bob')), 'storage expand: cross-user names never reach the K8s API')
  }

  // g) upstream error mapping: sanitized 4xx/5xx JSON, no internal text leaked.
  {
    const cookie = authCookie('alice')
    let m = storageMock({ slug: 'alice', pvcMissing: true })
    let res = await callExpand({ cookie, body: { sizeGi: 6 } })
    eq(res.statusCode, 404, 'storage expand: missing PVC -> 404')
    eq(res.json() && res.json().error, 'personal workspace claim not found', 'storage expand: missing PVC error text')

    m = storageMock({ slug: 'alice', pvcGetError: 403 })
    res = await callExpand({ cookie, body: { sizeGi: 6 } })
    eq(res.statusCode, 502, 'storage expand: PVC GET 403 -> 502')
    eq(res.json() && res.json().error, 'storage expansion failed; try again later', 'storage expand: GET 403 sanitized error text')
    check(!res.body.includes('pvc get boom'), 'storage expand: GET 403 must not leak internals')

    m = storageMock({ slug: 'alice', pvcStorage: 'not-a-quantity' })
    res = await callExpand({ cookie, body: { sizeGi: 6 } })
    eq(res.statusCode, 502, 'storage expand: unreadable current storage -> 502')
    eq(res.json() && res.json().error, 'storage expansion failed; try again later', 'storage expand: unreadable storage error text')
    check(!res.body.includes('not-a-quantity'), 'storage expand: unreadable storage must not leak the raw value')

    m = storageMock({ slug: 'alice', patchError: 422 })
    res = await callExpand({ cookie, body: { sizeGi: 6 } })
    eq(res.statusCode, 422, 'storage expand: PATCH 422 -> 422')
    eq(res.json() && res.json().error, 'the storage class rejected the resize (it may not support volume expansion)', 'storage expand: 422 sanitized error text')
    check(!res.body.includes('patch boom') && !res.body.includes('storageclass'), 'storage expand: PATCH 422 must not leak internals')

    for (const status of [403, 500]) {
      m = storageMock({ slug: 'alice', patchError: status })
      res = await callExpand({ cookie, body: { sizeGi: 6 } })
      eq(res.statusCode, 502, 'storage expand: PATCH ' + status + ' -> 502')
      eq(res.json() && res.json().error, 'storage expansion failed; try again later', 'storage expand: PATCH ' + status + ' sanitized error text')
      check(!res.body.includes('patch boom'), 'storage expand: PATCH ' + status + ' must not leak internals')
    }

    // StorageClass allowVolumeExpansion=false is rejected by the
    // PersistentVolumeClaimResize admission with 403 Forbidden (not 422). It
    // must surface the same actionable 422 hint; a plain RBAC 403 stays 502.
    m = storageMock({
      slug: 'alice',
      patchError: 403,
      patchErrorMessage: 'Kubernetes API PATCH /api/v1/... failed with 403',
      patchErrorPayload: {
        kind: 'Status', status: 'Failure', reason: 'Forbidden',
        message: 'persistentvolumeclaims "opencode-v2-ws-alice" is forbidden: only dynamically provisioned pvc can be resized and the storageclass that provisions the pvc must support resize',
      },
    })
    res = await callExpand({ cookie, body: { sizeGi: 6 } })
    eq(res.statusCode, 422, 'storage expand: PVC resize admission 403 -> actionable 422')
    eq(res.json() && res.json().error, 'the storage class rejected the resize (it may not support volume expansion)', 'storage expand: resize admission sanitized error text')
    check(!res.body.includes('persistentvolumeclaims') && !res.body.includes('must support resize'), 'storage expand: resize admission must not leak raw admission text')

    // A plain RBAC 403 (no resize/expansion wording) stays a generic 502.
    m = storageMock({
      slug: 'alice',
      patchError: 403,
      patchErrorMessage: 'Kubernetes API PATCH /api/v1/... failed with 403',
      patchErrorPayload: {
        kind: 'Status', status: 'Failure', reason: 'Forbidden',
        message: 'persistentvolumeclaims "x" is forbidden: User "system:serviceaccount:opencode-web-helm:opencode-web-helm-router" cannot patch resource "persistentvolumeclaims"',
      },
    })
    res = await callExpand({ cookie, body: { sizeGi: 6 } })
    eq(res.statusCode, 502, 'storage expand: RBAC 403 -> 502')
    eq(res.json() && res.json().error, 'storage expansion failed; try again later', 'storage expand: RBAC 403 sanitized error text')
    check(!res.body.includes('serviceaccount'), 'storage expand: RBAC 403 must not leak internals')

    m = storageMock({ slug: 'alice', resolveError: 500 })
    res = await callExpand({ cookie, body: { sizeGi: 6 } })
    eq(res.statusCode, 502, 'storage expand: resolve failure -> 502')
    eq(res.json() && res.json().error, 'storage expansion failed; try again later', 'storage expand: resolve failure sanitized error text')
    check(!res.body.includes('registry api down'), 'storage expand: resolve failure must not leak internals')
  }

  // h) quantity parser supports Gi/Mi/G/M/plain (+Ki/Ti/decimal) and rejects junk.
  {
    const GiB = 1024 ** 3
    const cases = [
      ['5Gi', 5 * GiB], ['5120Mi', 5 * GiB], ['5G', 5e9], ['5000M', 5e9],
      ['5368709120', 5 * GiB], ['1.5Gi', 1.5 * GiB], ['1024Ki', 1024 * 1024],
      ['2Ti', 2 * GiB * 1024],
    ]
    for (const [q, bytes] of cases) eq(mod.parseStorageQuantityBytes(q), bytes, 'parseStorageQuantityBytes(' + q + ')')
    for (const bad of ['', 'abc', '5XB', '5 Gi', null, undefined, {}]) eq(mod.parseStorageQuantityBytes(bad), null, 'parseStorageQuantityBytes rejects ' + JSON.stringify(bad))
  }

  // i) platform (SSO) unit: namespace + claim come from the platform
  //    environment and its own Deployment (not the release namespace or
  //    namesForSlug).
  {
    const m = storageMock({ slug: 'sso-alice', platform: true, claim: 'legacy-platform-ws' })
    const res = await callExpand({ cookie: authCookie('sso-alice'), body: { sizeGi: 9 } })
    eq(res.statusCode, 200, 'storage expand: platform unit -> 200')
    eq(res.json() && res.json().claim, 'legacy-platform-ws', 'storage expand: platform claim from the platform Deployment volume')
    eq(res.json() && res.json().namespace, 'project-user-sso-alice', 'storage expand: platform namespace from resolveUserEnvironment')
    const patches = pvcPatches(m.calls)
    eq(patches.length, 1, 'storage expand: platform -> one PVC PATCH')
    eq(patches[0] && patches[0].path, '/api/v1/namespaces/project-user-sso-alice/persistentvolumeclaims/legacy-platform-ws', 'storage expand: platform PATCH targets the project-namespace claim')
    check(!m.calls.some((c) => c.method === 'PATCH' && c.path.includes('/persistentvolumeclaims/') && c.path.startsWith('/api/v1/namespaces/' + RELEASE_NS + '/')), 'storage expand: platform unit must never patch a release-namespace claim')
  }

  // j) protected-claim rail: even a misconfigured Deployment 'personal-workspace'
  //    volume can never make the endpoint resize a shared or platform PVC.
  {
    const protectedClaims = ['kubeflow-shared-pvc', 'user-pvc', 'opencode-web-helm-shared-pvc', 'opencode-web-helm-shared-xns-pvc']
    for (const protectedClaim of protectedClaims) {
      const m = storageMock({ slug: 'alice', claim: protectedClaim, pvcStorage: '5Gi' })
      const res = await callExpand({ cookie: authCookie('alice'), body: { sizeGi: 6 } })
      eq(res.statusCode, 403, 'storage expand: protected claim ' + protectedClaim + ' -> 403')
      eq(res.json() && res.json().error, 'storage expansion is not permitted for this workspace', 'storage expand: protected claim error text')
      eq(pvcPatches(m.calls).length, 0, 'storage expand: protected claim must never be PATCHed')
    }
  }

  // k) malformed names fail closed before the handler issues any PVC GET/PATCH.
  {
    for (const badClaim of ['bad/claim', '../kube-system', 'UPPER', 'claim?x=1']) {
      const m = storageMock({ slug: 'alice', claim: badClaim, pvcStorage: '5Gi' })
      const res = await callExpand({ cookie: authCookie('alice'), body: { sizeGi: 6 } })
      eq(res.statusCode, 502, 'storage expand: malformed claim ' + JSON.stringify(badClaim) + ' -> 502')
      eq(res.json() && res.json().error, 'storage expansion failed; try again later', 'storage expand: malformed claim error text')
      eq(pvcPatches(m.calls).length, 0, 'storage expand: malformed claim must never be PATCHed')
      check(!res.body.includes('kube-system') && !res.body.includes('bad/claim') && !res.body.includes('UPPER'), 'storage expand: malformed claim must not leak the raw name')
    }
  }
}

if (fails.length) { console.error('FAILURES:'); for (const f of fails) console.error(' - ' + f); process.exit(1) }
console.log(`PASS: platform/classic user manifests, init/startup commands, Service, NetworkPolicy, fail-closed provisioning, DinD sweep, platform context, registry fail-closed, duplicate/orphan auto-heal (${uiMode}, ${mod.userTemplateVersion})`)
