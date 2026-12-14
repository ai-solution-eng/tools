"""
Cluster access for framework-upgrader: EzAppConfigs, operator Job pods/logs, ChartMuseum, backups.

Set FAKE_BACKEND=<dir> to run the UI offline against JSON/tgz fixtures (used by tests).
"""
import datetime as dt
import glob
import hashlib
import json
import os

import requests

GROUP = os.environ.get("EZAPP_GROUP", "ezconfig.hpe.ezaf.com")
VERSION = os.environ.get("EZAPP_VERSION", "v1alpha1")
PLURAL = "ezappconfigs"
CHARTMUSEUM = os.environ.get("CHARTMUSEUM_URL", "http://chartmuseum.ez-chartmuseum-ns:8080").rstrip("/")
OPERATOR_NS = os.environ.get("OPERATOR_NAMESPACE", "ezapp-system")
SELF_NS = os.environ.get("POD_NAMESPACE", "framework-upgrader")
BACKUP_LABEL = "framework-upgrader/backup"
KEEP_BACKUPS = int(os.environ.get("KEEP_BACKUPS", "10"))


class BackendError(Exception):
    pass


def _cr_key(ns, name):
    return hashlib.sha1(f"{ns}/{name}".encode()).hexdigest()[:10]


# ======================================================================= real
class KubeBackend:
    def __init__(self):
        from kubernetes import client, config

        config.load_incluster_config()
        self.client = client
        self.co = client.CustomObjectsApi()
        self.core = client.CoreV1Api()
        self.http = requests.Session()
        self.http_session = requests.Session()

    # ---------------- EzAppConfig
    def list_apps(self):
        return self.co.list_cluster_custom_object(GROUP, VERSION, PLURAL).get("items", [])

    def get_app(self, ns, name):
        if ns:
            return self.co.get_namespaced_custom_object(GROUP, VERSION, ns, PLURAL, name)
        return self.co.get_cluster_custom_object(GROUP, VERSION, PLURAL, name)

    def patch_app(self, ns, name, spec_patch, resource_version):
        body = {"metadata": {"resourceVersion": resource_version}, "spec": spec_patch}
        try:
            if ns:
                return self.co.patch_namespaced_custom_object(GROUP, VERSION, ns, PLURAL, name, body)
            return self.co.patch_cluster_custom_object(GROUP, VERSION, PLURAL, name, body)
        except self.client.exceptions.ApiException as e:
            if e.status == 409:
                raise BackendError("The app changed since this page loaded (someone else edited it). "
                                   "Reload and plan again.") from e
            raise BackendError(f"patch failed: {e.status} {e.reason}: {e.body}") from e

    # ---------------- operator jobs
    def job_pods(self, prefix):
        pods = self.core.list_namespaced_pod(OPERATOR_NS).items
        out = []
        for p in pods:
            if p.metadata.name.startswith(prefix + "-"):
                out.append({
                    "name": p.metadata.name,
                    "phase": p.status.phase,
                    "created": p.metadata.creation_timestamp,
                })
        return sorted(out, key=lambda x: x["created"] or dt.datetime.min, reverse=True)

    def pod_log(self, pod, tail=800):
        try:
            return self.core.read_namespaced_pod_log(pod, OPERATOR_NS, tail_lines=tail)
        except self.client.exceptions.ApiException as e:
            return f"(cannot read log: {e.status} {e.reason})"

    # ---------------- ChartMuseum
    def chart_versions(self, chart):
        r = self.http.get(f"{CHARTMUSEUM}/api/charts/{chart}", timeout=20)
        if r.status_code == 404:
            return []
        r.raise_for_status()
        return r.json()

    def chart_tgz(self, chart, version):
        for v in self.chart_versions(chart):
            if str(v.get("version")) == str(version):
                url = (v.get("urls") or [f"charts/{chart}-{version}.tgz"])[0]
                if not url.startswith("http"):
                    url = f"{CHARTMUSEUM}/{url.lstrip('/')}"
                r = self.http.get(url, timeout=60)
                r.raise_for_status()
                return r.content
        return None

    def upload_chart(self, data: bytes):
        r = self.http.post(f"{CHARTMUSEUM}/api/charts", data=data, timeout=120)
        if r.status_code == 409:
            return "exists"
        if r.status_code >= 300:
            raise BackendError(f"ChartMuseum upload failed: {r.status_code} {r.text[:300]}")
        return "created"

    # ---------------- backups (ConfigMaps in our own namespace)
    def save_backup(self, cr, user, note):
        md, spec = cr["metadata"], cr.get("spec", {})
        key = _cr_key(md.get("namespace", ""), md["name"])
        ts = dt.datetime.now(dt.timezone.utc)
        body = self.client.V1ConfigMap(
            metadata=self.client.V1ObjectMeta(
                name=f"fu-{key}-{ts:%Y%m%d%H%M%S}",
                labels={BACKUP_LABEL: "true", "framework-upgrader/cr": key},
                annotations={"framework-upgrader/cr-namespace": md.get("namespace", ""),
                             "framework-upgrader/cr-name": md["name"]},
            ),
            data=_backup_data(cr, user, note, ts),
        )
        self.core.create_namespaced_config_map(SELF_NS, body)
        self._prune(key)

    def list_backups(self, ns, name):
        key = _cr_key(ns, name)
        items = self.core.list_namespaced_config_map(
            SELF_NS, label_selector=f"framework-upgrader/cr={key}").items
        out = [dict(cm.data or {}, _name=cm.metadata.name) for cm in items]
        return sorted(out, key=lambda b: b.get("timestamp", ""), reverse=True)

    def _prune(self, key):
        items = self.core.list_namespaced_config_map(
            SELF_NS, label_selector=f"framework-upgrader/cr={key}").items
        items.sort(key=lambda c: c.metadata.name, reverse=True)
        for cm in items[KEEP_BACKUPS:]:
            self.core.delete_namespaced_config_map(cm.metadata.name, SELF_NS)


    # ---------------- app namespace (read-only insight)
    def _ser(self, obj):
        return self.client.ApiClient().sanitize_for_serialization(obj)

    def ns_pods(self, ns):
        out = []
        for p in self.core.list_namespaced_pod(ns).items:
            st = p.status
            cs = st.container_statuses or []
            waiting = next((c.state.waiting.reason for c in cs if c.state and c.state.waiting), None)
            term = next((c.last_state.terminated.reason for c in cs if c.last_state and c.last_state.terminated), None)
            out.append({
                "name": p.metadata.name, "phase": st.phase, "node": p.spec.node_name,
                "ready": sum(1 for c in cs if c.ready), "containers": len(p.spec.containers),
                "restarts": sum(c.restart_count for c in cs), "reason": waiting or (st.reason or ""),
                "lastTermination": term or "", "created": p.metadata.creation_timestamp,
                "images": [{"container": c.name, "image": c.image, "imageID": c.image_id} for c in cs],
                "containerNames": [c.name for c in p.spec.containers],
                "release": (p.metadata.annotations or {}).get("meta.helm.sh/release-name")
                           or (p.metadata.labels or {}).get("app.kubernetes.io/instance"),
            })
        return sorted(out, key=lambda x: x["name"])

    def ns_events(self, ns, limit=60):
        evs = self.core.list_namespaced_event(ns).items
        def ts(e):
            return e.last_timestamp or e.event_time or e.first_timestamp or e.metadata.creation_timestamp
        evs.sort(key=lambda e: ts(e) or dt.datetime.min.replace(tzinfo=dt.timezone.utc), reverse=True)
        return [{"time": ts(e), "type": e.type, "reason": e.reason, "object": f"{e.involved_object.kind}/{e.involved_object.name}",
                 "message": e.message, "count": e.count} for e in evs[:limit]]

    def ns_pod_log(self, ns, pod, container=None, previous=False, tail=400):
        try:
            return self.core.read_namespaced_pod_log(pod, ns, container=container, previous=previous, tail_lines=tail)
        except self.client.exceptions.ApiException as e:
            return f"(cannot read log: {e.status} {e.reason})"

    def ns_workloads(self, ns):
        apps = self.client.AppsV1Api()
        out = []
        for kind, fn in (("Deployment", apps.list_namespaced_deployment), ("StatefulSet", apps.list_namespaced_stateful_set),
                         ("DaemonSet", apps.list_namespaced_daemon_set)):
            for o in fn(ns).items:
                d = self._ser(o)
                d["kind"] = kind
                out.append(d)
        return out

    def ns_pvcs(self, ns):
        return [{"name": p.metadata.name, "status": p.status.phase, "size": (p.status.capacity or {}).get("storage"),
                 "storageClass": p.spec.storage_class_name, "created": p.metadata.creation_timestamp,
                 "keep": (p.metadata.annotations or {}).get("helm.sh/resource-policy") == "keep"}
                for p in self.core.list_namespaced_persistent_volume_claim(ns).items]

    def release_name(self, ns, fallback):
        from collections import Counter
        c = Counter()
        try:
            for w in self.ns_workloads(ns):
                r = ((w.get("metadata") or {}).get("annotations") or {}).get("meta.helm.sh/release-name")
                if r:
                    c[r] += 1
        except Exception:  # noqa: BLE001
            pass
        return c.most_common(1)[0][0] if c else fallback

    def capacity(self):
        from manifests import _cpu, _mem
        nodes = self.core.list_node().items
        alloc = {"cpu": 0.0, "mem": 0.0, "gpu": 0.0}
        for n in nodes:
            if n.spec.unschedulable:
                continue
            a = n.status.allocatable or {}
            alloc["cpu"] += _cpu(a.get("cpu", 0))
            alloc["mem"] += _mem(a.get("memory", 0))
            alloc["gpu"] += sum(float(v) for k, v in a.items() if "gpu" in k)
        used = {"cpu": 0.0, "mem": 0.0, "gpu": 0.0}
        for p in self.core.list_pod_for_all_namespaces(field_selector="status.phase=Running").items:
            for c in p.spec.containers:
                rq = (c.resources.requests or {}) if c.resources else {}
                lim = (c.resources.limits or {}) if c.resources else {}
                used["cpu"] += _cpu(rq.get("cpu", 0))
                used["mem"] += _mem(rq.get("memory", 0))
                used["gpu"] += sum(float(v) for k, v in {**lim, **rq}.items() if "gpu" in k)
        return {"freeCpu": round(alloc["cpu"] - used["cpu"], 2), "freeMemoryGi": round((alloc["mem"] - used["mem"]) / 2**30, 2),
                "freeGpu": alloc["gpu"] - used["gpu"], "nodes": len(nodes)}

    # ---------------- stop
    def delete_job(self, job):
        batch = self.client.BatchV1Api()
        try:
            batch.delete_namespaced_job(job, OPERATOR_NS, propagation_policy="Background")
            return True
        except self.client.exceptions.ApiException as e:
            if e.status == 404:
                return False
            raise BackendError(f"cannot delete job {job}: {e.status} {e.reason}") from e

    def running_jobs(self, prefix):
        batch = self.client.BatchV1Api()
        return [j.metadata.name for j in batch.list_namespaced_job(OPERATOR_NS).items
                if j.metadata.name.startswith(prefix + "-") and not j.status.completion_time and not j.status.failed]

    # ---------------- pre-pull
    def prepull(self, ns, node, images, pull_secrets, tag):
        made = []
        for i, img in enumerate(images):
            name = f"fu-prepull-{tag}-{i}"[:63]
            body = {
                "apiVersion": "v1", "kind": "Pod",
                "metadata": {"name": name, "labels": {"framework-upgrader/prepull": tag, "hpe-ezua/app": "framework-upgrader",
                                                      "hpe-ezua/type": "vendor-service"},
                             "annotations": {"sidecar.istio.io/inject": "false"}},
                "spec": {"restartPolicy": "Never", "nodeName": node, "terminationGracePeriodSeconds": 0,
                         "imagePullSecrets": [{"name": s} for s in pull_secrets],
                         "containers": [{"name": "pull", "image": img, "imagePullPolicy": "IfNotPresent",
                                         "command": ["sh", "-c", "exit 0"],
                                         "resources": {"requests": {"cpu": "10m", "memory": "16Mi"},
                                                       "limits": {"cpu": "100m", "memory": "64Mi"}}}]},
            }
            try:
                self.core.create_namespaced_pod(ns, body)
            except self.client.exceptions.ApiException as e:
                if e.status != 409:
                    raise BackendError(f"cannot create pre-pull pod: {e.status} {e.reason}") from e
            made.append(name)
        return made

    def prepull_status(self, ns, tag):
        out = []
        for p in self.core.list_namespaced_pod(ns, label_selector=f"framework-upgrader/prepull={tag}").items:
            cs = (p.status.container_statuses or [None])[0]
            image = p.spec.containers[0].image
            state, reason = "pending", ""
            if cs is not None:
                if cs.image_id:
                    state = "pulled"
                elif cs.state and cs.state.waiting:
                    reason = cs.state.waiting.reason or ""
                    state = "failed" if reason in ("ErrImagePull", "ImagePullBackOff", "InvalidImageName") else "pulling"
            out.append({"pod": p.metadata.name, "image": image, "state": state, "reason": reason})
        return out

    def prepull_cleanup(self, ns, tag):
        self.core.delete_collection_namespaced_pod(ns, label_selector=f"framework-upgrader/prepull={tag}")

    # ---------------- database dump (exec)
    def exec_to_file(self, ns, pod, container, command, path):
        from kubernetes.stream import stream
        import gzip
        resp = stream(self.core.connect_get_namespaced_pod_exec, pod, ns, container=container,
                      command=["sh", "-c", command], stderr=True, stdin=False, stdout=True, tty=False,
                      _preload_content=False)
        size, err = 0, []
        with gzip.open(path, "wb") as f:
            while resp.is_open():
                resp.update(timeout=5)
                if resp.peek_stdout():
                    chunk = resp.read_stdout()
                    data = chunk.encode() if isinstance(chunk, str) else chunk
                    f.write(data)
                    size += len(data)
                if resp.peek_stderr():
                    err.append(resp.read_stderr())
        resp.close()
        return size, "".join(err)[-2000:]

    # ---------------- http (health checks, webhooks, AI)
    def http(self, method, url, **kw):
        return self.http_session.request(method, url, timeout=kw.pop("timeout", 15), **kw)

    # ---------------- JSON stores (ConfigMaps in our namespace)
    def store_read(self, name):
        try:
            cm = self.core.read_namespaced_config_map(f"fu-{name}", SELF_NS)
            return json.loads((cm.data or {}).get("items", "[]"))
        except self.client.exceptions.ApiException as e:
            if e.status == 404:
                return []
            raise

    def store_write(self, name, items):
        body = {"metadata": {"name": f"fu-{name}", "labels": {"framework-upgrader/store": name}},
                "data": {"items": json.dumps(items, default=str)}}
        try:
            self.core.replace_namespaced_config_map(f"fu-{name}", SELF_NS, body)
        except self.client.exceptions.ApiException as e:
            if e.status != 404:
                raise
            self.core.create_namespaced_config_map(SELF_NS, body)


def _backup_data(cr, user, note, ts):
    spec = cr.get("spec", {})
    vals = spec.get("values")
    return {
        "timestamp": ts.isoformat(timespec="seconds"),
        "user": user or "unknown",
        "note": note,
        "chartVersion": str(spec.get("chartVersion", "")),
        "statusChartVersion": str((cr.get("status") or {}).get("chartVersion", "")),
        "values": vals if isinstance(vals, str) else json.dumps(vals or {}),
        "valuesIsString": "true" if isinstance(vals, str) else "false",
        "backoffLimit": str(spec.get("backoffLimit", "")),
        "options": json.dumps(spec.get("options") or {}),
    }


# ======================================================================= fake
class FakeBackend:
    """Fixtures dir: apps/*.json (EzAppConfig), charts/<name>-<ver>.tgz, pods.json, logs/<pod>.txt."""

    def __init__(self, root):
        self.root = root
        self.backups = []
        self.patches = []

    def list_apps(self):
        out = []
        for f in sorted(glob.glob(os.path.join(self.root, "apps", "*.json"))):
            with open(f) as fh:
                out.append(json.load(fh))
        return out

    def get_app(self, ns, name):
        for a in self.list_apps():
            if a["metadata"].get("namespace", "") == ns and a["metadata"]["name"] == name:
                return a
        raise BackendError("not found")

    def patch_app(self, ns, name, spec_patch, resource_version):
        self.patches.append((ns, name, spec_patch, resource_version))
        with open(os.path.join(self.root, "patches.json"), "a") as fh:
            fh.write(json.dumps({"ns": ns, "name": name, "spec": spec_patch, "rv": resource_version}) + "\n")
        return {}

    def job_pods(self, prefix):
        p = os.path.join(self.root, "pods.json")
        pods = json.load(open(p)) if os.path.exists(p) else []
        return [x for x in pods if x["name"].startswith(prefix + "-")]

    def pod_log(self, pod, tail=800):
        p = os.path.join(self.root, "logs", f"{pod}.txt")
        return open(p).read() if os.path.exists(p) else "(no log)"

    def chart_versions(self, chart):
        out = []
        for f in glob.glob(os.path.join(self.root, "charts", f"{chart}-*.tgz")):
            ver = os.path.basename(f)[len(chart) + 1:-4]
            out.append({"name": chart, "version": ver, "urls": [f"charts/{os.path.basename(f)}"]})
        return out

    def chart_tgz(self, chart, version):
        p = os.path.join(self.root, "charts", f"{chart}-{version}.tgz")
        return open(p, "rb").read() if os.path.exists(p) else None

    def upload_chart(self, data):
        from merge import chart_from_tgz
        name, ver, _, _ = chart_from_tgz(data)
        p = os.path.join(self.root, "charts", f"{name}-{ver}.tgz")
        if os.path.exists(p):
            return "exists"
        open(p, "wb").write(data)
        return "created"

    def save_backup(self, cr, user, note):
        md = cr["metadata"]
        d = _backup_data(cr, user, note, dt.datetime.now(dt.timezone.utc))
        d.update(_ns=md.get("namespace", ""), _cr=md["name"], _name=f"fu-{len(self.backups)}")
        self.backups.append(d)

    def list_backups(self, ns, name):
        return [b for b in reversed(self.backups) if b["_ns"] == ns and b["_cr"] == name]


    # ---- insight fakes: fixtures ns/<ns>/{pods,events,workloads,pvcs}.json, logs under ns/<ns>/logs
    def _nsfile(self, ns, name, default):
        p = os.path.join(self.root, "ns", ns or "_", name)
        return json.load(open(p)) if os.path.exists(p) else default

    def ns_pods(self, ns):
        return self._nsfile(ns, "pods.json", [])

    def ns_events(self, ns, limit=60):
        return self._nsfile(ns, "events.json", [])[:limit]

    def ns_pod_log(self, ns, pod, container=None, previous=False, tail=400):
        p = os.path.join(self.root, "ns", ns, "logs", f"{pod}{'.prev' if previous else ''}.txt")
        return open(p).read() if os.path.exists(p) else "(no log)"

    def ns_workloads(self, ns):
        return self._nsfile(ns, "workloads.json", [])

    def ns_pvcs(self, ns):
        return self._nsfile(ns, "pvcs.json", [])

    def release_name(self, ns, fallback):
        for w in self.ns_workloads(ns):
            r = ((w.get("metadata") or {}).get("annotations") or {}).get("meta.helm.sh/release-name")
            if r:
                return r
        return fallback

    def capacity(self):
        return {"freeCpu": 12.5, "freeMemoryGi": 48.0, "freeGpu": 1, "nodes": 3}

    def delete_job(self, job):
        self.deleted_jobs = getattr(self, "deleted_jobs", []) + [job]
        open(os.path.join(self.root, "deleted_jobs.txt"), "a").write(job + "\n")
        return True

    def running_jobs(self, prefix):
        return [p["name"].rsplit("-", 1)[0] for p in self.job_pods(prefix) if p.get("phase") == "Running"]

    def prepull(self, ns, node, images, pull_secrets, tag):
        self._pp = {tag: images}
        return [f"fu-prepull-{tag}-{i}" for i in range(len(images))]

    def prepull_status(self, ns, tag):
        imgs = getattr(self, "_pp", {}).get(tag, [])
        return [{"pod": f"fu-prepull-{tag}-{i}", "image": im, "state": "pulled", "reason": ""} for i, im in enumerate(imgs)]

    def prepull_cleanup(self, ns, tag):
        getattr(self, "_pp", {}).pop(tag, None)

    def exec_to_file(self, ns, pod, container, command, path):
        import gzip
        data = f"-- fake dump of {pod} ({command[:40]})\n".encode()
        with gzip.open(path, "wb") as f:
            f.write(data)
        return len(data), ""

    def http(self, method, url, **kw):
        class R:
            status_code = 200
            text = "ok"
            def json(self):
                return {"choices": [{"message": {"content": "Fake AI explanation: the database image goes down a major version."}}]}
        self.http_calls = getattr(self, "http_calls", []) + [(method, url, kw.get("json"))]
        return R()

    def store_read(self, name):
        p = os.path.join(self.root, f"store-{name}.json")
        return json.load(open(p)) if os.path.exists(p) else []

    def store_write(self, name, items):
        json.dump(items, open(os.path.join(self.root, f"store-{name}.json"), "w"), default=str)


def get_backend():
    root = os.environ.get("FAKE_BACKEND")
    return FakeBackend(root) if root else KubeBackend()
