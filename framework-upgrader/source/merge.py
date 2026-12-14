"""
Values logic for one-step PCAI framework upgrades.

    new spec.values = NEW chart values.yaml + site changes
    site changes    = keys in the current spec.values whose value differs from the OLD chart values.yaml

Pure functions only (no Kubernetes, no network) so they can be unit-tested.
"""
import copy
import io
import json
import re
import tarfile

import yaml

IMAGE_KEYS = {"tag", "image", "repository", "digest"}
PLACEHOLDER = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*\}")
_MISSING = object()


# ------------------------------------------------------------------ yaml
class _Dumper(yaml.SafeDumper):
    pass


def _str_rep(dumper, data):
    return dumper.represent_scalar("tag:yaml.org,2002:str", data, style="|" if "\n" in data else None)


_Dumper.add_representer(str, _str_rep)


def dump(d) -> str:
    if not d:
        return ""
    return yaml.dump(d, Dumper=_Dumper, sort_keys=False, width=4096, allow_unicode=True)


def load(text):
    if isinstance(text, dict):
        return text
    return yaml.safe_load(text or "") or {}


# ------------------------------------------------------------------ paths
def flatten(d, prefix=()):
    """dict -> {path_tuple: leaf}. Lists, scalars and empty dicts are leaves."""
    out = {}
    if isinstance(d, dict) and d:
        for k, v in d.items():
            out.update(flatten(v, prefix + (k,)))
    elif prefix:
        out[prefix] = d
    return out


def set_path(d, path, value):
    cur = d
    for p in path[:-1]:
        if not isinstance(cur.get(p), dict):
            cur[p] = {}
        cur = cur[p]
    cur[path[-1]] = value


def unflatten(flat):
    out = {}
    for p, v in flat.items():
        set_path(out, p, v)
    return out


def path_str(p):
    return ".".join(str(x) for x in p)


def short(v, n=80):
    s = v if isinstance(v, str) else json.dumps(v, default=str)
    s = s.replace("\n", "\\n")
    return s if len(s) <= n else s[: n - 1] + "…"


def has_placeholder(v):
    if isinstance(v, str):
        return bool(PLACEHOLDER.search(v))
    return bool(PLACEHOLDER.search(json.dumps(v, default=str)))


# ------------------------------------------------------------------ charts
def chart_from_tgz(data: bytes):
    """(name, version, appVersion, values_dict) of the top-level chart in a .tgz."""
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as t:
        names = t.getnames()
        tops = sorted(n for n in names if n.count("/") == 1 and n.endswith("/Chart.yaml"))
        if not tops:
            raise ValueError("no <chart>/Chart.yaml in archive")
        top = tops[0].split("/")[0]
        meta = yaml.safe_load(t.extractfile(f"{top}/Chart.yaml"))
        vf = f"{top}/values.yaml"
        values = yaml.safe_load(t.extractfile(vf)) if vf in names else {}
    return str(meta["name"]), str(meta["version"]), str(meta.get("appVersion", "")), values or {}


def version_key(v: str):
    """Sort key for semver-ish strings ('1.10.0' > '1.9.2', pre-releases before releases)."""
    main, _, pre = str(v).partition("-")
    nums = []
    for part in main.split("."):
        m = re.match(r"(\d+)", part)
        nums.append(int(m.group(1)) if m else 0)
    return (nums, 0 if pre else 1, pre)


# ------------------------------------------------------------------ plan
def build_plan(current, old_defaults, new_defaults):
    """Compare current spec.values with the old and new chart defaults.

    Returns a dict describing every site change and every new default.
    Nothing is decided here; apply_plan() builds the values from the user's choices.
    """
    cur_f, old_f, new_f = flatten(current), flatten(old_defaults), flatten(new_defaults)
    no_old = not old_f

    site = []
    for p, v in cur_f.items():
        old = old_f.get(p, _MISSING)
        if not no_old and old == v:
            continue  # identical to the old default -> just a copy, let the new chart decide
        in_new = p in new_f or any(p[: len(q)] == q for q in new_f)
        site.append({
            "path": p,
            "value": v,
            "old_default": None if old is _MISSING else old,
            "new_default": new_f.get(p),
            "is_image": bool(p) and str(p[-1]) in IMAGE_KEYS,
            "is_list": isinstance(v, list),
            "placeholder": has_placeholder(v),
            "missing_in_new": not in_new,
        })

    site_paths = {s["path"] for s in site}
    new_defaults_changed = [
        {"path": p, "old": old_f.get(p, "<new key>"), "new": v}
        for p, v in new_f.items()
        if old_f.get(p, _MISSING) != v and p not in site_paths
    ]
    removed_defaults = [p for p in old_f if p not in new_f and p not in site_paths]

    # keys that carry ${PLACEHOLDERS} in the new chart (must stay in spec.values to be rendered)
    placeholder_defaults = {p: v for p, v in new_f.items() if has_placeholder(v)}

    return {
        "site": site,
        "new_defaults_changed": new_defaults_changed,
        "removed_defaults": removed_defaults,
        "placeholder_defaults": placeholder_defaults,
        "no_old_chart": no_old,
    }


def apply_plan(plan, new_defaults, keep_paths, mode="full"):
    """Build the new spec.values.

    mode="full"    : new chart values.yaml + kept site changes        (always safe)
    mode="minimal" : kept site changes + every ${PLACEHOLDER} key only  (one-click upgrades later)
    """
    keep_paths = set(keep_paths)
    kept = {s["path"]: s["value"] for s in plan["site"] if s["path"] in keep_paths}
    if mode == "minimal":
        flat = dict(plan["placeholder_defaults"])
        flat.update(kept)
        return unflatten(flat)
    result = copy.deepcopy(new_defaults) or {}
    for p, v in kept.items():
        set_path(result, p, v)
    return result


def default_keep(site_item):
    """Image pins are dropped by default (they block new images); everything else is kept."""
    return not site_item["is_image"]
