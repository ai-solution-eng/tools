#!/usr/bin/env bash
# Security regression gate for the opencode-web-helm chart (1.2.73 hardening).
# Runs locally; needs helm + python3 (PyYAML) + node. No cluster required.
#
#   scripts/test-security-hardening.sh
#
# Set CHECK_CR=1 to also fail when the lead-owned EzAppConfig
# (../ezappconfig-opencode-web-helm.yaml) still carries the old k8s-ops token
# or sample credentials. It is warning-only by default because the chart zone
# does not own the CR file; run it after the CR deltas are applied.
set -euo pipefail
cd "$(dirname "$0")/.."
TMP="$(mktemp -d "${TMPDIR:-/tmp}/opencode-sec.XXXXXX")"
trap 'rm -rf "$TMP"' EXIT

echo '==> helm lint + render (values-g2, both UI modes)'
helm lint . -f values-g2.yaml >/dev/null
helm template opencode-web-helm . -f values-g2.yaml --namespace opencode-web-helm > "$TMP/render-g2.yaml"
helm template opencode-web-helm . -f values-g2.yaml --set ui.mode=opencode --namespace opencode-web-helm > "$TMP/render-g2-opencode.yaml"
helm template opencode-web-helm . -f values-devday.yaml --namespace opencode-web-helm > "$TMP/render-devday.yaml"
helm template opencode-web-helm . -f values-g2.yaml --set storage.maxWorkspaceGi=7 --namespace opencode-web-helm > "$TMP/render-max7.yaml"

python3 - "$TMP" <<'PY'
import json, os, pathlib, re, sys, yaml
out = pathlib.Path(sys.argv[1])
docs = [d for d in yaml.safe_load_all((out / 'render-g2.yaml').read_text()) if d]
devday_docs = [d for d in yaml.safe_load_all((out / 'render-devday.yaml').read_text()) if d]
fails = []
def check(cond, msg):
    if not cond: fails.append(msg)

def pods_in(ds):
    for d in ds:
        k = d.get('kind')
        if k in ('Deployment', 'StatefulSet', 'DaemonSet', 'Job', 'Pod'):
            spec = d.get('spec', {})
            tpl = spec.get('template', {}).get('spec', {}) if k != 'Pod' else spec
            yield d, tpl

for d, spec in pods_in(docs):
    name = d.get('metadata', {}).get('name')
    for field in ('hostNetwork', 'hostPID', 'hostIPC'):
        check(not spec.get(field), f'{name}: {field} must not be enabled')
    for v in spec.get('volumes', []):
        check('hostPath' not in v, f'{name}: hostPath volume {v.get("name")}')
    for c in (spec.get('containers') or []) + (spec.get('initContainers') or []):
        sc = c.get('securityContext') or {}
        check(not sc.get('privileged'), f'{name}/{c.get("name")}: privileged container')
        check('SYS_PTRACE' not in ((sc.get('capabilities') or {}).get('add') or []), f'{name}/{c.get("name")}: SYS_PTRACE')
        check('SYS_ADMIN' not in ((sc.get('capabilities') or {}).get('add') or []), f'{name}/{c.get("name")}: SYS_ADMIN')
        img = c.get('image', '')
        check(not img.startswith('docker:'), f'{name}/{c.get("name")}: docker:*-dind image')
        check(c.get('name') != 'docker-dind', f'{name}: docker-dind sidecar')
        check(not any(e.get('name') == 'DOCKER_HOST' for e in (c.get('env') or [])), f'{name}/{c.get("name")}: DOCKER_HOST env')

# Router Deployment hardening (the only chart-rendered Deployment).
routers = [d for d in docs if d.get('kind') == 'Deployment']
check(len(routers) == 1, 'expected one static Deployment (router)')
if routers:
    r = routers[0]
    rs = r['spec']['template']['spec']
    c = rs['containers'][0]
    sc = c.get('securityContext') or {}
    check(sc.get('runAsNonRoot') is True, 'router: runAsNonRoot')
    check(sc.get('runAsUser') == 1000, 'router: runAsUser 1000')
    check(sc.get('runAsGroup') == 1000, 'router: runAsGroup 1000')
    check(sc.get('readOnlyRootFilesystem') is True, 'router: readOnlyRootFilesystem')
    check(sc.get('allowPrivilegeEscalation') is False, 'router: allowPrivilegeEscalation false')
    check((sc.get('capabilities') or {}).get('drop') == ['ALL'], 'router: drop ALL caps')
    check((rs.get('securityContext') or {}).get('seccompProfile', {}).get('type') == 'RuntimeDefault', 'router: seccomp RuntimeDefault')
    check(any(v.get('name') == 'router-tmp' and v.get('emptyDir') is not None for v in rs.get('volumes', [])), 'router: /tmp emptyDir')
    check(any(m.get('name') == 'router-tmp' and m.get('mountPath') == '/tmp' for m in c.get('volumeMounts', [])), 'router: /tmp mount')
    check(rs.get('serviceAccountName', '').endswith('-router'), 'router: dedicated ServiceAccount kept')

# Router NetworkPolicy: gateway-only ingress, no node CIDRs, narrow egress.
nps = [d for d in docs if d.get('kind') == 'NetworkPolicy']
check(len(nps) == 1, 'expected exactly one static NetworkPolicy (router)')
if nps:
    np = nps[0]
    spec = np['spec']
    check(spec['podSelector']['matchLabels'].get('opencode-role') == 'router', 'router NP podSelector')
    ing = spec['ingress'][0]
    src = ing['from'][0]
    check(src['namespaceSelector']['matchLabels'].get('kubernetes.io/metadata.name') == 'istio-system', 'router NP ingress namespace')
    check(src['podSelector']['matchLabels'].get('istio') == 'ingressgateway', 'router NP ingress pod selector')
    check(ing['ports'] == [{'protocol': 'TCP', 'port': 8080}], 'router NP ingress port')
    check(len(spec['ingress'][0]['from']) == 1, 'router NP must not open node CIDRs')
    cidrs = [x['ipBlock']['cidr'] for x in spec['egress'][0]['to']]
    check(cidrs == ['10.96.0.0/12', '10.224.0.0/16', '172.28.1.61/32', '172.28.1.62/32', '172.28.1.63/32'], f'router NP egress cidrs: {cidrs}')
# devday disables networkPolicy -> no static NP.
check(not any(d.get('kind') == 'NetworkPolicy' for d in devday_docs), 'values-devday should not render the router NP')

# Router Service exposes only :8080 (user Services are generated at runtime and checked by the harness).
svcs = [d for d in docs if d.get('kind') == 'Service']
check(len(svcs) == 1, 'expected one static Service')
if svcs:
    ports = svcs[0]['spec']['ports']
    check(len(ports) == 1 and ports[0]['port'] == 8080, f'router Service ports: {ports}')

# Extract ConfigMaps for JS checks.
cms = {d['metadata']['name']: d.get('data', {}) for d in docs if d.get('kind') == 'ConfigMap'}
router_cm = next((v for k, v in cms.items() if k.endswith('-router-config')), None)
preview_cm = next((v for k, v in cms.items() if k.endswith('-preview-config')), None)
check(router_cm is not None, 'router-config ConfigMap missing')
check(preview_cm is not None, 'preview-config ConfigMap missing')
if router_cm:
    js = router_cm.get('server.mjs', '')
    (out / 'router-server.mjs').write_text(js)
    for banned in ['ensureDindBroker', 'deleteDindBroker', 'dindContainerSpec', 'dockerSidecarHere', 'dockerHostForUnit',
                   'dockerOnPlatformUnits', 'dockerBrokerForPlatformUnits', 'dindBrokerNames', 'SYS_PTRACE',
                   "name: 'DOCKER_HOST'", 'privileged: true', 'docker:28-dind', 'dockerbuild']:
        check(banned not in js, f'router JS still contains {banned}')
    for required in ['sweepLegacyDind', 'ensureUnitNetworkPolicy', 'unitNetworkPolicyManifest', 'unitNetworkPolicyName',
                     'automountServiceAccountToken: false', 'runAsNonRoot: true', "capabilities: { drop: ['ALL'] }",
                     "seccompProfile: { type: 'RuntimeDefault' }", 'opencode-np-', 'opencode-dind-broker',
                     'networkPolicyAllowPublicEgress', 'NODE_USE_ENV_PROXY', 'chmod 1777 /workspace /tmp',
                     '-i 127.0.0.1', "'opencode-role': 'router'", 'opencode-user-slug',
                     'user registry unavailable while resolving', 'user registry is corrupt',
                     'retireClassicReleaseUnit', 'cleanupOrphanedReleaseObjects', 'logLeftoverPvcs',
                     'handleHttpRequest', 'platform-context lookup errors, fail closed']:
        check(required in js, f'router JS missing {required}')
    check('isSsoUser = false' not in js, 'registry failure must not be treated as non-SSO (isSsoUser = false removed)')
    check('if (platformEnabled && isSsoUser)' in js, 'platform namespace adoption must be gated to SSO')
    check('const value = await fetchPlatformContext(userId)' in js, 'platform context must fail closed (no silent classic fallback)')
    check('if (error.statusCode === 404) return null' in js, 'platform PVC fetch must treat only 404 as absent')
    check('persistentvolumeclaims/${platformSharedClaim}`).catch' not in js, 'platform PVC fetch must not swallow errors with .catch(() => null)')
    check("pathname === '/__oc_register'" in js and 'self-registration is disabled' in js, 'self-registration must be disabled (403)')
    # No silent root fallbacks in the generated unit init/startup.
    check('apt-get install' not in js, 'router JS still has root apt-get install')
    check('setpriv --init-groups' not in js, 'router JS still has root setpriv --init-groups startup drop')
    check('useradd -M' not in js and 'groupadd -g' not in js, 'router JS still has root useradd/groupadd startup')
if preview_cm:
    dm = preview_cm.get('data_manager.mjs', '')
    tm = preview_cm.get('terminal_manager.js', '')
    check("DATA_MANAGER_HOST || '127.0.0.1'" in dm, 'data manager must bind loopback by default')
    check("TERMINAL_MANAGER_HOST || '127.0.0.1'" in tm, 'terminal manager must bind loopback by default')
    check("const HOST = '0.0.0.0'" not in dm and "const HOST = '0.0.0.0'" not in tm, 'preview backends must not hardcode 0.0.0.0')
    nginx = preview_cm.get('nginx.conf', '')
    check('proxy_pass http://127.0.0.1:7684' in nginx, 'nginx auth gate must proxy to loopback auth validator')
    check('proxy_pass http://127.0.0.1:7682' in nginx, 'nginx data-manager upstream must be loopback')
    check('proxy_pass http://127.0.0.1:7683' in nginx, 'nginx terminal-manager upstream must be loopback')
    check('proxy_pass http://127.0.0.1:7681' in nginx, 'nginx term upstream must be loopback')
    (out / 'data_manager.mjs').write_text(dm)
    (out / 'data_manager.html').write_text(preview_cm.get('data_manager.html', ''))
    # Storage self-service expansion (RUNTIME_REV bump): payload + UI markers.
    # Behavioral coverage lives in scripts/test-storage-expand.mjs and the
    # router endpoint tests in scripts/test-user-manifest.mjs.
    for required in ["DATA_MANAGER_MAX_WORKSPACE_GI || '50'", 'expandable: true, maxGi: MAX_WORKSPACE_GI', "url.searchParams.get('refresh') === '1'", 'return handleStorage(req, res, url)']:
        check(required in dm, f'data_manager.mjs missing storage-expand marker: {required}')
    html = preview_cm.get('data_manager.html', '')
    for required in ['function storageExpandRow(item)', "api('/storage/expand'", 'Math.min(maxGi, currentGi + 5)', 'increase only; up to ', 'resize may take a few seconds', 'loadStorage(true)']:
        check(required in html, f'data_manager.html missing storage-expand marker: {required}')

# Storage self-service personal-workspace expansion (1.2.73): router endpoint,
# RBAC patch verbs on both PVC rules, embedded cap, unit env, and values.
if router_cm:
    for required in ['handleStorageExpand', 'parseStorageQuantityBytes', 'mapStorageExpandUpstreamError',
                     "pathname === '/data-manager/api/storage/expand'", 'storage can only be increased',
                     'sizeGi exceeds the maximum of ', 'DATA_MANAGER_MAX_WORKSPACE_GI',
                     "const userRuntimeRev = '63'", "parseInt('50', 10)"]:
        check(required in js, f'router JS missing storage-expand marker: {required}')
    check("value: String(maxWorkspaceGi)" in js, 'router JS: DATA_MANAGER_MAX_WORKSPACE_GI must use String(maxWorkspaceGi)')

def pvc_verbs(doc):
    for rule in doc.get('rules', []):
        if 'persistentvolumeclaims' in (rule.get('resources') or []):
            return rule.get('verbs') or []
    return []
router_role = next((d for d in docs if d.get('kind') == 'Role' and d['metadata']['name'].endswith('-router')), None)
platform_role = next((d for d in docs if d.get('kind') == 'ClusterRole' and d['metadata']['name'].endswith('-router-platform')), None)
check(router_role is not None, 'router Role missing')
check(platform_role is not None, 'router platform ClusterRole missing')
for label, role in [('release Role', router_role), ('platform ClusterRole', platform_role)]:
    if not role:
        continue
    verbs = pvc_verbs(role)
    for verb in ['get', 'list', 'create', 'patch', 'delete']:
        check(verb in verbs, f'{label}: persistentvolumeclaims verb missing: {verb}')
    check('patch' in verbs, f'{label}: persistentvolumeclaims must allow patch')

# A render with storage.maxWorkspaceGi=7 must embed 7 in the router JS; the unit
# env uses the same maxWorkspaceGi constant. The Data Manager default stays 50.
docs7 = [d for d in yaml.safe_load_all((out / 'render-max7.yaml').read_text()) if d]
cm7 = next((d.get('data', {}) for d in docs7 if d.get('kind') == 'ConfigMap' and d['metadata']['name'].endswith('-router-config')), {})
js7 = cm7.get('server.mjs', '')
check("parseInt('7', 10)" in js7, 'storage.maxWorkspaceGi is embedded into the router JS (custom render)')
check('DATA_MANAGER_MAX_WORKSPACE_GI' in js7 and 'value: String(maxWorkspaceGi)' in js7, 'unit env follows storage.maxWorkspaceGi (custom render)')

# values-g2 hardening posture.
g2 = yaml.safe_load(pathlib.Path('values-g2.yaml').read_text())
npv = g2.get('networkPolicy') or {}
check(npv.get('enabled') is True, 'values-g2: networkPolicy.enabled true')
check(npv.get('allowPublicEgress') is False, 'values-g2: allowPublicEgress false')
check('docker' not in g2, 'values-g2: docker block removed')
check(g2.get('RUNTIME_REV') == 63, 'values-g2: RUNTIME_REV 63')
check((g2.get('storage') or {}).get('maxWorkspaceGi') == 50, 'values-g2: storage.maxWorkspaceGi 50')
for vf, want_rev in [('values.yaml', 63), ('values-devday.yaml', 63), ('values-ht.yaml', 63)]:
    vdata = yaml.safe_load(pathlib.Path(vf).read_text())
    check((vdata.get('storage') or {}).get('maxWorkspaceGi') == 50, f'{vf}: storage.maxWorkspaceGi 50')
    check(vdata.get('RUNTIME_REV') == want_rev, f'{vf}: RUNTIME_REV {want_rev}')
allowed = npv.get('allowedCidrs') or []
for cidr in ['10.96.0.10/32', '10.96.3.47/32', '10.96.3.231/32', '10.96.0.145/32', '10.96.3.219/32', '10.96.1.24/32', '10.79.90.173/32', '10.78.90.46/32']:
    check(cidr in allowed, f'values-g2 allowedCidrs missing {cidr}')
for bad in ['10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '0.0.0.0/0', '10.96.1.29/32', '10.96.2.111/32']:
    check(bad not in allowed, f'values-g2 allowedCidrs too broad: {bad}')
svcns = [e.get('namespace') for e in (npv.get('egressServices') or [])]
for ns in ['kube-system', 'pcai-llm', 'searxng-mcp', 'finance-mcp', 'hpe-networking-mcp', 'project-user-andrew-bydlon']:
    check(ns in svcns, f'values-g2 egressServices missing namespace {ns}')
check('k8s-mcp-ops' not in svcns, 'values-g2 egressServices must not allow k8s-mcp-ops')
check((npv.get('router') or {}).get('enabled') is True, 'values-g2: networkPolicy.router.enabled true')
check((npv.get('router') or {}).get('egressCidrs') == ['10.96.0.0/12', '10.224.0.0/16', '172.28.1.61/32', '172.28.1.62/32', '172.28.1.63/32'], 'values-g2: router egressCidrs')

# Secret hygiene: no tokens/credentials in values, package, docs, scripts or image metadata.
banned_secrets = [
    '9xT2mQvR4pS7kL1nW8yB5dF3hJ6cZ0aG',
    '7Vf9mQ2xKp8tL4nR6wY1cB3hDz5sUa0N',
    'd9e657d4799ba4ed9cddbe4539311c3174f58de8731f3cddf8a498ed139adf8a',
    '6c8a1c5a242793d5d792d9e54c58fade92f18c9fa2c80cf3807484b35e67cb9c',
]
for f in ['values.yaml', 'values-g2.yaml', 'values-devday.yaml', 'values-ht.yaml', 'README.md', 'docker/user/Dockerfile']:
    p = pathlib.Path(f)
    if not p.exists():
        continue
    t = p.read_text()
    for banned in banned_secrets:
        check(banned not in t, f'{f}: exposed credential/token present')
    if f.startswith('values'):
        check('Bearer ' not in t, f'{f}: bearer token present')
        check('k8s-ops-mcp' not in t and 'k8s-ops-dev-day-internal' not in t, f'{f}: k8s-ops MCP block still present')
        check('admin-password' not in t, f'{f}: sample admin password present')
# values-g2 must carry no live model-provider bearer tokens either.
cfg = json.loads(g2.get('opencodeConfig', '{}'))
for pname, prov in (cfg.get('provider') or {}).items():
    key = (prov.get('options') or {}).get('apiKey')
    check(key in (None, '', 'CHANGEME'), f'values-g2: provider {pname} still carries a live apiKey')
for pname in (cfg.get('mcp') or {}):
    check('k8s' not in pname.lower(), f'values-g2: MCP entry {pname} still configured')
for f in ['values-g2.yaml', 'values.yaml', 'values-devday.yaml', 'values-ht.yaml']:
    text = pathlib.Path(f).read_text()
    check('ghcr.io/ai-solution-eng/opencode-openchamber:1.19.4-1.24.2-r3' in text, f'{f}: hardened image tag missing')
    check('-dind' not in text.replace('# Docker-in-Docker is retired (1.2.70 security hardening); see README.', ''), f'{f}: stale -dind image/tag reference')
check('-dind' not in pathlib.Path('Chart.yaml').read_text(), 'Chart.yaml')
check(pathlib.Path('Chart.yaml').read_text().count('version: "1.2.73"') == 1, 'Chart.yaml version 1.2.73')
check('1.2.73' in pathlib.Path('README.md').read_text(), 'README must document 1.2.73')
# Dockerfile must not install Docker tooling.
df = pathlib.Path('docker/user/Dockerfile').read_text()
for banned in ['ARG DOCKER_VERSION', 'ARG BUILDX_VERSION', 'dockerbuild', 'docker-buildx', '/opt/opencode/bin/docker', 'DOCKER_BUILDKIT', 'download.docker.com', 'docker:28-dind', 'DOCKER_HOST']:
    check(banned not in df, f'Dockerfile still contains {banned}')
for required in ['opencode-ai@', '@openchamber/web@', 'ghcr.io/ai-solution-eng/opencode-openchamber:1.19.4-1.24.2-r3']:
    check(required in df, f'Dockerfile missing {required}')
# Build script default tag must be the hardened one, with no -dind default.
bs = pathlib.Path('scripts/build-user-image.sh').read_text()
check('1.19.4-1.24.2-r3' in bs, 'build-user-image.sh missing hardened tag example')
check('IMAGE_REV="3"' in bs and '${OPENCHAMBER_VERSION}-r${IMAGE_REV}' in bs, 'build-user-image.sh tag logic must use -r<rev>')
check('TAG="${TAG:-${OPENCODE_VERSION}-${OPENCHAMBER_VERSION}-dind}"' not in bs, 'build-user-image.sh still defaults to -dind')
# No old chart archives in the chart dir (stale -dind charts + sample secrets).
check(not list(pathlib.Path('.').glob('opencode-web-helm-*.tgz')), 'old chart archives should not remain in chart dir')

# CR check is opt-in (lead owns the CR; chart zone cannot edit it).
cr = pathlib.Path('../ezappconfig-opencode-web-helm.yaml')
cr_hits = []
if cr.exists():
    t = cr.read_text()
    for banned in banned_secrets + ['admin-password', 'k8s-ops-mcp']:
        if banned in t:
            cr_hits.append(banned)
    if cr_hits:
        msg = 'CR still contains legacy secrets/k8s-ops entries: ' + ', '.join(sorted(set(cr_hits)))
        if os.environ.get('CHECK_CR') == '1':
            fails.append(msg)
        else:
            print('WARN: ' + msg + ' (set CHECK_CR=1 to enforce after the lead applies CR deltas)')

if fails:
    print('FAILURES:')
    for x in fails: print(' -', x)
    sys.exit(1)
print('PASS: helm render static security assertions')
PY

echo '==> node --check rendered router server.mjs (both UI modes)'
node --check "$TMP/router-server.mjs"
python3 - "$TMP" <<'PY'
import pathlib, sys, yaml
out = pathlib.Path(sys.argv[1])
for d in yaml.safe_load_all((out / 'render-g2-opencode.yaml').read_text()):
    if d and d.get('kind') == 'ConfigMap' and d['metadata']['name'].endswith('-router-config'):
        (out / 'router-server-opencode.mjs').write_text(d['data']['server.mjs'])
PY
node --check "$TMP/router-server-opencode.mjs"

echo '==> Data Manager storage expansion payload + UI harness'
node scripts/test-storage-expand.mjs "$TMP/data_manager.mjs" "$TMP/data_manager.html"

echo '==> user manifest + NetworkPolicy + fail-closed + DinD-sweep harness'
POD_NAMESPACE=opencode-web-helm PLATFORM_INTEGRATION_ENABLED=true \
  USER_INSTANCE_IMAGE=ghcr.io/ai-solution-eng/opencode-openchamber:1.19.4-1.24.2-r3 \
  USER_INIT_IMAGE=ghcr.io/ai-solution-eng/opencode-openchamber:1.19.4-1.24.2-r3 \
  node scripts/test-user-manifest.mjs "$TMP/router-server.mjs" chamber
POD_NAMESPACE=opencode-web-helm PLATFORM_INTEGRATION_ENABLED=true \
  USER_INSTANCE_IMAGE=ghcr.io/ai-solution-eng/opencode-openchamber:1.19.4-1.24.2-r3 \
  USER_INIT_IMAGE=ghcr.io/ai-solution-eng/opencode-openchamber:1.19.4-1.24.2-r3 \
  node scripts/test-user-manifest.mjs "$TMP/router-server-opencode.mjs" opencode

echo '==> existing app regression suites'
bash scripts/test-npm-guard.sh >/dev/null
bash scripts/test-apply-defaults.sh >/dev/null
bash scripts/test-supervisor-version.sh >/dev/null

echo 'ALL SECURITY HARDENING TESTS PASSED'
