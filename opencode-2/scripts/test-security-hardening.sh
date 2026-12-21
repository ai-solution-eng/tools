#!/usr/bin/env bash
# Security regression gate for the opencode-2 chart (0.2.4 hardening).
# Runs locally; needs helm + python3(PyYAML) + node. No cluster required.
set -euo pipefail
cd "$(dirname "$0")/.."
TMP="$(mktemp -d "${TMPDIR:-/tmp}/oc2-sec.XXXXXX")"
trap 'rm -rf "$TMP"' EXIT

echo '==> helm lint + render (values-g2)'
helm lint . -f values-g2.yaml >/dev/null
helm template opencode-2-web-helm . -f values-g2.yaml --namespace opencode-2-web-helm > "$TMP/render.yaml"
helm template opencode-2-web-helm . -f values-g2.yaml --set storage.maxWorkspaceGi=7 --namespace opencode-2-web-helm > "$TMP/render-max7.yaml"

python3 - "$TMP" <<'PY'
import json, pathlib, sys, yaml
out = pathlib.Path(sys.argv[1])
raw = (out / 'render.yaml').read_text()
docs = [d for d in yaml.safe_load_all(raw) if d]
fails = []
def check(cond, msg):
    if not cond: fails.append(msg)

def pods_in(docs):
    for d in docs:
        k = d.get('kind')
        if k in ('Deployment', 'StatefulSet', 'DaemonSet', 'Job', 'Pod'):
            spec = d.get('spec', {})
            tpl = spec.get('template', {}).get('spec', {}) if k != 'Pod' else spec
            yield d, tpl

VF = {'Deployment', 'StatefulSet', 'DaemonSet', 'Job', 'Pod'}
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

# Router Deployment hardening
routers = [d for d in docs if d.get('kind') == 'Deployment' and d.get('metadata', {}).get('name', '').endswith('-web-helm')]
check(len(routers) == 1, 'expected one router Deployment')
if routers:
    rs = routers[0].get('spec', {}).get('template', {}).get('spec', {})
    c = rs['containers'][0]
    sc = c.get('securityContext') or {}
    check(sc.get('runAsNonRoot') is True, 'router: runAsNonRoot')
    check(sc.get('runAsUser') == 1000, 'router: runAsUser 1000')
    check(sc.get('readOnlyRootFilesystem') is True, 'router: readOnlyRootFilesystem')
    check((sc.get('capabilities') or {}).get('drop') == ['ALL'], 'router: drop ALL caps')
    check((rs.get('securityContext') or {}).get('seccompProfile', {}).get('type') == 'RuntimeDefault', 'router: seccomp RuntimeDefault')

# Router NetworkPolicy: gateway-only ingress, no node CIDRs, narrow egress
nps = [d for d in docs if d.get('kind') == 'NetworkPolicy']
check(len(nps) == 1, 'expected exactly one static NetworkPolicy (router)')
if nps:
    np = nps[0]
    spec = np['spec']
    check(spec['podSelector']['matchLabels'].get('opencode-2-role') == 'router', 'router NP podSelector')
    ing = spec['ingress'][0]
    src = ing['from'][0]
    check(src['namespaceSelector']['matchLabels'].get('kubernetes.io/metadata.name') == 'istio-system', 'router NP ingress namespace')
    check(src['podSelector']['matchLabels'].get('istio') == 'ingressgateway', 'router NP ingress pod selector')
    check(ing['ports'] == [{'protocol': 'TCP', 'port': 8080}], 'router NP ingress port')
    check(len(spec['ingress'][0]['from']) == 1, 'router NP must not open node CIDRs')
    cidrs = [x['ipBlock']['cidr'] for x in spec['egress'][0]['to']]
    check(cidrs == ['10.96.0.0/12', '10.224.0.0/16', '172.28.1.61/32', '172.28.1.62/32', '172.28.1.63/32'], f'router NP egress cidrs: {cidrs}')

# Extract ConfigMaps for JS checks
cms = {d['metadata']['name']: d.get('data', {}) for d in docs if d.get('kind') == 'ConfigMap'}
router_cm = next((v for k, v in cms.items() if k.endswith('-router-config')), None)
preview_cm = next((v for k, v in cms.items() if k.endswith('-preview-config')), None)
check(router_cm is not None, 'router-config ConfigMap missing')
check(preview_cm is not None, 'preview-config ConfigMap missing')
if router_cm:
    js = router_cm.get('server.mjs', '')
    (out / 'router-server.mjs').write_text(js)
    for banned in ['ensureDindBroker', 'deleteDindBroker', 'dindContainerSpec', 'dockerSidecarHere', 'dockerHostForUnit', 'SYS_PTRACE', "name: 'DOCKER_HOST'", 'privileged: true', 'docker:28-dind']:
        check(banned not in js, f'router JS still contains {banned}')
    for required in ['sweepLegacyDind', 'ensureUnitNetworkPolicy', 'automountServiceAccountToken: false', 'runAsNonRoot: true', "capabilities: { drop: ['ALL'] }", "seccompProfile: { type: 'RuntimeDefault' }", 'opencode-2-np-', 'networkPolicyAllowPublicEgress', 'NODE_USE_ENV_PROXY',
                     'user registry unavailable while resolving', 'user registry is corrupt',
                     'retireClassicReleaseUnit', 'cleanupOrphanedReleaseObjects', 'logLeftoverPvcs',
                     'handleHttpRequest', 'platform-context lookup errors, fail closed']:
        check(required in js, f'router JS missing {required}')
    check('isSsoUser = false' not in js, 'registry failure must not be treated as non-SSO (isSsoUser = false removed)')
    check('if (platformEnabled && isSsoUser)' in js, 'platform namespace adoption must be gated to SSO')
    check("pathname === '/__oc_register'" in js and "self-registration is disabled" in js, 'self-registration must be disabled')
if preview_cm:
    dm = preview_cm.get('data_manager.mjs', '')
    tm = preview_cm.get('terminal_manager.js', '')
    check("DATA_MANAGER_HOST || '127.0.0.1'" in dm, 'data manager must bind loopback by default')
    check("TERMINAL_MANAGER_HOST || '127.0.0.1'" in tm, 'terminal manager must bind loopback by default')
    check("const HOST = '0.0.0.0'" not in dm and "const HOST = '0.0.0.0'" not in tm, 'preview backends must not hardcode 0.0.0.0')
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

# Storage self-service personal-workspace expansion (0.2.4): router endpoint,
# RBAC patch verbs on both PVC rules, embedded cap, unit env, and values.
if router_cm:
    for required in ['handleStorageExpand', 'parseStorageQuantityBytes', 'mapStorageExpandUpstreamError',
                     "pathname === '/data-manager/api/storage/expand'", 'storage can only be increased',
                     'sizeGi exceeds the maximum of ', 'DATA_MANAGER_MAX_WORKSPACE_GI',
                     "const userRuntimeRev = '67'", "parseInt('50', 10)"]:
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

# Secret hygiene: no tokens/credentials in values, CR, package or docs
for f in ['values.yaml', 'values-g2.yaml', 'values-devday.yaml', 'values-ht.yaml', '../ezappconfig-opencode-2-web-helm.yaml', 'README.md']:
    p = pathlib.Path(f)
    if not p.exists():
        continue
    t = p.read_text()
    for banned in ['9xT2mQvR4pS7kL1nW8yB5dF3hJ6cZ0aG', '7Vf9mQ2xKp8tL4nR6wY1cB3hDz5sUa0N', 'd9e657d4799ba4ed9cddbe4539311c3174f58de8731f3cddf8a498ed139adf8a', '6c8a1c5a242793d5d792d9e54c58fade92f18c9fa2c80cf3807484b35e67cb9c']:
        check(banned not in t, f'{f}: exposed credential/token present')
    if f.startswith('values') or 'ezappconfig' in f:
        check('Bearer ' not in t, f'{f}: bearer token present')
for f in ['values-g2.yaml', '../ezappconfig-opencode-2-web-helm.yaml']:
    t = pathlib.Path(f).read_text()
    check('ghcr.io/ai-solution-eng/opencode-2:2.5.1-r2' in t, f'{f}: hardened image tag missing')
    check('k8s-ops-mcp' not in t, f'{f}: k8s-ops MCP credential block still present')
# Dockerfile must not install Docker tooling
root = pathlib.Path('.')
df = (root / 'docker/user/Dockerfile').read_text()
for banned in ['ARG DOCKER_VERSION', 'dockerbuild', 'docker-buildx', '/opt/opencode/bin/docker', 'DOCKER_BUILDKIT']:
    check(banned not in df, f'Dockerfile still contains {banned}')
# Chart/version hygiene: 0.2.4, README updated, RUNTIME_REV bumped 66 -> 67.
check(pathlib.Path('Chart.yaml').read_text().count('version: "0.2.4"') == 1, 'Chart.yaml version 0.2.4')
check('0.2.4' in pathlib.Path('README.md').read_text(), 'README must document 0.2.4')
g2v = yaml.safe_load(pathlib.Path('values-g2.yaml').read_text())
check(g2v.get('RUNTIME_REV') == 67, 'values-g2: RUNTIME_REV must be 67')
check((g2v.get('storage') or {}).get('maxWorkspaceGi') == 50, 'values-g2: storage.maxWorkspaceGi 50')
for vf, want_rev in [('values.yaml', 67), ('values-devday.yaml', 67)]:
    vdata = yaml.safe_load(pathlib.Path(vf).read_text())
    check((vdata.get('storage') or {}).get('maxWorkspaceGi') == 50, f'{vf}: storage.maxWorkspaceGi 50')
    check(vdata.get('RUNTIME_REV') == want_rev, f'{vf}: RUNTIME_REV {want_rev}')
# No old chart archives in chart dir
check(not list(root.glob('opencode-2-web-helm-*.tgz')), 'old chart archives should not remain in chart dir')

if fails:
    print('FAILURES:')
    for x in fails: print(' -', x)
    sys.exit(1)
print('PASS: helm render static security assertions')
PY

echo '==> node --check router server.js'
node --check "$TMP/router-server.mjs"

echo '==> Data Manager storage expansion payload + UI harness'
node scripts/test-storage-expand.mjs "$TMP/data_manager.mjs" "$TMP/data_manager.html"

echo '==> user manifest + NetworkPolicy harness'
POD_NAMESPACE=opencode-2-web-helm PLATFORM_INTEGRATION_ENABLED=true USER_INSTANCE_IMAGE=ghcr.io/ai-solution-eng/opencode-2:2.5.1-r2 USER_INIT_IMAGE=ghcr.io/ai-solution-eng/opencode-2:2.5.1-r2 node scripts/test-user-manifest.mjs "$TMP/router-server.mjs"

echo 'ALL SECURITY HARDENING TESTS PASSED'
