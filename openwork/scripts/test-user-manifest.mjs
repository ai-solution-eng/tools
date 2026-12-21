#!/usr/bin/env node
// Security regression tests for the openwork-web-helm runtime user manifest,
// Service and NetworkPolicy. The router generates these in JS (not Helm
// templates), so we load the RENDERED router server, stub its Kubernetes API
// side effects, and call userDeploymentManifest()/unitNetworkPolicyManifest()/
// serviceSpec()/servicePortsMatch() directly. Run through
// scripts/test-security-hardening.sh.
import fs from 'node:fs'
import path from 'node:path'
import { pathToFileURL } from 'node:url'

const src = process.argv[2]
if (!src) { console.error('usage: test-user-manifest.mjs <rendered-router-server.mjs>'); process.exit(2) }

let s = fs.readFileSync(src, 'utf8')
const stub = (from, to) => {
  if (!s.includes(from)) throw new Error('router source changed; update test stub: ' + from.slice(0, 60))
  s = s.replace(from, to)
}
stub("const serviceAccountToken = fs.readFileSync('/var/run/secrets/kubernetes.io/serviceaccount/token', 'utf8').trim()", "const serviceAccountToken = 'test-token'")
stub("const serviceAccountCa = fs.readFileSync('/var/run/secrets/kubernetes.io/serviceaccount/ca.crt')", "const serviceAccountCa = Buffer.from('test-ca')")
// Drop the listener + timers; keep all pure/helper functions.
s = s.replace(/server\.listen\(8080, '0\.0\.0\.0', \(\) => \{\n\s*console\.log\('opencode router listening on 0\.0\.0\.0:8080'\)\n\s*\}\)\n/, '')
s = s.replace(/\n\s*setInterval\(sweepStaleClearJobs, 60000\)\n/, '\n')
s = s.replace(/\n\s*setTimeout\(\(\) => \{\n\s*sweepLegacyDind\(\)[\s\S]*?\}, 1500\)\n/, '\n')
s += '\nexport { userDeploymentManifest, unitNetworkPolicyManifest, unitNetworkPolicyName, userTemplateVersion, namesForSlug, ensureUnitNetworkPolicy, serviceSpec, servicePortsMatch }\n'
const testable = path.join(path.dirname(src), 'router-testable.mjs')
fs.writeFileSync(testable, s)
const mod = await import(pathToFileURL(testable).href)

const fails = []
function check(cond, msg) { if (!cond) fails.push(msg) }
function eq(a, b, msg) { if (a !== b) fails.push(msg + ': got ' + JSON.stringify(a) + ', want ' + JSON.stringify(b)) }
function has(obj, pathStr, value, msg) {
  let cur = obj
  for (const k of pathStr.split('.')) cur = cur == null ? undefined : cur[k]
  if (cur !== value) fails.push(msg + ': ' + pathStr + ' = ' + JSON.stringify(cur) + ', want ' + JSON.stringify(value))
}

const platform = { identity: { uid: '10000029', gid: '1001', user: 'francesco-caliva', group: 'francesco-caliva', homedir: '/home/francesco-caliva' }, volumesMounted: true }
const platformManifest = await mod.userDeploymentManifest({ name: 'openwork-user-francesco-caliva', workspaceClaim: 'openwork-v2-ws-francesco-caliva', stateClaim: 'openwork-v2-st-francesco-caliva', slug: 'francesco-caliva', unitNs: 'project-user-francesco-caliva', ownerRefs: null, platform })
const classicManifest = await mod.userDeploymentManifest({ name: 'openwork-user-classic', workspaceClaim: 'openwork-v2-ws-classic', stateClaim: 'openwork-v2-st-classic', slug: 'classic', ownerRefs: null })

for (const item of [['platform', platformManifest, 10000029, 1001], ['classic', classicManifest, 1000, 1000]]) {
  const label = item[0], m = item[1], uid = item[2], gid = item[3]
  const p = m.spec.template.spec
  eq(p.automountServiceAccountToken, false, label + ': automountServiceAccountToken')
  eq(p.serviceAccountName, 'default', label + ': serviceAccountName')
  eq(p.securityContext.seccompProfile.type, 'RuntimeDefault', label + ': pod seccomp')
  check(!p.containers.some(c => c.name === 'docker-dind'), label + ': no DinD sidecar')
  check(!p.containers.some(c => (c.env || []).some(e => e.name === 'DOCKER_HOST')), label + ': no DOCKER_HOST')
  check(!p.volumes.some(v => v.name === 'docker-data'), label + ': no docker-data volume')
  const web = p.containers.find(c => c.name === 'openwork-web')
  const auth = p.containers.find(c => c.name === 'openwork-auth')
  const nginx = p.containers.find(c => c.name === 'openwork-preview-proxy')
  check(!!web && !!auth && !!nginx, label + ': expected openwork-web/auth/preview-proxy containers')
  const containers = [['openwork-web', web, uid, gid], ['openwork-auth', auth, uid, gid], ['openwork-preview-proxy', nginx, 1000, 1000]]
  for (const item2 of containers) {
    const name = item2[0], c = item2[1], wantUid = item2[2], wantGid = item2[3]
    const sc = c.securityContext || {}
    eq(sc.runAsNonRoot, true, label + '/' + name + ': runAsNonRoot')
    eq(sc.runAsUser, wantUid, label + '/' + name + ': runAsUser')
    eq(sc.runAsGroup, wantGid, label + '/' + name + ': runAsGroup')
    eq(sc.allowPrivilegeEscalation, false, label + '/' + name + ': allowPrivilegeEscalation')
    eq(sc.readOnlyRootFilesystem, true, label + '/' + name + ': readOnlyRootFilesystem')
    eq(JSON.stringify(sc.capabilities), JSON.stringify({ drop: ['ALL'] }), label + '/' + name + ': capabilities')
    eq(sc.seccompProfile && sc.seccompProfile.type, 'RuntimeDefault', label + '/' + name + ': seccomp')
  }
  check(!JSON.stringify(p).includes('SYS_PTRACE'), label + ': SYS_PTRACE removed')
  const init = p.initContainers.find(c => c.name === 'init-openwork-storage')
  const isc = init.securityContext
  eq(isc.runAsUser, 0, label + ': init uid')
  eq(isc.readOnlyRootFilesystem, true, label + ': init readOnly rootfs')
  eq(isc.allowPrivilegeEscalation, false, label + ': init allowPrivilegeEscalation')
  check(isc.capabilities.drop.includes('ALL'), label + ': init drops ALL')
  for (const bad of ['SYS_ADMIN', 'SYS_MODULE', 'SYS_PTRACE', 'MKNOD', 'NET_ADMIN', 'DAC_READ_SEARCH']) check(!isc.capabilities.add.includes(bad), label + ': init must not add ' + bad)
  for (const good of ['CHOWN', 'SETUID', 'SETGID', 'DAC_OVERRIDE', 'FOWNER']) check(isc.capabilities.add.includes(good), label + ': init needs ' + good)
  const ca = p.initContainers.find(c => c.name === 'build-ca-bundle')
  if (ca) { eq(ca.securityContext.runAsNonRoot, true, label + ': build-ca non-root'); eq(ca.securityContext.runAsUser, 1000, label + ': build-ca uid'); eq(ca.securityContext.readOnlyRootFilesystem, true, label + ': build-ca RO rootfs') }
  const cmd = init.command[2]
  check(cmd.includes('chmod 1777 /workspace /tmp /init/nginx-cache /init/nginx-logs /init/nginx-tmp'), label + ': init chmods writable dirs')
  check(cmd.includes('chown -R "$USER_INFO_UID:$USER_INFO_GID" /var/openwork/bin'), label + ': init chowns state bin dir')
  check(cmd.includes('&& [ "$(id -u)" = "0" ]'), label + ': init setpriv guarded on root')
  check(!cmd.includes('apt-get'), label + ': init has no root apt')
  check(cmd.includes('base64 -d > /var/openwork/bin/openwork-startup.sh'), label + ': startup script written as runtime user')
  // Decode the generated startup script and verify it is root-free / loopback-only.
  const b64 = cmd.match(/echo ([A-Za-z0-9+/=]+) \| base64 -d > \/var\/openwork\/bin\/openwork-startup\.sh/)
  check(!!b64, label + ': startup base64 payload present')
  if (b64) {
    const script = Buffer.from(b64[1], 'base64').toString('utf8')
    check(script.includes('start_services'), label + ': startup script has start_services')
    check(script.includes('-i 127.0.0.1'), label + ': ttyd bound to loopback')
    check(script.includes('exec node /opt/preview/opencode_supervisor.mjs'), label + ': supervisor exec present')
    for (const banned of ['apt-get', 'setpriv', 'useradd', 'groupadd', '/usr/local/bin', '0.0.0.0', 'DOCKER_HOST', 'docker']) check(!script.includes(banned), label + ': startup script must not contain ' + banned)
  }
  for (const v of ['workspace-root', 'tmp', 'nginx-cache', 'nginx-logs', 'nginx-tmp']) check(p.volumes.some(x => x.name === v), label + ': volume ' + v + ' present')
  check(p.volumes.some(v => v.name === 'workspace-root' && v.emptyDir), label + ': workspace-root emptyDir')
  check(p.volumes.some(v => v.name === 'tmp' && v.emptyDir), label + ': tmp emptyDir')
  for (const v of ['nginx-cache', 'nginx-logs', 'nginx-tmp']) check(p.volumes.some(x => x.name === v && x.emptyDir), label + ': ' + v + ' emptyDir')
  // Mounts: writable emptyDirs on every container that needs them.
  for (const item3 of [['openwork-web', web], ['openwork-auth', auth], ['openwork-preview-proxy', nginx], ['init-openwork-storage', init]]) {
    const name = item3[0], c = item3[1]
    check((c.volumeMounts || []).some(m => m.mountPath === '/tmp'), label + '/' + name + ': /tmp mount')
  }
  // /workspace is writable (emptyDir) for the main container and the init
  // container only; auth/nginx never touch it.
  for (const item4 of [['openwork-web', web], ['init-openwork-storage', init]]) {
    const name = item4[0], c = item4[1]
    check((c.volumeMounts || []).some(m => m.mountPath === '/workspace'), label + '/' + name + ': /workspace mount')
  }
  check((nginx.volumeMounts || []).some(m => m.mountPath === '/var/cache/nginx'), label + ': nginx cache mount')
  check((nginx.volumeMounts || []).some(m => m.mountPath === '/var/log/nginx'), label + ': nginx logs mount')
  // Env: identity always stamped; proxy-aware Node fetch; terminal daemon path.
  const env = Object.fromEntries((web.env || []).map(e => [e.name, e.value]))
  eq(env.USER_INFO_UID, String(uid), label + ': USER_INFO_UID')
  eq(env.USER_INFO_GID, String(gid), label + ': USER_INFO_GID')
  eq(env.NODE_USE_ENV_PROXY, '1', label + ': NODE_USE_ENV_PROXY')
  eq(env.TERMD_SOCKET, '/tmp/openwork-termd.sock', label + ': TERMD_SOCKET')
  eq(env.TERMD_SHELL, '/var/openwork/bin/openwork-login-shell', label + ': TERMD_SHELL')
  // Self-service personal-workspace expansion cap (storage.maxWorkspaceGi,
  // default 50): the same value the router enforces is handed to the Data
  // Manager UI on the container that runs /opt/preview/data_manager.mjs.
  eq(env.DATA_MANAGER_MAX_WORKSPACE_GI, '50', label + ': DATA_MANAGER_MAX_WORKSPACE_GI')
  eq(env.DATA_MANAGER_MAX_UPLOAD_MB, '2048', label + ': DATA_MANAGER_MAX_UPLOAD_MB')
  check(!('DOCKER_HOST' in env), label + ': no DOCKER_HOST env')
  check(!JSON.stringify(m).includes('Bearer '), label + ': no bearer token in manifest')
  const ann = m.spec.template.metadata.annotations || {}
  check(!('openwork-web-helm/docker' in ann), label + ': no docker annotation')
  check(String(ann['openwork-web-helm/user-template-version']).includes('openwork-secure'), label + ': secure template version marker')
  check(!String(ann['openwork-web-helm/user-template-version']).includes('dind'), label + ': template version has no dind')
  check(String(ann['openwork-web-helm/user-template-version']).endsWith('-r83'), label + ': RUNTIME_REV 83 marker (got ' + ann['openwork-web-helm/user-template-version'] + ')')
  // Platform volumes kept for platform units (kubeflow-shared-pvc + user-pvc).
  if (label === 'platform') {
    check(p.volumes.some(v => v.name === 'platform-shared' && v.persistentVolumeClaim && v.persistentVolumeClaim.claimName === 'kubeflow-shared-pvc'), 'platform: kubeflow-shared-pvc kept')
    check(p.volumes.some(v => v.name === 'platform-user' && v.persistentVolumeClaim && v.persistentVolumeClaim.claimName === 'user-pvc'), 'platform: user-pvc kept')
    check((web.volumeMounts || []).some(m => m.mountPath === '/mnt/shared'), 'platform: /mnt/shared mount')
    check((web.volumeMounts || []).some(m => m.mountPath === '/mnt/user'), 'platform: /mnt/user mount')
  } else {
    check(!p.volumes.some(v => v.name === 'platform-shared' || v.name === 'platform-user'), 'classic: no platform volumes')
  }
}

// NetworkPolicy: router-only ingress on :8082; exact restricted egress.
const np = mod.unitNetworkPolicyManifest('francesco-caliva', 'project-user-francesco-caliva')
eq(np.metadata.name, 'openwork-np-francesco-caliva', 'unit NP name')
eq(np.metadata.namespace, 'project-user-francesco-caliva', 'unit NP namespace')
eq(np.metadata.labels['openwork-user-managed'], 'true', 'unit NP managed label')
eq(np.metadata.labels['openwork-role'], 'unit-network-policy', 'unit NP role label')
eq(np.spec.policyTypes.join(','), 'Ingress,Egress', 'unit NP policyTypes')
const ing = np.spec.ingress[0]
eq(ing.from.length, 1, 'unit NP ingress source count')
eq(ing.from[0].namespaceSelector.matchLabels['kubernetes.io/metadata.name'], 'openwork-web-helm', 'unit NP ingress namespace')
eq(ing.from[0].podSelector.matchLabels['openwork-role'], 'router', 'unit NP ingress pod selector')
eq(ing.ports.length, 1, 'unit NP ingress port count')
eq(ing.ports[0].port, 8082, 'unit NP ingress port')
const egressBlocks = np.spec.egress[0].to.map(x => x.ipBlock.cidr)
for (const cidr of ['10.96.0.10/32', '10.96.3.47/32', '10.96.3.231/32', '10.96.0.145/32', '10.96.3.219/32', '10.96.1.24/32', '10.79.90.173/32', '10.78.90.46/32']) check(egressBlocks.includes(cidr), 'unit NP egress missing ' + cidr)
for (const bad of ['10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '0.0.0.0/0', '10.96.2.111/32', '10.96.0.0/12', '10.224.0.0/16']) check(!egressBlocks.includes(bad), 'unit NP egress too broad: ' + bad)
for (const svc of [{ns:'kube-system', port:53}, {ns:'pcai-llm', port:9200}, {ns:'searxng-mcp', port:9090}, {ns:'finance-mcp', port:8000}, {ns:'hpe-networking-mcp', port:8000}, {ns:'project-user-andrew-bydlon', port:80}]) {
  const rule = np.spec.egress.find(r => r.ports && r.ports.some(p => p.port === svc.port) && r.to && r.to.some(x => x.namespaceSelector && x.namespaceSelector.matchLabels && x.namespaceSelector.matchLabels['kubernetes.io/metadata.name'] === svc.ns))
  check(!!rule, 'unit NP missing post-DNAT egress rule for ' + svc.ns + ':' + svc.port)
}
// DNS rule must target kube-dns pods and both protocols.
const dnsRule = np.spec.egress.find(r => (r.ports || []).some(p => p.port === 53))
check(!!dnsRule && dnsRule.to.length === 1 && dnsRule.to[0].podSelector && dnsRule.to[0].podSelector.matchLabels['k8s-app'] === 'kube-dns', 'unit NP DNS rule must select kube-dns pods')
check((dnsRule.ports || []).length === 2 && dnsRule.ports.some(p => p.protocol === 'UDP') && dnsRule.ports.some(p => p.protocol === 'TCP'), 'unit NP DNS rule must allow UDP+TCP 53')
// No k8s-mcp-ops / blocklisted namespace rule may exist anywhere.
check(!JSON.stringify(np).includes('k8s-mcp-ops'), 'unit NP must not allow k8s-mcp-ops')
check(!JSON.stringify(np).includes('10.96.2.111'), 'unit NP must not allow 10.96.2.111')

// Long slugs must not overflow the 63-char DNS label.
const longSlug = 'a'.repeat(54) + '-abcdef'
const lnp = mod.unitNetworkPolicyManifest(longSlug, 'project-user-x')
check(lnp.metadata.name.length <= 63, 'unit NP name <= 63 chars (got ' + lnp.metadata.name.length + ')')
check(lnp.metadata.name.startsWith('openwork-np-'), 'long NP name prefix')

// Service must expose only the nginx auth gate.
const svc = mod.serviceSpec(8787)
eq(svc.ports.length, 1, 'user Service port count')
eq(svc.ports[0].port, 8082, 'user Service port')
eq(svc.ports[0].targetPort, 8082, 'user Service targetPort')
// Upgrade convergence: an old 5-port Service must NOT be considered a match.
const oldPorts = [
  { name: 'http', protocol: 'TCP', port: 8080, targetPort: 8787 },
  { name: 'http-preview', protocol: 'TCP', port: 8082, targetPort: 8082 },
  { name: 'ttyd', protocol: 'TCP', port: 7681, targetPort: 7681 },
  { name: 'data-manager', protocol: 'TCP', port: 7682, targetPort: 7682 },
  { name: 'term-mgr', protocol: 'TCP', port: 7683, targetPort: 7683 },
]
eq(mod.servicePortsMatch(oldPorts, svc.ports), false, 'old multi-port Service must be detected as drift')
eq(mod.servicePortsMatch(svc.ports, svc.ports), true, 'trimmed Service must match itself')

// namesForSlug sanity (claim naming contract used by the manifest harness).
const names = mod.namesForSlug('francesco-caliva', 'project-user-francesco-caliva')
eq(names.deployment, 'openwork-user-francesco-caliva', 'namesForSlug deployment')
eq(names.service, 'openwork-user-francesco-caliva-svc', 'namesForSlug service')

if (fails.length) { console.error('FAILURES:'); for (const f of fails) console.error(' - ' + f); process.exit(1) }
console.log('PASS: platform/classic user manifests, init/startup commands, Service and NetworkPolicy (' + mod.userTemplateVersion + ')')
