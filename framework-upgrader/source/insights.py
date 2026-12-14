"""
Playbooks, secrets hygiene, "pin what is running" and drift detection. Pure functions.
"""
import os
import re

import yaml

import manifests as MF
import merge as M

HERE = os.path.dirname(os.path.abspath(__file__))
SECRET_KEY = re.compile(r"(password|passwd|secret|token|salt|apikey|api_key|accesskey|access_key|masterkey|private_?key|credential)", re.I)


# ------------------------------------------------------------------ playbooks
def load_playbooks():
    out = []
    for p in (os.path.join(HERE, "playbooks.yaml"), os.environ.get("PLAYBOOKS_FILE", "/config/playbooks.yaml")):
        try:
            with open(p) as f:
                d = yaml.safe_load(f) or {}
            out = (d.get("playbooks") or []) + out  # user playbooks first (override)
        except FileNotFoundError:
            continue
        except Exception:  # noqa: BLE001
            continue
    return out


def playbook_for(chart):
    merged = {"name": None, "notes": [], "immutableValues": [], "pinImages": [], "dependsOn": []}
    for pb in load_playbooks():
        try:
            if not re.search(pb.get("match", "^$"), chart or "", re.I):
                continue
        except re.error:
            continue
        merged["name"] = merged["name"] or pb.get("name")
        for k in ("notes", "immutableValues", "pinImages", "dependsOn"):
            merged[k] += [x for x in pb.get(k) or [] if x not in merged[k]]
        for k in ("backupRequired", "applyCrdsFirst", "health", "timeout", "attempts"):
            if k in pb and k not in merged:
                merged[k] = pb[k]
    return merged


def immutable_violations(pb, current_vals, new_vals):
    cf, nf = M.flatten(current_vals), M.flatten(new_vals)
    out = []
    for p in pb.get("immutableValues", []):
        path = tuple(p.split("."))
        a, b = cf.get(path, "<unset>"), nf.get(path, "<unset>")
        if a != b and a != "<unset>":
            out.append({"key": p, "detail": "would change – this value must stay the same across versions"})
    return out


def pin_violations(pb, new_objs):
    out = []
    pats = [re.compile(p, re.I) for p in pb.get("pinImages", [])]
    if not pats:
        return out
    for k, img in MF.workload_images(new_objs).items():
        repo, tag, dg, _ = MF.split_image(img)
        if any(p.search(repo) for p in pats) and MF.STATEFUL_IMG.search(repo) and not dg:
            out.append({"workload": f"{k[0]}/{k[1]}", "container": k[2], "image": img})
    return out


# ------------------------------------------------------------------ secrets hygiene
def plaintext_secrets(values):
    out = []
    for p, v in M.flatten(values).items():
        if not isinstance(v, str) or not v or M.has_placeholder(v):
            continue
        last = str(p[-1])
        if SECRET_KEY.search(last) and not re.search(r"(secretname|secretkey|existingsecret|keyref|secretref|name)$",
                                                     last, re.I):
            out.append({"key": M.path_str(p), "length": len(v)})
    return out


# ------------------------------------------------------------------ pin what is running
def _image_blocks(values, prefix=()):
    """Yield (path, dict) for every dict that looks like an image spec (has 'repository')."""
    if isinstance(values, dict):
        if "repository" in values and isinstance(values.get("repository"), str):
            yield prefix, values
        for k, v in values.items():
            yield from _image_blocks(v, prefix + (k,))


def pin_suggestions(effective_values, chart_defaults, running):
    """running: [{image, imageID, workload, container}] from live pods.

    Returns suggestions [{path, set:{field: value}, image, digest, database}] that pin each value block
    whose repository matches a running image to that image's digest.
    """
    defaults_blocks = {p: b for p, b in _image_blocks(chart_defaults)}
    out, seen = [], set()
    for r in running:
        img, iid = r.get("image", ""), r.get("imageID", "")
        m = re.search(r"(sha256:[0-9a-f]{64})", iid or "")
        if not m:
            continue
        digest = m.group(1)
        repo, tag, _, full = MF.split_image(img)
        for path, block in _image_blocks(effective_values):
            brepo = str(block.get("repository", ""))
            breg = str(block.get("registry", "") or "")
            cand = f"{breg}/{brepo}" if breg else brepo
            if not (cand.endswith(repo) or repo.endswith(brepo)):
                continue
            if path in seen:
                continue
            seen.add(path)
            supports_digest = "digest" in (defaults_blocks.get(path) or {}) or "digest" in block
            reg_part = full[: -len(repo)].rstrip("/") if full.endswith(repo) else ""
            if "registry" in block or "registry" in (defaults_blocks.get(path) or {}):
                sets = {"registry": reg_part or str(block.get("registry", "")), "repository": repo}
            else:
                sets = {"repository": full}
            if supports_digest:
                sets.update({"tag": tag or "latest", "digest": digest})
            else:
                sets["tag"] = f"{tag or 'latest'}@{digest}"
            out.append({"path": M.path_str(path), "set": sets, "image": img, "digest": digest,
                        "database": bool(MF.STATEFUL_IMG.search(repo)), "workload": r.get("workload", "")})
    return out


def apply_pins(values, suggestions):
    import copy
    v = copy.deepcopy(values or {})
    for s in suggestions:
        base = tuple(s["path"].split(".")) if s["path"] else ()
        for field, val in s["set"].items():
            M.set_path(v, base + (field,), val)
    return v


# ------------------------------------------------------------------ drift
def live_vs_planned(live_workloads, planned_objs):
    """Running image versions that are NEWER than what the plan would run (a hidden downgrade)."""
    live = MF.workload_images(live_workloads)
    plan = MF.workload_images(planned_objs)
    out = []
    for k, img in plan.items():
        cur = live.get(k)
        if not cur:
            continue
        r1, t1, _, _ = MF.split_image(cur)
        r2, t2, _, _ = MF.split_image(img)
        v1, v2 = MF.version_tuple(t1), MF.version_tuple(t2)
        if v1 and v2 and v2 < v1:
            out.append({"workload": f"{k[0]}/{k[1]}", "container": k[2], "running": cur, "planned": img,
                        "database": bool(MF.STATEFUL_IMG.search(r1) or MF.STATEFUL_IMG.search(r2)),
                        "major": v2[0] < v1[0]})
    return out


def drift(rendered_current, live_workloads):
    """Compare images in what helm would render for the CURRENT version with what runs live."""
    want = MF.workload_images(rendered_current)
    have = MF.workload_images(live_workloads)
    out = []
    for k, img in want.items():
        live = have.get(k)
        if live is None:
            continue
        if live != img:
            out.append({"workload": f"{k[0]}/{k[1]}", "container": k[2], "chart": img, "live": live})
    return out
