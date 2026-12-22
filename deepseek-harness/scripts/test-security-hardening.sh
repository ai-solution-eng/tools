#!/usr/bin/env bash
# Stage B security regression gate for the DSH chart (0.4.86).
# Full hardening: Docker-in-Docker removed (no broker/dind/DOCKER_HOST), unit
# pod non-root/RO rootfs/drop ALL/seccomp/automount off + minimal root init,
# loopback internal binds, ingress+egress per-unit NP allowlist, hardened
# router pod + router NP egress, startup broker sweep + gated re-stamp sweep,
# Service trim to 8082, register 403, SSO-gated fail-closed platform adoption,
# RBAC/cleanup, scrubbed placeholder secrets. 0.4.85 also gates the
# self-service personal-workspace expansion (router PVC-patch RBAC + expand
# endpoint, DATA_MANAGER_MAX_WORKSPACE_GI, Data Manager payload/UI; see
# scripts/test-storage.mjs).
# Runs locally; needs helm + python3(PyYAML) + node. No cluster required.
set -euo pipefail
cd "$(dirname "$0")/.."
TMP="$(mktemp -d /tmp/dsh-sec.XXXXXX)"
trap 'rm -rf "$TMP"' EXIT

echo '==> helm lint + render (values-g2)'
helm lint . -f values-g2.yaml >/dev/null
helm template dsh-web-helm . -f values-g2.yaml --namespace dsh-web-helm > "$TMP/render.yaml"
helm template dsh-web-helm . -f values-g2.yaml --namespace dsh-web-helm --set networkPolicy.router.enabled=false > "$TMP/render-no-router-np.yaml"
helm template dsh-web-helm . -f values-g2.yaml --namespace dsh-web-helm --set networkPolicy.enabled=false > "$TMP/render-no-np.yaml"
helm template dsh-web-helm . -f values-g2.yaml --namespace dsh-web-helm --set rollout.restampOnStart=false > "$TMP/render-restamp-off.yaml"
helm template dsh-web-helm . -f values-g2.yaml --namespace dsh-web-helm --set storage.maxWorkspaceGi=17 > "$TMP/render-max17.yaml"
helm template dsh-web-helm . -f values-g2.yaml --namespace dsh-web-helm --set storage.maxWorkspaceGi=null > "$TMP/render-max-default.yaml"
helm template dsh-web-helm . -f values.yaml --namespace dsh-web-helm > "$TMP/render-default.yaml"
helm template dsh-web-helm . -f values-dev-day.yaml --namespace dsh-web-helm > "$TMP/render-devday.yaml"

python3 - "$TMP" <<'PY'
import pathlib, re, sys, yaml
out = pathlib.Path(sys.argv[1])
raw = (out / 'render.yaml').read_text()
docs = [d for d in yaml.safe_load_all(raw) if d]
fails = []
def check(cond, msg):
    if not cond:
        fails.append(msg)
root = pathlib.Path('.')
def read(rel):
    return (root / rel).read_text()

# ---- Chart / values invariants (Stage B) ----
chart = read('Chart.yaml')
check('version: "0.4.87"' in chart, 'Chart.yaml version must be 0.4.87')
for name in ['values.yaml', 'values-g2.yaml', 'values-dev-day.yaml']:
    v = yaml.safe_load(read(name))
    check(v.get('RUNTIME_REV') == 85, name + ': RUNTIME_REV must be 85')
    check(v.get('storage', {}).get('maxWorkspaceGi') == 50, name + ': storage.maxWorkspaceGi must be 50')
    check(v.get('storage', {}).get('workspaceSize') == '5Gi', name + ': storage.workspaceSize must stay 5Gi')
    check(v.get('images', {}).get('user') == 'ghcr.io/ai-solution-eng/deepseek-harness:0.3.0-rc.4-r2', name + ': images.user must be the -r2 image')
    check(v.get('images', {}).get('init') == 'ghcr.io/ai-solution-eng/deepseek-harness:0.3.0-rc.4-r2', name + ': images.init must be the -r2 image')
    check('docker' not in v, name + ': docker.* block must be removed')
    check('auth' not in v, name + ': dead auth block must be removed')
    check(v.get('sessionSecret') == 'CHANGEME', name + ': sessionSecret must be a CHANGEME placeholder')
    check(v.get('admin', {}).get('password') == 'CHANGEME', name + ': admin.password must be a CHANGEME placeholder')
    check(v.get('rollout', {}).get('restampOnStart') is True, name + ': rollout.restampOnStart must default true')
    np = v.get('networkPolicy', {})
    check(np.get('enabled') is True, name + ': networkPolicy.enabled true')
    check(np.get('allowPublicEgress') is False, name + ': networkPolicy.allowPublicEgress false')
    cidrs = np.get('allowedCidrs') or []
    for c in ['10.96.0.10/32', '10.96.0.196/32', '10.79.90.173/32', '10.78.90.46/32']:
        check(c in cidrs, name + ': allowedCidrs missing ' + c)
    for bad in ['10.0.0.0/8', '172.16.0.0/12', '10.96.0.1/32', '172.28.1.61/32', '172.28.1.62/32', '172.28.1.63/32', '0.0.0.0/0']:
        check(bad not in cidrs, name + ': allowedCidrs must NOT contain ' + bad)
    svc = {e.get('namespace'): e for e in (np.get('egressServices') or [])}
    for ns, port in [('kube-system', 53), ('pcai-llm', 9200), ('hpe-networking-mcp', 8000), ('outlook-mcp', 9104), ('litellm-0-4-12', 4000), ('litellm', 4000), ('trivy-mcp', 8080), ('langfuse-v4', 3000), ('ezapp-deploy-mcp', 9090), ('applygate-mcp', 9102), ('finance-mcp', 8000), ('searxng-mcp', 9090)]:
        check(ns in svc, name + ': egressServices missing namespace ' + ns)
        if ns in svc:
            check(any(p.get('port') == port for p in svc[ns].get('ports', [])), name + ': egressServices ' + ns + ' missing port ' + str(port))
    check('k8s-mcp-ops' not in svc, name + ': egressServices must not allow k8s-mcp-ops')
    router = np.get('router', {})
    check(router.get('enabled') is True, name + ': networkPolicy.router.enabled true')
    check(router.get('egressCidrs') == ['10.96.0.0/12', '10.224.0.0/16', '172.28.1.61/32', '172.28.1.62/32', '172.28.1.63/32'], name + ': router egressCidrs exact')

# ---- no committed sample secrets anywhere in values/README ----
for name in ['values.yaml', 'values-g2.yaml', 'values-dev-day.yaml', 'README.md']:
    text = read(name)
    for secret in ['4nK8wQ2vR7pT3kL1mX9yB5dF3hJ6cZ0aG', '2vF6mQ4xKp8tL1nR7wY5cB9hDz3sUa0N', 'admin-password']:
        check(secret not in text, name + ': stale sample secret still present: ' + secret[:8] + '...')
check('Docker-in-Docker retired' in read('README.md'), 'README: Docker-in-Docker retirement documented')
check('Security hardening (0.4.80' in read('README.md'), 'README: Stage B security section present')
check('0.4.84' in read('README.md') and 'bash login shell' in read('README.md'), 'README: 0.4.84 bash login-shell fix documented')
check('0.4.85' in read('README.md') and 'maxWorkspaceGi' in read('README.md'), 'README: 0.4.85 self-service workspace expansion documented')
check('0.4.86' in read('README.md') and '0.3.0-rc.4' in read('README.md'), 'README: 0.4.86 dsh 0.3.0-rc.4 upgrade documented')
check('0.4.87' in read('README.md') and 'prefer-offline=true' in read('README.md'), 'README: 0.4.87 pnpm offline seed documented')
check('0.4.81' in read('README.md'), 'README: 0.4.81 init migration fix documented')
check('rollout.restampOnStart' in read('README.md'), 'README: restampOnStart documented')
check('Rollback / kill switches' in read('README.md'), 'README: rollback documented')

# ---- Static router NetworkPolicy (ingress + egress) ----
nps = [d for d in docs if d.get('kind') == 'NetworkPolicy']
check(len(nps) == 1, 'expected exactly one static NetworkPolicy (router); got ' + str(len(nps)))
if nps:
    np = nps[0]
    spec = np['spec']
    check(np['metadata']['name'] == 'dsh-web-helm-router-netpol', 'router NP name')
    check(np['metadata']['namespace'] == 'dsh-web-helm', 'router NP namespace')
    check(spec.get('podSelector', {}).get('matchLabels') == {'dsh-role': 'router'}, 'router NP podSelector must be dsh-role=router')
    check(spec.get('policyTypes') == ['Ingress', 'Egress'], 'router NP policyTypes must be [Ingress, Egress]')
    ing = spec.get('ingress', [])
    check(len(ing) == 1, 'router NP must have exactly one ingress rule')
    if ing:
        src = ing[0].get('from', [])
        check(len(src) == 1, 'router NP must have exactly one ingress source (no node CIDRs)')
        if src:
            check(src[0].get('namespaceSelector', {}).get('matchLabels', {}).get('kubernetes.io/metadata.name') == 'istio-system', 'router NP ingress namespace must be istio-system')
            check(src[0].get('podSelector', {}).get('matchLabels', {}).get('istio') == 'ingressgateway', 'router NP ingress pod selector must be istio=ingressgateway')
        check(ing[0].get('ports') == [{'protocol': 'TCP', 'port': 8080}], 'router NP ingress port must be TCP/8080 only')
    eg = spec.get('egress', [])
    check(len(eg) == 1, 'router NP must have exactly one egress rule')
    if eg:
        cidrs = [t.get('ipBlock', {}).get('cidr') for t in eg[0].get('to', [])]
        check(cidrs == ['10.96.0.0/12', '10.224.0.0/16', '172.28.1.61/32', '172.28.1.62/32', '172.28.1.63/32'], 'router NP egress CIDRs must be cluster/API only: ' + str(cidrs))
        check('0.0.0.0/0' not in cidrs, 'router NP must not allow public egress')

for fname, label in [('render-no-router-np.yaml', 'networkPolicy.router.enabled=false'), ('render-no-np.yaml', 'networkPolicy.enabled=false')]:
    other = [d for d in yaml.safe_load_all((out / fname).read_text()) if d]
    check(not [d for d in other if d.get('kind') == 'NetworkPolicy'], 'no NetworkPolicy should render with ' + label)
# restamp-off render: same static objects, router JS has restampOnStart=false
off_docs = [d for d in yaml.safe_load_all((out / 'render-restamp-off.yaml').read_text()) if d]
check(len([d for d in off_docs if d.get('kind') == 'NetworkPolicy']) == 1, 'restamp-off render keeps the router NP')

# ---- Router pod hardening (pod + container) ----
routers = [d for d in docs if d.get('kind') == 'Deployment' and d['metadata']['name'] == 'dsh-web-helm']
check(len(routers) == 1, 'expected one router Deployment')
if routers:
    tpl = routers[0]['spec']['template']
    check(tpl['metadata']['labels'].get('dsh-role') == 'router', 'router pod template must carry dsh-role=router')
    tps = tpl['spec']
    check(tps.get('serviceAccountName') == 'dsh-web-helm-router', 'router keeps its ServiceAccount (K8s API)')
    check(tps.get('automountServiceAccountToken') is not False, 'router must keep its ServiceAccount token mounted')
    check(tps.get('securityContext', {}).get('seccompProfile', {}).get('type') == 'RuntimeDefault', 'router pod seccompProfile RuntimeDefault')
    c = tps['containers'][0]
    check(c['image'] == 'node:22-bookworm-slim', 'router image must stay node:22-bookworm-slim')
    sc = c.get('securityContext') or {}
    check(sc.get('runAsNonRoot') is True, 'router runAsNonRoot true')
    check(sc.get('runAsUser') == 1000, 'router runAsUser 1000')
    check(sc.get('runAsGroup') == 1000, 'router runAsGroup 1000')
    check(sc.get('allowPrivilegeEscalation') is False, 'router allowPrivilegeEscalation false')
    check(sc.get('readOnlyRootFilesystem') is True, 'router readOnlyRootFilesystem true')
    check(sc.get('capabilities', {}).get('drop') == ['ALL'], 'router capabilities drop ALL')
    check(sc.get('seccompProfile', {}).get('type') == 'RuntimeDefault', 'router container seccomp RuntimeDefault')
    check(any(v.get('name') == 'router-tmp' and 'emptyDir' in v for v in tps.get('volumes', [])), 'router /tmp emptyDir volume')
    check(any(m.get('name') == 'router-tmp' and m.get('mountPath') == '/tmp' for m in c.get('volumeMounts', [])), 'router mounts /tmp emptyDir')

# ---- RBAC: netpol verbs + services list ----
roles = {d['metadata']['name']: d for d in docs if d.get('kind') == 'Role'}
crs = {d['metadata']['name']: d for d in docs if d.get('kind') == 'ClusterRole'}
def rule(obj, group, resource):
    for r in obj.get('rules', []):
        if r.get('apiGroups') == [group] and r.get('resources') == [resource]:
            return set(r.get('verbs', []))
    return set()
rel = roles.get('dsh-web-helm-router', {})
rel_np = rule(rel, 'networking.k8s.io', 'networkpolicies')
check({'get', 'list', 'create', 'patch', 'update', 'delete'} <= rel_np, 'release Role networkpolicies verbs incomplete: ' + str(sorted(rel_np)))
svc_verbs = rule(rel, '', 'services')
check({'get', 'list', 'create', 'patch', 'update', 'delete'} <= svc_verbs, 'release Role services verbs must keep list/get/create/patch/update/delete: ' + str(sorted(svc_verbs)))
dep_verbs = rule(rel, 'apps', 'deployments')
check({'get', 'list', 'create', 'patch', 'update', 'delete'} <= dep_verbs, 'release Role deployments verbs incomplete (restamp needs get/list/patch): ' + str(sorted(dep_verbs)))
plat = crs.get('dsh-web-helm-router-platform', {})
plat_np = rule(plat, 'networking.k8s.io', 'networkpolicies')
check({'get', 'list', 'create', 'patch', 'update', 'delete'} <= plat_np, 'platform ClusterRole networkpolicies verbs incomplete: ' + str(sorted(plat_np)))
plat_dep = rule(plat, 'apps', 'deployments')
check({'get', 'list', 'create', 'patch', 'update', 'delete'} <= plat_dep, 'platform ClusterRole deployments verbs incomplete (restamp needs cluster-wide get/list/patch): ' + str(sorted(plat_dep)))
cleanup_plat = crs.get('dsh-web-helm-cleanup-platform', {})
cp_np = rule(cleanup_plat, 'networking.k8s.io', 'networkpolicies')
check({'get', 'list', 'delete'} <= cp_np, 'cleanup platform ClusterRole networkpolicies verbs incomplete: ' + str(sorted(cp_np)))
cleanup_rel = roles.get('dsh-web-helm-cleanup', {})
cr_np = rule(cleanup_rel, 'networking.k8s.io', 'networkpolicies')
check({'get', 'list', 'delete'} <= cr_np, 'cleanup release Role networkpolicies verbs incomplete: ' + str(sorted(cr_np)))
# ---- 0.4.85 RBAC: self-service personal workspace expansion PATCHes a PVC ----
pvc_rel = rule(rel, '', 'persistentvolumeclaims')
check({'get', 'create', 'list', 'delete', 'patch'} <= pvc_rel, 'release Role persistentvolumeclaims must include patch for self-service expand: ' + str(sorted(pvc_rel)))
pvc_plat = rule(plat, '', 'persistentvolumeclaims')
check({'get', 'list', 'create', 'delete', 'patch'} <= pvc_plat, 'platform ClusterRole persistentvolumeclaims must include patch for self-service expand: ' + str(sorted(pvc_plat)))

# ---- Pre-delete cleanup script: per-unit NPs in release + platform namespaces ----
cleanup_jobs = [d for d in docs if d.get('kind') == 'Job' and d['metadata']['name'] == 'dsh-web-helm-cleanup']
check(bool(cleanup_jobs), 'cleanup Job dsh-web-helm-cleanup missing')
if cleanup_jobs:
    c = cleanup_jobs[0]['spec']['template']['spec']['containers'][0]
    script = (c.get('args') or [''])[0]
    check("'/apis/networking.k8s.io/v1/networkpolicies'" in script, 'cleanup script must scan networkpolicies cluster-wide')
    check("deleteByLabel('/apis/networking.k8s.io/v1/namespaces/' + ns + '/networkpolicies', um, 'networkpolicies', ns)" in script, 'cleanup script must delete per-unit NPs in every unit namespace (release + platform)')
    check("deleteByLabel('/api/v1/namespaces/' + ns + '/services', um, 'services', ns)" in script, 'cleanup script must keep deleting unit Services')

# ---- Router JS: hardening, allowlist NP, sweep + restamp, register 403, SSO gate/fail-closed ----
cms = {d['metadata']['name']: d.get('data', {}) for d in docs if d.get('kind') == 'ConfigMap'}
router_cm = next((v for k, v in cms.items() if k.endswith('-router-config')), None)
check(router_cm is not None, 'router-config ConfigMap missing')
if router_cm:
    js = router_cm.get('server.mjs', '')
    (out / 'router-server.mjs').write_text(js)
    # banned: dead DinD builders/specs, privileged/Ptrace, old root-boot steps, Docker image
    for banned in ['ensureDindBroker', 'dindBrokerDeploymentManifest', 'dindBrokerServiceManifest', 'dindBrokerNetpolManifest', 'dindBrokerVersion', 'dindContainerSpec', 'dindDaemonEnv', 'dockerSidecarHere', 'dockerBrokerHere', 'dockerHostForUnit', 'SYS_PTRACE', 'SYS_ADMIN', 'docker:28-dind', "name: 'DOCKER_HOST'", '-i 0.0.0.0', "const HOST = '0.0.0.0'", 'privileged: true', 'ln -sf /var/dsh/bin/uv /usr/local/bin', 'ln -sf /opt/dsh/npm/bin/dsh /usr/local/bin', 'ln -sf /var/dsh/data/npm/bin/pnpm /usr/local/bin', 'ln -sf /var/dsh/data/npm/bin/dsh /usr/local/bin', 'rm -f /usr/lib/python', 'apt-get install', 'apt-get update', 'useradd -M', 'groupadd -g', "pathname === '/__dsh_register' && method === 'POST'"]:
        check(banned not in js, 'router JS still contains ' + banned)
    # ---- 0.4.84: dsh-web must be a BASH login shell; init-dsh-storage stays sh ----
    check("command: ['/bin/bash', '-lc', appCommand]" in js, "router JS must launch dsh-web with ['/bin/bash', '-lc', appCommand] (0.4.84 login-shell fix)")
    check("command: ['/bin/sh', '-lc', appCommand]" not in js, "router JS must NOT launch dsh-web with '/bin/sh -lc' (dash aborts on a bash-only user .bashrc)")
    check("command: ['/bin/sh', '-lc', initCommand]" in js, "router JS must keep init-dsh-storage on ['/bin/sh', '-lc', initCommand]")
    check("command: ['/bin/bash', '-lc', initCommand]" not in js, "init-dsh-storage must stay on /bin/sh, not move to bash")
    check("const RUNTIME_REV = '85'" in js, "rendered router JS RUNTIME_REV must be 85")
    check("prefer-offline=true" in js and "ignore-workspace-root-check=true" in js, "router JS must seed .npmrc with prefer-offline and ignore-workspace-root-check")
    # ---- 0.4.85: self-service personal workspace expansion (router-served) ----
    check("const maxWorkspaceGiRaw = parseInt('50', 10)" in js, "router must embed storage.maxWorkspaceGi (50) for the expand cap")
    check("const maxWorkspaceGi = Number.isFinite(maxWorkspaceGiRaw) && maxWorkspaceGiRaw > 0 ? maxWorkspaceGiRaw : 50" in js, "router must default the expand cap to 50 when storage.maxWorkspaceGi is absent/invalid")
    check("{ name: 'DATA_MANAGER_MAX_WORKSPACE_GI', value: String(maxWorkspaceGi) }" in js, "dsh-web container must get DATA_MANAGER_MAX_WORKSPACE_GI from the router max")
    check("if (pathname === '/data-manager/api/storage/expand')" in js, "router must intercept POST /data-manager/api/storage/expand before proxying")
    check("if (method !== 'POST')" in js and "allow: 'POST'" in js, "expand path must answer non-POST with 405 + Allow: POST")
    check("error: 'authentication required'" in js, "expand endpoint must 401 without a session")
    check("error: 'method not allowed'" in js, "expand endpoint 405 JSON")
    check("error: 'invalid JSON body'" in js, "expand endpoint 400 invalid JSON body")
    check("error: 'sizeGi must be a whole number of GiB'" in js, "expand endpoint 400 invalid sizeGi")
    check("error: 'sizeGi exceeds the maximum of ' + maxWorkspaceGi + ' GiB'" in js, "expand endpoint 400 over-max")
    check("error: 'storage can only be increased'" in js, "expand endpoint 400 increase-only phrase")
    check("error: 'personal workspace claim not found'" in js, "expand endpoint 404 claim-not-found JSON")
    check("error: 'the storage class rejected the resize (it may not support volume expansion)'" in js, "expand endpoint 422 storage-class rejection JSON")
    check("function mapStorageUpstreamError(error)" in js and "status === 403 && /resiz|expan/i.test(raw)" in js, "expand endpoint must map the K8s 403 resize-admission rejection to the storage-class 422 hint")
    check("const mapped = mapStorageUpstreamError(error)" in js, "expand endpoint must route upstream errors through mapStorageUpstreamError")
    check("error: 'storage expansion failed; try again later'" in js, "expand endpoint generic 502 JSON")
    check("async function handleStorageExpand(request, response, identity)" in js, "handleStorageExpand handler missing")
    check("claimForDeploymentVolume(deployment, 'personal-workspace') || claimName" in js, "expand endpoint must derive the claim from the user's own Deployment (fallback names.workspaceClaim)")
    check("const unitNs = names.namespace || namespace" in js, "expand endpoint must use the resolved unit namespace")
    check("storage: sizeGi + 'Gi'" in js, "expand PATCH body must be the validated integer + Gi")
    check("json(response, 200, { ok: true, previousGi, sizeGi, maxGi: maxWorkspaceGi, claim: claimName, namespace: unitNs })" in js, "expand success payload shape")
    check("console.log('[storage] ' + slug + ': expanded ' + unitNs + '/' + claimName + ' ' + String(currentRaw) + ' -> ' + sizeGi + 'Gi')" in js, "[storage] expand log line")
    check("function parseStorageQuantityBytes(value)" in js and "Ki|Mi|Gi|Ti|K|M|G|T" in js, "storage quantity parser (Gi/Mi/G/M/plain) missing")
    check("sizeGi * GIB_BYTES <= currentBytes" in js, "increase-only check must compare bytes")
    check("function readExpandBody(request, maxBytes = 1024)" in js, "expand body reader must be capped at 1 KiB")
    check("error: 'storage expansion is not permitted for this workspace'" in js, "expand endpoint must refuse protected shared/platform claims with 403")
    check("const protectedClaims = [platformSharedClaim, platformUserClaim, unitSharedClaim, sharedWorkspaceClaim]" in js, "protected-claim rail missing")
    check("const PVC_NAME_RE = /^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$/" in js, "PVC name validation regex missing")
    check("claimName.indexOf('..') >= 0 || !PVC_NAME_RE.test(claimName)" in js, "expand endpoint must reject a malformed Deployment claim name before building an API path")
    check("unhandled expand failure" in js, "expand intercept must catch a rejected handler and answer JSON")
    for forbidden in ['body.claim', 'body.namespace', 'body.user', 'body.slug', 'body.maxGi', 'body.storage']:
        check(forbidden not in js, 'expand endpoint must never read ' + forbidden + ' from the request body')
    # ---- 0.4.81 init fixes must remain in place alongside the 0.4.84 shell change ----
    check('if [ -n "$USER_INFO_UID" ] && [ "$USER_INFO_UID" != "0" ] && [ "$(id -u)" = "0" ]' in js, '0.4.81 root guard (USER_INFO_UID/forced-UID namespaces) missing from init command')
    check('chown -R "$USER_INFO_UID:$USER_INFO_GID" /var/dsh/bin' in js, '0.4.81 root chown of /var/dsh/bin missing from init command')
    check('rm -f /var/dsh/bin/dsh-startup.sh' in js, '0.4.81 stale startup-launcher removal missing from init command')
    # r2 image must ship /bin/bash for the dsh-web login shell; the startup launcher is bash.
    dockerfile = read('docker/user/Dockerfile')
    check('FROM node:24.24.0-bookworm-slim' in dockerfile, 'user image base must remain node:24.24.0-bookworm-slim (ships /bin/bash)')
    check('bash ca-certificates' in dockerfile, 'user image Dockerfile must install bash (r2 image has /bin/bash)')
    check('SHELL ["/bin/bash", "-o", "pipefail", "-c"]' in dockerfile, 'user image Dockerfile must build with /bin/bash')
    sweep_start = js.find('async function sweepLegacyDind()')
    sweep_end = js.find('// --- Stage B startup re-stamp sweep', sweep_start)
    check(sweep_start > 0 and sweep_end > sweep_start, 'sweepLegacyDind function not found / extent not found')
    sweep = js[sweep_start:sweep_end] if sweep_start >= 0 and sweep_end > sweep_start else ''
    check("k8sRequest('PATCH'" not in sweep, 'sweepLegacyDind must not PATCH (restamp is a separate gated pass; unit Deployments/annotations/templates untouched by the sweep)')
    check("labels['dsh-dind-broker'] === 'true' || name.startsWith('dsh-dind-')" in sweep, 'sweep must match brokers by label AND dsh-dind-* name')
    check("if (name.startsWith('dsh-user-')) continue" in sweep, 'sweep must never delete dsh-user-* unit objects')
    check('ensureService(' in sweep, 'sweep must trim existing unit Services via ensureService')
    check('ensureUnitNetworkPolicy(' in sweep, 'sweep must ensure per-unit NetworkPolicies')
    check("unit-dedup" in sweep and "retiring duplicate release-namespace unit" in sweep, 'sweep must retire release-ns duplicate in favour of the platform unit')
    # restamp function: converges via upsert, handles failure, logs, preserves platform context
    rs_start = js.find('async function restampAllUnits()')
    rs_end = js.find("const ttydVersion = '1.7.7'", rs_start)
    restamp = js[rs_start:rs_end] if rs_start >= 0 and rs_end > rs_start else ''
    check(rs_start > 0 and rs_end > rs_start, 'restampAllUnits not found')
    for req in ['if (!restampOnStart)', 'skipping release-namespace duplicate', 'platformFromExistingDeployment', 'claimForDeploymentVolume', 'ensureService(', 'ensureUnitNetworkPolicy(', 'upsertUserDeployment(', 'failed += 1', '[restamp] done:', 'dsh-user-managed=true']:
        check(req in restamp, 'restampAllUnits missing: ' + req)
    for required in [
        'function sweepLegacyDind',
        'async function restampAllUnits',
        'function platformFromExistingDeployment',
        'function deploymentHasDockerArtifacts',
        'function ensureUnitNetworkPolicy',
        'function unitNetworkPolicyManifest',
        'function unitNetworkPolicyName',
        'const fetchPlatformPvc = async (claimName)',
        'self-registration is disabled',
        'if (platformEnabled && isSsoUser)',
        "unitNetworkPolicyName(slug)",
        "policyTypes: ['Ingress', 'Egress']",
        "namespaceSelector: { matchLabels: { 'kubernetes.io/metadata.name: namespace } }".replace('metadata.name:', 'metadata.name\':'),
        "podSelector: { matchLabels: { 'dsh-role': 'router' } }",
        "ports: [{ protocol: 'TCP', port: 8082 }]",
        "if (error.statusCode === 404) return null",
        "throw error",
        "const value = await fetchPlatformContext(userId)",
        "platformContextCache.set(userId, { at: now, value })",
        "function servicePortsMatch(existingPorts, desiredPorts)",
        "if (existingList.length !== desiredList.length) return false",
        "{ name: 'http-preview', protocol: 'TCP', port: 8082, targetPort: 8082 }",
        "port: 8082",
        "const restampOnStart = true",
        "if (!restampOnStart) return",
        "'dsh-web-helm/docker': null",
        "automountServiceAccountToken: false",
        "serviceAccountName: 'default'",
        "seccompProfile: { type: 'RuntimeDefault' }",
        "readOnlyRootFilesystem: true",
        "runAsNonRoot: true",
        "capabilities: { drop: ['ALL'] }",
        "add: ['CHOWN', 'DAC_OVERRIDE', 'FOWNER', 'SETUID', 'SETGID']",
        "drop: ['ALL'], add: ['CHOWN', 'DAC_OVERRIDE', 'FOWNER', 'SETUID', 'SETGID']",
        "NODE_USE_ENV_PROXY",
        "'NODE_USE_ENV_PROXY', value: '1'",
        "-i 127.0.0.1",
        "required command missing",
        "refusing to start with a missing toolchain",
        "--reuid=$USER_INFO_UID --regid=$USER_INFO_GID",
        "const runtimeUid = platform && platform.identity ? Number(platform.identity.uid) : 1000",
        "const runtimeGid = platform && platform.identity ? Number(platform.identity.gid) : 1000",
        "networkPolicyEgressServices",
        "networkPolicyAllowPublicEgress",
        "networkPolicyAllowedCidrs",
    ]:
        check(required in js, 'router JS missing required Stage B marker: ' + required)
    check(re.search(r"setTimeout\(\(\) => \{\s*sweepLegacyDind\(\)\s*\.catch\([\s\S]*?\.finally\(\(\) => \{\s*setTimeout\(\(\) => \{\s*restampAllUnits\(\)\.catch\([\s\S]*?\}, 1500\)\s*\}\)\s*\}, 1500\)", js) is not None, 'startup timer must chain sweepLegacyDind -> restampAllUnits (two 1.5s delays, catch/log)')
    check(re.search(r'persistentvolumeclaims/[^\n]*platformSharedClaim[^\n]*\.catch\(', js) is None, 'platform shared PVC fetch must not fail open with .catch()')
    check(re.search(r'persistentvolumeclaims/[^\n]*platformUserClaim[^\n]*\.catch\(', js) is None, 'platform user PVC fetch must not fail open with .catch()')
    check("if (platformEnabled) {\n        const platform = await platformContextForUser(userId)" not in js, 'ungated platform adoption branch still present')

# ---- restamp-off render: router JS carries restampOnStart=false ----
off_cm = next((d.get('data', {}) for d in off_docs if d.get('kind') == 'ConfigMap' and d['metadata']['name'].endswith('-router-config')), None)
check(off_cm is not None, 'restamp-off router-config missing')
if off_cm:
    (out / 'router-restamp-off.mjs').write_text(off_cm.get('server.mjs', ''))
    check('const restampOnStart = false' in off_cm.get('server.mjs', ''), 'restamp-off render must set const restampOnStart = false')

# ---- 0.4.85: storage.maxWorkspaceGi is embedded in the router; absent -> default 50 ----
for fname, expected in [('render-max17.yaml', '17'), ('render-max-default.yaml', '50')]:
    md = [d for d in yaml.safe_load_all((out / fname).read_text()) if d]
    mcm = next((v for k, v in {d['metadata']['name']: d.get('data', {}) for d in md if d.get('kind') == 'ConfigMap'}.items() if k.endswith('-router-config')), None)
    check(mcm is not None and ("const maxWorkspaceGiRaw = parseInt('" + expected + "', 10)") in mcm.get('server.mjs', ''), fname + ': router expand cap must render storage.maxWorkspaceGi as ' + expected)
    check(mcm is not None and "{ name: 'DATA_MANAGER_MAX_WORKSPACE_GI', value: String(maxWorkspaceGi) }" in mcm.get('server.mjs', ''), fname + ': dsh-web env must carry the rendered cap')

# ---- preview config: loopback binds + nginx non-root paths ----
pv = next((d.get('data', {}) for d in docs if d.get('kind') == 'ConfigMap' and d['metadata']['name'].endswith('-preview-config')), None)
check(pv is not None, 'preview-config ConfigMap missing')
if pv:
    dm = pv.get('data_manager.mjs', '')
    tm = pv.get('terminal_manager.js', '')
    ng = pv.get('nginx.conf', '')
    av = pv.get('auth_validator.mjs', '')
    dhtml = pv.get('data_manager.html', '')
    (out / 'data_manager.mjs').write_text(dm)
    (out / 'data_manager.html').write_text(dhtml)
    check("const HOST = process.env.DATA_MANAGER_HOST || '127.0.0.1'" in dm, 'data_manager must default to 127.0.0.1')
    check("const HOST = process.env.TERMINAL_MANAGER_HOST || '127.0.0.1'" in tm, 'terminal_manager must default to 127.0.0.1')
    check("const HOST = '0.0.0.0'" not in dm and "const HOST = '0.0.0.0'" not in tm, 'managers must not hardcode 0.0.0.0')
    check("server.listen(PORT, '127.0.0.1'" in av, 'auth validator binds 127.0.0.1')
    check('pid /tmp/nginx.pid;' in ng, 'nginx pid under /tmp')
    check('listen 8082;' in ng, 'nginx listens on 8082')
    check('worker_processes 1;' in ng and 'user ' not in ng.split('http {')[0], 'nginx stays non-root-safe (no user directive)')
    # ---- 0.4.85: data_manager storage payload + refresh + expand UI ----
    check("process.env.DATA_MANAGER_MAX_WORKSPACE_GI || '50'" in dm, 'data_manager must read DATA_MANAGER_MAX_WORKSPACE_GI with a 50 default')
    check('const MAX_WORKSPACE_GI' in dm, 'data_manager MAX_WORKSPACE_GI missing')
    check("async function handleStorage(req, res, url)" in dm, 'handleStorage must receive the request URL (for ?refresh=1)')
    check("return handleStorage(req, res, url)" in dm, 'storage route must pass the URL to handleStorage')
    check("const refresh = !!(url && url.searchParams && url.searchParams.get('refresh') === '1')" in dm, 'handleStorage must parse refresh=1')
    check("if (!refresh && storageCache && now - storageCacheTime < STORAGE_CACHE_MS)" in dm, 'refresh=1 must bypass storageCache')
    check("expandable: root.key === 'personal'" in dm, 'only the personal root must be expandable in /api/storage')
    check("...(root.key === 'personal' ? { maxGi: MAX_WORKSPACE_GI } : {})" in dm, 'personal root must carry maxGi from MAX_WORKSPACE_GI')
    check("const API = '/data-manager/api';" in dhtml, 'Data Manager API base must be root-relative /data-manager/api')
    for marker in [
        "api('/storage/expand'",
        "method: 'POST'",
        "'Content-Type': 'application/json'",
        'JSON.stringify({ sizeGi })',
        'setTimeout(function () { loadStorage(true); }, 4000)',
        'setTimeout(function () { loadStorage(true); }, 10000)',
        "'/storage' + (refresh ? '?refresh=1' : '')",
        'si-expand-input',
        'si-expand-note',
        'increase only; up to ',
        'resize may take a few seconds',
        'Expand',
    ]:
        check(marker in dhtml, 'data_manager.html missing storage-expand marker: ' + marker)

# ---- default/dev-day renders are Stage B too ----
for fname in ['render-default.yaml', 'render-devday.yaml']:
    dd = [d for d in yaml.safe_load_all((out / fname).read_text()) if d]
    dcm = next((v for k, v in {d['metadata']['name']: d.get('data', {}) for d in dd if d.get('kind') == 'ConfigMap'}.items() if k.endswith('-router-config')), None)
    check(dcm is not None and 'const restampOnStart = true' in dcm.get('server.mjs', ''), fname + ': router restampOnStart true')
    dnps = [d for d in dd if d.get('kind') == 'NetworkPolicy']
    check(len(dnps) == 1 and dnps[0]['spec'].get('policyTypes') == ['Ingress', 'Egress'], fname + ': router NP ingress+egress')

if fails:
    print('FAILURES:')
    for x in fails:
        print(' -', x)
    sys.exit(1)
print('PASS: helm render Stage B static security assertions (0.4.87, values/images/RUNTIME_REV 85/no docker, bash login shell for dsh-web + sh init, 0.4.81 init fixes preserved, router NP ingress+egress, hardened router pod, RBAC/cleanup incl. PVC patch, unit/pod/NP/startup markers, restamp gating, register 403, SSO gate/fail-closed, loopback binds, scrubbed secrets, self-service storage: storage.maxWorkspaceGi/default 50 + DATA_MANAGER_MAX_WORKSPACE_GI + expand endpoint markers/error map + data_manager refresh/payload + UI markers, profile .npmrc prefer-offline seed)')
PY

echo '==> node --check router server.mjs'
node --check "$TMP/router-server.mjs"
node --check "$TMP/router-restamp-off.mjs"

echo '==> runtime manifest / NetworkPolicy / sweep / restamp / platform harness'
POD_NAMESPACE=dsh-web-helm PLATFORM_INTEGRATION_ENABLED=true USER_REGISTRY_SECRET=dsh-web-helm-users node scripts/test-user-manifest.mjs "$TMP/router-server.mjs" "$TMP/router-restamp-off.mjs"

echo '==> self-service storage expansion (router endpoint/auth/validation/cross-user, DM payload/refresh, UI, env/max)'
node scripts/test-storage.mjs "$TMP/router-server.mjs" "$TMP/data_manager.mjs" "$TMP/data_manager.html"

echo '==> classic user .bashrc login-shell regression (bash -lc succeeds, dash sh -lc fails)'
REG_HOME="$TMP/classic-user-home"
mkdir -p "$REG_HOME"
printf '%s\n' '[ -f "$HOME/.bashrc" ] && . "$HOME/.bashrc"' > "$REG_HOME/.bash_profile"
cp "$REG_HOME/.bash_profile" "$REG_HOME/.profile"
cat > "$REG_HOME/.bashrc" <<'RC'
export PATH="$HOME/.local/bin:/var/dsh/bin:/var/dsh/data/npm/bin:$PATH"
function simplemind_prompt() { echo simplemind-prompt; }
eval 'function simplemind_eval() { echo simplemind-eval; }'
RC
if ! bash_out="$(env -i HOME="$REG_HOME" PATH="/usr/local/bin:/usr/bin:/bin" /bin/bash -lc 'simplemind_prompt && simplemind_eval' 2>&1)"; then
  echo "FAIL: /bin/bash -lc rejected a bash-only .bashrc: $bash_out" >&2
  exit 1
fi
case "$bash_out" in
  *simplemind-prompt*simplemind-eval*) ;;
  *) echo "FAIL: /bin/bash -lc did not run both bash-only functions: $bash_out" >&2; exit 1 ;;
esac
sh_rc=0
sh_err="$(env -i HOME="$REG_HOME" PATH="/usr/local/bin:/usr/bin:/bin" /bin/sh -lc 'true' 2>&1)" || sh_rc=$?
if [ "$sh_rc" = "0" ]; then
  echo "FAIL: /bin/sh -lc accepted the bash-only .bashrc — /bin/sh is not dash on this host; regression baseline cannot be demonstrated" >&2
  exit 1
fi
case "$sh_err" in
  *"Syntax error"*) ;;
  *) echo "FAIL: /bin/sh -lc failed without a syntax error: $sh_err" >&2; exit 1 ;;
esac
# The chart's chosen dsh-web login shell must be bash; init must remain sh.
grep -Fq "command: ['/bin/bash', '-lc', appCommand]" "$TMP/router-server.mjs" || { echo "FAIL: rendered router dsh-web command is not bash -lc" >&2; exit 1; }
grep -Fq "command: ['/bin/sh', '-lc', initCommand]" "$TMP/router-server.mjs" || { echo "FAIL: rendered router init command is not sh -lc" >&2; exit 1; }
echo "PASS: classic bash-only .bashrc — bash -lc exit 0 ($bash_out); sh -lc exit $sh_rc ($sh_err); chart uses bash for dsh-web, sh for init"

echo 'ALL STAGE B SECURITY HARDENING TESTS PASSED'
