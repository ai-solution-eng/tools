# AEGIS scan triage — `scan_9f4545c5f621` (2026-12-10)

External scan (**AEGIS**, joint mode: static archive + live URL probe), completed 2026-12-10 13:50Z.
Target: archive `arc_acf0dd18150a5516` + `http://pcai-llm-gateway-service.pcai-llm.svc.cluster.local`.
**21 findings** — 0 critical, 20 high, 1 medium, risk 78.8/100. By engine: opengrep 12, llm_code 5,
secret 3, trivy 1. Raw bundle: `.scratch/scan_9f4545c5f621/bundle/` (local only — `.scratch/` is in
both `.gitignore` and `.dockerignore`).

**Disposition: 3 code fixes + 1 dependency bump applied; 17 no-change.** Every no-change item has a
reason below — nothing was dismissed without one.

## Read a finding against the right tree first

The scanner archived the whole *working tree*, not the two delivery artifacts. The first triage question
is therefore "does this file ship anywhere?":

| Scope | What is in it | Delivered as |
| --- | --- | --- |
| **Image** | `src/` (plus `pyproject.toml`, `README.md`, `docker/requirements.lock` as build inputs) | `docker/Dockerfile` COPYs nothing else — no `scripts/`, no `tests/`, no `documentation/` |
| **GitHub variant** | the mirrored tree `pcai-solutions/tools/pcai-llm-gateway/` (same inodes as this repo) | everything except the `hardlink_config.json` ignore list: `hardlinker.py`, `automation.sh`, `hardlink_config.json`, `helm*/local`, `.scratch`, `documentation/history` |
| **Local only** | `hardlinker.py`, `automation.sh`, `helm/local/`, `documentation/history/`, `.scratch/`, `scratch_workspace/` | neither artifact |

`helm/local/` is gitignored on purpose (live site secrets); `documentation/history/` holds superseded
configs that are never activated. A finding there is only actionable if it is also in shipped code.

## Finding-by-finding

### Fixed in this change

| # | Finding | Location | Fix |
| --- | --- | --- | --- |
| 2 | JWT signature verification disabled (SAST-010) | `src/pcai_llm/core/identity.py:479` | The azp fallback no longer peeks at unverified claims. It re-decodes once with the audience check unpinned — signature/issuer/exp still enforced under the pinned JWKS key — and then enforces `azp` on those verified claims. One decode fewer, and no unverified decode exists anywhere in the token path. |
| 1 | Command execution through a shell (SAST-004) | `hardlinker.py:162` | `os.system(f'bash "{scanner}" "{dest}"')` → `subprocess.run(["bash", scanner, dest])`, matching the `--files` sibling gate already in the file. No shell parses the paths; stdio is still inherited, so scanner output streams as before. Fleet-shared inode (`pcai_utils` is the canonical copy): fixed once, live in every linked repo at once. |
| 4 | Unsafe YAML deserialisation (SAST-006) | `apply-direct-foreign-tools.py:61` | `yaml.load(..., Loader=<permissive SafeLoader>)` → `yaml.compose(text, Loader=yaml.SafeLoader)`. The check only ever needed "does this parse"; `compose` builds the node graph and runs **no constructor at all**, so a crafted tag cannot build a Python object. Verified identical verdicts on the real `cordis.patch.yml`, valid, `!!js`-tagged, mis-indented, broken-flow and multi-document samples. |
| 16 | CVE-2026-126360, `opentelemetry-api` 1.45.1 (trivy, medium) | `uv.lock`, `docker/requirements.lock` | Bumped to 1.45.2 (the fixed release) in both locks. Transitive dependency of `fastapi`/`mcp`; the vulnerable API (`TraceContextTextMapPropagator.extract`) is never called here — this gateway hand-rolls traceparent parsing in `core/tracing.py` — but the pin is now on the fixed release. |

Verification: `4999 passed` (full suite), `tests/test_identity_phaseb.py` 56/56 including the four azp
tests, `mypy` clean on `identity.py`, and the rewritten secret-scan gate exercised with passing and
failing scanner stubs (including paths with spaces). `ruff check` on `apply-direct-foreign-tools.py`
reports two findings that pre-date this work and are unrelated to it (`EXE001` shebang-present-but-not-
executable, `RUF100` unused `noqa` for the globally-ignored `BLE001`); the edit removed a third (the
now-obsolete `S506` suppression). The file is a root-level local utility, outside the `formatter.sh`
scope the release gate lints.

### No change — false positive

All eight "hardcoded credential" (SAST-015) hits are *names*, not secrets. The rule matches a
secret-ish identifier with a string default:

| # | Location | What it actually is |
| --- | --- | --- |
| 12 | `src/pcai_llm/config.py:1235` | `token_shadow_key_name` — the default *name* given to a provisioned key |
| 14 | `src/pcai_llm/core/identity.py:104` | `VIA_TOKEN_SHADOW = "token-shadow"` — a `bound_via` vocabulary value |
| 10 | `src/pcai_llm/api/auth.py:62` | `API_KEY_HEADER = "x-api-key"` — an HTTP header name |
| 11 | `src/pcai_llm/api/routes_identity.py:82` | a 503 refusal *message* string |
| 13 | `src/pcai_llm/core/enroll_memory.py:97` | `MEMORY_HEADER_PASSWORD = "X-Dataset-Password"` — a header name |
| 9 | `scripts/tool_approval_admin.py:101` | a SQL statement (parameterised, `$1`) |
| 7, 8 | `documentation/history/relay-visibility/gateway/{orig,work}/config.py:{419,432}` | the same `token_shadow_key_name` default, in archived snapshots that are neither built nor mirrored |

Others:

| # | Finding | Location | Why it is not a defect |
| --- | --- | --- | --- |
| 5 | Connection string with embedded password (SECRET-009) | `scripts/partition_ledger.py:393` | The user and password come from `PCAI_LLM_DB_USER`/`PCAI_LLM_DB_PASSWORD`; nothing is committed. (Optional follow-up, unrelated to security: percent-encode those two halves with `urllib.parse.quote` so a password containing `@ / : #` cannot re-split the DSN.) |
| 6 | Connection string with embedded password | `tests/test_trace_payloads.py:96` | A redaction *test fixture* — the assertion is that the DSN is scrubbed. |
| 17 | Dynamic code execution (LLM-002) | `tests/test_admin_ui_inspector.py:522` | JavaScript `RegExp.exec()` inside an HTML/JS fixture string, executed by `node` in a test. No Python `eval`/`exec`. |
| 18 | Hardcoded credential (LLM-010) | `tests/test_admin_ui.py:1436` | JS fixture value `sk-fresh` asserting the endpoint editor's merge behaviour. |
| 19-21 | Hardcoded credential (LLM-010) | `tests/test_trace_payloads.py:690,725,726` | Fixtures assembled at runtime by a `_fake()` helper to test redaction; no literal secret exists in the file. |

The five `llm_code` findings are the scanner's low-confidence heuristic tier (`confidence: low` in the
report) — all five are test code or fixtures.

### No change — out of both delivery artifacts

| # | Finding | Location | Why |
| --- | --- | --- | --- |
| 3 | TLS verification disabled (SAST-014) | `scratch_workspace/relay-loop/repro.py:27` | A one-off probe of an internal hosted-trial endpoint (`*.hst.rdlabs.hpecorp.net`), `verify=False` for the internal CA. Gitignored, untracked in the mirror repo, not in the image. If this script is kept as a tool, point `httpx` at the internal CA bundle (`verify=<ca.pem>`) instead. |
| 15 | Hardcoded credential (SECRET-010) | `helm/local/secrets.alaris.yaml:46` | This is the live site-values Secret (Postgres password in `stringData`). `helm/local/` is gitignored by design, excluded from `.dockerignore` and from the mirror, so it never travels through either artifact — the scan only saw it because the archive was the whole working tree, and it recorded the value **masked** (`ef9a…037b (len=48)`). No source change is possible or wanted here; it stays a local file by design. |

## Release action (needs network, cannot be done from the agent sandbox)

The lock edit was made offline from the PyPI JSON metadata for 1.45.2 — the exact sha256, size and
upload time of both the sdist and the wheel, whose file URLs are themselves derived from the
`blake2b_256` digests PyPI returned in the same record, so the entry is internally consistent. It was
not produced by `uv`, and a wrong hash fails loudly (uv refuses the download) rather than silently. The
host has no outbound egress, so the venv could not be refreshed here:

```bash
# confirm the hand-edited lock, then refresh the venv the release lock is frozen from
uv lock --check                                  # or: uv lock --upgrade-package opentelemetry-api
.venv/bin/pip install -U 'opentelemetry-api==1.45.2'
```

Why it matters: `docker/requirements.lock` is documented as regenerated at release time from the venv
that passed the tests. Until the venv is refreshed, a regeneration would put 1.45.1 back. The image
itself gets 1.45.2 on the next build with the lock as committed.

## For the next scan

Findings 5-15 and 17-21 are pattern matches and will recur. This file is the disposition record: point
the next triage here rather than re-deriving it. If a suppression is ever wanted, put it on the scanner
side (rule tuning for "credential-shaped identifier whose value is a name") rather than weakening the
redaction tests or renaming header constants.
