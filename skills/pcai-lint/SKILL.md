---
name: pcai-lint
description: Use when running ruff or mypy on PCAI code, formatting Python in this fleet's repos, or when asked to identify lint/type issues or make code format-clean. Also covers adding lint or typecheck suppressions. Grounded in the shared pcai_utils formatter.sh + ruff.toml + mypy.ini. NOT for propagating shared changes across repos (see shared-file-propagation) or release verification (release-verify).
---

# pcai-lint — ruff + mypy, the PCAI fleet way

## THE FACT (read twice)

Every PCAI repo lints through ONE shared script, `formatter.sh`, hardlinked fleet-wide (canonical copy:
`<your pcai_utils checkout>/formatter.sh`). Per target it runs, in order:

1. `ruff format <target>`
2. `ruff check --fix <target>`
3. `mypy --config-file <repo-root>/mypy.ini <target>`

Any failed step fails the whole run; success prints `FORMATTER: all clean`. SKIP lines are skips, NOT
failures ("no ruff.toml found" / "mypy.ini not found next to ruff.toml" / "no Python files").

Config is canonical in `<your pcai_utils checkout>/` (`ruff.toml`, `mypy.ini`) and hardlinked into every repo
root — one inode, every repo. The script locates the repo root by walking up from its own location to the
first directory containing `ruff.toml`.

## Run it

| You want | Do this |
|---|---|
| Full repo pass (default) | `<your pcai_utils checkout>/formatter.sh <repo-root>` — any explicit arg = repo-wide run (all `src/*` packages + `tests/`), regardless of which copy you invoke |
| One package + its tests | run the copy at `<repo>/src/<pkg>/formatter.sh` (no arg) |
| tests/ only | run `<repo>/tests/formatter.sh` (no arg) |
| pcai_utils itself | `cd <your pcai_utils checkout> && ./formatter.sh` (no `src/` tree → lints the flat root files + `tests/`) |
| Identify issues WITHOUT touching files | `ruff check --no-cache <target>` · `ruff format --check --no-cache <target>` · `mypy --config-file <repo-root>/mypy.ini --cache-dir=<writable-dir> <target>` |

- **`formatter.sh` MUTATES** (format + autofix). "Identify issues" = the read-only row; "make it clean" = the run rows.
- **Sandboxed/agent runs MUST bypass the tool caches** (verified 2026-10-06): under the DSH file sandbox
  your repo tree is read-only, and both tools crash writing their caches there — ruff dies with
  `Failed to create temporary file ... .ruff_cache` (exit 2), mypy 2.3.0 with an INTERNAL ERROR (exit 2).
  Add `--no-cache` to every ruff call and `--cache-dir=$DSH_HOME/<tmp>` to every mypy call. Both
  workarounds verified clean on pcai_utils; a bare invocation that exits 2 is usually this, not a code finding.
- `ruff check --fix` applies only safe autofixes; whatever remains is reported and needs hand-editing. mypy is
  always report-only — it never rewrites code.
- ruff auto-discovers the root `ruff.toml` by walking up from the target. **mypy does not walk up** — it reads
  `mypy.ini` from the CWD only. Outside formatter.sh, always pass `--config-file <repo-root>/mypy.ini`.
- There is no lint pre-commit hook (the hook does secret scanning only) — run formatter.sh yourself before commit.
- **mypy.ini's header says "ADVISORY, NOT A GATE" — but PCAI_LLM's `automation.sh` overrides that.** Its
  release gate runs `ruff check src/ tests/ scripts/`, `mypy --config-file mypy.ini
  --disable-error-code=annotation-unchecked src/`, `pytest`, then `scripts/check_agent_eval.py` before
  building the image. The `annotation-unchecked` note is suppressed at that invocation, not in `mypy.ini` —
  do not propagate the suppression to the shared config. A mypy error there blocks a release.

## The suppression rules (single-homed config)

- ruff: line-length 120, target py312, `output-format = "full"`, `extend-select = ["E402"]`; ignores
  `BLE001 B008 ASYNC230 SIM115 B023 DTZ005 DTZ006 S110 S112 PLW1510` — each is a deliberate code-wide
  pattern with its reason commented in the file. `extend-exclude`: `build`, `**/src/sqlhandler/mcp_fleet_common`.
  Per-file: `src/*/helper_scripts/*` ignores E402 (scripts that set sys.path before project imports).
- mypy: checks under `python_version = 3.14` while ruff formats for py312 — the interpreter typechecks ahead
  of the format floor; do not "fix" the mismatch. `ignore_missing_imports = True`; recursive discovery excludes
  build/.venv/node_modules/mcp_fleet_common trees, but explicitly listed files are still checked.
- Silence ONE spot in code with `# noqa: <CODE>` — the established pattern for intentional late imports is
  `# noqa: E402` (E402 is not on by default; it was added to keep the coverage flake8 provided).
- Silence a pattern code-wide ONLY by editing the canonical config in pcai_utils. Adding per-repo ignores is
  fleet drift by definition.
- **Never edit `ruff.toml`/`mypy.ini` in a consumer repo** — same inode everywhere; the edit lands in every
  repo instantly. Edit in place in pcai_utils (**truncate-and-write**; the DSH edit/write tools and any
  temp-file-and-rename detach inodes and break every hardlink), then run the drift gate:
  `cd <your pcai_utils checkout> && ./fleet_drift_check.sh`. A config change is a shared-file propagation event
  (see `shared-file-propagation`).

## Gotchas

- **FLY002 on literal joins** (verified 2026-12-17, ruff 0.16.3 with the shared config): `".".join(["a", "b"])`
  and any static join is flagged `FLY002` — `", ".join(names)` on a variable is not. Use the single string
  literal. That is also what the secret scanner wants: an assembled JWT via `".".join(...)` still trips the
  scanner regex — write the literal or add `# secret-scan:allow` (`shared-file-propagation`).
- **RUF100 / EXE001 on scripts**: a `# noqa: <CODE>` naming a rule not enabled in the shared config (e.g.
  `BLE001`, which is in the ignore list) is reported as RUF100 unused-noqa — remove it. EXE001 (shebang present,
  file not executable) can be pre-existing; do not chmod files to silence it unless they should be executable.
- formatter.sh must live inside the repo it lints (it walks up for `ruff.toml`); a stray copy elsewhere
  SKIPs harmlessly instead of linting with defaults.
- `formatter.sh` missing from `<repo>/src/<pkg>/` or `<repo>/tests/` after git operations = broken hardlinks.
  Repair with `link_utils.sh <repo>` — never git state operations to fix it (guard-uncommitted-work, shared-file-propagation).
- `.mypy_cache` / `.ruff_cache` at repo roots are normal tool caches; they must never enter a delivery tree.
- Output is interleaved per target (`== <target> ==` sections): a mypy failure after two clean ruff steps
  still fails the run — read every section before declaring victory.
- After fixing reported issues by hand, re-run formatter.sh on the same target: hand edits can introduce
  formatting drift the first pass did not cover.
