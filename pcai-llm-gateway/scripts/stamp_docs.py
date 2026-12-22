#!/usr/bin/env python3
"""stamp_docs.py — stamp the release version into the docs that
`bump_version.sh` does not propagate (2026-12-22, audit-2026-12-21 P2-16).

`bump_version.sh` maintains helm/Chart.yaml, pyproject.toml,
src/pcai_llm/__init__.py and the values image tags. Five version stamps
in operator-facing docs were updated by hand each release and drifted
twice (audit P2-16); `tests/test_docs_consistency_20261221.py` pins them
to `helm/Chart.yaml`, so a bump without re-stamping fails Gate 3. This
script is the propagation step, run by automation.sh immediately after
bump_version.sh.

Usage:
  python scripts/stamp_docs.py <version> [--root <dir>]
  python scripts/stamp_docs.py [--check] [--root <dir>]

Stamps (exactly these five files; each pattern must be found EXACTLY
ONCE per file unless marked "all occurrences" — otherwise the file is
left untouched and the script exits non-zero naming the file and the
pattern):
  README.md                  `**<ver>** — that sits between` (line 5)
                             `pcai-llm-gateway-<ver>.tar.gz` (ALL occurrences)
  documentation/ROADMAP.md   `- **Current release:** <ver>` (parenthetical untouched)
  documentation/DEPLOYMENT.md  `this document matches chart <ver>.`
  documentation/headers.md   `Verified against the <ver> working tree (<date>).`
                             (stamping sets the date to the current UTC date;
                              --check compares the version only, never the date)
  documentation/LITELLM-COMPARISON.md  `this repo is at <ver>`

Rules:
  * idempotent — re-running with the same version rewrites the same bytes
    (headers.md date advances only with the calendar);
  * validate-then-write — if ANY stamp fails to resolve, NOTHING is written;
  * --check compares the five stamps to the version in <root>/helm/Chart.yaml,
    lists the out-of-sync files and exits 1 (writes nothing); exits 0 when all
    match. A positional <version> with --check must equal the Chart.yaml
    version (exit 2 otherwise).
"""

from __future__ import annotations

import argparse
import datetime
import re
import sys
from pathlib import Path

VERSION_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
CHART_VERSION_RE = re.compile(r"^version:\s*[\"']?([0-9]+\.[0-9]+\.[0-9]+)", re.MULTILINE)


def _v(pattern_body: str) -> re.Pattern[str]:
    # one capture group for the version inside a literal wrapper
    return re.compile(pattern_body.replace("<ver>", r"([0-9]+\.[0-9]+\.[0-9]+)"))


class Stamp:
    def __init__(self, path: str, regex: re.Pattern[str], render, all_occurrences: bool = False):
        self.path = path
        self.regex = regex
        self.render = render          # (match, version, date) -> replacement string
        self.all_occurrences = all_occurrences


def _stamps():
    return [
        Stamp(
            "README.md",
            _v(r"\*\*<ver>\*\* — that sits between"),
            lambda m, v, d: f"**{v}** — that sits between",
        ),
        Stamp(
            "README.md",
            _v(r"pcai-llm-gateway-<ver>\.tar\.gz"),
            lambda m, v, d: f"pcai-llm-gateway-{v}.tar.gz",
            all_occurrences=True,
        ),
        Stamp(
            "documentation/ROADMAP.md",
            _v(r"- \*\*Current release:\*\* <ver>"),
            lambda m, v, d: f"- **Current release:** {v}",
        ),
        Stamp(
            "documentation/DEPLOYMENT.md",
            _v(r"this document matches chart <ver>\."),
            lambda m, v, d: f"this document matches chart {v}.",
        ),
        Stamp(
            "documentation/headers.md",
            re.compile(r"Verified against the ([0-9]+\.[0-9]+\.[0-9]+) working tree \([0-9]{4}-[0-9]{2}-[0-9]{2}\)\."),
            lambda m, v, d: f"Verified against the {v} working tree ({d}).",
        ),
        Stamp(
            "documentation/LITELLM-COMPARISON.md",
            _v(r"this repo is at <ver>"),
            lambda m, v, d: f"this repo is at {v}",
        ),
    ]


def _read(root: Path, rel: str) -> str | None:
    path = root / rel
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"error: cannot read {rel}: {exc}", file=sys.stderr)
        return None


def main() -> int:
    parser = argparse.ArgumentParser(description="Stamp the release version into the five release docs.")
    parser.add_argument("version", nargs="?", help="the release version, e.g. 4.12.0 (optional with --check; must then equal helm/Chart.yaml)")
    parser.add_argument("--check", action="store_true", help="compare the docs to helm/Chart.yaml; writes nothing")
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[1]), help="repo root (default: the parent of this script's directory)")
    args = parser.parse_args()

    root = Path(args.root).resolve()
    today = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%d")

    if args.check:
        chart = _read(root, "helm/Chart.yaml")
        if chart is None:
            return 1
        m = CHART_VERSION_RE.search(chart)
        if not m:
            print("error: helm/Chart.yaml: no `version:` line found", file=sys.stderr)
            return 1
        chart_version = m.group(1)
        if args.version and args.version != chart_version:
            print(f"error: positional version {args.version} != helm/Chart.yaml version {chart_version}", file=sys.stderr)
            return 2
        stale = []
        for stamp in _stamps():
            text = _read(root, stamp.path)
            if text is None:
                stale.append((stamp.path, "unreadable"))
                continue
            matches = list(stamp.regex.finditer(text))
            if not matches:
                stale.append((stamp.path, f"pattern not found: {stamp.regex.pattern}"))
                continue
            if not stamp.all_occurrences and len(matches) != 1:
                stale.append((stamp.path, f"pattern matches {len(matches)} times (expected 1): {stamp.regex.pattern}"))
                continue
            versions = {m.group(1) for m in matches}
            if versions != {chart_version}:
                stale.append((stamp.path, f"carries {sorted(versions)}, chart says {chart_version}"))
        if stale:
            print("out-of-sync docs (chart version " + chart_version + "):", file=sys.stderr)
            for rel, why in stale:
                print(f"  {rel}: {why}", file=sys.stderr)
            return 1
        print(f"stamp_docs: all five docs match chart {chart_version}")
        return 0

    version = args.version
    if not version:
        parser.error("the <version> argument is required unless --check is given")
    if not VERSION_RE.fullmatch(version):
        print(f"error: version must look like X.Y.Z, got {version!r}", file=sys.stderr)
        return 2

    # Phase 1 — validate everything; write nothing until all stamps resolve.
    errors: list[str] = []
    texts: dict[str, str] = {}
    for stamp in _stamps():
        if stamp.path not in texts:
            t = _read(root, stamp.path)
            if t is None:
                errors.append(f"{stamp.path}: unreadable")
                continue
            texts[stamp.path] = t
    if errors:
        for e in errors:
            print(f"error: {e}", file=sys.stderr)
        return 1

    new_texts = dict(texts)
    for stamp in _stamps():
        text = new_texts[stamp.path]
        matches = list(stamp.regex.finditer(text))
        if not matches:
            errors.append(f"{stamp.path}: pattern not found: {stamp.regex.pattern}")
            continue
        if not stamp.all_occurrences and len(matches) != 1:
            errors.append(f"{stamp.path}: pattern matches {len(matches)} times (expected 1): {stamp.regex.pattern}")
            continue
        new_texts[stamp.path] = stamp.regex.sub(lambda m: stamp.render(m, version, today), new_texts[stamp.path])
    if errors:
        for e in errors:
            print(f"error: {e}", file=sys.stderr)
        print("error: no files were modified", file=sys.stderr)
        return 1

    # Phase 2 — write.
    for rel, new_text in new_texts.items():
        if new_text != texts[rel]:
            (root / rel).write_text(new_text, encoding="utf-8")
            print(f"stamped {rel}")
        else:
            print(f"ok (already {version}) {rel}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
