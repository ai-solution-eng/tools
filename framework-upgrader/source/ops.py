"""
Operations shared by the API and the background worker:
apply / stop / restore, database dumps, verification, audit, notifications,
approval + schedule queue, fleet summary, AI explanations.
"""
import datetime as dt
import json
import os
import re
import threading
import time
import uuid

import insights as IN
import manifests as MF
import merge as M
import render as R

ENV = os.environ.get


def flag(name, default=False):
    return (ENV(name, str(default)).lower() in ("1", "true", "yes", "on"))


FEATURES = {
    "appInsight": flag("FEATURE_APP_INSIGHT", True),
    "stop": flag("FEATURE_STOP", True),
    "prePull": flag("FEATURE_PREPULL", False),
    "dbBackup": flag("FEATURE_DB_BACKUP", False),
    "approvals": ENV("APPROVALS_REQUIRED_FOR", "none"),            # none | risky | all
    "notifications": bool(ENV("WEBHOOK_URL", "")),
    "ai": bool(ENV("AI_BASE_URL", "") and ENV("AI_MODEL", "")),
    "helm": R.helm_available(),
}
APPROVERS = [u.strip().lower() for u in ENV("APPROVERS", "").split(",") if u.strip()]
DUMP_DIR = ENV("DUMP_DIR", "/data/dumps")
VERIFY_SECONDS = int(ENV("VERIFY_STABLE_SECONDS", "120"))
AUDIT_MAX = 500


def now():
    return dt.datetime.now(dt.timezone.utc)


def iso(t=None):
    return (t or now()).isoformat(timespec="seconds")


def state_of(cr):
    return ((cr.get("status") or {}).get("status") or "unknown").lower()


def app_ref(cr):
    md = cr["metadata"]
    return {"ns": md.get("namespace") or "_", "name": md["name"],
            "label": (cr.get("spec") or {}).get("label") or (cr.get("spec") or {}).get("name"),
            "chart": (cr.get("spec") or {}).get("name")}


def install_ns(cr):
    return ((cr.get("spec") or {}).get("options") or {}).get("namespace") or (cr.get("spec") or {}).get("name")


class Ops:
    def __init__(self, be):
        self.be = be
        self.lock = threading.Lock()

    # ------------------------------------------------------------ audit + notify
    def audit(self, user, action, app, detail):
        with self.lock:
            items = self.be.store_read("audit")
            items.insert(0, {"time": iso(), "user": user or "unknown", "action": action,
                             "app": app.get("label") if isinstance(app, dict) else app,
                             "appRef": app, "detail": detail})
            self.be.store_write("audit", items[:AUDIT_MAX])

    def notify(self, title, text, level="info", app=None):
        url = ENV("WEBHOOK_URL", "")
        if not url:
            return
        icon = {"success": "✅", "failure": "❌", "warning": "⚠️"}.get(level, "ℹ️")
        body = {"text": f"{icon} {title}\n{text}", "title": title, "level": level, "app": app,
                "source": "framework-upgrader", "time": iso()}
        try:
            self.be.http("POST", url, json=body, timeout=10)
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------ ops store
    def _ops(self):
        return self.be.store_read("ops")

    def _save_ops(self, items):
        self.be.store_write("ops", items[:200])

    def record_op(self, cr, kind, frm, to, user, extra=None):
        with self.lock:
            items = self._ops()
            op = {"id": uuid.uuid4().hex[:10], "app": app_ref(cr), "kind": kind, "from": frm, "to": to,
                  "user": user, "startedAt": iso(), "state": "running", **(extra or {})}
            items.insert(0, op)
            self._save_ops(items)
            return op

    def update_op(self, op_id, **kw):
        with self.lock:
            items = self._ops()
            for o in items:
                if o["id"] == op_id:
                    o.update(kw)
            self._save_ops(items)

    def last_op(self, ref):
        for o in self._ops():
            if o["app"]["name"] == ref["name"] and o["app"]["ns"] == ref["ns"]:
                return o
        return None

    # ------------------------------------------------------------ database dump
    def db_targets(self, cr):
        ns = install_ns(cr)
        out = []
        for p in self.be.ns_pods(ns):
            for im in p.get("images", []):
                repo = MF.split_image(im["image"])[0]
                kind = ("postgres" if re.search("postgres|pgvector", repo) else
                        "mysql" if re.search("mysql|mariadb", repo) else
                        "mongo" if re.search("mongo", repo) else None)
                if kind and p.get("phase") == "Running" and re.search(r"-0$", p["name"]):
                    out.append({"pod": p["name"], "container": im["container"], "kind": kind, "ns": ns})
        return out

    DUMP_CMD = {
        "postgres": 'P="${POSTGRES_POSTGRES_PASSWORD:-${POSTGRES_PASSWORD:-$POSTGRESQL_POSTGRES_PASSWORD}}"; '
                    'U=postgres; [ -z "$POSTGRES_POSTGRES_PASSWORD" ] && [ -n "$POSTGRES_USER" ] && U="$POSTGRES_USER"; '
                    'PGPASSWORD="$P" pg_dumpall -U "$U" -h 127.0.0.1',
        "mysql": 'P="${MYSQL_ROOT_PASSWORD:-$MARIADB_ROOT_PASSWORD}"; '
                 'D=$(command -v mysqldump || command -v mariadb-dump); '
                 '$D -uroot -p"$P" --all-databases --single-transaction --routines --events',
        "mongo": 'U="${MONGODB_ROOT_USER:-${MONGO_INITDB_ROOT_USERNAME:-root}}"; '
                 'P="${MONGODB_ROOT_PASSWORD:-$MONGO_INITDB_ROOT_PASSWORD}"; '
                 'mongodump --archive -u "$U" -p "$P" --authenticationDatabase admin',
    }

    def dump_databases(self, cr, user):
        if not FEATURES["dbBackup"]:
            return []
        ref = app_ref(cr)
        stamp = now().strftime("%Y%m%d-%H%M%S")
        folder = os.path.join(DUMP_DIR, re.sub(r"[^a-z0-9.-]", "-", ref["name"].lower()))
        os.makedirs(folder, exist_ok=True)
        results = []
        for t in self.db_targets(cr):
            path = os.path.join(folder, f"{stamp}-{t['pod']}-{t['kind']}.gz")
            try:
                size, err = self.be.exec_to_file(t["ns"], t["pod"], t["container"], self.DUMP_CMD[t["kind"]], path)
                ok = size > 0
                results.append({**t, "file": os.path.relpath(path, DUMP_DIR), "bytes": size, "ok": ok,
                                "error": "" if ok else (err or "empty dump")})
            except Exception as e:  # noqa: BLE001
                results.append({**t, "file": "", "bytes": 0, "ok": False, "error": str(e)[:300]})
        self.audit(user, "db-dump", ref, ", ".join(f"{r['pod']}: {'ok' if r['ok'] else r['error']}" for r in results)
                   or "no database pods found")
        return results

    def list_dumps(self, ref):
        folder = os.path.join(DUMP_DIR, re.sub(r"[^a-z0-9.-]", "-", ref["name"].lower()))
        if not os.path.isdir(folder):
            return []
        return sorted(({"file": os.path.relpath(os.path.join(folder, f), DUMP_DIR),
                        "bytes": os.path.getsize(os.path.join(folder, f))} for f in os.listdir(folder)),
                      key=lambda x: x["file"], reverse=True)

    # ------------------------------------------------------------ apply / stop / restore
    def apply(self, cr, target, values_patch, user, note, timeout=None, backoff=None, dump=False, expected_images=None,
              kind="apply"):
        md, sp = cr["metadata"], cr.get("spec") or {}
        patch = {"chartVersion": target}
        if values_patch is not None:
            patch["values"] = values_patch
        if backoff is not None and backoff != sp.get("backoffLimit"):
            patch["backoffLimit"] = int(backoff)
        if timeout and timeout != (sp.get("options") or {}).get("timeout"):
            patch["options"] = {"timeout": timeout}
        dumps = self.dump_databases(cr, user) if dump else []
        if dump and FEATURES["dbBackup"] and any(not d["ok"] for d in dumps):
            raise RuntimeError("database dump failed: " + "; ".join(d["error"] for d in dumps if not d["ok"]))
        self.be.save_backup(cr, user, note)
        self.be.patch_app(md.get("namespace", ""), md["name"], patch, md.get("resourceVersion"))
        frm = str((cr.get("status") or {}).get("chartVersion") or sp.get("chartVersion", ""))
        op = self.record_op(cr, kind, frm, target, user, {"expectedImages": expected_images or [], "dumps": dumps,
                                                          "note": note})
        self.audit(user, kind, app_ref(cr), f"{frm} → {target}" + (f" · {note}" if note else ""))
        self.notify(f"{kind.capitalize()} started: {app_ref(cr)['label']}", f"{frm} → {target} by {user}", "info", app_ref(cr))
        return op

    def stop(self, cr, user):
        md, st, sp = cr["metadata"], cr.get("status") or {}, cr.get("spec") or {}
        running = str(st.get("chartVersion", ""))
        if not running:
            raise RuntimeError("no running version known – cannot stop")
        self.be.save_backup(cr, user, "before stop")
        if str(sp.get("chartVersion")) != running:
            self.be.patch_app(md.get("namespace", ""), md["name"], {"chartVersion": running}, md.get("resourceVersion"))
        killed = []
        if FEATURES["stop"]:
            for j in self.be.running_jobs(sp.get("name")):
                if self.be.delete_job(j):
                    killed.append(j)
        for o in self._ops():
            if o["app"]["name"] == md["name"] and o["state"] == "running":
                self.update_op(o["id"], state="stopped", endedAt=iso())
        self.audit(user, "stop", app_ref(cr), f"wanted set back to {running}; jobs ended: {', '.join(killed) or 'none'}")
        self.notify(f"Upgrade stopped: {app_ref(cr)['label']}", f"set back to {running} by {user}", "warning", app_ref(cr))
        return {"chartVersion": running, "jobsEnded": killed}

    # ------------------------------------------------------------ verification
    def verify(self, cr, expected_images=None, since=None):
        checks = []

        def add(ok, label, detail, level=None):
            checks.append({"status": level or ("ok" if ok else "fail"), "label": label, "detail": detail})

        sp, st = cr.get("spec") or {}, cr.get("status") or {}
        add(state_of(cr) == "ready", "Operator state", f"status = {state_of(cr)}")
        add(str(sp.get("chartVersion")) == str(st.get("chartVersion")), "Wanted = running",
            f"{sp.get('chartVersion')} / {st.get('chartVersion')}")
        if FEATURES["appInsight"]:
            ns = install_ns(cr)
            pods = [p for p in self.be.ns_pods(ns) if not p["name"].startswith("fu-prepull")]
            bad = [p for p in pods if p.get("phase") not in ("Running", "Succeeded")
                   or (p.get("phase") == "Running" and p.get("ready", 0) < p.get("containers", 1))]
            add(not bad, "Pods ready", "all ready" if not bad else ", ".join(f"{p['name']} ({p.get('reason') or p.get('phase')})" for p in bad))
            restarted = [p for p in pods if p.get("restarts", 0) > 0 and (not since or str(p.get("created", "")) >= since)]
            add(not restarted, "No restarts in new pods",
                "none" if not restarted else ", ".join(f"{p['name']} ×{p['restarts']}" for p in restarted),
                None if not restarted else "warn")
            if expected_images:
                live = {MF.split_image(i["image"])[0] + ":" + MF.split_image(i["image"])[1]
                        for p in pods for i in p.get("images", [])}
                want = {MF.split_image(i)[0] + ":" + MF.split_image(i)[1] for i in expected_images}
                missing = sorted(want - live)
                add(not missing, "Images as planned", "all planned images running" if not missing
                    else "not running: " + ", ".join(missing[:6]))
            pb = IN.playbook_for(sp.get("name"))
            h = pb.get("health")
            if h:
                rel = self.be.release_name(ns, sp.get("name"))
                svc = str(h.get("service", "{release}")).replace("{release}", rel)
                url = f"http://{svc}.{ns}.svc.cluster.local:{h.get('port', 80)}{h.get('path', '/')}"
                try:
                    r = self.be.http("GET", url, timeout=8)
                    add(r.status_code < 400, "Health endpoint", f"{url} → HTTP {r.status_code}")
                except Exception as e:  # noqa: BLE001
                    add(False, "Health endpoint", f"{url} → {str(e)[:120]}")
            for dep_cr in self.dependents(sp.get("name")):
                add(state_of(dep_cr) == "ready", f"Dependent app {app_ref(dep_cr)['label']}",
                    f"state {state_of(dep_cr)}", None if state_of(dep_cr) == "ready" else "warn")
        overall = "fail" if any(c["status"] == "fail" for c in checks) else (
            "warn" if any(c["status"] == "warn" for c in checks) else "ok")
        return {"overall": overall, "checks": checks, "time": iso()}

    def dependents(self, chart):
        out = []
        try:
            apps = self.be.list_apps()
        except Exception:  # noqa: BLE001
            return out
        for a in apps:
            pb = IN.playbook_for((a.get("spec") or {}).get("name"))
            if any(re.search(f"^{re.escape(d)}", chart or "", re.I) for d in pb.get("dependsOn", [])):
                out.append(a)
        return out

    def dependencies(self, chart):
        pb = IN.playbook_for(chart)
        out = []
        if not pb.get("dependsOn"):
            return out
        try:
            apps = self.be.list_apps()
        except Exception:  # noqa: BLE001
            return out
        for d in pb["dependsOn"]:
            match = [a for a in apps if re.search(f"^{re.escape(d)}", (a.get("spec") or {}).get("name", ""), re.I)]
            out.append({"dependsOn": d, "apps": [{"label": app_ref(a)["label"], "state": state_of(a)} for a in match]})
        return out

    # ------------------------------------------------------------ approvals / schedule
    def requests(self):
        return self.be.store_read("requests")

    def save_requests(self, items):
        self.be.store_write("requests", items[:200])

    def needs_approval(self, risky):
        mode = FEATURES["approvals"]
        return mode == "all" or (mode == "risky" and risky)

    def submit(self, cr, body, user, risky):
        req = {"id": uuid.uuid4().hex[:10], "app": app_ref(cr), "target": body["target"], "yaml": body["yaml"],
               "timeout": body.get("timeout"), "backoffLimit": body.get("backoffLimit"), "dump": body.get("dump", False),
               "expectedImages": body.get("expectedImages") or [], "note": body.get("note", ""),
               "from": str((cr.get("status") or {}).get("chartVersion", "")), "risky": risky,
               "requester": user, "createdAt": iso(), "scheduleAt": body.get("scheduleAt") or None,
               "state": "pending" if self.needs_approval(risky) else "scheduled", "approver": None}
        with self.lock:
            items = self.requests()
            items.insert(0, req)
            self.save_requests(items)
        self.audit(user, "request", req["app"], f"{req['from']} → {req['target']}"
                   + (f" scheduled {req['scheduleAt']}" if req["scheduleAt"] else "") + f" · {req['state']}")
        self.notify(f"Upgrade requested: {req['app']['label']}",
                    f"{req['from']} → {req['target']} by {user} · {req['state']}"
                    + (f" · at {req['scheduleAt']}" if req["scheduleAt"] else ""), "info", req["app"])
        return req

    def decide(self, req_id, user, approve, identities):
        with self.lock:
            items = self.requests()
            req = next((r for r in items if r["id"] == req_id), None)
            if not req or req["state"] != "pending":
                raise RuntimeError("request not pending")
            ids = {i.lower() for i in identities}
            if APPROVERS and not (ids & set(APPROVERS)):
                raise PermissionError("you are not an approver")
            if req["requester"] and req["requester"].lower() in ids:
                raise PermissionError("the requester cannot approve their own request")
            req["state"] = "scheduled" if approve else "rejected"
            req["approver"] = user
            req["decidedAt"] = iso()
            self.save_requests(items)
        self.audit(user, "approve" if approve else "reject", req["app"], f"request {req_id}")
        return req

    def run_due(self, get_cr):
        """Apply scheduled requests whose time has come. Called by the worker."""
        items = self.requests()
        changed = False
        for req in items:
            if req["state"] != "scheduled":
                continue
            due = not req.get("scheduleAt") or req["scheduleAt"] <= iso()
            if not due:
                continue
            try:
                cr = get_cr(req["app"]["ns"], req["app"]["name"])
                if state_of(cr) not in ("ready", "warning", "error"):
                    continue  # wait for the operator to be idle
                vals = req["yaml"] if isinstance((cr.get("spec") or {}).get("values"), str) else M.load(req["yaml"])
                self.apply(cr, req["target"], vals, req["requester"] + (f" (approved by {req['approver']})" if req.get("approver") else ""),
                           f"scheduled {req['from']} -> {req['target']}", req.get("timeout"), req.get("backoffLimit"),
                           req.get("dump", False), req.get("expectedImages"))
                req["state"] = "applied"
            except Exception as e:  # noqa: BLE001
                req["state"] = "failed"
                req["error"] = str(e)[:300]
            req["ranAt"] = iso()
            changed = True
        if changed:
            self.save_requests(items)

    # ------------------------------------------------------------ worker
    def track(self, get_cr):
        for o in self._ops():
            if o["state"] != "running":
                continue
            try:
                cr = get_cr(o["app"]["ns"], o["app"]["name"])
            except Exception:  # noqa: BLE001
                continue
            st, s = cr.get("status") or {}, state_of(cr)
            started = dt.datetime.fromisoformat(o["startedAt"])
            age = (now() - started).total_seconds()
            if str(st.get("chartVersion")) == str(o["to"]) and s == "ready":
                if age < VERIFY_SECONDS and not o.get("readyAt"):
                    self.update_op(o["id"], readyAt=iso())
                    continue
                ver = self.verify(cr, o.get("expectedImages"), o["startedAt"])
                state = "succeeded" if ver["overall"] != "fail" else "verify-failed"
                self.update_op(o["id"], state=state, endedAt=iso(), verify=ver)
                self.audit("worker", "verified", o["app"], f"{o['from']} → {o['to']}: {ver['overall']}")
                self.notify(f"{'Upgrade succeeded' if state == 'succeeded' else 'Upgrade needs attention'}: {o['app']['label']}",
                            f"{o['from']} → {o['to']} · verification {ver['overall']}",
                            "success" if state == "succeeded" else "warning", o["app"])
            elif s in ("warning", "error") and str(st.get("chartVersion")) != str(o["to"]):
                fr = str(st.get("failureReason", ""))[-600:]
                self.update_op(o["id"], state="failed", endedAt=iso(), failure=fr)
                self.audit("worker", "failed", o["app"], f"{o['from']} → {o['to']}")
                self.notify(f"Upgrade FAILED: {o['app']['label']}", f"{o['from']} → {o['to']}\n{fr[-300:]}", "failure", o["app"])
            elif age > 6 * 3600:
                self.update_op(o["id"], state="unknown", endedAt=iso())

    def start_worker(self, get_cr, interval=20):
        def loop():
            while True:
                try:
                    self.track(get_cr)
                    self.run_due(get_cr)
                except Exception:  # noqa: BLE001
                    pass
                time.sleep(interval)
        t = threading.Thread(target=loop, name="fu-worker", daemon=True)
        t.start()
        return t

    # ------------------------------------------------------------ AI
    def explain(self, question, context):
        if not FEATURES["ai"]:
            raise RuntimeError("AI explanations are not configured (ai.baseUrl / ai.model)")
        url = ENV("AI_BASE_URL").rstrip("/") + "/chat/completions"
        headers = {"Content-Type": "application/json"}
        if ENV("AI_API_KEY"):
            headers["Authorization"] = f"Bearer {ENV('AI_API_KEY')}"
        msgs = [
            {"role": "system", "content":
                "You are a senior Kubernetes and Helm engineer helping a platform admin upgrade an application "
                "on an enterprise Kubernetes AI platform. Be concise and concrete: state the most likely cause, "
                "the risk to data, and the exact next steps (commands or values to set). Never suggest deleting PVCs."},
            {"role": "user", "content": f"{question}\n\nContext (JSON):\n{json.dumps(context, default=str)[:24000]}"},
        ]
        r = self.be.http("POST", url, json={"model": ENV("AI_MODEL"), "messages": msgs, "temperature": 0.2},
                         headers=headers, timeout=90)
        if r.status_code >= 300:
            raise RuntimeError(f"AI endpoint returned {r.status_code}: {r.text[:300]}")
        return r.json()["choices"][0]["message"]["content"]
