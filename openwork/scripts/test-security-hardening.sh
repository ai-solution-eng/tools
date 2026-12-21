#!/usr/bin/env bash
# Security regression gate for the openwork-web-helm chart (0.1.92 hardening +
# self-service personal-workspace expansion).
# Runs locally; needs helm + python3(PyYAML) + node. No cluster required.
# Modelled on the opencode-2 0.2.1 gate; adapted to the OpenWork surface
# (openwork-* names, nginx :8082 service, OpenWork server/auth/supervisor).
set -euo pipefail
cd "$(dirname "$0")/.."
TMP="$(mktemp -d "${TMPDIR:-/tmp}/ow-sec.XXXXXX")"
trap 'rm -rf "$TMP"' EXIT

echo '==> helm lint + render (values-g2)'
helm lint . -f values-g2.yaml >/dev/null
helm template openwork-web-helm . -f values-g2.yaml --namespace openwork-web-helm > "$TMP/render.yaml"

python3 - "$TMP" <<'PY'
import pathlib, re, sys, yaml

out = pathlib.Path(sys.argv[1])
raw = (out / 'render.yaml').read_text()

# Strict parse: duplicate YAML keys are a manifest bug (a later duplicate wins
# silently and the effective config becomes parser-dependent).
class DupLoader(yaml.SafeLoader):
    pass
def _no_dup(loader, node, deep=False):
    mapping = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise ValueError(f'duplicate key {key!r} at line {key_node.start_mark.line + 1}')
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping
DupLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _no_dup)
docs = [d for d in yaml.load_all(raw, Loader=DupLoader) if d]

fails = []
def check(cond, msg):
    if not cond:
        fails.append(msg)

def pods_in(docs):
    for d in docs:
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

# ---- Router Deployment hardening -----------------------------------------
routers = [d for d in docs if d.get('kind') == 'Deployment' and (d.get('spec', {}).get('template', {}).get('metadata', {}).get('labels') or {}).get('openwork-role') == 'router']
check(len(routers) == 1, 'expected exactly one router Deployment (label openwork-role=router)')
if routers:
    rs = routers[0]['spec']['template']['spec']
    check(rs.get('serviceAccountName') == 'openwork-web-helm-router', 'router: serviceAccountName')
    check(rs.get('automountServiceAccountToken') is not False, 'router: must keep its ServiceAccount token')
    check((rs.get('securityContext') or {}).get('seccompProfile', {}).get('type') == 'RuntimeDefault', 'router: pod seccomp RuntimeDefault')
    c = rs['containers'][0]
    sc = c.get('securityContext') or {}
    check(sc.get('runAsNonRoot') is True, 'router: runAsNonRoot')
    check(sc.get('runAsUser') == 1000, 'router: runAsUser 1000')
    check(sc.get('runAsGroup') == 1000, 'router: runAsGroup 1000')
    check(sc.get('allowPrivilegeEscalation') is False, 'router: allowPrivilegeEscalation false')
    check(sc.get('readOnlyRootFilesystem') is True, 'router: readOnlyRootFilesystem')
    check((sc.get('capabilities') or {}).get('drop') == ['ALL'], 'router: drop ALL caps')
    check(any(m.get('mountPath') == '/tmp' for m in c.get('volumeMounts', [])), 'router: /tmp mount')
    check(any(v.get('name') == 'router-tmp' and 'emptyDir' in v for v in rs.get('volumes', [])), 'router: router-tmp emptyDir')

# ---- Router NetworkPolicy (static, gateway-only ingress, narrow egress) ---
nps = [d for d in docs if d.get('kind') == 'NetworkPolicy']
check(len(nps) == 1, f'expected exactly one static NetworkPolicy (router); got {len(nps)}')
if nps:
    np = nps[0]
    spec = np['spec']
    check(spec['podSelector']['matchLabels'].get('openwork-role') == 'router', 'router NP podSelector')
    ing = spec['ingress'][0]
    src = ing['from'][0]
    check(src['namespaceSelector']['matchLabels'].get('kubernetes.io/metadata.name') == 'istio-system', 'router NP ingress namespace')
    check(src['podSelector']['matchLabels'].get('istio') == 'ingressgateway', 'router NP ingress pod selector')
    check(ing['ports'] == [{'protocol': 'TCP', 'port': 8080}], 'router NP ingress port')
    check(len(spec['ingress'][0]['from']) == 1, 'router NP must not open node CIDRs')
    cidrs = [x['ipBlock']['cidr'] for x in spec['egress'][0]['to']]
    check(cidrs == ['10.96.0.0/12', '10.224.0.0/16', '172.28.1.61/32', '172.28.1.62/32', '172.28.1.63/32'], f'router NP egress cidrs: {cidrs}')

# ---- RBAC: PVC patch for self-service storage expand ----------------------
# The router's namespaced Role (classic units in the release namespace) and its
# platform ClusterRole (SSO units in project-user-<name>) must grant `patch` on
# persistentvolumeclaims — and only add it: no existing verb may be dropped.
def pvc_rule(role):
    for rule in role.get('rules', []):
        if 'persistentvolumeclaims' in (rule.get('resources') or []):
            return rule
    return None

router_role = next((d for d in docs if d.get('kind') == 'Role' and d.get('metadata', {}).get('name', '').endswith('-router')), None)
check(router_role is not None, 'router namespaced Role missing')
if router_role:
    r = pvc_rule(router_role)
    check(r is not None, 'router Role: persistentvolumeclaims rule missing')
    if r:
        check('patch' in r['verbs'], 'router Role: persistentvolumeclaims must grant patch (self-service expand)')
        for v in ['get', 'create', 'list', 'delete']:
            check(v in r['verbs'], f'router Role: persistentvolumeclaims lost existing verb {v}')
        check('update' not in r['verbs'] and 'deletecollection' not in r['verbs'], 'router Role: persistentvolumeclaims must not gain update/deletecollection')
platform_role = next((d for d in docs if d.get('kind') == 'ClusterRole' and d.get('metadata', {}).get('name', '').endswith('-router-platform')), None)
check(platform_role is not None, 'router platform ClusterRole missing')
if platform_role:
    r = pvc_rule(platform_role)
    check(r is not None, 'platform ClusterRole: persistentvolumeclaims rule missing')
    if r:
        check('patch' in r['verbs'], 'platform ClusterRole: persistentvolumeclaims must grant patch (self-service expand)')
        for v in ['get', 'list', 'create', 'delete']:
            check(v in r['verbs'], f'platform ClusterRole: persistentvolumeclaims lost existing verb {v}')
        check('update' not in r['verbs'] and 'deletecollection' not in r['verbs'], 'platform ClusterRole: persistentvolumeclaims must not gain update/deletecollection')

# ---- ConfigMaps: router JS + preview JS -----------------------------------
cms = {d['metadata']['name']: d.get('data', {}) for d in docs if d.get('kind') == 'ConfigMap'}
router_cm = next((v for k, v in cms.items() if k.endswith('-router-config')), None)
preview_cm = next((v for k, v in cms.items() if k.endswith('-preview-config')), None)
check(router_cm is not None, 'router-config ConfigMap missing')
check(preview_cm is not None, 'preview-config ConfigMap missing')
if router_cm:
    js = router_cm.get('server.mjs', '')
    (out / 'router-server.mjs').write_text(js)
    for banned in ['ensureDindBroker', 'deleteDindBroker', 'dindContainerSpec', 'dockerSidecarHere', 'dockerHostForUnit', 'SYS_PTRACE', "name: 'DOCKER_HOST'", 'privileged: true', 'docker:28-dind', 'dockerd --host', 'dockerSidecar']:
        check(banned not in js, f'router JS still contains {banned}')
    for required in ['sweepLegacyDind', 'ensureUnitNetworkPolicy', 'unitNetworkPolicyManifest', 'automountServiceAccountToken: false',
                     "serviceAccountName: 'default'", 'runAsNonRoot: true', "capabilities: { drop: ['ALL'] }",
                     "seccompProfile: { type: 'RuntimeDefault' }", 'openwork-np-', 'networkPolicyAllowPublicEgress',
                     'NODE_USE_ENV_PROXY', 'platformEnabled && isSsoUser', 'fetchPlatformPvc', 'openwork-dind-broker',
                     'retireClassicReleaseUnit', 'cleanupOrphanedReleaseObjects', 'deleteOwnedReleaseAnchor',
                     'logLeftoverPvcs', 'adoptClassicReleaseEnvironment', 'handleHttpRequest',
                     'unit-heal', 'user registry is corrupt', 'user registry unavailable', 'registryErrorStatus',
                     'leftover release-namespace PVCs kept']:
        check(required in js, f'router JS missing {required}')
    # 0.1.91 fail-closed: a registry read/API error or corrupt payload must never
    # become isSsoUser=false (the fail-open bug that produced duplicate classic
    # units); the old swallow must be gone and the error must be rethrown.
    check("  } catch {\n    isSsoUser = false\n  }" not in js, 'resolveUserEnvironment must not fail open to isSsoUser=false')
    check("const failure = new Error(`user registry unavailable: ${error.message}`)" in js, 'registry read failure must be rethrown as a 5xx')
    check("corrupt.corruptRegistry = true" in js and "corrupt.statusCode = 503" in js, 'corrupt registry parse must throw (5xx)')
    # 0.1.92 self-service personal-workspace expansion: hardened units have no
    # SA token / K8s API access, so the router intercepts the exact root-relative
    # POST path before proxying and patches ONLY the signed-in user's own
    # personal-workspace claim, increase-only, capped at storage.maxWorkspaceGi.
    check("const storageExpandPath = '/data-manager/api/storage/expand'" in js, 'router JS missing the storage expand path constant')
    check("const maxWorkspaceGi = " in js and "parseInt('50', 10)" in js, 'router JS must embed storage.maxWorkspaceGi (rendered 50)')
    check("const userRuntimeRev = '83'" in js, 'router JS must render RUNTIME_REV 83')
    for required in ["async function handleStorageExpand(request, response)",
                     "claimForDeploymentVolume(deployment, 'personal-workspace')",
                     "const identity = readSessionIdentity(request)",
                     "sizeGi must be a whole number of GiB",
                     "'sizeGi exceeds the maximum of ' + maxWorkspaceGi + ' GiB'",
                     "'storage can only be increased'",
                     "'authentication required'",
                     "'invalid JSON body'",
                     "'personal workspace claim not found'",
                     "the storage class rejected the resize (it may not support volume expansion)",
                     "'storage expansion failed; try again later'",
                     "pathname === storageExpandPath",
                     "const previousGi = Math.round((currentBytes / (1024 ** 3)) * 100) / 100",
                     "readSessionIdentity(request)"]:
        check(required in js, f'router JS storage expand missing {required}')
    # Defense-in-depth extras (aligned with the sibling charts): a 1 KiB body
    # cap on the expand POST, and a rail that refuses shared/platform claims
    # even if a misconfigured Deployment mapped one to 'personal-workspace'.
    for required in ["const storageExpandBodyLimit = 1024", "function readJsonBodyLimited(request, limitBytes)",
                     "readJsonBodyLimited(request, storageExpandBodyLimit)", "request body too large",
                     "const protectedClaims = new Set([unitSharedClaim, sharedWorkspaceClaim, platformSharedClaim, platformUserClaim])",
                     "storage expansion is not permitted for this workspace", "refusing to expand protected claim"]:
        check(required in js, f'router JS storage expand defense-in-depth missing {required}')
    check(js.find('const protectedClaims = new Set(') < js.find('const claimPath = `/api/v1/namespaces/${unitNs}/persistentvolumeclaims/${claim}`'), 'protected-claim rail must run before the claim PV get/patch path')
    # Parsing: bytes comparison, Gi/Mi/G/M/plain (+Ki/Ti/decimal).
    for required in ["function parseStorageBytes(quantity)", "Gi: 1024 ** 3", "Mi: 1024 ** 2", "G: 1000 ** 3", "M: 1000 ** 2", "T: 1000 ** 4", "if (!suffix) return amount"]:
        check(required in js, f'router JS storage quantity parser missing {required}')
    check("if (sizeGi * (1024 ** 3) <= currentBytes) {" in js, 'storage expand must compare new size against the current request in BYTES (increase-only)')
    # Exact-path interception: 405 for other methods, before per-user routing and
    # the session passthrough so the request never reaches the in-pod app.
    check("if (pathname === storageExpandPath) {" in js and "if (method !== 'POST') {" in js and "allow: 'POST'" in js and "{ error: 'method not allowed' }" in js,
          'router must intercept the exact expand path: POST handled, other methods 405 (+Allow: POST)')
    expand_pos = js.find('if (pathname === storageExpandPath) {')
    path_route_pos = js.find('const userPathMatch = pathname.match')
    passthrough_pos = js.find('// Session-keyed passthrough: any other path on the main host')
    check(0 < expand_pos < path_route_pos < passthrough_pos, 'storage expand route must be intercepted before per-user routing and the session passthrough')
    # Claim/namespace only from resolveUserEnvironment + the user's own
    # Deployment — never from the request body.
    check('body.claim' not in js and 'body.namespace' not in js and 'body.slug' not in js and 'body.user' not in js, 'storage expand must never read claim/namespace/user/slug from the request body')
    check("const sizeGi = body && typeof body === 'object' && !Array.isArray(body) ? body.sizeGi : undefined" in js, 'storage expand must read only an integer sizeGi from the body')
    check("const unitNs = (environment.names && environment.names.namespace) || namespace" in js, 'storage expand namespace must come from resolveUserEnvironment')
    check("{ name: 'DATA_MANAGER_MAX_WORKSPACE_GI', value: String(maxWorkspaceGi) }" in js, 'unit env DATA_MANAGER_MAX_WORKSPACE_GI must come from the same rendered max constant')
    check("retireClassicReleaseUnit(slug, existingDedicated" in js and "logTag: 'unit-heal'" in js, 'on-resolve SSO dedup must retire classic resources')
    check("cleanupOrphanedReleaseObjects(slug, platformNs" in js, 'orphan sweep must clean release-ns leftovers without a classic deployment')
    check("labels['openwork-user-slug'] !== slug || labels['openwork-user-managed'] !== 'true'" in js, 'release-ns anchor cleanup must be label-verified')
    check("k8sRequest('GET', `/api/v1/namespaces/${namespace}/persistentvolumeclaims`)" in js, 'PVC leftover logging must list release-ns PVCs')
    check("pathname === '/__oc_register'" in js and 'self-registration is disabled' in js, 'self-registration must be disabled')
    check('if (platformEnabled && isSsoUser)' in js, 'platform namespace adoption must be gated to SSO')
    check("if (error.statusCode === 404) return null" in js, 'platform PVC fetch must only treat 404 as absent')
    check('if (error.statusCode === 404) continue // candidate not provisioned' in js, 'project-info fetch must only treat 404 as absent')
    check("runAsUser: 0" in js and "runAsNonRoot: false" in js, 'root init container expected (minimal caps, RO rootfs)')
    check("add: ['CHOWN', 'DAC_OVERRIDE', 'FOWNER', 'SETUID', 'SETGID']" in js, 'root init must only add minimal caps')
    check('-i 127.0.0.1' in js, 'ttyd must bind loopback')
    check("'openwork-role': 'router'" in js, 'unit NP must select router pod')
    check('servicePortsMatch' in js and 'existingList.length !== desiredPorts.length' in js, 'service port trim convergence guard')
if preview_cm:
    dm = preview_cm.get('data_manager.mjs', '')
    html = preview_cm.get('data_manager.html', '')
    tm = preview_cm.get('terminal_manager.js', '')
    ng = preview_cm.get('nginx.conf', '')
    sv = preview_cm.get('opencode_supervisor.mjs', '')
    (out / 'data-manager.mjs').write_text(dm)
    check("DATA_MANAGER_HOST || '127.0.0.1'" in dm, 'data manager must bind loopback by default')
    check("TERMINAL_MANAGER_HOST || '127.0.0.1'" in tm, 'terminal manager must bind loopback by default')
    check("const HOST = '0.0.0.0'" not in dm and "const HOST = '0.0.0.0'" not in tm, 'preview backends must not hardcode 0.0.0.0')
    check('pid /tmp/nginx.pid;' in ng, 'nginx must write its pid under /tmp (non-root/RO rootfs)')
    check('auth_request /__auth;' in ng and 'proxy_pass http://127.0.0.1:7684;' in ng, 'nginx auth gate must stay')
    check("const webHost = process.env.OPENWORK_HOST || '127.0.0.1'" in sv, 'openwork-server must stay loopback-bound')
    # 0.1.92 self-service storage expansion — backend payload + cache bypass.
    check("const MAX_WORKSPACE_GI = " in dm and "process.env.DATA_MANAGER_MAX_WORKSPACE_GI || '50'" in dm, 'data manager must read DATA_MANAGER_MAX_WORKSPACE_GI with default 50')
    check("...(root.key === 'personal' ? { expandable: true, maxGi: MAX_WORKSPACE_GI } : {})" in dm and "expandable: true" in dm and "maxGi: MAX_WORKSPACE_GI" in dm, 'only the personal storage root must be expandable and carry maxGi')
    check("url.searchParams.get('refresh') === '1'" in dm and "if (!refresh && storageCache" in dm, 'GET /api/storage?refresh=1 must bypass the 2s storage cache')
    check("return handleStorage(req, res, url)" in dm and "async function handleStorage(req, res, url)" in dm, 'the storage route must pass the request URL for ?refresh=1')
    check("if (subPath === '/api/storage' && req.method === 'GET')" in dm, 'GET /api/storage route must stay')
    # 0.1.92 self-service storage expansion — UI controls + endpoint call.
    for required in ["/* Self-service expand row", ".si-expand {", ".si-expand-input {", ".si-expand-btn", ".si-expand-hint {", "if (item.expandable) {",
                     "input.type = 'number'", "input.step = '1'", "setAttribute('aria-label', 'New personal workspace size in GiB')",
                     "btn.textContent = 'Expand'", "Math.min(maxGi, currentGi + 5)", "Number.isInteger(sizeGi)", "sizeGi <= currentGi", "sizeGi > maxGi",
                     "api('/storage/expand'", "method: 'POST'", "headers: { 'Content-Type': 'application/json' }", "body: JSON.stringify({ sizeGi })",
                     "btn.disabled = inFlight", "input.disabled = inFlight", "loadStorage(true)", "}, 4000)", "}, 10000)",
                     "increase only; up to ", "resize may take a few seconds", "toast('Personal workspace expanded: ", "toast('Expand failed: ",
                     "function loadStorage(refresh)", "api('/storage' + (refresh ? '?refresh=1' : ''))"]:
        check(required in html, f'data manager UI missing {required}')
    check("btn.textContent = 'Expanding…'" in html, 'expand button must show an in-flight state')
    # Syntax-check the Data Manager's inline UI scripts with node --check (the
    # expand row lives in the big inline block; a broken edit must fail the gate).
    ui_blocks = re.findall(r'<script(?![^>]*src=)[^>]*>(.*?)</script>', html, re.S)
    check(len(ui_blocks) >= 1, 'data manager UI inline script blocks missing')
    for i, block in enumerate(ui_blocks):
        (out / f'ui-{i}.js').write_text(block)
    # Duplicate keys must be gone: exactly one termd.py / term_attach.py block.
    raw_preview = (pathlib.Path('templates/configmap-preview.yaml').read_text())
    check(raw_preview.count('\n  termd.py: |') == 1, 'configmap-preview must contain exactly one termd.py')
    check(raw_preview.count('\n  term_attach.py: |') == 1, 'configmap-preview must contain exactly one term_attach.py')

# ---- Secret hygiene: no credentials/tokens in chart values or docs --------
banned_secrets = ['9xT2mQvR4pS7kL1nW8yB5dF3hJ6cZ0aG', '7Vf9mQ2xKp8tL4nR6wY1cB3hDz5sUa0N',
                  'd9e657d4799ba4ed9cddbe4539311c3174f58de8731f3cddf8a498ed139adf8a', '6c8a1c5a242793d5d792d9e54c58fade92f18c9fa2c80cf3807484b35e67cb9c']
for f in ['values.yaml', 'values-g2.yaml', 'values-default.yaml', 'README.md']:
    p = pathlib.Path(f)
    if not p.exists():
        continue
    t = p.read_text()
    for banned in banned_secrets + ['admin-password', 'YOUR_API_KEY', 'k8s-ops-mcp', 'eyJ']:
        check(banned not in t, f'{f}: exposed credential/token/placeholder present: {banned}')
    if f.startswith('values'):
        check('Bearer ' not in t, f'{f}: bearer token present')
        check('\ndocker:' not in t, f'{f}: docker values block still present')
        check('\nnetworkPolicy:' in t, f'{f}: networkPolicy block missing')
        check('RUNTIME_REV: 83' in t, f'{f}: RUNTIME_REV must be 83')
        check('maxWorkspaceGi: 50' in t, f'{f}: storage.maxWorkspaceGi: 50 missing')
        check('ghcr.io/ai-solution-eng/openwork-server:0.18.59-1.18.30-r4' in t, f'{f}: hardened image tag r4 missing')
        check('-dind' not in t, f'{f}: stale -dind tag reference')

# Chart version / appVersion / RUNTIME_REV defaults
chart = yaml.safe_load(pathlib.Path('Chart.yaml').read_text())
check(chart.get('version') == '0.1.92', f'Chart.version must be 0.1.92, got {chart.get("version")}')
notes = pathlib.Path('templates/NOTES.txt').read_text()
check('.Values.RUNTIME_REV | default 83' in notes, 'NOTES.txt: RUNTIME_REV default must be 83')

# Dockerfile must not install Docker tooling; default non-root.
df = pathlib.Path('docker/user/Dockerfile').read_text()
for banned in ['ARG DOCKER_VERSION', 'dockerbuild', 'docker-buildx', '/opt/openwork/bin/docker', 'DOCKER_BUILDKIT', 'FROM docker:', 'docker.io', 'docker-ce', 'install docker']:
    check(banned not in df, f'Dockerfile still contains {banned}')
check('USER 1000:1000' in df, 'Dockerfile: non-root USER 1000:1000 missing')
check('ARG APT_PACKAGES' in df, 'Dockerfile: APT_PACKAGES build-arg missing')
check('${APT_PACKAGES}' in df, 'Dockerfile: apt install must use APT_PACKAGES')
check('/usr/local/bin/xdg-open' in df, 'Dockerfile: baked xdg-open wrapper missing')

# Build script: no -dind, no DinD comments, fixed BUILD_ARGS (all args inside the array).
bs = pathlib.Path('scripts/build-user-image.sh').read_text()
for banned in ['-dind', 'dockerbuild', 'DinD sidecar', 'docker:28-dind']:
    check(banned not in bs, f'build-user-image.sh still contains {banned}')
for required in ['IMAGE_REV="4"', 'OPENWORK_SERVER_VERSION}-${OPENCODE_VERSION}-r${IMAGE_REV}',
                 '--build-arg "OPENCODE_VERSION=${OPENCODE_VERSION}"',
                 '--build-arg "OPENWORK_SERVER_VERSION=${OPENWORK_SERVER_VERSION}"',
                 '--build-arg "TTYD_VERSION=${TTYD_VERSION}"',
                 '--build-arg "HELM_VERSION=${HELM_VERSION}"',
                 '--build-arg "APT_PACKAGES=${APT_PACKAGES}"']:
    check(required in bs, f'build-user-image.sh missing {required}')
# Regression for the original bug: no stray line-continuation inside BUILD_ARGS.
check('--build-arg "OPENCODE_VERSION=${OPENCODE_VERSION}" \\' not in bs, 'build script: stray line-continuation in BUILD_ARGS')

if fails:
    print('FAILURES:')
    for x in fails:
        print(' -', x)
    sys.exit(1)
print('PASS: helm render static security assertions')
PY

echo '==> node --check router server.mjs + data manager + inline UI scripts'
node --check "$TMP/router-server.mjs"
node --check "$TMP/data-manager.mjs"
for f in "$TMP"/ui-*.js; do node --check "$f"; done

echo '==> storage expand harness (override + absent-default renders)'
helm template openwork-web-helm . -f values-g2.yaml --namespace openwork-web-helm --set storage.maxWorkspaceGi=30 > "$TMP/render-max30.yaml"
helm template openwork-web-helm . -f values-g2.yaml --namespace openwork-web-helm --set storage.maxWorkspaceGi=null > "$TMP/render-maxdefault.yaml"
python3 - "$TMP" <<'PY'
import pathlib, sys, yaml
out = pathlib.Path(sys.argv[1])
def router_js(name):
    docs = [d for d in yaml.safe_load_all((out / name).read_text()) if d]
    cms = {d['metadata']['name']: d.get('data', {}) for d in docs if d.get('kind') == 'ConfigMap'}
    return next(v['server.mjs'] for k, v in cms.items() if k.endswith('-router-config'))
js30 = router_js('render-max30.yaml')
if "parseInt('30', 10)" not in js30 or "parseInt('50', 10)" in js30:
    raise SystemExit('FAIL: storage.maxWorkspaceGi=30 override did not reach the rendered router (or default 50 leaked)')
(out / 'router-server-max30.mjs').write_text(js30)
jsdef = router_js('render-maxdefault.yaml')
if "parseInt('50', 10)" not in jsdef:
    raise SystemExit('FAIL: absent storage.maxWorkspaceGi did not fall back to the default 50')
print('override render: max=30 embedded; absent value falls back to 50')
PY
POD_NAMESPACE=openwork-web-helm PLATFORM_INTEGRATION_ENABLED=true USER_REGISTRY_SECRET=openwork-web-helm-users \
  USER_INSTANCE_IMAGE=ghcr.io/ai-solution-eng/openwork-server:0.18.59-1.18.30-r4 \
  USER_INIT_IMAGE=ghcr.io/ai-solution-eng/openwork-server:0.18.59-1.18.30-r4 \
  SESSION_SECRET=storage-expand-test-session-secret \
  node scripts/test-storage-expand.mjs "$TMP/router-server.mjs" "$TMP/router-server-max30.mjs" "$TMP/data-manager.mjs"

echo '==> user manifest + NetworkPolicy harness'
POD_NAMESPACE=openwork-web-helm USER_INSTANCE_IMAGE=ghcr.io/ai-solution-eng/openwork-server:0.18.59-1.18.30-r4 USER_INIT_IMAGE=ghcr.io/ai-solution-eng/openwork-server:0.18.59-1.18.30-r4 node scripts/test-user-manifest.mjs "$TMP/router-server.mjs"

echo '==> fail-closed registry + orphan/classic auto-heal harness'
POD_NAMESPACE=openwork-web-helm PLATFORM_INTEGRATION_ENABLED=true USER_REGISTRY_SECRET=openwork-web-helm-users \
  USER_INSTANCE_IMAGE=ghcr.io/ai-solution-eng/openwork-server:0.18.59-1.18.30-r4 \
  USER_INIT_IMAGE=ghcr.io/ai-solution-eng/openwork-server:0.18.59-1.18.30-r4 \
  node scripts/test-fail-closed.mjs "$TMP/router-server.mjs"

echo 'ALL SECURITY HARDENING TESTS PASSED'
