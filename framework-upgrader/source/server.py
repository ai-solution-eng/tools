"""
Framework Upgrader - API + static React UI (FastAPI) on port 8501.

Namespace-less (cluster-scoped) EzAppConfigs are addressed with the namespace token "_".
Feature flags come from environment variables (see ops.FEATURES).
"""
import base64
import functools
import hashlib
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fastapi import FastAPI, File, HTTPException, Request, UploadFile  # noqa: E402
from fastapi.responses import FileResponse, JSONResponse  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402
from pydantic import BaseModel  # noqa: E402

import insights as IN  # noqa: E402
import manifests as MF  # noqa: E402
import merge as M  # noqa: E402
import ops as OPS  # noqa: E402
import render as R  # noqa: E402
from backend import BackendError, CHARTMUSEUM, OPERATOR_NS, get_backend  # noqa: E402

ALLOWED = [u.strip().lower() for u in os.environ.get("ALLOWED_USERS", "").split(",") if u.strip()]
READ_ONLY = os.environ.get("READ_ONLY", "false").lower() == "true"
OK_STATES = {"ready", "warning", "error"}
STATIC = os.environ.get("STATIC_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "static"))

app = FastAPI(title="Framework Upgrader", docs_url="/api/docs", openapi_url="/api/openapi.json")
be = get_backend()
ops = OPS.Ops(be)
F = OPS.FEATURES


# ================================================================== identity
def _claims(h):
    for k in ("authorization", "x-forwarded-access-token", "x-auth-request-access-token"):
        v = h.get(k, "")
        tok = v.split(" ", 1)[1] if v.lower().startswith("bearer ") else v
        if tok.count(".") == 2:
            try:
                p = tok.split(".")[1]
                return json.loads(base64.urlsafe_b64decode(p + "=" * (-len(p) % 4)))
            except Exception:  # noqa: BLE001
                pass
    return {}


def identities(req: Request):
    h, c = req.headers, _claims(req.headers)
    out = []
    for v in (h.get("x-auth-request-email"), h.get("x-forwarded-email"), c.get("email"),
              h.get("x-auth-request-preferred-username"), c.get("preferred_username"), c.get("name"),
              h.get("x-auth-request-user"), h.get("x-forwarded-user"), c.get("sub")):
        if v and v not in out:
            out.append(v)
    return out


def user_of(req):
    return (identities(req) or ["unknown"])[0]


def can_write(req: Request):
    ids = identities(req)
    return not READ_ONLY and (not ALLOWED or any(i.lower() in ALLOWED for i in ids))


def require_write(req: Request):
    if not can_write(req):
        raise HTTPException(403, "You are not allowed to apply changes (access.allowedUsers / readOnly).")
    return user_of(req)


def require(feature):
    if not F.get(feature):
        raise HTTPException(400, f"Feature '{feature}' is disabled in this installation.")


# ================================================================== helpers
def ns_of(token):
    return "" if token == "_" else token


def state_of(cr):
    return ((cr.get("status") or {}).get("status") or "unknown").lower()


def get_cr(ns, name):
    try:
        return be.get_app(ns_of(ns), name)
    except BackendError as e:
        raise HTTPException(404, str(e)) from e
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"Kubernetes: {e}") from e


def get_cr_raw(ns, name):
    return be.get_app(ns_of(ns), name)


@functools.lru_cache(maxsize=64)
def chart_bytes(chart, version):
    return be.chart_tgz(chart, version)


@functools.lru_cache(maxsize=64)
def chart_values(chart, version):
    data = chart_bytes(chart, version)
    if data is None:
        return None
    return M.chart_from_tgz(data)


def baseline_version(cr):
    sp, st = cr.get("spec") or {}, cr.get("status") or {}
    return str(st.get("chartVersion") or sp.get("chartVersion", ""))


def install_ns(cr):
    return OPS.install_ns(cr)


def summary(a):
    md, sp, st = a["metadata"], a.get("spec") or {}, a.get("status") or {}
    return {
        "ns": md.get("namespace") or "_", "name": md["name"],
        "label": sp.get("label") or sp.get("name"), "chart": sp.get("name"),
        "wanted": str(sp.get("chartVersion", "")), "running": str(st.get("chartVersion", "")),
        "appVersion": str(st.get("version", "")), "state": state_of(a), "health": st.get("healthState", ""),
        "imported": (md.get("labels") or {}).get("hpe-ezua/imported-app") == "true",
        "category": sp.get("category", ""), "installNs": (sp.get("options") or {}).get("namespace", ""),
        "logo": sp.get("logoImage", "") if str(sp.get("logoImage", "")).startswith("data:image") else "",
    }


def jsonable(v):
    return json.loads(json.dumps(v, default=str))


# ================================================================== basics
@app.get("/_stcore/health")
@app.get("/healthz")
def health():
    return {"ok": True}


@app.get("/api/me")
def me(req: Request):
    ids = identities(req)
    return {"user": ids[0] if ids else None, "identities": ids, "canWrite": can_write(req),
            "readOnly": READ_ONLY, "restricted": bool(ALLOWED), "chartmuseum": CHARTMUSEUM,
            "operatorNamespace": OPERATOR_NS, "features": F,
            "isApprover": (not OPS.APPROVERS) or any(i.lower() in OPS.APPROVERS for i in ids)}


@app.get("/api/apps")
def apps():
    try:
        items = be.list_apps()
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"Cannot list EzAppConfigs: {e}") from e
    return sorted((summary(a) for a in items), key=lambda x: (not x["imported"], (x["label"] or "").lower()))


@app.get("/api/apps/{ns}/{name}")
def app_detail(ns: str, name: str):
    cr = get_cr(ns, name)
    sp = dict(cr.get("spec") or {})
    sp.pop("logoImage", None)
    vals = sp.pop("values", None)
    st = dict(cr.get("status") or {})
    st.pop("logoImage", None)
    ins = install_ns(cr)
    rel = be.release_name(ins, sp.get("name")) if F["appInsight"] else sp.get("name")
    return jsonable({
        **summary(cr), "resourceVersion": cr["metadata"].get("resourceVersion"),
        "generation": cr["metadata"].get("generation"), "spec": sp, "status": st,
        "valuesText": vals if isinstance(vals, str) else M.dump(vals or {}),
        "valuesIsString": isinstance(vals, str), "timeout": (sp.get("options") or {}).get("timeout", ""),
        "backoffLimit": sp.get("backoffLimit"), "release": rel, "installNs": ins,
        "playbook": IN.playbook_for(sp.get("name")), "lastOp": ops.last_op(OPS.app_ref(cr)),
        "dependencies": ops.dependencies(sp.get("name")),
    })


@app.get("/api/apps/{ns}/{name}/versions")
def versions(ns: str, name: str):
    cr = get_cr(ns, name)
    chart = (cr.get("spec") or {}).get("name")
    try:
        vs = be.chart_versions(chart)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"ChartMuseum ({CHARTMUSEUM}): {e}") from e
    out = sorted({str(v["version"]): v for v in vs}.values(), key=lambda v: M.version_key(str(v["version"])), reverse=True)
    return [{"version": str(v["version"]), "appVersion": v.get("appVersion", ""), "created": v.get("created", ""),
             "description": v.get("description", "")} for v in out]


@app.post("/api/charts")
async def upload(req: Request, file: UploadFile = File(...), chart: str = ""):
    require_write(req)
    data = await file.read()
    try:
        n, v, av, _ = M.chart_from_tgz(data)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, f"Not a valid chart package: {e}") from e
    if chart and n != chart:
        raise HTTPException(400, f"This package is chart '{n}', but the framework uses chart '{chart}'.")
    try:
        res = be.upload_chart(data)
    except BackendError as e:
        raise HTTPException(502, str(e)) from e
    chart_values.cache_clear()
    chart_bytes.cache_clear()
    ops.audit(user_of(req), "upload", n, f"{n} {v}: {res}")
    return {"name": n, "version": v, "appVersion": av, "result": res}


# ================================================================== plan
class PlanReq(BaseModel):
    target: str
    keep: list[str] | None = None
    mode: str = "full"
    pins: list[dict] | None = None          # pin suggestions to merge into the result
    promotion: dict | None = None           # imported plan from another cluster


def _plan(cr, target):
    sp = cr.get("spec") or {}
    chart, base = sp.get("name"), baseline_version(cr)
    old, new = chart_values(chart, base), chart_values(chart, target)
    if old is None and base != str(sp.get("chartVersion", "")):
        base = str(sp.get("chartVersion", ""))
        old = chart_values(chart, base)
    if new is None:
        raise HTTPException(404, f"{chart}-{target}.tgz not found in ChartMuseum")
    plan = M.build_plan(M.load(sp.get("values")), old[3] if old else {}, new[3])
    plan["baseline"] = base
    return plan, new, old is None


@app.post("/api/apps/{ns}/{name}/plan")
def plan(ns: str, name: str, body: PlanReq):
    cr = get_cr(ns, name)
    p, new, no_old = _plan(cr, body.target)
    by_path = {M.path_str(s["path"]): s for s in p["site"]}
    keep = ({k for k, s in by_path.items() if M.default_keep(s)} if body.keep is None
            else {k for k in body.keep if k in by_path})
    values = M.apply_plan(p, new[3], {by_path[k]["path"] for k in keep}, body.mode)
    if body.pins:
        values = IN.apply_pins(values, body.pins)
    cur = str((cr.get("spec") or {}).get("chartVersion", ""))
    pb = IN.playbook_for((cr.get("spec") or {}).get("name"))
    return jsonable({
        "current": cur, "baseline": p["baseline"], "target": body.target, "targetAppVersion": new[2],
        "direction": ("retry" if body.target == cur and p["baseline"] != cur else
                      "same" if body.target == p["baseline"] else
                      "down" if M.version_key(body.target) < M.version_key(p["baseline"]) else "up"),
        "noOldChart": no_old,
        "site": [{"key": k, "keep": k in keep, "value": M.short(s["value"], 120),
                  "oldDefault": M.short(s["old_default"], 120), "newDefault": M.short(s["new_default"], 120),
                  "isImage": s["is_image"], "isList": s["is_list"], "placeholder": s["placeholder"],
                  "missingInNew": s["missing_in_new"]} for k, s in by_path.items()],
        "newDefaults": [{"key": M.path_str(d["path"]), "old": M.short(d["old"], 120), "new": M.short(d["new"], 120)}
                        for d in p["new_defaults_changed"]],
        "yaml": M.dump(values),
        "state": state_of(cr), "resourceVersion": cr["metadata"].get("resourceVersion"),
        "immutable": IN.immutable_violations(pb, M.load((cr.get("spec") or {}).get("values")), values),
        "secrets": IN.plaintext_secrets(values),
        "playbook": pb,
        "suggested": {"timeout": pb.get("timeout"), "attempts": pb.get("attempts")},
    })


# ================================================================== analysis (rendered manifests)
_ANALYSIS = {}


class AnalyzeReq(BaseModel):
    target: str
    yaml: str
    expectedImages: list[str] | None = None   # from an imported (promoted) plan


@app.post("/api/apps/{ns}/{name}/analyze")
def analyze(ns: str, name: str, body: AnalyzeReq):
    cr = get_cr(ns, name)
    sp = cr.get("spec") or {}
    chart, base = sp.get("name"), baseline_version(cr)
    ckey = hashlib.sha1(json.dumps([chart, base, body.target, body.yaml, sp.get("values")], default=str).encode()).hexdigest()
    hit = _ANALYSIS.get(ckey)
    if hit and time.time() - hit[0] < 600:
        res = hit[1]
    else:
        if not F["helm"]:
            return {"available": False, "reason": "helm binary not found in the tile image"}
        old_b, new_b = chart_bytes(chart, base), chart_bytes(chart, body.target)
        if new_b is None:
            raise HTTPException(404, f"{chart}-{body.target}.tgz not in ChartMuseum")
        ins = install_ns(cr)
        rel = be.release_name(ins, chart) if F["appInsight"] else chart
        cur_vals = M.load(sp.get("values"))
        try:
            new_vals = M.load(body.yaml)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(400, f"YAML error: {e}") from e
        old_objs, err_old = R.render(old_b, cur_vals, rel, ins) if old_b else ([], "installed chart not in ChartMuseum")
        new_objs, err_new = R.render(new_b, new_vals, rel, ins)
        if err_new:
            return {"available": False, "reason": f"helm template failed for {body.target}: {err_new}"}
        old_objs = old_objs or []
        pb = IN.playbook_for(chart)
        flags = MF.risk_flags(old_objs, new_objs, base, body.target)
        for v in IN.pin_violations(pb, new_objs):
            flags.insert(0, {"level": "critical", "kind": "playbook-pin", "title": "Playbook: database image must be pinned by digest",
                             "detail": f"{v['workload']} · {v['container']}: {v['image']}"})
        if pb.get("applyCrdsFirst"):
            flags.append({"level": "warning", "kind": "crds", "title": "Apply the new CRDs first",
                          "detail": "Helm does not upgrade CRDs. Apply the target chart's CRDs before this upgrade."})
        d = MF.diff(old_objs, new_objs)
        if d["pvcDeleted"]:
            flags.insert(0, {"level": "critical", "kind": "pvc-delete", "title": "PersistentVolumeClaims would be DELETED",
                             "detail": ", ".join(p["name"] for p in d["pvcDeleted"]) + " – data loss"})
        for im in d["immutable"]:
            flags.insert(0, {"level": "critical", "kind": "immutable", "title": "Change to an immutable field – helm will fail",
                             "detail": f"{im['kind']}/{im['name']}: {im['field']}"})
        if d["crds"]:
            flags.append({"level": "warning", "kind": "crds", "title": f"Chart contains {len(d['crds'])} CRD(s)",
                          "detail": "Helm installs CRDs once and never upgrades them: " + ", ".join(d["crds"][:6])})
        if F["appInsight"]:
            try:
                for h in IN.live_vs_planned(be.ns_workloads(ins), new_objs):
                    flags.insert(0, {"level": "critical" if (h["database"] or h["major"]) else "warning", "kind": "live-downgrade",
                                     "title": "Running version is NEWER than planned" + (" – database will not start" if h["database"] and h["major"] else ""),
                                     "detail": f"{h['workload']} · {h['container']}: running {h['running']} → planned {h['planned']}. "
                                               "Pin the running image (Pins) or plan a proper database upgrade."})
            except Exception:  # noqa: BLE001
                pass
        req_old, req_new = MF.requests_total(old_objs), MF.requests_total(new_objs)
        res = {"available": True, "oldError": err_old, "release": rel, "namespace": ins,
               "images": MF.image_changes(old_objs, new_objs), "flags": flags, "diff": d,
               "requests": {"old": req_old, "new": req_new},
               "plannedImages": sorted(set(MF.workload_images(new_objs).values())),
               "pullSecrets": MF.pull_secrets(new_objs)}
        _ANALYSIS[ckey] = (time.time(), res)
    if body.expectedImages:
        planned = set(res.get("plannedImages", []))
        exp = set(body.expectedImages)
        res = {**res, "promotion": {"missing": sorted(exp - planned), "extra": sorted(planned - exp),
                                    "match": exp == planned}}
    return jsonable(res)


# ================================================================== pre-flight
@app.get("/api/apps/{ns}/{name}/preflight")
def preflight(ns: str, name: str, target: str):
    cr = get_cr(ns, name)
    sp, st = cr.get("spec") or {}, cr.get("status") or {}
    chart, ins = sp.get("name"), install_ns(cr)
    checks = []

    def add(status, label, detail):
        checks.append({"status": status, "label": label, "detail": detail})

    s = state_of(cr)
    add("ok" if s == "ready" else "warn" if s in ("warning", "error") else "fail", "Operator is idle",
        f"state {s}" + ("" if s == "ready" else " – the operator is busy or the last run failed"))
    try:
        running = be.running_jobs(chart)
        add("ok" if not running else "fail", "No helm Job running", ", ".join(running) or "none")
    except Exception as e:  # noqa: BLE001
        add("warn", "No helm Job running", f"cannot check: {e}")
    try:
        others = [a for a in be.list_apps() if a["metadata"]["name"] != cr["metadata"]["name"]
                  and install_ns(a) == ins]
        add("ok" if not others else "fail", "Only this app installs into its namespace",
            "yes" if not others else "also: " + ", ".join(a["metadata"]["name"] for a in others))
    except Exception:  # noqa: BLE001
        pass
    base = baseline_version(cr)
    add("ok" if chart_bytes(chart, base) else "warn", "Installed chart in ChartMuseum",
        f"{chart}-{base}" + ("" if chart_bytes(chart, base) else " missing – plan keeps every stored value"))
    add("ok" if chart_bytes(chart, target) else "fail", "Target chart in ChartMuseum", f"{chart}-{target}")
    if F["appInsight"]:
        try:
            pods = [p for p in be.ns_pods(ins) if not p["name"].startswith("fu-prepull")]
            bad = [p for p in pods if p.get("phase") == "Running" and p.get("ready", 0) < p.get("containers", 1)
                   or p.get("phase") not in ("Running", "Succeeded")]
            add("ok" if not bad else "warn", "App pods healthy now",
                f"{len(pods)} pods" if not bad else ", ".join(f"{p['name']} {p.get('reason') or p.get('phase')}" for p in bad))
        except Exception as e:  # noqa: BLE001
            add("warn", "App pods healthy now", f"cannot read: {e}")
        try:
            cap = be.capacity()
            add("ok", "Cluster capacity", f"free {cap['freeCpu']} CPU, {cap['freeMemoryGi']} GiB, {cap['freeGpu']} GPU "
                                          f"(compare with the request delta in Risks)")
        except Exception as e:  # noqa: BLE001
            add("warn", "Cluster capacity", f"cannot read nodes: {e}")
    for dep in ops.dependencies(chart):
        bad = [a for a in dep["apps"] if a["state"] != "ready"]
        add("ok" if dep["apps"] and not bad else "warn", f"Dependency {dep['dependsOn']}",
            "not installed" if not dep["apps"] else ", ".join(f"{a['label']} {a['state']}" for a in dep["apps"]))
    add("ok" if F["helm"] else "warn", "Manifest analysis available", "helm template" if F["helm"] else "helm binary missing")
    return checks


# ================================================================== live namespace
@app.get("/api/apps/{ns}/{name}/namespace")
def namespace(ns: str, name: str):
    require("appInsight")
    cr = get_cr(ns, name)
    ins = install_ns(cr)
    try:
        return jsonable({"namespace": ins, "pods": be.ns_pods(ins), "events": be.ns_events(ins), "pvcs": be.ns_pvcs(ins)})
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"cannot read namespace {ins}: {e}") from e


@app.get("/api/apps/{ns}/{name}/podlog")
def podlog(ns: str, name: str, pod: str, container: str = "", previous: bool = False):
    require("appInsight")
    cr = get_cr(ns, name)
    return {"log": be.ns_pod_log(install_ns(cr), pod, container or None, previous)}


@app.get("/api/apps/{ns}/{name}/pins")
def pins(ns: str, name: str):
    require("appInsight")
    cr = get_cr(ns, name)
    sp = cr.get("spec") or {}
    ins = install_ns(cr)
    running = [{"image": i["image"], "imageID": i.get("imageID", ""), "workload": p["name"]}
               for p in be.ns_pods(ins) for i in p.get("images", [])]
    cur = chart_values(sp.get("name"), baseline_version(cr))
    defaults = cur[3] if cur else {}
    effective = M.load(sp.get("values"))
    eff = M.apply_plan(M.build_plan(effective, defaults, defaults), defaults,
                       {s["path"] for s in M.build_plan(effective, defaults, defaults)["site"]}, "full")
    return IN.pin_suggestions(eff, defaults, running)


@app.get("/api/apps/{ns}/{name}/drift")
def drift(ns: str, name: str):
    require("appInsight")
    if not F["helm"]:
        return {"available": False, "reason": "helm binary not found"}
    cr = get_cr(ns, name)
    sp = cr.get("spec") or {}
    ins = install_ns(cr)
    b = chart_bytes(sp.get("name"), baseline_version(cr))
    if not b:
        return {"available": False, "reason": "installed chart not in ChartMuseum"}
    rel = be.release_name(ins, sp.get("name"))
    objs, err = R.render(b, M.load(sp.get("values")), rel, ins)
    if err:
        return {"available": False, "reason": err}
    return {"available": True, "items": IN.drift(objs, be.ns_workloads(ins))}


# ================================================================== pre-pull
class PrepullReq(BaseModel):
    images: list[str]
    pullSecrets: list[str] = []


@app.post("/api/apps/{ns}/{name}/prepull")
def prepull(ns: str, name: str, body: PrepullReq, req: Request):
    require("prePull")
    user = require_write(req)
    cr = get_cr(ns, name)
    ins = install_ns(cr)
    nodes = sorted({p["node"] for p in be.ns_pods(ins) if p.get("node")}) or [None]
    tag = hashlib.sha1(("".join(body.images) + str(time.time())).encode()).hexdigest()[:8]
    made = []
    for n in nodes:
        made += be.prepull(ins, n, body.images, body.pullSecrets, tag)
    ops.audit(user, "pre-pull", OPS.app_ref(cr), f"{len(body.images)} images on {len(nodes)} node(s)")
    return {"tag": tag, "pods": made, "nodes": nodes}


@app.get("/api/apps/{ns}/{name}/prepull/{tag}")
def prepull_status(ns: str, name: str, tag: str, cleanup: bool = False):
    cr = get_cr(ns, name)
    ins = install_ns(cr)
    st = be.prepull_status(ins, tag)
    if cleanup or (st and all(s["state"] in ("pulled", "failed") for s in st)):
        be.prepull_cleanup(ins, tag)
    return st


# ================================================================== apply / stop / restore / verify
class ApplyReq(BaseModel):
    target: str
    yaml: str
    resourceVersion: str | None = None
    timeout: str | None = None
    backoffLimit: int | None = None
    force: bool = False
    dump: bool = False
    acceptImmutable: bool = False
    expectedImages: list[str] | None = None
    risky: bool = False
    scheduleAt: str | None = None
    note: str = ""


@app.post("/api/apps/{ns}/{name}/apply")
def apply(ns: str, name: str, body: ApplyReq, req: Request):
    user = require_write(req)
    cr = get_cr(ns, name)
    sp, st = cr.get("spec") or {}, state_of(cr)
    try:
        parsed = M.load(body.yaml)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, f"YAML error: {e}") from e
    pb = IN.playbook_for(sp.get("name"))
    viol = IN.immutable_violations(pb, M.load(sp.get("values")), parsed)
    if viol and not body.acceptImmutable:
        raise HTTPException(409, "Values that must never change would change: " + ", ".join(v["key"] for v in viol))
    if body.scheduleAt or ops.needs_approval(body.risky):
        r = ops.submit(cr, body.model_dump(), user, body.risky)
        return {"ok": True, "queued": True, "request": r}
    if st not in OK_STATES and not body.force:
        raise HTTPException(409, f"State is '{st}': the operator is busy. Wait, stop it, or force.")
    if body.resourceVersion and body.resourceVersion != cr["metadata"].get("resourceVersion"):
        raise HTTPException(409, "This framework changed since the plan was made. Re-plan.")
    values = body.yaml if isinstance(sp.get("values"), str) or sp.get("values") is None else parsed
    try:
        op = ops.apply(cr, body.target, values, user, body.note or f"before {sp.get('chartVersion')} -> {body.target}",
                       body.timeout, body.backoffLimit, body.dump, body.expectedImages)
    except (BackendError, RuntimeError) as e:
        raise HTTPException(409, str(e)) from e
    return {"ok": True, "op": op}


@app.post("/api/apps/{ns}/{name}/stop")
def stop(ns: str, name: str, req: Request):
    user = require_write(req)
    cr = get_cr(ns, name)
    try:
        return ops.stop(cr, user)
    except (BackendError, RuntimeError) as e:
        raise HTTPException(409, str(e)) from e


class RestoreReq(BaseModel):
    id: str | None = None


@app.post("/api/apps/{ns}/{name}/restore")
def restore(ns: str, name: str, body: RestoreReq, req: Request):
    user = require_write(req)
    cr = get_cr(ns, name)
    if not body.id:
        return stop(ns, name, req)
    bk = next((b for b in be.list_backups(ns_of(ns), name) if b.get("_name") == body.id), None)
    if not bk:
        raise HTTPException(404, "backup not found")
    vals = bk["values"] if bk.get("valuesIsString") == "true" else json.loads(bk["values"])
    try:
        ops.apply(cr, bk["chartVersion"], vals, user, f"before restore ({bk.get('note')})", kind="restore")
    except (BackendError, RuntimeError) as e:
        raise HTTPException(409, str(e)) from e
    return {"ok": True, "chartVersion": bk["chartVersion"]}


@app.post("/api/apps/{ns}/{name}/verify")
def verify(ns: str, name: str):
    cr = get_cr(ns, name)
    last = ops.last_op(OPS.app_ref(cr)) or {}
    return ops.verify(cr, last.get("expectedImages"), last.get("startedAt"))


# ================================================================== history, audit, dumps
@app.get("/api/apps/{ns}/{name}/jobs")
def jobs(ns: str, name: str):
    cr = get_cr(ns, name)
    try:
        return jsonable(be.job_pods((cr.get("spec") or {}).get("name")))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"Cannot list pods in {OPERATOR_NS}: {e}") from e


@app.get("/api/jobs/{pod}/log")
def job_log(pod: str, tail: int = 800):
    return {"log": be.pod_log(pod, tail)}


@app.get("/api/apps/{ns}/{name}/backups")
def backups(ns: str, name: str):
    try:
        bs = be.list_backups(ns_of(ns), name)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"Cannot read backups: {e}") from e
    return [{"id": b.get("_name"), "timestamp": b.get("timestamp"), "user": b.get("user"), "note": b.get("note"),
             "chartVersion": b.get("chartVersion"), "runningVersion": b.get("statusChartVersion"),
             "yaml": b.get("values", "") if b.get("valuesIsString") == "true" else M.dump(json.loads(b.get("values") or "{}"))}
            for b in bs]


@app.get("/api/audit")
def audit(app_name: str = ""):
    items = be.store_read("audit")
    if app_name:
        items = [i for i in items if (i.get("appRef") or {}).get("name") == app_name or i.get("app") == app_name]
    return items[:300]


@app.get("/api/ops")
def ops_list(app_name: str = ""):
    items = be.store_read("ops")
    return [o for o in items if not app_name or o["app"]["name"] == app_name][:100]


@app.get("/api/apps/{ns}/{name}/dumps")
def dumps(ns: str, name: str):
    cr = get_cr(ns, name)
    return {"enabled": F["dbBackup"], "targets": ops.db_targets(cr) if F["appInsight"] else [],
            "files": ops.list_dumps(OPS.app_ref(cr))}


@app.get("/api/dumps/{path:path}")
def dump_file(path: str, req: Request):
    require("dbBackup")
    require_write(req)
    full = os.path.realpath(os.path.join(OPS.DUMP_DIR, path))
    if not full.startswith(os.path.realpath(OPS.DUMP_DIR)) or not os.path.isfile(full):
        raise HTTPException(404, "not found")
    return FileResponse(full, filename=os.path.basename(full))


# ================================================================== approvals / schedule
@app.get("/api/requests")
def requests_list():
    return [{k: v for k, v in r.items() if k != "yaml"} | {"yamlLines": len(r.get("yaml", "").splitlines())}
            for r in ops.requests()]


@app.post("/api/requests/{rid}/{decision}")
def decide(rid: str, decision: str, req: Request):
    user = require_write(req)
    if decision not in ("approve", "reject"):
        raise HTTPException(400, "approve or reject")
    try:
        return ops.decide(rid, user, decision == "approve", identities(req))
    except PermissionError as e:
        raise HTTPException(403, str(e)) from e
    except RuntimeError as e:
        raise HTTPException(409, str(e)) from e


# ================================================================== fleet
_FLEET = {"t": 0, "data": None}


@app.get("/api/fleet")
def fleet(refresh: bool = False):
    if _FLEET["data"] is not None and not refresh and time.time() - _FLEET["t"] < 60:
        return _FLEET["data"]
    rows = []
    for a in be.list_apps():
        s = summary(a)
        sp = a.get("spec") or {}
        try:
            vs = sorted({str(v["version"]) for v in be.chart_versions(s["chart"])}, key=M.version_key)
        except Exception:  # noqa: BLE001
            vs = []
        newest = vs[-1] if vs else ""
        cur = chart_values(s["chart"], s["running"] or s["wanted"]) if s["chart"] else None
        pinned, risks = 0, []
        if cur:
            d = M.flatten(cur[3])
            pinned = sum(1 for p, v in M.flatten(M.load(sp.get("values"))).items() if d.get(p, object()) == v
                         and not M.has_placeholder(v))
            for p, v in d.items():
                if str(p[-1]) == "tag" and str(v) in ("latest", "") and MF.STATEFUL_IMG.search(M.path_str(p)):
                    risks.append(f"{M.path_str(p)} unpinned")
            if any("/crds/" in n for n in _tar_names(s["chart"], s["running"] or s["wanted"])):
                risks.append("CRDs")
        pb = IN.playbook_for(s["chart"])
        if pb.get("backupRequired"):
            risks.append("stateful")
        last = ops.last_op({"ns": s["ns"], "name": s["name"]}) or {}
        rows.append({**{k: s[k] for k in ("ns", "name", "label", "chart", "wanted", "running", "state", "health",
                                           "imported", "logo")},
                     "newest": newest,
                     "updateAvailable": bool(newest and M.version_key(newest) > M.version_key(s["running"] or s["wanted"])),
                     "pinnedCopies": pinned, "risks": risks,
                     "lastOp": {k: last.get(k) for k in ("kind", "from", "to", "state", "startedAt", "user")} if last else None})
    rows.sort(key=lambda r: (not r["imported"], not r["updateAvailable"], r["label"] or ""))
    _FLEET.update(t=time.time(), data=rows)
    return rows


@functools.lru_cache(maxsize=128)
def _tar_names(chart, version):
    import io
    import tarfile
    b = chart_bytes(chart, version)
    if not b:
        return ()
    try:
        with tarfile.open(fileobj=io.BytesIO(b), mode="r:gz") as t:
            return tuple(t.getnames())
    except Exception:  # noqa: BLE001
        return ()


# ================================================================== promotion (export / import)
class ExportReq(BaseModel):
    target: str
    keep: list[str]
    mode: str = "full"
    timeout: str | None = None
    backoffLimit: int | None = None
    plannedImages: list[str] = []
    pins: list[dict] | None = None


@app.post("/api/apps/{ns}/{name}/export")
def export_plan(ns: str, name: str, body: ExportReq, req: Request):
    cr = get_cr(ns, name)
    sp = cr.get("spec") or {}
    return {"kind": "FrameworkUpgradePlan", "version": 1, "exportedAt": OPS.iso(), "exportedBy": user_of(req),
            "chart": sp.get("name"), "from": baseline_version(cr), "target": body.target,
            "decisions": {"keep": body.keep, "mode": body.mode, "timeout": body.timeout,
                          "backoffLimit": body.backoffLimit, "pins": body.pins or []},
            "expectedImages": sorted(set(body.plannedImages))}


# ================================================================== AI
class ExplainReq(BaseModel):
    question: str
    context: dict = {}


@app.post("/api/apps/{ns}/{name}/explain")
def explain(ns: str, name: str, body: ExplainReq):
    require("ai")
    cr = get_cr(ns, name)
    st = cr.get("status") or {}
    ctx = {"app": OPS.app_ref(cr), "wanted": (cr.get("spec") or {}).get("chartVersion"),
           "running": st.get("chartVersion"), "state": state_of(cr),
           "failureReason": str(st.get("failureReason", ""))[-6000:], **body.context}
    if F["appInsight"] and "events" not in ctx:
        try:
            ctx["events"] = jsonable(be.ns_events(install_ns(cr), 25))
            ctx["pods"] = [{k: p.get(k) for k in ("name", "phase", "reason", "restarts", "lastTermination")}
                           for p in be.ns_pods(install_ns(cr))]
        except Exception:  # noqa: BLE001
            pass
    try:
        return {"answer": ops.explain(body.question, ctx)}
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, str(e)) from e


@app.exception_handler(BackendError)
def _be_err(_, exc):
    return JSONResponse({"detail": str(exc)}, status_code=409)


# ================================================================== worker + static
if os.environ.get("DISABLE_WORKER", "false").lower() != "true":
    ops.start_worker(get_cr_raw)

if os.path.isdir(STATIC):
    app.mount("/assets", StaticFiles(directory=os.path.join(STATIC, "assets")), name="assets")

    @app.get("/{path:path}")
    def spa(path: str):
        f = os.path.join(STATIC, path)
        if path and os.path.isfile(f) and os.path.realpath(f).startswith(os.path.realpath(STATIC)):
            return FileResponse(f)
        return FileResponse(os.path.join(STATIC, "index.html"))
