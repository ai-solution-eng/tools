#!/usr/bin/env node
// Stage B security regression tests for the DSH runtime unit manifest, the
// hardened unit pod, per-unit NetworkPolicy (ingress + egress allowlist),
// Service trim, self-registration 403, platform SSO gate / fail-closed, the
// legacy DinD startup sweep, and the startup re-stamp sweep / gating.
// The router generates manifests and policies in JS (not Helm templates), so
// we load the RENDERED router server, stub its Kubernetes API side effects,
// and call the real functions. Run through scripts/test-security-hardening.sh.
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import http from 'node:http'
import crypto from 'node:crypto'
import { spawnSync } from 'node:child_process'
import { pathToFileURL } from 'node:url'

process.env.POD_NAMESPACE = 'dsh-web-helm'
process.env.PLATFORM_INTEGRATION_ENABLED = 'true'
process.env.USER_REGISTRY_SECRET = 'dsh-web-helm-users'

const srcPath = process.argv[2]
const offPath = process.argv[3]
if (!srcPath) { console.error('usage: test-user-manifest.mjs <rendered-router-server.mjs> [router-restamp-off.mjs]'); process.exit(2) }
const src = fs.readFileSync(srcPath, 'utf8')
const outDir = path.dirname(srcPath)

const fails = []
function check(cond, msg) { if (!cond) fails.push(msg) }
function eq(a, b, msg) { if (a !== b) fails.push(msg + ': got ' + JSON.stringify(a) + ', want ' + JSON.stringify(b)) }
function has(list, item) { return list.indexOf(item) >= 0 }

// ---- Load the router with stubs + no listener/timers -----------------------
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
  '    if (r.error) return Promise.reject(Object.assign(new Error("stub " + r.error), { statusCode: r.error }))',
  '    const reply = typeof r.reply === "function" ? r.reply(path, body) : r.reply',
  '    return Promise.resolve(reply)',
  '  }',
  '  if (method === "GET") return Promise.resolve(null)',
  '  return Promise.resolve({})',
  '}',
  'export { userDeploymentManifest, userTemplateVersion, serviceSpec, servicePortsMatch, unitNetworkPolicyName, unitNetworkPolicyManifest, targetForUserPath, targetForPassthrough, sweepLegacyDind, restampAllUnits, platformFromExistingDeployment, deploymentHasDockerArtifacts, upsertUserDeployment, ensureUnitNetworkPolicy, fetchPlatformContext, platformContextForUser, resolveUserEnvironment, __reset, __getCalls }',
  '',
].join('\n')
let s = stubCommon(src)
s = s.replace(/server\.listen\(8080, '0\.0\.0\.0', \(\) => \{\n\s*console\.log\('dsh router listening on 0\.0\.0\.0:8080'\)\n\s*\}\)\n/, '')
s += harness
const testable = path.join(outDir, 'router-testable.mjs')
fs.writeFileSync(testable, s)
const mod = await import(pathToFileURL(testable).href)

// ===========================================================================
// 1. Unit template: new version, hardened pod, no Docker artifacts
// ===========================================================================
const EXPECTED_VERSION = 'dsh-web-v85-0.3.0-rc.4-0.3.0-rc.4-r2'
eq(mod.userTemplateVersion, EXPECTED_VERSION, 'userTemplateVersion must be the r83 / -r2 template')
check(!/dind/.test(mod.userTemplateVersion), 'userTemplateVersion must not contain dind')
const platform = {
  identity: { uid: '10000029', gid: '1001', user: 'francesco-caliva', group: 'francesco-caliva', homedir: '/home/francesco-caliva' },
  volumesMounted: true,
}
const mk = (opts) => mod.userDeploymentManifest(Object.assign({
  workspaceClaim: 'dsh-v2-ws-' + opts.slug,
  stateClaim: 'dsh-v2-st-' + opts.slug,
  ownerRefs: null,
}, opts))
const platformManifest = mk({ name: 'dsh-user-francesco-caliva', slug: 'francesco-caliva', unitNs: 'project-user-francesco-caliva', platform })
const classicManifest = mk({ name: 'dsh-user-classic', slug: 'classic', ssoUnit: true })
const podSpec = (m) => m.spec.template.spec
const ctr = (m, n) => podSpec(m).containers.find((c) => c.name === n)
const initCtr = (m, n) => podSpec(m).initContainers.find((c) => c.name === n)
const imageOf = (m, n) => m.spec.template.spec.containers.find((c) => c.name === n).image

for (const [label, m] of [['platform', platformManifest], ['classic', classicManifest]]) {
  const ps = podSpec(m)
  check(!ps.containers.some((c) => c.name === 'docker-dind'), label + ': no docker-dind sidecar')
  check(!(ps.volumes || []).some((v) => v.name === 'docker-data'), label + ': no docker-data volume')
  check(!ps.containers.some((c) => (c.env || []).some((e) => e.name === 'DOCKER_HOST')), label + ': no DOCKER_HOST env')
  eq(m.spec.template.metadata.annotations['dsh-web-helm/docker'], undefined, label + ': no dsh-web-helm/docker annotation')
  check(!('dsh-web-helm/docker' in m.spec.template.metadata.annotations), label + ': docker annotation key absent')
  eq(ps.automountServiceAccountToken, false, label + ': automountServiceAccountToken false')
  eq(ps.serviceAccountName, 'default', label + ': serviceAccountName default')
  eq(JSON.stringify(ps.securityContext.seccompProfile), JSON.stringify({ type: 'RuntimeDefault' }), label + ': pod seccomp RuntimeDefault')
  check(!JSON.stringify(m).includes('privileged'), label + ': no privileged container')
  check(!JSON.stringify(m).includes('SYS_PTRACE'), label + ': no SYS_PTRACE anywhere')
  check(!JSON.stringify(m).includes('SYS_ADMIN'), label + ': no SYS_ADMIN anywhere')
  // init container (root only)
  const init = initCtr(m, 'init-dsh-storage')
  const isc = init.securityContext
  eq(isc.runAsUser, 0, label + ': init runAsUser 0')
  eq(isc.runAsNonRoot, false, label + ': init runAsNonRoot false')
  eq(isc.allowPrivilegeEscalation, false, label + ': init allowPrivilegeEscalation false')
  eq(isc.readOnlyRootFilesystem, true, label + ': init RO rootfs')
  eq(JSON.stringify(isc.capabilities), JSON.stringify({ drop: ['ALL'], add: ['CHOWN', 'DAC_OVERRIDE', 'FOWNER', 'SETUID', 'SETGID'] }), label + ': init caps minimal')
  eq(JSON.stringify(isc.seccompProfile), JSON.stringify({ type: 'RuntimeDefault' }), label + ': init seccomp')
  eq(isc.privileged, undefined, label + ': init not privileged')
  // build-ca-bundle: non-root, RO, drop ALL
  const ca = initCtr(m, 'build-ca-bundle')
  eq(ca.securityContext.runAsUser, 1000, label + ': ca init uid 1000')
  eq(ca.securityContext.runAsNonRoot, true, label + ': ca init non-root')
  eq(ca.securityContext.readOnlyRootFilesystem, true, label + ': ca init RO rootfs')
  eq(JSON.stringify(ca.securityContext.capabilities), JSON.stringify({ drop: ['ALL'] }), label + ': ca init drop ALL')
  // nginx: fixed 1000:1000, non-root, RO, drop ALL, seccomp
  for (const name of ['dsh-web', 'dsh-auth']) {
    const sc = ctr(m, name).securityContext
    eq(sc.runAsNonRoot, true, label + ': ' + name + ' runAsNonRoot')
    eq(sc.allowPrivilegeEscalation, false, label + ': ' + name + ' allowPrivilegeEscalation false')
    eq(sc.readOnlyRootFilesystem, true, label + ': ' + name + ' RO rootfs')
    eq(JSON.stringify(sc.capabilities), JSON.stringify({ drop: ['ALL'] }), label + ': ' + name + ' drop ALL')
    eq(JSON.stringify(sc.seccompProfile), JSON.stringify({ type: 'RuntimeDefault' }), label + ': ' + name + ' seccomp')
  }
  const ng = ctr(m, 'dsh-preview-proxy').securityContext
  eq(ng.runAsNonRoot, true, label + ': nginx runAsNonRoot')
  eq(ng.runAsUser, 1000, label + ': nginx uid 1000')
  eq(ng.runAsGroup, 1000, label + ': nginx gid 1000')
  eq(ng.allowPrivilegeEscalation, false, label + ': nginx allowPrivilegeEscalation false')
  eq(ng.readOnlyRootFilesystem, true, label + ': nginx RO rootfs')
  eq(JSON.stringify(ng.capabilities), JSON.stringify({ drop: ['ALL'] }), label + ': nginx drop ALL')
  eq(JSON.stringify(ng.seccompProfile), JSON.stringify({ type: 'RuntimeDefault' }), label + ': nginx seccomp')
  // writable paths via emptyDir
  for (const v of ['workspace-root', 'tmp', 'nginx-cache', 'nginx-logs', 'nginx-tmp']) {
    const vol = (ps.volumes || []).find((x) => x.name === v)
    check(!!vol && vol.emptyDir !== undefined, label + ': ' + v + ' emptyDir volume')
  }
  check(ctr(m, 'dsh-web').volumeMounts.some((v) => v.name === 'tmp' && v.mountPath === '/tmp'), label + ': dsh-web mounts /tmp emptyDir')
  check(ctr(m, 'dsh-web').volumeMounts.some((v) => v.name === 'workspace-root' && v.mountPath === '/workspace'), label + ': dsh-web mounts workspace-root')
  check(ctr(m, 'dsh-preview-proxy').volumeMounts.some((v) => v.name === 'nginx-tmp' && v.mountPath === '/tmp'), label + ': nginx mounts nginx-tmp at /tmp')
  check(ctr(m, 'dsh-auth').volumeMounts.some((v) => v.name === 'tmp' && v.mountPath === '/tmp'), label + ': auth mounts /tmp')
  // env
  const webEnv = ctr(m, 'dsh-web').env
  const ev = (n) => { const e = webEnv.find((x) => x.name === n); return e ? e.value : undefined }
  eq(ev('NODE_USE_ENV_PROXY'), '1', label + ': NODE_USE_ENV_PROXY=1')
  eq(ev('DATA_MANAGER_HOST'), '127.0.0.1', label + ': DATA_MANAGER_HOST loopback')
  eq(ev('TERMINAL_MANAGER_HOST'), '127.0.0.1', label + ': TERMINAL_MANAGER_HOST loopback')
  eq(ev('DATA_MANAGER_MAX_WORKSPACE_GI'), '50', label + ': DATA_MANAGER_MAX_WORKSPACE_GI=50 (r83 self-service expansion cap)')
  eq(ev('DOCKER_HOST'), undefined, label + ': no DOCKER_HOST env')
  check('HTTP_PROXY' in webEnv.map((e) => e.name).reduce((a, k) => { a[k] = 1; return a }, {}), label + ': proxy env preserved')
  // 0.4.84 login-shell contract: dsh-web runs under /bin/bash -lc (a classic
  // user's .bashrc may contain bash-only function/eval syntax, which dash
  // aborts on); init-dsh-storage deliberately stays /bin/sh -lc.
  const webCtr = ctr(m, 'dsh-web')
  eq(JSON.stringify(webCtr.command.slice(0, 2)), JSON.stringify(['/bin/bash', '-lc']), label + ': dsh-web command uses /bin/bash -lc (0.4.84 login-shell fix)')
  check(webCtr.command[2] === 'cp /var/dsh/bin/create-server.sh /workspace/create-server.sh 2>/dev/null || true && /var/dsh/bin/dsh-startup.sh', label + ': dsh-web command still runs dsh-startup.sh')
  eq(JSON.stringify(init.command.slice(0, 2)), JSON.stringify(['/bin/sh', '-lc']), label + ': init-dsh-storage stays on /bin/sh -lc')
  // init script must not install or write rootfs
  const icmd = init.command[2]
  // Executable syntax gate: the init command is a single `/bin/sh -lc` string assembled with\n  // ' && ' joins, so a stray trailing ';' (e.g. from a conditional block) yields\n  // `/bin/sh: Syntax error: && unexpected` only at pod boot. Catch it here.
  const shSyntax = spawnSync('/bin/sh', ['-n'], { input: icmd, encoding: 'utf8' })
  check(shSyntax.status === 0, label + ': init command sh -n syntax: ' + String(shSyntax.stderr || '').trim().slice(0, 200))
  for (const bad of ['apt-get', 'useradd', 'groupadd', '/usr/local/bin', '/usr/lib/python', '/mnt/shared', '/mnt/user']) {
    check(!icmd.includes(bad), label + ': init command must not reference ' + bad)
  }
  check(icmd.includes('setpriv --clear-groups --reuid=$USER_INFO_UID --regid=$USER_INFO_GID'), label + ': init drops to runtime UID via setpriv')
  check(icmd.includes('RUN_AS_USER=""; if [ -n "$USER_INFO_UID" ]') && icmd.includes('[ "$(id -u)" = "0" ]'), label + ': init restores the root guard for forced-uid namespaces')
  check(icmd.includes('chown -R "$USER_INFO_UID:$USER_INFO_GID" /var/dsh/bin'), label + ': init re-owns stale root-owned /var/dsh/bin files')
  check(icmd.includes('rm -f /var/dsh/bin/dsh-startup.sh'), label + ': init removes stale root-owned startup launcher before writing')
  check(icmd.includes('chown -R "$USER_INFO_UID:$USER_INFO_GID" "$d"'), label + ': init chowns chart-owned PVC paths only')
  check(icmd.includes('base64 -d > /var/dsh/bin/dsh-startup.sh'), label + ': startup launcher written via base64')
  check(icmd.includes('/var/dsh/bin/dsh-startup.sh') && icmd.includes('chmod 0755'), label + ': startup launcher chmod as runtime UID')
  check(icmd.includes('for cmd in git curl base64 setpriv bash'), label + ': init fails loudly on missing tools')
  // ── decoded startup launcher ──
  const b64 = icmd.match(/echo ([A-Za-z0-9+/=]+) \| base64 -d > \/var\/dsh\/bin\/dsh-startup\.sh/)
  check(!!b64, label + ': startup launcher base64 present')
  const startup = b64 ? Buffer.from(b64[1], 'base64').toString('utf8') : ''
  const bashSyntax = spawnSync('/bin/bash', ['-n'], { input: startup, encoding: 'utf8' })
  check(bashSyntax.status === 0, label + ': startup launcher bash -n syntax: ' + String(bashSyntax.stderr || '').trim().slice(0, 200))
  check(startup.startsWith('#!/bin/bash\nset -e\n'), label + ': startup has shebang + set -e')
  check(startup.includes('-i 127.0.0.1'), label + ': ttyd binds 127.0.0.1')
  check(!startup.includes('0.0.0.0'), label + ': startup has no 0.0.0.0 bind')
  for (const bad of ['apt-get', 'useradd', 'groupadd', 'setpriv', 'EXTERNALLY-MANAGED']) {
    check(!startup.includes(bad), label + ': startup must not contain ' + bad)
  }
  check(!/ln -sf\s+\S+\s+\/usr\/local\/bin/.test(startup), label + ': startup must not write symlinks into /usr/local/bin')
  check(!/>\s*\/usr\/local\/bin/.test(startup), label + ': startup must not write files into /usr/local/bin')
  check(startup.includes('required command missing'), label + ': startup fails loudly on missing required commands')
  check(startup.includes('refusing to start with a missing toolchain'), label + ': startup aborts on missing toolchain')
  check(startup.includes('exec node /opt/preview/dsh_supervisor.mjs'), label + ': startup still launches supervisor')
  check(startup.includes('python3 /opt/preview/termd.py'), label + ': startup still launches termd/terminal stack')
}
// ===========================================================================
// 1b. Classic-user .bashrc regression (0.4.84 login shell)
// A classic unit's existing ~/.bashrc can contain bash-only function/eval
// syntax (`function foo() { …; }` / `eval 'function …'`). The chart's dsh-web
// login shell must parse it; /bin/sh (dash) aborts before dsh-startup.sh runs.
// This is the simplemind CrashLoopBackOff bug.
// ===========================================================================
{
  const regHome = fs.mkdtempSync(path.join(os.tmpdir(), 'dsh-bashrc-'))
  try {
    fs.writeFileSync(path.join(regHome, '.bash_profile'), '[ -f "$HOME/.bashrc" ] && . "$HOME/.bashrc"\n')
    fs.writeFileSync(path.join(regHome, '.profile'), '[ -f "$HOME/.bashrc" ] && . "$HOME/.bashrc"\n')
    fs.writeFileSync(path.join(regHome, '.bashrc'), [
      'export PATH="$HOME/.local/bin:/var/dsh/bin:/var/dsh/data/npm/bin:$PATH"',
      'function simplemind_prompt() { echo simplemind-prompt; }',
      "eval 'function simplemind_eval() { echo simplemind-eval; }'",
      '',
    ].join('\n'))
    const chosen = ctr(classicManifest, 'dsh-web').command[0]
    eq(chosen, '/bin/bash', 'dsh-web command must select /bin/bash as the login shell')
    const env = { HOME: regHome, PATH: '/usr/local/bin:/usr/bin:/bin' }
    const chosenRun = spawnSync(chosen, ['-lc', 'simplemind_prompt && simplemind_eval'], { encoding: 'utf8', env })
    eq(chosenRun.status, 0, 'chosen dsh-web shell (' + chosen + ') -lc must parse a bash-only .bashrc; stderr: ' + String(chosenRun.stderr || '').trim().slice(0, 200))
    check(String(chosenRun.stdout || '').includes('simplemind-prompt') && String(chosenRun.stdout || '').includes('simplemind-eval'), 'chosen dsh-web shell must run both bash-only functions; stdout: ' + String(chosenRun.stdout || '').trim().slice(0, 200))
    const shRun = spawnSync('/bin/sh', ['-lc', 'true'], { encoding: 'utf8', env })
    check(shRun.status !== 0, '/bin/sh -lc must fail on a bash-only .bashrc (dash is the old shell; regression baseline)')
    check(/Syntax error/i.test(String(shRun.stderr || '')), '/bin/sh -lc must fail with a syntax error; stderr: ' + String(shRun.stderr || '').trim().slice(0, 200))
  } finally {
    fs.rmSync(regHome, { recursive: true, force: true })
  }
}
// identity: platform = project uid/gid; classic = 1000:1000
eq(ctr(platformManifest, 'dsh-web').securityContext.runAsUser, 10000029, 'platform dsh-web uid = platform identity')
eq(ctr(platformManifest, 'dsh-web').securityContext.runAsGroup, 1001, 'platform dsh-web gid = platform identity')
eq(ctr(platformManifest, 'dsh-auth').securityContext.runAsUser, 10000029, 'platform auth uid = platform identity')
eq(ctr(classicManifest, 'dsh-web').securityContext.runAsUser, 1000, 'classic dsh-web uid 1000')
eq(ctr(classicManifest, 'dsh-web').securityContext.runAsGroup, 1000, 'classic dsh-web gid 1000')
const pEnv = ctr(platformManifest, 'dsh-web').env
eq(pEnv.find((e) => e.name === 'USER_INFO_UID').value, '10000029', 'platform USER_INFO_UID env')
eq(ctr(classicManifest, 'dsh-web').env.find((e) => e.name === 'USER_INFO_UID').value, '1000', 'classic USER_INFO_UID env defaults 1000')
check(platformManifest.spec.template.spec.volumes.some((v) => v.name === 'platform-shared'), 'platform mounts platform-shared')
check(!classicManifest.spec.template.spec.volumes.some((v) => v.name === 'platform-shared'), 'classic does not mount platform volumes')

// Router source must not carry dead DinD builders/specs.
for (const banned of ['ensureDindBroker', 'dindBrokerDeploymentManifest', 'dindContainerSpec', 'dindDaemonEnv', 'SYS_PTRACE', 'dockerHostForUnit', 'dockerSidecarHere', "name: 'DOCKER_HOST'"]) {
  check(!src.includes(banned), 'router source must not contain ' + banned)
}
check(src.includes('function sweepLegacyDind'), 'router defines sweepLegacyDind')
check(src.includes('async function restampAllUnits'), 'router defines restampAllUnits')
check(src.includes('function platformFromExistingDeployment'), 'router defines platformFromExistingDeployment')
check(src.includes('function deploymentHasDockerArtifacts'), 'router defines deploymentHasDockerArtifacts')
check(src.includes('const restampOnStart = true'), 'rendered router: restampOnStart defaults true')

// ===========================================================================
// 2. Per-unit NetworkPolicy: ingress (router -> 8082) + egress allowlist
// ===========================================================================
const np = mod.unitNetworkPolicyManifest('francesco-caliva', 'project-user-francesco-caliva')
eq(np.kind, 'NetworkPolicy', 'unit NP kind')
eq(np.metadata.name, mod.unitNetworkPolicyName('francesco-caliva'), 'unit NP name')
eq(np.metadata.namespace, 'project-user-francesco-caliva', 'unit NP namespace')
eq(np.metadata.labels['dsh-user-managed'], 'true', 'unit NP dsh-user-managed label (pre-delete cleanup)')
eq(JSON.stringify(np.spec.podSelector.matchLabels), JSON.stringify({ 'dsh-user-slug': 'francesco-caliva' }), 'unit NP pod selector')
eq(JSON.stringify(np.spec.policyTypes), JSON.stringify(['Ingress', 'Egress']), 'unit NP policyTypes must be [Ingress, Egress]')
eq(np.spec.ingress.length, 1, 'unit NP must have exactly one ingress rule')
const from = np.spec.ingress[0].from
eq(from.length, 1, 'unit NP must have exactly one ingress source')
eq(from[0].namespaceSelector.matchLabels['kubernetes.io/metadata.name'], 'dsh-web-helm', 'unit NP ingress from release namespace')
eq(JSON.stringify(from[0].podSelector.matchLabels), JSON.stringify({ 'dsh-role': 'router' }), 'unit NP ingress from dsh-role=router pod')
eq(JSON.stringify(np.spec.ingress[0].ports), JSON.stringify([{ protocol: 'TCP', port: 8082 }]), 'unit NP ingress port must be TCP/8082 only')
// egress: one CIDR rule + one rule per egressServices entry (allowPublicEgress false)
const egress = np.spec.egress
check(Array.isArray(egress) && egress.length >= 13, 'unit NP egress rules present')
eq(JSON.stringify(egress[0].to.map((t) => t.ipBlock.cidr)), JSON.stringify([
  '10.96.0.10/32', '10.96.0.196/32', '10.96.1.24/32', '10.96.0.251/32', '10.96.2.240/32', '10.96.2.239/32',
  '10.96.3.108/32', '10.96.1.247/32', '10.96.1.100/32', '10.96.1.173/32', '10.96.0.145/32', '10.96.3.219/32',
  '10.96.3.231/32', '10.79.90.173/32', '10.78.90.46/32',
]), 'unit NP allowedCidrs = DNS + live MCP/model ClusterIPs + proxy')
for (const forbidden of ['10.0.0.0/8', '172.16.0.0/12', '10.96.0.1/32', '10.96.0.1', '172.28.1.61/32', '172.28.1.62/32', '172.28.1.63/32', '0.0.0.0/0', '10.96.0.0/12']) {
  check(egress[0].to.every((t) => t.ipBlock.cidr !== forbidden), 'unit NP must not allow CIDR ' + forbidden)
}
const svcRules = egress.slice(1)
const svcMap = {}
for (const r of svcRules) {
  const m = r.to[0].namespaceSelector.matchLabels['kubernetes.io/metadata.name']
  svcMap[m] = { ports: r.ports.map((p) => p.protocol + '/' + p.port), pod: r.to[0].podSelector ? r.to[0].podSelector.matchLabels : null }
}
const expectSvc = {
  'kube-system': ['UDP/53', 'TCP/53'],
  'pcai-llm': ['TCP/9200'],
  'hpe-networking-mcp': ['TCP/8000'],
  'outlook-mcp': ['TCP/9104'],
  'litellm-0-4-12': ['TCP/4000'],
  'litellm': ['TCP/4000'],
  'trivy-mcp': ['TCP/8080'],
  'langfuse-v4': ['TCP/3000'],
  'ezapp-deploy-mcp': ['TCP/9090'],
  'applygate-mcp': ['TCP/9102'],
  'finance-mcp': ['TCP/8000'],
  'searxng-mcp': ['TCP/9090'],
}
for (const ns of Object.keys(expectSvc)) {
  check(!!svcMap[ns], 'unit NP egressServices missing namespace ' + ns)
  if (svcMap[ns]) eq(JSON.stringify(svcMap[ns].ports), JSON.stringify(expectSvc[ns]), 'unit NP egress ports for ' + ns)
}
eq(JSON.stringify(svcMap['kube-system'].pod), JSON.stringify({ 'k8s-app': 'kube-dns' }), 'DNS rule selects k8s-app=kube-dns pods')
for (const bad of ['k8s-mcp-ops', 'default', 'kube-system-other', 'istio-system']) {
  check(!svcMap[bad], 'unit NP egressServices must not include namespace ' + bad)
}
check(svcRules.every((r) => r.to.length === 1 && r.to[0].namespaceSelector), 'every egress service rule is namespace-scoped (post-DNAT-safe)')
const npClassic = mod.unitNetworkPolicyManifest('classic', 'dsh-web-helm')
eq(npClassic.metadata.namespace, 'dsh-web-helm', 'release-ns unit NP namespace')
eq(npClassic.spec.ingress[0].from[0].namespaceSelector.matchLabels['kubernetes.io/metadata.name'], 'dsh-web-helm', 'release-ns unit NP ingress from release namespace')
eq(npClassic.spec.podSelector.matchLabels['dsh-user-slug'], 'classic', 'release-ns unit NP pod selector')

// ===========================================================================
// 3. Service trim: 8082 only + exact-length convergence + router targets 8082
// ===========================================================================
const svc = mod.serviceSpec()
eq(JSON.stringify(svc.ports), JSON.stringify([{ name: 'http-preview', protocol: 'TCP', port: 8082, targetPort: 8082 }]), 'user Service must expose only http-preview:8082')
const legacyPorts = [
  { name: 'http', protocol: 'TCP', port: 8080, targetPort: 8082 },
  { name: 'http-preview', protocol: 'TCP', port: 8082, targetPort: 8082 },
  { name: 'ttyd', protocol: 'TCP', port: 7681, targetPort: 7681 },
  { name: 'data-manager', protocol: 'TCP', port: 7682, targetPort: 7682 },
  { name: 'term-mgr', protocol: 'TCP', port: 7683, targetPort: 7683 },
]
eq(mod.servicePortsMatch(legacyPorts, svc.ports), false, 'legacy 5-port Service must NOT match the 1-port desired spec (must PATCH)')
eq(mod.servicePortsMatch(svc.ports, svc.ports), true, 'single 8082 Service must match')
eq(mod.servicePortsMatch([{ name: 'http-preview', protocol: 'TCP', port: 8082, targetPort: 8082 }, { name: 'extra', protocol: 'TCP', port: 9999, targetPort: 9999 }], svc.ports), false, 'extra-port Service must NOT match (exact-length)')
eq(mod.servicePortsMatch([{ name: 'http-preview', protocol: 'TCP', port: 8082, targetPort: 8081 }], svc.ports), false, 'wrong targetPort must NOT match')
const names = { service: 'dsh-user-francesco-caliva-svc', namespace: 'project-user-francesco-caliva' }
eq(mod.targetForUserPath(names, '/x', '/francesco-caliva').port, 8082, 'targetForUserPath must target 8082')
eq(mod.targetForPassthrough(names, '/x').port, 8082, 'targetForPassthrough must target 8082')

// ===========================================================================
// 4. Startup sweep: brokers deleted, unit objects untouched, NO Deployment
//    patches (restamp is a separate, gated pass); Service trim; NP ensure;
//    dedup prefers platform unit.
// ===========================================================================
const REL = 'dsh-web-helm'
const reg = (users) => ({ data: { users: Buffer.from(JSON.stringify(users)).toString('base64') } })
const unitDep = (name, ns, slug) => ({ metadata: { name, namespace: ns, labels: { app: 'dsh-user', 'dsh-user-managed': 'true', 'dsh-user-slug': slug } } })
const brokerDep = (name, ns) => ({ metadata: { name, namespace: ns, labels: { app: 'dsh-web-helm', 'dsh-user-managed': 'true', 'dsh-dind-broker': 'true', 'dsh-dind-slug': 'alice' } } })
const svcExisting = (name, ns, slug, ports) => ({ metadata: { name, namespace: ns, labels: { app: 'dsh-user', 'dsh-user-managed': 'true', 'dsh-user-slug': slug } }, spec: { type: 'ClusterIP', selector: { 'dsh-user-slug': slug }, ports } })
mod.__reset([
  { method: 'GET', match: '/apis/networking.k8s.io/v1/namespaces/' + REL + '/networkpolicies', reply: { items: [
    { metadata: { name: 'dsh-dind-alice-netpol', namespace: REL, labels: { 'dsh-dind-broker': 'true' } } },
    { metadata: { name: 'legacy-dind-np', namespace: REL, labels: { 'dsh-dind-broker': 'true' } } },
    { metadata: { name: 'dsh-user-np-classic', namespace: REL, labels: { 'dsh-user-managed': 'true' } } },
  ] } },
  { method: 'GET', match: '/api/v1/namespaces/' + REL + '/services', reply: { items: [
    { metadata: { name: 'dsh-dind-alice-svc', namespace: REL, labels: { 'dsh-dind-broker': 'true' } } },
    { metadata: { name: 'dsh-user-classic-svc', namespace: REL, labels: { 'dsh-user-managed': 'true', 'dsh-user-slug': 'classic' } } },
    { metadata: { name: 'dsh-user-dup-svc', namespace: REL, labels: { 'dsh-user-managed': 'true', 'dsh-user-slug': 'dup' } } },
    { metadata: { name: 'dsh-web-helm-svc', namespace: REL, labels: { app: 'dsh-web-helm' } } },
  ] } },
  { method: 'GET', match: '/apis/apps/v1/namespaces/' + REL + '/deployments', reply: { items: [
    brokerDep('dsh-dind-alice', REL),
    unitDep('dsh-user-classic', REL, 'classic'),
    unitDep('dsh-user-dup', REL, 'dup'),
    { metadata: { name: 'dsh-web-helm', namespace: REL, labels: { app: 'dsh-web-helm' } } },
  ] } },
  { method: 'GET', match: (p) => p.startsWith('/apis/apps/v1/deployments?labelSelector='), reply: { items: [
    brokerDep('dsh-dind-alice', REL),
    unitDep('dsh-user-classic', REL, 'classic'),
    unitDep('dsh-user-dup', REL, 'dup'),
    unitDep('dsh-user-dup', 'project-user-dup', 'dup'),
    unitDep('dsh-user-francesco-caliva', 'project-user-francesco-caliva', 'francesco-caliva'),
  ] } },
  { method: 'GET', match: '/api/v1/namespaces/' + REL + '/services/dsh-user-classic-svc', reply: svcExisting('dsh-user-classic-svc', REL, 'classic', legacyPorts) },
  { method: 'GET', match: '/api/v1/namespaces/project-user-francesco-caliva/services/dsh-user-francesco-caliva-svc', reply: svcExisting('dsh-user-francesco-caliva-svc', 'project-user-francesco-caliva', 'francesco-caliva', legacyPorts) },
  { method: 'GET', match: '/api/v1/namespaces/project-user-dup/services/dsh-user-dup-svc', reply: svcExisting('dsh-user-dup-svc', 'project-user-dup', 'dup', [{ name: 'http-preview', protocol: 'TCP', port: 8082, targetPort: 8082 }]) },
])
const origLog = console.log
const sweepLogs = []
console.log = (...args) => { sweepLogs.push(args.join(' ')) }
try { await mod.sweepLegacyDind() } finally { console.log = origLog }
const calls = mod.__getCalls()
const clean = (c) => c.path.split('?')[0]
const deletes = calls.filter((c) => c.method === 'DELETE').map(clean)
const patches = calls.filter((c) => c.method === 'PATCH')
const posts = calls.filter((c) => c.method === 'POST')
const depPatches = patches.filter((c) => c.path.includes('/deployments/'))
eq(depPatches.length, 0, 'sweepLegacyDind must NEVER PATCH Deployments (restamp is a separate gated pass)')
const npPatches = patches.filter((c) => c.path.includes('/networkpolicies/'))
eq(npPatches.length, 0, 'sweep must not PATCH NPs that do not exist (creates them instead)')
check(posts.length > 0 && posts.every((c) => clean(c).endsWith('/networkpolicies')), 'sweep POSTs only NetworkPolicies: ' + JSON.stringify(posts.map(clean)))
for (const p of [
  '/apis/networking.k8s.io/v1/namespaces/' + REL + '/networkpolicies/dsh-dind-alice-netpol',
  '/apis/networking.k8s.io/v1/namespaces/' + REL + '/networkpolicies/legacy-dind-np',
  '/api/v1/namespaces/' + REL + '/services/dsh-dind-alice-svc',
  '/apis/apps/v1/namespaces/' + REL + '/deployments/dsh-dind-alice',
]) check(deletes.includes(p), 'sweep must delete legacy broker ' + p)
for (const bad of [
  '/apis/networking.k8s.io/v1/namespaces/' + REL + '/networkpolicies/dsh-user-np-classic',
  '/api/v1/namespaces/' + REL + '/services/dsh-user-classic-svc',
  '/apis/apps/v1/namespaces/' + REL + '/deployments/dsh-user-classic',
  '/apis/apps/v1/namespaces/' + REL + '/deployments/dsh-web-helm',
]) check(!deletes.includes(bad), 'sweep must NOT delete ' + bad)
const svcPatches = patches.map((c) => ({ path: c.path, ports: c.body && c.body.spec && c.body.spec.ports, selector: c.body && c.body.spec && c.body.spec.selector }))
eq(svcPatches.length, 2, 'sweep PATCHes exactly the two legacy-port unit Services')
for (const p of svcPatches) {
  eq(JSON.stringify(p.ports), JSON.stringify([{ name: 'http-preview', protocol: 'TCP', port: 8082, targetPort: 8082 }]), 'Service trim PATCH ports for ' + p.path)
  check(!!p.selector && !!p.selector['dsh-user-slug'], 'Service trim PATCH keeps dsh-user-slug selector for ' + p.path)
}
for (const p of [
  '/apis/apps/v1/namespaces/' + REL + '/deployments/dsh-user-dup',
  '/api/v1/namespaces/' + REL + '/services/dsh-user-dup-svc',
  '/apis/networking.k8s.io/v1/namespaces/' + REL + '/networkpolicies/dsh-user-np-dup',
  '/apis/coordination.k8s.io/v1/namespaces/' + REL + '/leases/dsh-user-dup',
]) check(deletes.includes(p), 'dedup must retire classic duplicate: ' + p)
check(!deletes.some((p) => p.startsWith('/apis/apps/v1/namespaces/project-user-')), 'sweep must not delete anything in project namespaces')
const npPosts = posts.filter((c) => clean(c).endsWith('/networkpolicies'))
const posted = npPosts.map((c) => ({ ns: c.path.split('/namespaces/')[1].split('/')[0], manifest: c.body }))
const byNsName = new Map(posted.map((p) => [p.ns + '/' + p.manifest.metadata.name, p]))
for (const key of ['dsh-web-helm/dsh-user-np-classic', 'project-user-francesco-caliva/dsh-user-np-francesco-caliva', 'project-user-dup/dsh-user-np-dup']) {
  check(byNsName.has(key), 'sweep must ensure per-unit NP ' + key)
}
check(!byNsName.has('dsh-web-helm/dsh-user-np-dup'), 'retired classic duplicate must not get an NP')
check(!byNsName.has('dsh-web-helm/dsh-user-np-alice'), 'broker deployment must not get a unit NP')
for (const [key, p] of byNsName) {
  const spec = p.manifest.spec
  eq(JSON.stringify(spec.policyTypes), JSON.stringify(['Ingress', 'Egress']), key + ': policyTypes ingress+egress')
  check(Array.isArray(spec.egress) && spec.egress.length >= 13, key + ': egress allowlist rules present')
  eq(spec.podSelector.matchLabels['dsh-user-slug'], p.manifest.metadata.labels['dsh-user-slug'], key + ': pod selector uses dsh-user-slug')
  eq(spec.ingress.length, 1, key + ': one ingress rule')
  eq(spec.ingress[0].from[0].namespaceSelector.matchLabels['kubernetes.io/metadata.name'], REL, key + ': ingress from release namespace')
  eq(spec.ingress[0].from[0].podSelector.matchLabels['dsh-role'], 'router', key + ': ingress from dsh-role=router')
  eq(JSON.stringify(spec.ingress[0].ports), JSON.stringify([{ protocol: 'TCP', port: 8082 }]), key + ': ingress port 8082')
}
check(sweepLogs.some((l) => l.includes('[dind-cleanup] deleted legacy broker networkpolicies/dsh-dind-alice-netpol')), 'sweep logs broker deletion')
check(sweepLogs.some((l) => l.includes('[unit-dedup]') && l.includes('PVCs kept')), 'sweep logs duplicate cleanup')

// ensureUnitNetworkPolicy creates when absent and PATCHes when present.
mod.__reset([])
await mod.ensureUnitNetworkPolicy('newuser', 'project-user-newuser')
let c2 = mod.__getCalls()
const npCreate = c2.find((c) => c.method === 'POST' && c.path === '/apis/networking.k8s.io/v1/namespaces/project-user-newuser/networkpolicies')
check(!!npCreate && npCreate.body.metadata.name === 'dsh-user-np-newuser', 'ensureUnitNetworkPolicy creates NP in the unit namespace')
check(!!npCreate && JSON.stringify(npCreate.body.spec.policyTypes) === JSON.stringify(['Ingress', 'Egress']), 'created NP has ingress+egress policyTypes')
mod.__reset([{ method: 'GET', match: '/apis/networking.k8s.io/v1/namespaces/project-user-newuser/networkpolicies/dsh-user-np-newuser', reply: { metadata: { name: 'dsh-user-np-newuser' } } }])
await mod.ensureUnitNetworkPolicy('newuser', 'project-user-newuser')
c2 = mod.__getCalls()
check(c2.some((c) => c.method === 'PATCH' && c.path === '/apis/networking.k8s.io/v1/namespaces/project-user-newuser/networkpolicies/dsh-user-np-newuser'), 'ensureUnitNetworkPolicy PATCHes existing NP spec')
check(!c2.some((c) => c.method === 'POST'), 'ensureUnitNetworkPolicy does not POST when NP exists')

// ===========================================================================
// 5. Startup re-stamp sweep: converges ALL units, preserves platform identity
//    + claims, nulls the docker annotation, skips brokers/duplicates, logs,
//    keeps going after a per-unit failure, is a no-op for current units.
// ===========================================================================
const PNS = 'project-user-francesco-caliva'
const SHARED = 'dsh-web-helm-shared-xns-pvc'
const oldDep = (o) => {
  const ann = {
    'sidecar.istio.io/inject': 'false',
    'dsh-web-helm/user-template-version': o.version || 'dsh-web-v79-dind-classic-0.2.2-rc.5-0.2.2-rc.5-dind',
    'dsh-web-helm/platform-mounts': o.platform ? 'mounted' : 'off',
    'dsh-web-helm/claims': o.ws + ',' + o.st + ',' + SHARED,
  }
  if (o.docker !== false) ann['dsh-web-helm/docker'] = 'tcp://dsh-dind-' + o.slug + '-svc.dsh-web-helm.svc.cluster.local:2375'
  const env = []
  if (o.platform) {
    env.push({ name: 'USER_INFO_UID', value: '10000029' }, { name: 'USER_INFO_GID', value: '1001' }, { name: 'USER_INFO_USERNAME', value: 'francesco-caliva' }, { name: 'USER_INFO_GROUP', value: 'francesco-caliva' }, { name: 'USER_INFO_HOMEDIR', value: '/home/francesco-caliva' })
  }
  if (o.docker !== false) env.push({ name: 'DOCKER_HOST', value: 'tcp://dsh-dind-' + o.slug + '-svc.dsh-web-helm.svc.cluster.local:2375' })
  const containers = [{ name: 'dsh-web', image: 'ghcr.io/ai-solution-eng/deepseek-harness:0.2.2-rc.5-dind', env, securityContext: { capabilities: { add: ['SYS_PTRACE'] } } }, { name: 'dsh-preview-proxy', image: 'nginx:1.27-alpine', env: [] }, { name: 'dsh-auth', image: 'ghcr.io/ai-solution-eng/deepseek-harness:0.2.2-rc.5-dind', env: [] }]
  if (o.docker !== false) containers.push({ name: 'docker-dind', image: 'docker:28-dind', env: [], securityContext: { privileged: true, runAsUser: 0 } })
  const volumes = [
    { name: 'personal-workspace', persistentVolumeClaim: { claimName: o.ws } },
    { name: 'shared-workspace', persistentVolumeClaim: { claimName: SHARED } },
    { name: 'state', persistentVolumeClaim: { claimName: o.st } },
  ]
  if (o.docker !== false) volumes.push({ name: 'docker-data', emptyDir: { sizeLimit: '50Gi' } })
  if (o.platform) volumes.push({ name: 'platform-shared', persistentVolumeClaim: { claimName: 'kubeflow-shared-pvc' } }, { name: 'platform-user', persistentVolumeClaim: { claimName: 'user-pvc' } })
  return {
    metadata: { name: 'dsh-user-' + o.slug, namespace: o.ns, labels: { app: 'dsh-user', 'dsh-user-managed': 'true', 'dsh-user-slug': o.slug } },
    spec: { strategy: { type: 'Recreate' }, template: { metadata: { labels: { app: 'dsh-user', 'dsh-user-managed': 'true', 'dsh-user-role': 'preview', 'dsh-user-slug': o.slug }, annotations: ann }, spec: { containers, volumes } } },
  }
}
const deps = {
  francesco: oldDep({ slug: 'francesco-caliva', ns: PNS, platform: true, ws: 'dsh-v2-ws-francesco-caliva', st: 'dsh-v2-st-francesco-caliva' }),
  classic: oldDep({ slug: 'classic', ns: REL, ws: 'dsh-v2-ws-classic', st: 'dsh-v2-st-classic' }),
  dupClassic: oldDep({ slug: 'dup', ns: REL, ws: 'dsh-v2-ws-dup-old', st: 'dsh-v2-st-dup-old' }),
  dupPlatform: oldDep({ slug: 'dup', ns: 'project-user-dup', platform: false, ws: 'dsh-v2-ws-dup', st: 'dsh-v2-st-dup' }),
  fail: oldDep({ slug: 'fail', ns: 'project-user-fail', ws: 'dsh-v2-ws-fail', st: 'dsh-v2-st-fail' }),
  current: oldDep({ slug: 'current', ns: 'project-user-current', ws: 'dsh-v2-ws-current', st: 'dsh-v2-st-current', docker: false, version: mod.userTemplateVersion }),
}
const restampRoutes = [
  { method: 'GET', match: (p) => p.startsWith('/apis/apps/v1/deployments?labelSelector='), reply: { items: [deps.francesco, deps.classic, deps.dupClassic, deps.dupPlatform, brokerDep('dsh-dind-alice', REL), deps.fail, deps.current] } },
  { method: 'GET', match: '/apis/apps/v1/namespaces/' + PNS + '/deployments/dsh-user-francesco-caliva', reply: deps.francesco },
  { method: 'GET', match: '/apis/apps/v1/namespaces/' + REL + '/deployments/dsh-user-classic', reply: deps.classic },
  { method: 'GET', match: '/apis/apps/v1/namespaces/project-user-dup/deployments/dsh-user-dup', reply: deps.dupPlatform },
  { method: 'GET', match: '/apis/apps/v1/namespaces/project-user-fail/deployments/dsh-user-fail', error: 500 },
  { method: 'GET', match: '/apis/apps/v1/namespaces/project-user-current/deployments/dsh-user-current', reply: deps.current },
]
mod.__reset(restampRoutes)
const restampLogs = []
const origErr = console.error
console.log = (...args) => { restampLogs.push(args.join(' ')) }
console.error = (...args) => { restampLogs.push(args.join(' ')) }
try { await mod.restampAllUnits() } finally { console.log = origLog; console.error = origErr }
const rc = mod.__getCalls()
const rPatches = rc.filter((c) => c.method === 'PATCH' && c.path.includes('/deployments/'))
const rDepPosts = rc.filter((c) => c.method === 'POST' && c.path.includes('/deployments'))
eq(rDepPosts.length, 0, 'restamp does not create Deployments')
const rSharedPvcPosts = rc.filter((c) => c.method === 'POST' && c.path.endsWith('/persistentvolumeclaims') && c.body && c.body.metadata && c.body.metadata.name === 'dsh-web-helm-shared-xns-pvc')
check(rSharedPvcPosts.some((c) => c.path.includes('/namespaces/' + PNS + '/')), 'restamp ensures missing shared-xns PVC in platform namespace')
check(rSharedPvcPosts.some((c) => c.path.includes('/namespaces/' + REL + '/')), 'restamp ensures missing shared-xns PVC in release namespace')
const patchedPaths = rPatches.map((c) => c.path)
eq(patchedPaths.length, 3, 'restamp PATCHes exactly 3 unit Deployments (platform, classic, platform dup): ' + JSON.stringify(patchedPaths))
check(has(patchedPaths, '/apis/apps/v1/namespaces/' + PNS + '/deployments/dsh-user-francesco-caliva'), 'restamp patches platform unit dsh-user-francesco-caliva')
check(has(patchedPaths, '/apis/apps/v1/namespaces/' + REL + '/deployments/dsh-user-classic'), 'restamp patches classic unit dsh-user-classic')
check(has(patchedPaths, '/apis/apps/v1/namespaces/project-user-dup/deployments/dsh-user-dup'), 'restamp patches platform dup unit')
check(!has(patchedPaths, '/apis/apps/v1/namespaces/' + REL + '/deployments/dsh-user-dup'), 'restamp must NOT patch the classic duplicate being retired')
check(!patchedPaths.some((p) => p.includes('dsh-dind-')), 'restamp must not touch brokers')
check(!has(patchedPaths, '/apis/apps/v1/namespaces/project-user-current/deployments/dsh-user-current'), 'restamp leaves an already-current unit untouched')
check(!has(patchedPaths, '/apis/apps/v1/namespaces/project-user-fail/deployments/dsh-user-fail'), 'restamp did not patch the failing unit')
const now = Date.now()
for (const p of rPatches) {
  const tpl = p.body.spec.template
  const ann = tpl.metadata.annotations
  eq(tpl.metadata.annotations['dsh-web-helm/user-template-version'], mod.userTemplateVersion, 'restamp PATCH sets new template version for ' + p.path)
  check('dsh-web-helm/docker' in ann, 'restamp PATCH includes the obsolete docker annotation key for ' + p.path)
  eq(ann['dsh-web-helm/docker'], null, 'restamp PATCH nulls the docker annotation for ' + p.path)
  eq(p.body.spec.strategy.type, 'Recreate', 'restamp PATCH keeps Recreate strategy for ' + p.path)
  const ps = tpl.spec
  eq(ps.automountServiceAccountToken, false, 'restamp template automount false for ' + p.path)
  eq(ps.serviceAccountName, 'default', 'restamp template SA default for ' + p.path)
  check(!ps.containers.some((c) => c.name === 'docker-dind'), 'restamp template has no docker-dind for ' + p.path)
  check(!ps.containers.some((c) => (c.env || []).some((e) => e.name === 'DOCKER_HOST')), 'restamp template has no DOCKER_HOST for ' + p.path)
  check(!(ps.volumes || []).some((v) => v.name === 'docker-data'), 'restamp template has no docker-data for ' + p.path)
  check(ps.containers.every((c) => c.name === 'dsh-web' || c.name === 'dsh-preview-proxy' || c.name === 'dsh-auth'), 'restamp template containers are the 3 hardened ones for ' + p.path)
  check(!JSON.stringify(ps).includes('SYS_PTRACE'), 'restamp template has no SYS_PTRACE for ' + p.path)
  const web = ps.containers.find((c) => c.name === 'dsh-web')
  eq(web.securityContext.runAsNonRoot, true, 'restamp web non-root for ' + p.path)
  eq(web.securityContext.readOnlyRootFilesystem, true, 'restamp web RO rootfs for ' + p.path)
}
const fp = rPatches.find((c) => c.path.includes('francesco-caliva'))
const fWeb = fp.body.spec.template.spec.containers.find((c) => c.name === 'dsh-web')
eq(fWeb.securityContext.runAsUser, 10000029, 'restamp preserves platform UID 10000029')
eq(fWeb.securityContext.runAsGroup, 1001, 'restamp preserves platform GID 1001')
check(fp.body.spec.template.spec.volumes.some((v) => v.name === 'platform-shared' && v.persistentVolumeClaim.claimName === 'kubeflow-shared-pvc'), 'restamp preserves platform-shared mount')
check(fp.body.spec.template.spec.volumes.some((v) => v.name === 'platform-user' && v.persistentVolumeClaim.claimName === 'user-pvc'), 'restamp preserves platform-user mount')
check(fp.body.spec.template.spec.volumes.some((v) => v.name === 'personal-workspace' && v.persistentVolumeClaim.claimName === 'dsh-v2-ws-francesco-caliva'), 'restamp preserves workspace claim')
check(fp.body.spec.template.spec.volumes.some((v) => v.name === 'state' && v.persistentVolumeClaim.claimName === 'dsh-v2-st-francesco-caliva'), 'restamp preserves state claim')
eq(fp.body.spec.template.metadata.annotations['dsh-web-helm/platform-mounts'], 'mounted', 'restamp keeps platform-mounts mounted')
eq(fp.body.spec.template.metadata.annotations['dsh-web-helm/claims'], 'dsh-v2-ws-francesco-caliva,dsh-v2-st-francesco-caliva,' + SHARED, 'restamp keeps claims annotation')
const cp = rPatches.find((c) => c.path.includes('dsh-user-classic'))
const cWeb = cp.body.spec.template.spec.containers.find((c) => c.name === 'dsh-web')
eq(cWeb.securityContext.runAsUser, 1000, 'restamp classic unit gets runtime UID 1000')
eq(cWeb.securityContext.runAsGroup, 1000, 'restamp classic unit gets runtime GID 1000')
eq(cWeb.env.find((e) => e.name === 'USER_INFO_UID').value, '1000', 'restamp classic unit stamps USER_INFO_UID 1000')
check(!cp.body.spec.template.spec.volumes.some((v) => v.name === 'platform-shared'), 'restamp classic unit has no platform volumes')
eq(cp.body.spec.template.metadata.annotations['dsh-web-helm/platform-mounts'], 'off', 'restamp classic keeps platform-mounts off')
// NP + Service ensured for every processed unit
const rNpPosts = rc.filter((c) => c.method === 'POST' && c.path.endsWith('/networkpolicies'))
const rNpKeys = rNpPosts.map((c) => c.path.split('/namespaces/')[1].split('/')[0] + '/' + c.body.metadata.name)
for (const key of [PNS + '/dsh-user-np-francesco-caliva', REL + '/dsh-user-np-classic', 'project-user-dup/dsh-user-np-dup', 'project-user-current/dsh-user-np-current']) {
  check(has(rNpKeys, key), 'restamp ensures NP ' + key)
}
check(!has(rNpKeys, REL + '/dsh-user-np-dup'), 'restamp does not ensure NP for the retiring classic duplicate')
const rSvcPosts = rc.filter((c) => c.method === 'POST' && c.path.endsWith('/services'))
check(rSvcPosts.length >= 4, 'restamp ensures unit Services')
check(restampLogs.some((l) => l.includes('[restamp] ' + PNS + '/dsh-user-francesco-caliva: dsh-web-v79-dind-classic')), 'restamp logs old -> new for platform unit')
check(restampLogs.some((l) => l.includes('skipping release-namespace duplicate')), 'restamp logs skipped classic duplicate')
check(restampLogs.some((l) => l.includes('[restamp] project-user-fail/dsh-user-fail failed:')), 'restamp logs per-unit failure and continues')
check(restampLogs.some((l) => l.includes('[restamp] done: 3 rolled, 1 already current, 1 failed (of 6)')), 'restamp summary: 3 rolled, 1 current, 1 failed of 6 units; got: ' + JSON.stringify(restampLogs.filter((l) => l.includes('[restamp]'))))
// upsert convergence on docker-annotation-only drift (current version, no other docker artifacts)
const driftDep = oldDep({ slug: 'drift', ns: PNS, ws: 'dsh-v2-ws-drift', st: 'dsh-v2-st-drift', docker: false, version: mod.userTemplateVersion })
driftDep.spec.template.metadata.annotations['dsh-web-helm/docker'] = 'none'
mod.__reset([{ method: 'GET', match: '/apis/apps/v1/namespaces/' + PNS + '/deployments/dsh-user-drift', reply: driftDep }])
const driftManifest = mod.userDeploymentManifest({ name: 'dsh-user-drift', workspaceClaim: 'dsh-v2-ws-drift', stateClaim: 'dsh-v2-st-drift', slug: 'drift', unitNs: PNS })
await mod.upsertUserDeployment('dsh-user-drift', driftManifest)
const driftPatch = mod.__getCalls().find((c) => c.method === 'PATCH')
check(!!driftPatch, 'upsertUserDeployment converges a current-version unit that still carries the docker annotation')
if (driftPatch) eq(driftPatch.body.spec.template.metadata.annotations['dsh-web-helm/docker'], null, 'upsert PATCH nulls the stale docker annotation')

// restampOnStart=false: router still sweeps/NPs/trims, but patches NO unit Deployments
if (offPath) {
  const offSrc = fs.readFileSync(offPath, 'utf8')
  check(offSrc.includes('const restampOnStart = false'), 'restamp-off render: restampOnStart=false')
  let so = stubCommon(offSrc)
  so = so.replace(/server\.listen\(8080, '0\.0\.0\.0', \(\) => \{\n\s*console\.log\('dsh router listening on 0\.0\.0\.0:8080'\)\n\s*\}\)\n/, '')
  so += harness
  const offTestable = path.join(outDir, 'router-restamp-off-testable.mjs')
  fs.writeFileSync(offTestable, so)
  const offMod = await import(pathToFileURL(offTestable).href)
  eq(offMod.userTemplateVersion, EXPECTED_VERSION, 'restamp-off render still has the same new template version (new resolves get it)')
  offMod.__reset(restampRoutes)
  const offLogs = []
  console.log = (...args) => { offLogs.push(args.join(' ')) }
  try { await offMod.restampAllUnits() } finally { console.log = origLog }
  const offCalls = offMod.__getCalls()
  eq(offCalls.length, 0, 'restampOnStart=false: restampAllUnits makes ZERO API calls (no unit Deployments patched)')
  check(offLogs.some((l) => l.includes('[restamp] skipped: rollout.restampOnStart=false')), 'restampOnStart=false: logs an explicit skip')
  // existing-unit upsert (reconcile path) is also a no-op when restampOnStart=false
  offMod.__reset([{ method: 'GET', match: '/apis/apps/v1/namespaces/' + PNS + '/deployments/dsh-user-francesco-caliva', reply: deps.francesco }])
  const offManifest = offMod.userDeploymentManifest({ name: 'dsh-user-francesco-caliva', workspaceClaim: 'dsh-v2-ws-francesco-caliva', stateClaim: 'dsh-v2-st-francesco-caliva', slug: 'francesco-caliva', unitNs: PNS, platform, ownerRefs: null })
  await offMod.upsertUserDeployment('dsh-user-francesco-caliva', offManifest)
  const offUpsertCalls = offMod.__getCalls()
  eq(offUpsertCalls.filter((c) => c.method === 'PATCH').length, 0, 'restampOnStart=false: existing-unit upsert makes no PATCH (no unit restart on login)')
  // a brand-new unit still gets the hardened template (POST)
  offMod.__reset([])
  await offMod.upsertUserDeployment('dsh-user-newbie', offMod.userDeploymentManifest({ name: 'dsh-user-newbie', workspaceClaim: 'dsh-v2-ws-newbie', stateClaim: 'dsh-v2-st-newbie', slug: 'newbie', ownerRefs: null }))
  const offNew = offMod.__getCalls().find((c) => c.method === 'POST' && c.path === '/apis/apps/v1/namespaces/dsh-web-helm/deployments')
  check(!!offNew && offNew.body.spec.template.spec.automountServiceAccountToken === false, 'restampOnStart=false: newly created units still get the hardened template')
  // the sweep still runs and never patches Deployments
  offMod.__reset([
    { method: 'GET', match: '/apis/networking.k8s.io/v1/namespaces/' + REL + '/networkpolicies', reply: { items: [] } },
    { method: 'GET', match: '/api/v1/namespaces/' + REL + '/services', reply: { items: [] } },
    { method: 'GET', match: '/apis/apps/v1/namespaces/' + REL + '/deployments', reply: { items: [] } },
    { method: 'GET', match: (p) => p.startsWith('/apis/apps/v1/deployments?labelSelector='), reply: { items: [deps.classic] } },
    { method: 'GET', match: '/api/v1/namespaces/' + REL + '/services/dsh-user-classic-svc', reply: svcExisting('dsh-user-classic-svc', REL, 'classic', legacyPorts) },
  ])
  const offSweepLogs = []
  console.log = (...args) => { offSweepLogs.push(args.join(' ')) }
  try { await offMod.sweepLegacyDind() } finally { console.log = origLog }
  const offSweep = offMod.__getCalls()
  check(offSweep.some((c) => c.method === 'PATCH' && c.path === '/api/v1/namespaces/' + REL + '/services/dsh-user-classic-svc'), 'restampOnStart=false: sweep still trims unit Service to 8082')
  check(!offSweep.some((c) => c.method === 'PATCH' && c.path.includes('/deployments/')), 'restampOnStart=false: sweep still patches ZERO Deployments')
}

// ===========================================================================
// 6. Platform context: PVC 404 = absent; other errors throw (fail closed)
// ===========================================================================
mod.__reset([
  { method: 'GET', match: '/api/v1/namespaces/project-user-pvc500/configmaps/project-info', reply: { data: { uid: '10000029', gid: '1001', user: 'pvc500', group: 'pvc500', homedir: '/home/pvc500' } } },
  { method: 'GET', match: '/api/v1/namespaces/project-user-pvc500/persistentvolumeclaims/kubeflow-shared-pvc', error: 500 },
  { method: 'GET', match: '/api/v1/namespaces/project-user-pvc500/persistentvolumeclaims/user-pvc', reply: { status: { phase: 'Bound' } } },
])
let threw = null
try { await mod.platformContextForUser('pvc500') } catch (error) { threw = error }
check(!!threw, 'PVC 500 must throw (fail closed), not return null / fall back to classic')
mod.__reset([
  { method: 'GET', match: '/api/v1/namespaces/project-user-pvc500/configmaps/project-info', reply: { data: { uid: '10000029', gid: '1001', user: 'pvc500', group: 'pvc500', homedir: '/home/pvc500' } } },
  { method: 'GET', match: '/api/v1/namespaces/project-user-pvc500/persistentvolumeclaims/kubeflow-shared-pvc', reply: { status: { phase: 'Bound' } } },
  { method: 'GET', match: '/api/v1/namespaces/project-user-pvc500/persistentvolumeclaims/user-pvc', reply: { status: { phase: 'Bound' } } },
])
let ctx = null
try { ctx = await mod.platformContextForUser('pvc500') } catch (error) { threw = error }
check(!!ctx && ctx.unitNamespace === 'project-user-pvc500' && ctx.volumesMounted === true, 'retry after failed PVC fetch resolves the platform context')
mod.__reset([
  { method: 'GET', match: '/api/v1/namespaces/project-user-pvc404/configmaps/project-info', reply: { data: { uid: '10000029', gid: '1001', user: 'pvc404', group: 'pvc404', homedir: '/home/pvc404' } } },
])
const ctx404 = await mod.platformContextForUser('pvc404')
check(!!ctx404 && ctx404.volumesMounted === false, 'PVC 404 = absent (volumesMounted false), not an error')
mod.__reset([{ method: 'GET', match: '/api/v1/namespaces/project-user-ns403/configmaps/project-info', error: 403 }])
threw = null
try { await mod.platformContextForUser('ns403') } catch (error) { threw = error }
check(!!threw, 'project-info 403 must throw (fail closed)')
mod.__reset([])
eq(await mod.platformContextForUser('nons'), null, 'project-info 404 returns null (not provisioned)')

// ===========================================================================
// 7. Platform adoption gated on platformEnabled && isSsoUser (behavioral)
// ===========================================================================
mod.__reset([
  { method: 'GET', match: '/api/v1/namespaces/' + REL + '/secrets/dsh-web-helm-users', reply: reg({ mallory: { sso: false, slug: 'mallory' } }) },
  { method: 'GET', match: '/api/v1/namespaces/project-user-mallory/configmaps/project-info', reply: { data: { uid: '10000029', gid: '1001', user: 'mallory', group: 'mallory', homedir: '/home/mallory' } } },
])
const malloryEnv = await mod.resolveUserEnvironment('mallory')
eq(malloryEnv.names.namespace, 'dsh-web-helm', 'non-SSO user must stay in the release namespace')
const malloryCalls = mod.__getCalls()
check(!malloryCalls.some((c) => c.path.includes('project-user-mallory')), 'non-SSO user must not trigger platform namespace adoption/API calls')
const malloryPost = malloryCalls.find((c) => c.method === 'POST' && c.path === '/apis/apps/v1/namespaces/dsh-web-helm/deployments')
check(!!malloryPost, 'non-SSO user unit created in release namespace')
if (malloryPost) {
  const ms = malloryPost.body.spec.template.spec
  eq(ms.automountServiceAccountToken, false, 'reconcile-created unit: automount false')
  eq(ms.containers.find((c) => c.name === 'dsh-web').securityContext.runAsUser, 1000, 'reconcile-created classic unit: uid 1000')
  check(!JSON.stringify(malloryPost.body).includes('DOCKER_HOST'), 'reconcile-created unit: no DOCKER_HOST')
}
check(malloryCalls.some((c) => c.method === 'POST' && c.path === '/apis/networking.k8s.io/v1/namespaces/dsh-web-helm/networkpolicies' && c.body.metadata.name === 'dsh-user-np-mallory'), 'non-SSO reconcile ensures per-unit NP in release namespace')
check(!malloryCalls.some((c) => c.method === 'PATCH' && c.path.includes('/deployments/')), 'reconcile must not PATCH an existing unit Deployment on template')

mod.__reset([
  { method: 'GET', match: '/api/v1/namespaces/' + REL + '/secrets/dsh-web-helm-users', reply: reg({ bob: { sso: true, slug: 'bob' } }) },
  { method: 'GET', match: '/api/v1/namespaces/project-user-bob/configmaps/project-info', reply: { data: { uid: '10000029', gid: '1001', user: 'bob', group: 'bob', homedir: '/home/bob' } } },
  { method: 'GET', match: '/api/v1/namespaces/project-user-bob/persistentvolumeclaims/kubeflow-shared-pvc', reply: { status: { phase: 'Bound' } } },
  { method: 'GET', match: '/api/v1/namespaces/project-user-bob/persistentvolumeclaims/user-pvc', reply: { status: { phase: 'Bound' } } },
])
const bobEnv = await mod.resolveUserEnvironment('bob')
eq(bobEnv.names.namespace, 'project-user-bob', 'SSO user is adopted into the platform namespace')
const bobCalls = mod.__getCalls()
check(bobCalls.some((c) => c.method === 'GET' && c.path.includes('project-user-bob/configmaps/project-info')), 'SSO user consults project-info')
const bobDepPost = bobCalls.find((c) => c.method === 'POST' && c.path === '/apis/apps/v1/namespaces/project-user-bob/deployments')
check(!!bobDepPost && bobDepPost.body.metadata.name === 'dsh-user-bob', 'SSO unit Deployment created in project-user-bob')
if (bobDepPost) {
  const bs = bobDepPost.body.spec.template.spec
  eq(bs.containers.find((c) => c.name === 'dsh-web').securityContext.runAsUser, 10000029, 'new platform unit: web runs as project uid')
  eq(bs.automountServiceAccountToken, false, 'new platform unit: automount false')
  check(bs.volumes.some((v) => v.name === 'platform-shared'), 'new platform unit: platform-shared mounted')
}
check(!bobCalls.some((c) => c.method === 'POST' && c.path === '/apis/apps/v1/namespaces/dsh-web-helm/deployments'), 'SSO user must not also create a release-namespace unit')
const bobNp = bobCalls.find((c) => c.method === 'POST' && c.path === '/apis/networking.k8s.io/v1/namespaces/project-user-bob/networkpolicies' && c.body.metadata.name === 'dsh-user-np-bob')
check(!!bobNp, 'SSO reconcile ensures per-unit NP in platform namespace')
if (bobNp) {
  eq(JSON.stringify(bobNp.body.spec.policyTypes), JSON.stringify(['Ingress', 'Egress']), 'reconcile-created NP: ingress+egress policyTypes')
  check(bobNp.body.spec.egress.length >= 13, 'reconcile-created NP: egress allowlist populated')
}

// ===========================================================================
// 8. /__dsh_register -> 403 for ALL methods (behavioral, real HTTP handler)
// ===========================================================================
let authSrc = stubCommon(src)
authSrc = authSrc.replace(/server\.listen\(8080, '0\.0\.0\.0', \(\) => \{\n\s*console\.log\('dsh router listening on 0\.0\.0\.0:8080'\)\n\s*\}\)\n/, "server.listen(0, '127.0.0.1', () => {})\n")
authSrc += '\nexport { server }\n'
const authPath = path.join(outDir, 'router-auth-testable.mjs')
fs.writeFileSync(authPath, authSrc)
const authMod = await import(pathToFileURL(authPath).href)
if (!authMod.server.listening) await new Promise((resolve) => authMod.server.once('listening', resolve))
const port = authMod.server.address().port
function httpReq(method, reqPath) {
  return new Promise((resolve, reject) => {
    const req = http.request({ host: '127.0.0.1', port, path: reqPath, method }, (res) => {
      let body = ''
      res.on('data', (chunk) => { body += chunk })
      res.on('end', () => resolve({ status: res.statusCode, body }))
    })
    req.on('error', reject)
    req.end()
  })
}
for (const method of ['GET', 'POST', 'PUT', 'PATCH', 'DELETE']) {
  const res = await httpReq(method, '/__dsh_register')
  eq(res.status, 403, '/__dsh_register ' + method + ' must return 403')
  let parsed = null
  try { parsed = JSON.parse(res.body) } catch (e) { parsed = null }
  check(!!parsed && String(parsed.error || '').includes('self-registration is disabled'), '/__dsh_register ' + method + ' error text')
}
const hz = await httpReq('GET', '/healthz')
eq(hz.status, 200, '/healthz still returns 200')
await new Promise((resolve) => authMod.server.close(resolve))

// ===========================================================================
if (fails.length) {
  console.error('FAILURES:')
  for (const f of fails) console.error(' - ' + f)
  process.exit(1)
}
console.log('PASS: r84 hardened unit manifest (' + mod.userTemplateVersion + '), DATA_MANAGER_MAX_WORKSPACE_GI env, bash login shell for dsh-web (bash -lc parses a bash-only .bashrc; sh -lc fails), init stays sh -lc with sh -n gate + startup bash -n gate, no Docker artifacts, non-root/RO/drop ALL/seccomp/init caps, egress allowlist NP, Service 8082 trim, broker sweep (no unit patch), restamp sweep (all units, platform identity/claims preserved, docker annotation nulled, skip/failure handling, restampOnStart gating), register 403, platform SSO gate + fail-closed, dedup prefers platform')
