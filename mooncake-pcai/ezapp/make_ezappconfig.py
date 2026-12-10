"""Regenerate the PCAI import artifact from the chart.

Values source: helm/local/values.g2.yaml when it exists (the site/demo file),
otherwise helm/values.yaml (chart defaults). Run it from anywhere:

    python3 ezapp/make_ezappconfig.py
"""

import base64
import os
import pathlib
import re
import time

import yaml

# The CR metadata.name and spec.chartVersion are built by interpolation below,
# so Chart.yaml must supply values that are valid Kubernetes/YAML as-is: a
# "Bad Name" would fail EzAppConfig validation after the import, long after this
# script looked successful. RFC 1123 label for the name, X.Y.Z for the version.
# fullmatch (not match) at both call sites: "$" also matches before a trailing
# newline, so match() accepted "mooncake\n" and wrote a broken artifact followed
# by a traceback (wave-2 review). app.py uses fullmatch for exactly this reason.
_NAME_RE = re.compile(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?")
_VERSION_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+([-+][0-9A-Za-z.+-]+)?")


def _png_alpha(data):
    """(color type, has tRNS) — color type 4/6 or a tRNS chunk means alpha."""
    i, trns = 8, False
    while i + 8 <= len(data):
        length = int.from_bytes(data[i : i + 4], "big")
        kind = data[i + 4 : i + 8]
        if kind == b"tRNS":
            trns = True
        if kind == b"IDAT":
            break
        i += 12 + length
    return data[25], trns


def _fail(message):
    """Exit with one readable line: a traceback does not say which field was bad."""
    raise SystemExit("make_ezappconfig.py: " + message)


def _chart_fields(chart):
    """Return the validated (name, version) from helm/Chart.yaml."""
    name = chart.get("name") if isinstance(chart, dict) else None
    version = chart.get("version") if isinstance(chart, dict) else None
    if not isinstance(name, str) or len(name) > 63 or not _NAME_RE.fullmatch(name):
        _fail(f"helm/Chart.yaml name {name!r} is not an RFC 1123 label")
    if not isinstance(version, str) or not _VERSION_RE.fullmatch(version):
        _fail(f"helm/Chart.yaml version {version!r} is not X.Y.Z (optionally -prerelease/+build)")
    return name, version


def _write_artifact(path, text):
    """Write one generated artifact, never through a symlink, keeping its inode.

    A symlink at the target is refused: a link planted in the tree must not
    redirect a write out of the repo. An existing regular file is TRUNCATED AND
    REWRITTEN IN PLACE, never renamed over, because both outputs are tracked
    files and hardlinks into the delivery repo (nlink 2): rename(2) swaps the
    directory entry, so replace() would give this file a new inode and leave the
    delivery twin holding the old bytes. Only a target that does not exist yet is
    built under a unique sibling name with the final 0o644 mode and renamed into
    place - there is no inode to keep, and a reader must never see a partial
    file. A failed write removes that temp file.
    """
    if path.is_symlink():
        _fail(f"refusing to write through a symlink: {path}")
    create = not path.exists()
    tmp = None
    if create:
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    elif path.is_file():
        fd = os.open(path, os.O_WRONLY | os.O_TRUNC)
    else:
        _fail(f"refusing to overwrite a non-regular file: {path}")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        if tmp is not None:
            os.replace(tmp, path)
    except BaseException:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
        raise


root = pathlib.Path(__file__).resolve().parent.parent
try:
    chart = yaml.safe_load((root / "helm/Chart.yaml").read_text())
except yaml.YAMLError as exc:
    _fail(f"helm/Chart.yaml is not valid YAML: {exc}")
name, version = _chart_fields(chart)
_site = root / "helm/local/values.g2.yaml"
values_path = _site if _site.exists() else root / "helm/values.yaml"
values = values_path.read_text()
print("values source:", values_path.relative_to(root))
# App icon: ezapp/logo.png — the architecture diagram (hicache-arch-simple.png,
# white-backed) fitted to 224px wide and centred on a 256x256 white canvas. PCAI
# paints the icon on a dark card, so it must be opaque: a transparent PNG lets the
# card show through and the icon reads as broken. Re-derive it if the diagram
# changes. The blue HPE icon is kept as ezapp/logo-blue.png if it is ever wanted back.
logo_bytes = (root / "ezapp/logo.png").read_bytes()
assert logo_bytes[:8] == b"\x89PNG\r\n\x1a\n", "ezapp/logo.png is not a PNG"
_color_type, _has_trns = _png_alpha(logo_bytes)
assert _color_type not in (4, 6) and not _has_trns, (
    "ezapp/logo.png has an alpha channel; flatten it onto white first: "
    "python3 -c \"from PIL import Image; im = Image.open('ezapp/logo.png').convert('RGBA'); "
    "Image.alpha_composite(Image.new('RGBA', im.size, (255, 255, 255, 255)), im)"
    ".convert('RGB').save('ezapp/logo.png')\""
)
logo = base64.b64encode(logo_bytes).decode()
epoch_ms = int(time.time() * 1000)
desc = (
    "Shared KV-cache store for model deployments: one Mooncake pool, many replicas, with a live statistics dashboard."
)
# desc is interpolated inside `description: "..."`, so a quote, newline or
# backslash there would end the YAML scalar early and turn the rest of the
# sentence into document structure.
if any(ch in desc for ch in ('"', "\\", "\n")):
    _fail("description contains a quote, newline or backslash: it is written into a double-quoted YAML scalar")
indented = "\n".join(("    " + line) if line.strip() else "" for line in values.splitlines())
cr = f"""apiVersion: ezconfig.hpe.ezaf.com/v1alpha1
kind: EzAppConfig
metadata:
  labels:
    hpe-ezua/imported-app: "true"
  name: {name}-{version}-{epoch_ms}
spec:
  backoffLimit: 3
  category: dataScience
  chartVersion: "{version}"
  description: "{desc}"
  install: true
  label: "Mooncake"
  logoImage: {logo}
  name: "{name}"
  options:
    create-namespace: "true"
    namespace: "mooncake"
    timeout: 45m
    wait: "true"
  values: |-
{indented}
  version: ""
"""
_write_artifact(root / "ezapp/values-override.yaml", values)
_write_artifact(root / "ezapp/ezappconfig-mooncake.yaml", cr)
doc = yaml.safe_load(cr)
assert doc["spec"]["values"].rstrip("\n") == values.rstrip("\n"), "values block mismatch"
assert doc["spec"]["name"] == name and doc["spec"]["chartVersion"] == version
raw = base64.b64decode(doc["spec"]["logoImage"])
assert raw[:8] == b"\x89PNG\r\n\x1a\n", "logo is not a PNG"
print("OK", doc["metadata"]["name"], "values lines", len(values.splitlines()), "logo bytes", len(raw))
