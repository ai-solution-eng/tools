"""Release hygiene pins (2026-12-22 residual wave).

Covers:
  * documentation/LITELLM-COMPARISON.md citations re-anchored to current content
    (no dead file:line refs, no dead section anchors);
  * scripts/stamp_docs.py: --check on the tree, idempotent stamping in a temp
    tree, fail-loud on a missing pattern, validate-then-write;
  * automation.sh: release interpreter preference (release venv 3.14.10 over the
    dev venv) AND an enforced Python floor (>= 3.14.10, the Dockerfile floor;
    the failure names PY/RELEASE_PY), floor check before stamping and the
    gates, stamp step after bump_version.sh and BEFORE the gates, gate order
    before the docker build, bash -n syntax;
  * docker/requirements.lock: runtime closure only — no test/lint/type/build
    toolchain, every direct [project].dependencies package present with its
    floor satisfied, closure computed from installed package metadata under
    this interpreter's environment markers (Linux/cpython-3.14-applicable
    requirements included: httpcore2 and truststore, required by httpx2).
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tomllib
from importlib import metadata
from pathlib import Path

import pytest
from packaging.markers import Marker

ROOT = Path(__file__).resolve().parents[1]
STAMP = ROOT / "scripts" / "stamp_docs.py"
AUTOMATION = ROOT / "automation.sh"
LOCK = ROOT / "docker" / "requirements.lock"
LITELLM = ROOT / "documentation" / "LITELLM-COMPARISON.md"
CHART = ROOT / "helm" / "Chart.yaml"

DOC_STAMPS = (
    "README.md",
    "documentation/ROADMAP.md",
    "documentation/DEPLOYMENT.md",
    "documentation/headers.md",
    "documentation/LITELLM-COMPARISON.md",
)


def _run(*args: str, cwd: Path = ROOT) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, *args], cwd=cwd, capture_output=True, text=True, timeout=120)


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


# ---------------------------------------------------------------------------
# LITELLM-COMPARISON citations
# ---------------------------------------------------------------------------


def _github_slug(heading: str) -> str:
    """GitHub-style heading slug: lowercase, drop punctuation, each space -> '-'."""
    text = heading.strip().lower()
    text = re.sub(r"[^\w\- ]", "", text, flags=re.UNICODE)
    return text.replace(" ", "-")


def test_litellm_file_line_citations_are_in_range() -> None:
    """Every `[file:line](../path)` citation in the table points at a real line.

    The 2026-12-22 re-anchor rewrote the evidence cells to markdown links:
    `[schema.py:290](../src/pcai_llm/db/schema.py)`, `[values.yaml:599-622](../helm/values.yaml)`.
    The check resolves the LINK TARGET (not the label name) and asserts the
    cited line range exists in it.
    """
    text = LITELLM.read_text()
    refs = re.findall(r"\[([A-Za-z0-9_./-]+\.(?:md|py|yaml)):(\d+)(?:-(\d+))?\]\(([^)]+)\)", text)
    assert refs, "no [file:line](path) citations found in LITELLM-COMPARISON.md"
    checked = 0
    for label, start, end, target in refs:
        target_path = target.split("#", 1)[0]
        path = (LITELLM.parent / target_path).resolve()
        assert path.is_file(), f"citation target missing: {target} (label {label})"
        # the label's basename must match the linked file's basename
        assert Path(label).name == path.name, f"citation label {label} != linked target {target}"
        lines = path.read_text().splitlines()
        lo = int(start)
        hi = int(end) if end else lo
        assert 1 <= lo <= hi <= len(lines), f"{target}:{start}-{end} out of range ({len(lines)} lines)"
        checked += 1
    assert checked >= 5, f"only {checked} file:line citations checked"


def test_litellm_section_anchor_links_resolve() -> None:
    text = LITELLM.read_text()
    anchors = re.findall(r"\(([A-Za-z0-9_./-]+\.md)#([a-z0-9-]+)\)", text)
    assert anchors, "no section anchor links found in LITELLM-COMPARISON.md"
    for target, anchor in anchors:
        path = (LITELLM.parent / target).resolve()
        assert path.is_file(), f"anchor target missing: {target}"
        slugs = {_github_slug(line.lstrip("#")) for line in path.read_text().splitlines() if line.startswith("#")}
        assert anchor in slugs, f"dead anchor link {target}#{anchor} (no heading slugs to it)"


def test_litellm_does_not_cite_the_old_drifted_line_ranges() -> None:
    # The pre-2026-12-22 rows cited these exact FEATURES.md ranges for the
    # ledger/ACL/relay/fallback rows; the content moved. Anchors are the stable
    # form now — a reintroduced bare range is drift waiting to happen again.
    text = LITELLM.read_text()
    for old in ("FEATURES.md:9-27", "FEATURES.md:551-565", "FEATURES.md:147-214", "FEATURES.md:975-1000"):
        assert old not in text, f"old drifted citation {old} reintroduced"


# ---------------------------------------------------------------------------
# scripts/stamp_docs.py
# ---------------------------------------------------------------------------


def test_stamp_docs_check_passes_on_the_current_tree() -> None:
    r = _run(str(STAMP), "--check")
    assert r.returncode == 0, f"stamp_docs --check failed:\n{r.stdout}\n{r.stderr}"


def _tmp_tree(tmp_path: Path, chart_version: str) -> Path:
    root = tmp_path / "repo"
    (root / "helm").mkdir(parents=True)
    (root / "documentation").mkdir()
    (root / "helm" / "Chart.yaml").write_text(
        f"apiVersion: v2\nname: pcai-llm-gateway\nversion: {chart_version}\nappVersion: \"v{chart_version}\"\n",
        encoding="utf-8",
    )
    for rel in DOC_STAMPS:
        shutil.copy2(ROOT / rel, root / rel)
    return root


def test_stamp_docs_stamps_a_bumped_tree_and_check_then_passes(tmp_path: Path) -> None:
    root = _tmp_tree(tmp_path, "9.9.9")
    r = _run(str(STAMP), "9.9.9", "--root", str(root))
    assert r.returncode == 0, f"stamp failed:\n{r.stdout}\n{r.stderr}"
    readme = (root / "README.md").read_text()
    assert "**9.9.9**" in readme
    assert "pcai-llm-gateway-9.9.9.tar.gz" in readme
    assert "pcai-llm-gateway-4.11.0.tar.gz" not in readme
    assert "**Current release:** 9.9.9" in (root / "documentation/ROADMAP.md").read_text()
    assert "this document matches chart 9.9.9." in (root / "documentation/DEPLOYMENT.md").read_text()
    assert "Verified against the 9.9.9 working tree (" in (root / "documentation/headers.md").read_text()
    assert "this repo is at 9.9.9" in (root / "documentation/LITELLM-COMPARISON.md").read_text()
    assert _run(str(STAMP), "--check", "--root", str(root)).returncode == 0
    again = _run(str(STAMP), "9.9.9", "--root", str(root))
    assert again.returncode == 0, again.stderr
    # mutating one doc makes --check fail
    hdr = root / "documentation/headers.md"
    hdr.write_text(hdr.read_text().replace("9.9.9", "1.2.3"))
    bad = _run(str(STAMP), "--check", "--root", str(root))
    assert bad.returncode == 1, f"--check should fail on an out-of-sync doc:\n{bad.stdout}\n{bad.stderr}"


def test_stamp_docs_missing_pattern_fails_loud_and_writes_nothing(tmp_path: Path) -> None:
    root = _tmp_tree(tmp_path, "4.11.0")
    broken = root / "documentation/ROADMAP.md"
    broken.write_text("# Roadmap\n\nNo release stamp here.\n")
    before = {rel: (root / rel).read_text() for rel in DOC_STAMPS}
    r = _run(str(STAMP), "9.9.9", "--root", str(root))
    assert r.returncode != 0, "a missing stamp pattern must fail the stamp"
    assert "ROADMAP.md" in (r.stdout + r.stderr)
    after = {rel: (root / rel).read_text() for rel in DOC_STAMPS}
    assert before == after, "validate-then-write: a failed stamp must not modify any file"


def test_stamp_docs_positional_version_must_match_chart_in_check_mode(tmp_path: Path) -> None:
    root = _tmp_tree(tmp_path, "4.11.0")
    r = _run(str(STAMP), "9.9.9", "--check", "--root", str(root))
    assert r.returncode != 0


# ---------------------------------------------------------------------------
# automation.sh
# ---------------------------------------------------------------------------


def test_automation_gate_and_stamp_order() -> None:
    text = AUTOMATION.read_text()
    assert "./bump_version.sh" in text
    order = [
        text.index("./bump_version.sh"),
        text.index("scripts/stamp_docs.py"),
        text.index("Gate 1/4"),
        text.index("Gate 2/4"),
        text.index("Gate 2b/4"),
        text.index("Gate 3/4"),
        text.index("Gate 4/4"),
        text.index("docker buildx build"),
        text.index("helm-p"),
    ]
    assert order == sorted(order), f"release step order regressed: {order}"


def test_automation_prefers_the_release_venv_and_honours_overrides() -> None:
    text = AUTOMATION.read_text()
    # release venv (3.14.10, the Dockerfile floor) is preferred over the dev venv
    assert text.index(".venv31410/bin/python") < text.index("elif [[ -x .venv/bin/python ]]")
    assert "RELEASE_PY" in text and "${PY:-}" in text
    # the old unconditional .venv override is gone
    assert '[[ -x .venv/bin/python ]] && PY=.venv/bin/python' not in text
    # the stamp call uses the resolved interpreter and the bump version
    assert '"${PY}" scripts/stamp_docs.py "${VERSION}"' in text


def test_automation_enforces_the_python_floor_before_stamping_and_gates() -> None:
    """CV wave-1 P2: preferring .venv31410 is NOT enforcement.

    The script must fail loud on an interpreter below the image floor (3.14.10)
    BEFORE it stamps or runs a gate: the old silent fallback ran the whole gate
    on .venv (3.14.6) while README/DEPLOYMENT claimed 3.14.10.
    """
    text = AUTOMATION.read_text()
    assert "sys.version_info" in text, "the release gate must assert the Python floor"
    floor_at = text.index("sys.version_info")
    # AFTER resolving the interpreter, BEFORE the first step that runs on it.
    assert text.index('echo "==> Release tooling interpreter') < floor_at
    assert floor_at < text.index("scripts/stamp_docs.py")
    assert floor_at < text.index("Gate 1/4")
    block = text[text.index('echo "==> Release tooling interpreter') : text.index("scripts/stamp_docs.py")]
    for needle in ("3.14.10", "docker/Dockerfile", "RELEASE_PY", "PY", "sys.version_info", "SystemExit"):
        assert needle in block, f"floor assertion must reference {needle!r}"
    assert '"${PY}" - <<' in text, "the floor check must run under the resolved interpreter"
    assert "<<'PY'" in text, "the floor check must use a quoted heredoc (no shell expansion)"


def _floor_heredoc() -> str:
    """The python body automation.sh feeds to the resolved interpreter."""
    m = re.search(r"\"\$\{PY\}\" - <<'PY'\n(.*?)\nPY\n", AUTOMATION.read_text(), re.DOTALL)
    assert m, "floor heredoc not found in automation.sh"
    return m.group(1)


def test_automation_floor_check_refuses_a_below_floor_interpreter() -> None:
    """CV wave-2 P3: the floor assertion is EXECUTED, not just grepped.

    This host's dev venv is Python 3.14.6 (below the 3.14.10 image floor) and
    .venv31410 is 3.14.10. Running the REAL heredoc under both proves the
    comparison has teeth: a regression that neuters it (e.g. a constant-false
    condition) makes the below-floor run exit 0 and fails HERE, where the
    textual assertions would stay green."""
    below = ROOT / ".venv" / "bin" / "python"
    above = ROOT / ".venv31410" / "bin" / "python"
    if not (below.exists() and above.exists()):
        pytest.skip("dev/release venvs not both present; cannot execute the floor check")
    body = _floor_heredoc()
    r_below = subprocess.run([str(below), "-"], input=body, capture_output=True, text=True, timeout=30)
    out = r_below.stdout + r_below.stderr
    assert r_below.returncode != 0, "a 3.14.6 interpreter below the 3.14.10 floor must be refused"
    for needle in ("3.14.10", "RELEASE_PY", "docker/Dockerfile"):
        assert needle in out, f"the floor error must name {needle!r}: {out}"
    r_above = subprocess.run([str(above), "-"], input=body, capture_output=True, text=True, timeout=30)
    assert r_above.returncode == 0, f"the release venv must pass the floor check: {r_above.stdout}{r_above.stderr}"
    assert "floor check OK" in r_above.stdout


def test_automation_interpreter_selection_in_fake_venv_dirs(tmp_path: Path) -> None:
    """CV wave-2 P3: EXECUTE the real PY-resolution snippet in fake venv dirs.

    Grepping the script let a broken RELEASE_PY assignment stay green; this
    runs the actual shell block for every branch (PY > RELEASE_PY > release
    venv > dev venv > python3) in a tmp dir with stub interpreters."""
    text = AUTOMATION.read_text()
    start = text.index('if [[ -z "${PY:-}" && -n "${RELEASE_PY:-}" ]]; then')
    end = text.index('echo "==> Release tooling interpreter')
    snippet = text[start:end]

    def run(name: str, *, dev: bool, rel: bool, env_extra: dict[str, str], expect: str) -> None:
        d = tmp_path / name
        d.mkdir(parents=True, exist_ok=True)
        for venv, present in ((".venv", dev), (".venv31410", rel)):
            if present:
                p = d / venv / "bin" / "python"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("#!/bin/bash\necho STUB\n")
                p.chmod(0o755)
        env = {k: v for k, v in os.environ.items() if k not in ("PY", "RELEASE_PY")}
        env.update(env_extra)
        script = "set -euo pipefail\n" + snippet + '\necho "SELECTED=$PY"\n'
        r = subprocess.run(["bash", "-c", script], cwd=str(d), env=env, capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, r.stderr
        selected = [ln.split("=", 1)[1] for ln in r.stdout.splitlines() if ln.startswith("SELECTED=")]
        assert selected == [expect], f"{name}: selected {selected}, expected {expect}"

    run("only-dev", dev=True, rel=False, env_extra={}, expect=".venv/bin/python")
    run("only-rel", dev=False, rel=True, env_extra={}, expect=".venv31410/bin/python")
    run("both-rel-wins", dev=True, rel=True, env_extra={}, expect=".venv31410/bin/python")
    run("neither-py3", dev=False, rel=False, env_extra={}, expect="python3")
    run("py-explicit", dev=True, rel=True, env_extra={"PY": "/explicit/py"}, expect="/explicit/py")
    run("release-py", dev=True, rel=True, env_extra={"RELEASE_PY": "/rel/py"}, expect="/rel/py")
    run("py-beats-release-py", dev=True, rel=True, env_extra={"PY": "/py", "RELEASE_PY": "/rel"}, expect="/py")


def test_automation_syntax_is_valid() -> None:
    r = subprocess.run(["bash", "-n", str(AUTOMATION)], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr


# ---------------------------------------------------------------------------
# docker/requirements.lock — runtime closure only
# ---------------------------------------------------------------------------

# tools that belong to the release-gate venv, never to the runtime image
DEV_TOOLS = {
    "pytest",
    "pytest-asyncio",
    "iniconfig",
    "ruff",
    "mypy",
    "mypy-extensions",
    "hatchling",
    "librt",
    "pluggy",
    "pathspec",
    "pygments",
    "ast-serialize",
    "esprima",
    "pillow",
}


def _lock() -> dict[str, str]:
    out: dict[str, str] = {}
    for line in LOCK.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r"([A-Za-z0-9_.-]+)==([^\s;]+)", line)
        assert m, f"unparseable requirements.lock line: {line!r}"
        out[_norm(m.group(1))] = m.group(2)
    return out


def test_lock_is_runtime_only() -> None:
    lock = _lock()
    leaked = sorted(set(lock) & DEV_TOOLS)
    assert not leaked, f"dev tools shipped in the runtime lock: {leaked}"
    text = LOCK.read_text()
    assert "RUNTIME-ONLY" in text, "lock header must document the runtime-only refresh contract"
    entries = "\n".join(line for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#"))
    assert "-e " not in entries and "file:" not in entries, "editable/local path in the runtime lock"


def _requirement_applies(req: str) -> bool:
    """True when ``req`` is part of the runtime closure on THIS interpreter.

    CV wave-1 P3: the old walk dropped EVERY requirement carrying a marker, so
    httpx2's Linux dependencies httpcore2 and truststore (``sys_platform !=
    'emscripten'``) were never checked against the lock. Evaluate markers
    against the running environment instead: extra-gated deps are optional by
    construction and never part of the runtime closure; platform/version
    markers apply exactly when they hold here (Linux/cpython-3.14).
    """
    if ";" not in req:
        return True
    marker = req.partition(";")[2].strip()
    if re.search(r"\bextra\b", marker):
        return False
    return bool(Marker(marker).evaluate({"extra": ""}))


def test_lock_covers_the_runtime_closure_of_direct_dependencies() -> None:
    lock = _lock()
    py = tomllib.loads((ROOT / "pyproject.toml").read_text())
    direct = [_norm(re.match(r"\s*([A-Za-z0-9_.-]+)", d).group(1)) for d in py["project"]["dependencies"]]
    seen: set[str] = set()
    stack = list(direct)
    while stack:
        name = stack.pop()
        if name in seen:
            continue
        seen.add(name)
        try:
            reqs = metadata.requires(name) or []
        except metadata.PackageNotFoundError:
            pytest.skip(f"{name} is not installed in this environment; cannot walk its runtime requires")
        for req in reqs:
            if not _requirement_applies(req):
                continue
            base = req.partition(";")[0]
            m = re.match(r"\s*([A-Za-z0-9_.-]+)", base)
            if m:
                stack.append(_norm(m.group(1)))
    # CV wave-1 P3: these ARE required on Linux by httpx2, so the walk must reach
    # them and the runtime lock must pin them.
    for required in ("httpcore2", "truststore"):
        assert required in seen, f"{required} is a runtime dependency of httpx2 on Linux but was not walked"
        assert required in lock, f"{required} is missing from docker/requirements.lock"
    missing = sorted(seen - lock.keys())
    assert not missing, f"runtime dependencies missing from docker/requirements.lock: {missing}"


def test_lock_satisfies_every_direct_dependency_floor() -> None:
    lock = _lock()
    py = tomllib.loads((ROOT / "pyproject.toml").read_text())

    def base(v: str) -> tuple[int, ...]:
        nums = re.findall(r"\d+", v)
        return tuple(int(x) for x in nums[:3]) + (0,) * max(0, 3 - len(nums[:3]))

    checked = 0
    for dep in py["project"]["dependencies"]:
        m = re.match(r"\s*([A-Za-z0-9_.-]+)\s*(?:\[[^\]]*\])?\s*(?:>=|==|~=)\s*([0-9][0-9A-Za-z.]*)", dep)
        if not m:
            continue
        name = _norm(m.group(1))
        floor = m.group(2)
        assert name in lock, f"direct runtime dependency {name} missing from lock"
        assert base(lock[name]) >= base(floor), f"{name}: lock {lock[name]} is below the pyproject floor {floor}"
        checked += 1
    assert checked == len(py["project"]["dependencies"]), f"only {checked} of {len(py['project']['dependencies'])} direct deps carried a verifiable floor"
