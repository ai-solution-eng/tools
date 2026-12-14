"""
Compare two rendered releases (old chart + current values  vs  new chart + planned values).

Pure functions: no Kubernetes or network access.
"""
import re

WORKLOADS = {"Deployment", "StatefulSet", "DaemonSet", "Job", "CronJob", "ReplicaSet"}
STATEFUL_IMG = re.compile(
    r"(postgres|pgvector|mysql|mariadb|mongo|redis|valkey|clickhouse|minio|etcd|kafka|zookeeper|"
    r"elasticsearch|opensearch|cassandra|rabbitmq|seaweed|neo4j|milvus|qdrant|weaviate)", re.I)
DIGEST = re.compile(r"@sha256:[0-9a-f]{64}$")


# ------------------------------------------------------------------ images
def split_image(ref: str):
    """'reg/repo:tag@sha256:x' -> (repo_without_registry, tag, digest, full_repo)"""
    ref = ref or ""
    digest = ""
    if "@" in ref:
        ref, digest = ref.split("@", 1)
    last = ref.rsplit("/", 1)[-1]
    tag = ""
    if ":" in last:
        ref, tag = ref.rsplit(":", 1)
    parts = ref.split("/")
    if len(parts) > 1 and ("." in parts[0] or ":" in parts[0] or parts[0] == "localhost"):
        short = "/".join(parts[1:])
    else:
        short = ref
    if short.startswith("library/"):
        short = short[len("library/"):]
    return short, tag, digest, ref


def version_tuple(tag: str):
    m = re.match(r"v?(\d+)(?:\.(\d+))?(?:\.(\d+))?", tag or "")
    if not m:
        return None
    return tuple(int(x or 0) for x in m.groups())


def pod_spec(obj):
    k = obj.get("kind")
    spec = obj.get("spec") or {}
    if k == "CronJob":
        return ((spec.get("jobTemplate") or {}).get("spec") or {}).get("template", {}).get("spec") or {}
    if k in WORKLOADS:
        return (spec.get("template") or {}).get("spec") or {}
    if k == "Pod":
        return spec
    return None


def workload_images(objs):
    """{(kind, name, container): image} for every container and initContainer."""
    out = {}
    for o in objs:
        ps = pod_spec(o)
        if ps is None:
            continue
        name = (o.get("metadata") or {}).get("name", "?")
        for c in (ps.get("initContainers") or []) + (ps.get("containers") or []):
            out[(o["kind"], name, c.get("name", "?"))] = str(c.get("image", ""))
    return out


def key(o):
    md = o.get("metadata") or {}
    return (o.get("kind"), md.get("namespace", ""), md.get("name"))


# ------------------------------------------------------------------ diff
def _vct(o):
    return [((t.get("metadata") or {}).get("name"), ((t.get("spec") or {}).get("resources") or {}).get("requests", {}),
             (t.get("spec") or {}).get("storageClassName"))
            for t in ((o.get("spec") or {}).get("volumeClaimTemplates") or [])]


def _selector(o):
    return ((o.get("spec") or {}).get("selector") or {}).get("matchLabels")


def _strip(o):
    o = dict(o)
    md = dict(o.get("metadata") or {})
    for k in ("labels", "annotations"):
        if k in md:
            md[k] = {a: b for a, b in md[k].items()
                     if not re.search(r"(helm\.sh/chart|app\.kubernetes\.io/version|checksum/)", a)}
    o["metadata"] = md
    return o


def diff(old_objs, new_objs):
    old = {key(o): o for o in old_objs}
    new = {key(o): o for o in new_objs}
    added = [k for k in new if k not in old]
    removed = [k for k in old if k not in new]
    changed, immutable = [], []
    for k in new:
        if k not in old:
            continue
        a, b = old[k], new[k]
        if _strip(a) == _strip(b):
            continue
        notes = []
        if a.get("kind") == "StatefulSet":
            if _vct(a) != _vct(b):
                immutable.append({"kind": k[0], "name": k[2], "field": "spec.volumeClaimTemplates"})
                notes.append("volumeClaimTemplates changed (immutable)")
            if _selector(a) != _selector(b):
                immutable.append({"kind": k[0], "name": k[2], "field": "spec.selector"})
                notes.append("selector changed (immutable)")
        if a.get("kind") in ("Deployment", "DaemonSet") and _selector(a) != _selector(b):
            immutable.append({"kind": k[0], "name": k[2], "field": "spec.selector"})
            notes.append("selector changed (immutable)")
        if a.get("kind") == "PersistentVolumeClaim":
            sa, sb = a.get("spec") or {}, b.get("spec") or {}
            if {x: y for x, y in sa.items() if x != "resources"} != {x: y for x, y in sb.items() if x != "resources"}:
                immutable.append({"kind": k[0], "name": k[2], "field": "spec (PVC)"})
                notes.append("PVC spec changed (immutable except size)")
        rolls = pod_spec(a) is not None and pod_spec(a) != pod_spec(b)
        changed.append({"kind": k[0], "name": k[2], "rolls": rolls, "notes": notes})

    def lst(keys, src):
        return [{"kind": k[0], "name": k[2],
                 "keep": ((src[k].get("metadata") or {}).get("annotations") or {}).get("helm.sh/resource-policy") == "keep"}
                for k in keys]
    rem = lst(removed, old)
    return {
        "added": lst(added, new),
        "removed": rem,
        "changed": changed,
        "immutable": immutable,
        "pvcDeleted": [r for r in rem if r["kind"] == "PersistentVolumeClaim" and not r["keep"]],
        "crds": sorted({o["metadata"]["name"] for o in new_objs if o.get("kind") == "CustomResourceDefinition"}),
        "counts": {"old": len(old), "new": len(new)},
    }


# ------------------------------------------------------------------ risks
def image_changes(old_objs, new_objs):
    oi, ni = workload_images(old_objs), workload_images(new_objs)
    rows = []
    for k in sorted(set(oi) | set(ni)):
        a, b = oi.get(k), ni.get(k)
        if a == b:
            continue
        rows.append({"workload": f"{k[0]}/{k[1]}", "container": k[2], "old": a or "", "new": b or ""})
    return rows


def risk_flags(old_objs, new_objs, chart_old="", chart_new=""):
    flags = []

    def add(level, kind, title, detail):
        flags.append({"level": level, "kind": kind, "title": title, "detail": detail})

    for r in image_changes(old_objs, new_objs):
        a, b = r["old"], r["new"]
        where = f"{r['workload']} · {r['container']}"
        if not a:
            if b and (":" not in b.rsplit("/", 1)[-1] or b.endswith(":latest")) and not DIGEST.search(b):
                add("warning", "latest", "New container uses an unpinned image", f"{where}: {b}")
            continue
        if not b:
            continue
        ra, ta, da, fa = split_image(a)
        rb, tb, db, fb = split_image(b)
        if fa == fb and ta == tb and db and db != da:
            add("info", "pinned", "Image pinned by digest", f"{where}: {b}")
            continue
        stateful = bool(STATEFUL_IMG.search(ra) or STATEFUL_IMG.search(rb))
        va, vb = version_tuple(ta), version_tuple(tb)
        if ra != rb:
            add("critical" if stateful else "warning", "repository", "Image repository changes", f"{where}: {a} → {b}")
        if va and vb and vb < va:
            add("critical", "downgrade", "Image version goes DOWN", f"{where}: {ta} → {tb}")
        elif va and vb and vb[0] != va[0]:
            add("critical" if stateful else "warning", "major", "Major version change", f"{where}: {ta} → {tb}")
        if (tb in ("", "latest")) and not db:
            add("critical" if stateful else "warning", "latest", "Image tag is 'latest' or missing",
                f"{where}: {b} – the version can change on any restart")
        if ta in ("", "latest") and tb not in ("", "latest") and stateful:
            add("critical", "latest-to-pinned",
                "Database image moves from 'latest' to a fixed version",
                f"{where}: {a} → {b}. The data may have been created by a NEWER version than {tb} – check the running version and pin it.")
        if stateful and a != b:
            add("critical", "database", "Database / stateful image changes",
                f"{where}: {a} → {b}. Back up first; a major change needs dump/restore or pg_upgrade.")
    # unchanged but risky stateful images
    for k, img in workload_images(new_objs).items():
        r, t, d, _ = split_image(img)
        if STATEFUL_IMG.search(r) and t in ("", "latest") and not d:
            add("warning", "latest", "Database image is not pinned",
                f"{k[0]}/{k[1]} · {k[2]}: {img} – pin it by digest so a future pull cannot change its major version.")
    ca, cb = version_tuple(chart_old), version_tuple(chart_new)
    if ca and cb and cb[0] != ca[0]:
        add("warning", "chart-major", "Major chart version jump", f"{chart_old} → {chart_new}: read the chart's upgrade notes")
    if ca and cb and cb < ca:
        add("warning", "chart-down", "Chart downgrade", f"{chart_old} → {chart_new}")
    # de-duplicate (same level/kind/detail)
    seen, out = set(), []
    for f in flags:
        k = (f["kind"], f["detail"])
        if k not in seen:
            seen.add(k)
            out.append(f)
    order = {"critical": 0, "warning": 1, "info": 2}
    return sorted(out, key=lambda f: order[f["level"]])


# ------------------------------------------------------------------ resources
def _cpu(v):
    v = str(v)
    return float(v[:-1]) / 1000 if v.endswith("m") else float(v or 0)


def _mem(v):
    v = str(v)
    units = {"Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40, "K": 1e3, "M": 1e6, "G": 1e9}
    for u, f in units.items():
        if v.endswith(u):
            return float(v[: -len(u)]) * f
    try:
        return float(v)
    except ValueError:
        return 0.0


def requests_total(objs):
    cpu = mem = gpu = 0.0
    for o in objs:
        ps = pod_spec(o)
        if ps is None or o.get("kind") in ("Job", "CronJob"):
            continue
        reps = (o.get("spec") or {}).get("replicas", 1) or 1
        for c in ps.get("containers") or []:
            rq = ((c.get("resources") or {}).get("requests") or {})
            lim = ((c.get("resources") or {}).get("limits") or {})
            cpu += _cpu(rq.get("cpu", 0)) * reps
            mem += _mem(rq.get("memory", 0)) * reps
            gpu += sum(float(v) for k, v in {**lim, **rq}.items() if "gpu" in k) * reps
    return {"cpu": round(cpu, 2), "memoryGi": round(mem / 2**30, 2), "gpu": gpu}


def pull_secrets(objs):
    s = set()
    for o in objs:
        ps = pod_spec(o)
        for p in (ps or {}).get("imagePullSecrets") or []:
            if p.get("name"):
                s.add(p["name"])
    return sorted(s)
