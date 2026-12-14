"""
Render charts with `helm template` (templating only - this tool never installs with helm).

Placeholders such as ${DOMAIN_NAME} are replaced by a fixed token before rendering, so the
old and the new render are comparable; resource names and images are unaffected.
"""
import os
import re
import shutil
import subprocess
import tempfile

import yaml

HELM = os.environ.get("HELM_BIN", "helm")
PLACEHOLDER = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def helm_available():
    return shutil.which(HELM) is not None


def _fill_placeholders(obj):
    if isinstance(obj, dict):
        return {k: _fill_placeholders(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_fill_placeholders(v) for v in obj]
    if isinstance(obj, str):
        return PLACEHOLDER.sub(lambda m: f"placeholder-{m.group(1).lower().replace('_', '-')}", obj)
    return obj


def render(chart_tgz: bytes, values: dict, release: str, namespace: str, timeout=90):
    """Return (list_of_manifests, error). Manifests include CRDs (--include-crds)."""
    if not helm_available():
        return None, "helm binary not found in the tile image"
    with tempfile.TemporaryDirectory() as d:
        cp, vp = os.path.join(d, "chart.tgz"), os.path.join(d, "values.yaml")
        with open(cp, "wb") as f:
            f.write(chart_tgz)
        with open(vp, "w") as f:
            yaml.safe_dump(_fill_placeholders(values or {}), f)
        cmd = [HELM, "template", release, cp, "-n", namespace, "-f", vp, "--include-crds"]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                               env={**os.environ, "HELM_CACHE_HOME": d, "HELM_CONFIG_HOME": d, "HELM_DATA_HOME": d})
        except subprocess.TimeoutExpired:
            return None, "helm template timed out"
        if r.returncode:
            return None, (r.stderr or r.stdout)[-2000:]
        docs = []
        for doc in yaml.safe_load_all(r.stdout):
            if isinstance(doc, dict) and doc.get("kind"):
                if doc.get("kind") == "List":
                    docs.extend(i for i in doc.get("items", []) if isinstance(i, dict))
                else:
                    docs.append(doc)
        for doc in docs:
            doc.setdefault("metadata", {}).setdefault("namespace", namespace)
        return docs, None
