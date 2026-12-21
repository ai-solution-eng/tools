"""Playbook emission QUALITY gate (2026-12-17).

The structural gate (core.playbook.emission_eligible) decides whether a SESSION
qualifies; validate_playbook decides whether an OBJECT matches the shape
contract. Neither asks whether the object is a reusable, portable procedure
worth a place in a team-shared store: a two-step "check the logs / done" note
with the signature "fix a bug" validates cleanly. This file pins the
deterministic floor added on the WRITE path (the shared store is the reason it
exists):

* playbook_quality_errors rules and their boundaries - 3 concrete steps, a
  specific reusable signature, a substantive precondition, at least one named
  failure mode, portable text (no date / session / first-person in the
  signature or preconditions, no personal home path anywhere) and no
  credential-shaped value;
* validation and PLAYBOOK_KEYS are UNCHANGED - a weak object still parses; it
  is the emission path that omits it, and the summary is still written with
  the Playbook section stripped;
* the prompt guidance and the version bump (PROMPT_VERSION_BUMP ==
  distiller.PROMPT_VERSION == dsh-2026-12-17).

No database, no network: the emission path is driven through the real overlay
with a stub MCP call, exactly as tests/test_playbook_evidence.py does.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest

from pcai_llm.core import distiller, memory_write, playbook

# A strong fixture: specific reusable signature, 3 concrete steps (>=16 chars
# each), an observable precondition, a named failure mode. It passes BOTH the
# shape contract and the quality gate.
GOOD: dict[str, Any] = {
    "task_signature": "recover a Kubernetes pod stuck in Terminating on a stuck finalizer",
    "applies_when": ["a pod is Terminating with a finalizer that will not clear"],
    "steps": [
        "inspect the pod finalizers and deletionTimestamp",
        "clear the blocking finalizer off the stuck pod",
        "verify the pod is recreated and reaches Running",
    ],
    "failure_modes": ["forcing deletion before the finalizer clears"],
    "outcome": "success",
}


def _with(**overrides: Any) -> dict[str, Any]:
    """GOOD with fields replaced (a deep-enough copy for these list fields)."""
    obj = dict(GOOD)
    obj.update(overrides)
    return obj


def _errors(obj: Any) -> list[str]:
    return playbook.playbook_quality_errors(obj)


# ---------------------------------------------------------------------------
# contract boundary: the gate adds a floor, it does not change validation
# ---------------------------------------------------------------------------


def test_the_clean_fixture_passes_both_contract_and_gate() -> None:
    assert playbook.validate_playbook(GOOD) == []
    assert _errors(GOOD) == []


def test_quality_floors_stay_inside_the_shape_bounds() -> None:
    """The gate is stricter than validation, never contradictory: a playbook
    that meets the quality floor must also be within validate_playbook's shape
    bounds (so a kept playbook can never be one the contract would reject)."""
    assert playbook.SIGNATURE_MIN_CHARS <= playbook.QUALITY_MIN_SIGNATURE_CHARS <= playbook.SIGNATURE_MAX_CHARS
    assert playbook.QUALITY_MIN_STEPS <= playbook.STEPS_MAX
    assert playbook.QUALITY_MIN_SUBSTANTIVE_STEPS <= playbook.STEPS_MAX
    assert playbook.QUALITY_MIN_PRECONDITIONS <= playbook.APPLIES_WHEN_MAX
    assert playbook.QUALITY_MIN_FAILURE_MODES <= playbook.FAILURE_MODES_MAX
    assert 0 < playbook.QUALITY_MIN_STEP_CHARS
    assert 0 < playbook.QUALITY_MIN_SIGNATURE_WORDS
    assert 0 < playbook.QUALITY_MIN_SPECIFIC_TOKENS
    assert 0 < playbook.QUALITY_MIN_PRECONDITION_CHARS
    assert 0 < playbook.QUALITY_MIN_FAILURE_MODE_CHARS


def test_a_weak_playbook_still_validates_and_parses_but_fails_the_gate() -> None:
    """Validation/PLAYBOOK_KEYS are unchanged: stored weak records must keep
    parsing for recall. The write path is where the floor applies."""
    weak = _with(task_signature="fix a bug", steps=["check it", "done"])
    assert playbook.validate_playbook(weak) == []
    section = playbook.format_playbook_section(weak)
    assert playbook.parse_playbook("intro\n\n" + section + "\n") == weak
    assert _errors(weak), "the gate must reject the shape-valid weak object"
    assert playbook.PLAYBOOK_KEYS == (
        "task_signature",
        "applies_when",
        "steps",
        "failure_modes",
        "outcome",
    )


# ---------------------------------------------------------------------------
# steps: >= 3, at least 3 substantive (>= 16 chars, non-placeholder)
# ---------------------------------------------------------------------------


def test_two_steps_are_not_a_procedure() -> None:
    errors = _errors(_with(steps=GOOD["steps"][:2]))
    assert any("steps: 2 < 3 required" in e for e in errors)
    assert any("2 substantive < 3 required" in e for e in errors)


def test_three_concrete_steps_pass_including_the_16_char_floor() -> None:
    steps = ["check finalizers", "delete the stuck pod", "verify reschedule done"]
    assert len(steps[0]) == 16
    assert _errors(_with(steps=steps)) == []


def test_a_short_step_does_not_count_as_substantive() -> None:
    steps = ["check finalizer", "delete the stuck pod", "verify reschedule done"]
    assert len(steps[0]) == 15
    errors = _errors(_with(steps=steps))
    assert any("2 substantive < 3 required" in e for e in errors)
    assert not any("steps: 3 < 3" in e for e in errors)


def test_placeholder_steps_do_not_count_as_substantive() -> None:
    for filler in ("TODO", "TBD", "n/a", "...", "step 1", "<placeholder>", "same as above"):
        steps = [
            "inspect the pod finalizers and deletionTimestamp",
            filler,
            "verify the pod is recreated and reaches Running",
        ]
        errors = _errors(_with(steps=steps))
        assert any("2 substantive < 3 required" in e for e in errors), filler


def test_a_short_filler_is_tolerated_when_three_steps_are_concrete() -> None:
    """The floor counts SUBSTANTIVE steps, so one short note does not sink an
    otherwise concrete three-step procedure."""
    steps = GOOD["steps"] + ["verify"]
    assert _errors(_with(steps=steps)) == []


# ---------------------------------------------------------------------------
# task_signature: specific, reusable, portable
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "signature",
    [
        "fix a bug",
        "Fix the login bug",
        "Deploy the app",
        "Debug the failing test",
        "Update the docs",
        "Run the test suite",
        "Debug an issue with the gateway",
        "Recover a stuck pod",
    ],
)
def test_generic_or_thin_signatures_are_rejected(signature: str) -> None:
    errors = _errors(_with(task_signature=signature))
    assert any(e.startswith("task_signature:") for e in errors), signature


@pytest.mark.parametrize(
    "signature",
    [
        "Fix login redirect loop in OAuth callback",
        "Deploy a Helm chart to the EzAppConfig cluster",
        "Fix the CI pipeline for the frontend build",
        "Rotate a vault secret and restart its consumers",
        "Investigate why the Kubernetes pod keeps restarting",
    ],
)
def test_specific_reusable_signatures_pass(signature: str) -> None:
    assert _errors(_with(task_signature=signature)) == []


def test_signature_char_and_word_boundaries() -> None:
    """At least 24 chars AND 5 words AND 2 domain tokens. The 24-char/5-word
    fixture passes; each floor is exercised independently."""
    ok = "helm cache pod stuck fin"
    assert len(ok) == 24 and len(ok.split()) == 5
    assert _errors(_with(task_signature=ok)) == []

    too_short = "helm cache po stuck fin"
    assert len(too_short) == 23
    errors = _errors(_with(task_signature=too_short))
    assert any("23 chars < 24 required" in e for e in errors)
    assert not any("words <" in e for e in errors)

    too_few_words = "helm cache pods stuckfinal"
    assert len(too_few_words) >= 24 and len(too_few_words.split()) == 4
    errors = _errors(_with(task_signature=too_few_words))
    assert any("4 words < 5 required" in e for e in errors)
    assert not any("chars <" in e for e in errors)


@pytest.mark.parametrize(
    "signature",
    [
        "Recover my stuck Kubernetes pod in Terminating state",
        "Recover a Kubernetes pod stuck in Terminating during this session",
        "Recover a Kubernetes pod stuck in Terminating after the 2026-12-17 change",
        "Recover a Kubernetes pod stuck in Terminating on a /home/andrew/ checkout",
        "Recover a Kubernetes pod stuck in Terminating so I can finish today",
    ],
)
def test_personal_and_session_specific_signatures_are_rejected(signature: str) -> None:
    errors = _errors(_with(task_signature=signature))
    assert any(e.startswith("task_signature:") for e in errors), signature


def test_deliberate_non_matches_stay_accepted() -> None:
    """The marker rules are narrow on purpose: 'US' (country), 'Mine' (verb)
    and a 'me/...' directory are not first-person references."""
    assert _errors(_with(task_signature="Deploy a gateway service in the US region with TLS")) == []
    assert _errors(_with(task_signature="Mine a PDF text dump for capability facts from a local file")) == []
    assert _errors(_with(applies_when=["log entries live in me/quarter.html homes"])) == []


# ---------------------------------------------------------------------------
# applies_when / failure_modes: observable preconditions, named traps
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("placeholder", [["always"], ["any"], ["when needed"], ["pod down"], ["   "]])
def test_placeholder_or_too_short_preconditions_are_rejected(placeholder: list[str]) -> None:
    errors = _errors(_with(applies_when=placeholder))
    assert any("applies_when: 0 substantive" in e for e in errors), placeholder


def test_precondition_12_char_boundary_and_one_good_entry_is_enough() -> None:
    assert len("pod is stuck") == 12
    assert _errors(_with(applies_when=["pod is stuck"])) == []
    errors = _errors(_with(applies_when=["pod stuck"]))
    assert any("applies_when: 0 substantive" in e for e in errors)
    assert _errors(_with(applies_when=["when needed", "kubectl admin access to the cluster"])) == []


@pytest.mark.parametrize(
    "entry",
    [
        "a checkout exists at /home/andrew/Code/HPE/ModelManager",
        "the operator hit this today with kubectl",
        "my cluster has the CRD installed",
        "the object was created on 2026-12-17",
    ],
)
def test_personal_or_session_preconditions_are_rejected(entry: str) -> None:
    errors = _errors(_with(applies_when=[entry]))
    assert any(e.startswith("applies_when:") for e in errors), entry


def test_a_shared_playbook_needs_at_least_one_named_failure_mode() -> None:
    errors = _errors(_with(failure_modes=[]))
    assert any("failure_modes: 0 substantive" in e for e in errors)
    for placeholder in (["TODO"], ["TBD"], ["n/a"], ["short"]):
        errors = _errors(_with(failure_modes=placeholder))
        assert any("failure_modes: 0 substantive" in e for e in errors), placeholder


def test_failure_mode_8_char_boundary() -> None:
    assert len("bad RBAC") == 8
    assert _errors(_with(failure_modes=["bad RBAC"])) == []
    errors = _errors(_with(failure_modes=["bad RBX"]))
    assert any("failure_modes: 0 substantive" in e for e in errors)


# ---------------------------------------------------------------------------
# portability: no personal home path anywhere; "~/" stays allowed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("task_signature", "Recover a Kubernetes pod under /home/andrew/Code/HPE/work"),
        ("applies_when", ["a checkout exists at /home/andrew/Code/HPE/ModelManager"]),
        ("steps", ["edit /home/andrew/.dsh/AGENTS.md managed blocks", GOOD["steps"][1], GOOD["steps"][2]]),
        ("failure_modes", ["left a stale copy in /home/andrew/.dsh/profiles"]),
    ],
)
def test_a_personal_home_path_is_rejected_in_every_field(field: str, value: Any) -> None:
    errors = _errors(_with(**{field: value}))
    assert any("personal home path" in e for e in errors), (field, value)


@pytest.mark.parametrize("path", ["/Users/andrew/Code/repo", r"C:\Users\andrew\repo"])
def test_macos_and_windows_personal_home_paths_are_rejected(path: str) -> None:
    steps = ["edit " + path + " managed block", GOOD["steps"][1], GOOD["steps"][2]]
    errors = _errors(_with(steps=steps))
    assert any("personal home path" in e for e in errors), path


def test_portable_tilde_paths_are_allowed() -> None:
    steps = ["edit ~/.dsh/AGENTS.md managed block", GOOD["steps"][1], GOOD["steps"][2]]
    assert _errors(_with(steps=steps)) == []


def test_personal_path_boundary_does_not_flag_a_relative_users_segment() -> None:
    """2026-12-18: '/Users/<name>/' is case-insensitive, so without a boundary
    'ctx/users/tasks/fingerprint' read as a personal home path (live seed record
    2f0283d5). A path boundary before the leading slash fixes it; real absolute
    home paths still fail and '~/' stays portable."""
    relative = "write the fingerprint under ctx/users/tasks/fingerprint"
    steps = [relative, GOOD["steps"][1], GOOD["steps"][2]]
    assert _errors(_with(steps=steps)) == []
    assert playbook._PERSONAL_PATH_RE.search(relative) is None
    for real in ("/home/andrew/Code", "/Users/alice/x", "C:\\Users\\alice\\x"):
        assert playbook._PERSONAL_PATH_RE.search("edit " + real + " now") is not None, real
    assert playbook._PERSONAL_PATH_RE.search("edit ~/.config/x now") is None


# ---------------------------------------------------------------------------
# secrets: credential-shaped values never enter a shared playbook
# ---------------------------------------------------------------------------

# Built at runtime so no contiguous credential-shaped literal lives in the
# source tree (scripts/secret_scan.py scans it too).
_FAKE_SECRETS: list[tuple[str, str]] = [
    ("PEM private key", "-----BEGIN RSA " + "PRIVATE KEY-----"),
    ("AWS access key", "AKIA" + "ABCDEFGHIJKLMNOP"),
    ("GitHub token", "ghp_" + "a" * 24),
    ("provider key", "sk-" + "a" * 24),
    ("JWT", "eyJ" + "a" * 12 + "." + "b" * 12 + "." + "c" * 12),
    ("Bearer token", "Bearer " + "a" * 20),
    ("credential assignment", "token=" + "abcdef1234567890"),
]


@pytest.mark.parametrize(("label", "secret"), _FAKE_SECRETS)
def test_credential_shaped_values_are_rejected_without_echoing_the_value(label: str, secret: str) -> None:
    steps = ["export the value " + secret, GOOD["steps"][1], GOOD["steps"][2]]
    errors = _errors(_with(steps=steps))
    assert any("credential-like material (" + label + ")" in e for e in errors), errors
    # the gate's reasons are logged by the emission path: they must never
    # repeat the matched secret
    assert not any(secret in e for e in errors)


def test_password_assignment_is_rejected() -> None:
    errors = _errors(_with(failure_modes=["logged in with password: " + "hunter2" * 3]))
    assert any("credential-like material (credential assignment)" in e for e in errors)


def test_ordinary_git_ssh_targets_and_short_words_are_not_secrets() -> None:
    """Emails are deliberately not matched ('git@github.com:org/repo.git' is a
    normal clone target), and a short 'token: expired' phrase is not a key."""
    steps = ["git clone git@github.com:org/repo.git checkout", GOOD["steps"][1], GOOD["steps"][2]]
    assert _errors(_with(steps=steps)) == []
    assert _errors(_with(failure_modes=["the token: expired before the call"])) == []


def test_quality_gate_never_raises_on_garbage() -> None:
    for garbage in (None, 3, "playbook", [1, 2], {"task_signature": "x"}):
        errors = playbook.playbook_quality_errors(garbage)  # type: ignore[arg-type]
        assert isinstance(errors, list) and errors


def test_quality_gate_reasons_are_deterministic() -> None:
    weak = _with(task_signature="fix a bug", steps=["check it"], failure_modes=[], applies_when=["always"])
    assert _errors(weak) == _errors(weak)
    assert all(isinstance(e, str) and e for e in _errors(weak))


# ---------------------------------------------------------------------------
# prompt guidance + version bump
# ---------------------------------------------------------------------------


def test_prompt_version_bump_is_consistent_across_playbook_and_distiller() -> None:
    assert playbook.PROMPT_VERSION_BUMP == "dsh-2026-12-17"
    assert distiller.PROMPT_VERSION == playbook.PROMPT_VERSION_BUMP
    assert distiller.DISTILL_SYSTEM_PROMPT.endswith(playbook.PLAYBOOK_PROMPT)


def test_prompt_guides_a_shared_store_quality_bar() -> None:
    prompt = " ".join(playbook.PLAYBOOK_PROMPT.split())
    # the reusable-procedure guidance the quality gate enforces
    assert "at least 5 words / 24 chars" in prompt
    assert "at least two domain-bearing words" in prompt
    assert "No names, first-person pronouns, dates, session references, or personal home paths" in prompt
    assert "Each entry >= 12 chars" in prompt
    assert "3-15 ordered, imperative, executable actions" in prompt
    assert "Each step >= 16 chars" in prompt
    assert "1-8 named traps" in prompt
    assert "At least one is required" in prompt
    assert "ONE-OFF" in prompt and "reusable" in prompt
    assert "Never include credentials, tokens, API keys, passwords" in prompt
    # existing contract phrasing the overlay tests also pin
    assert "4 tool calls" in prompt
    assert "budget_exceeded" in prompt
    assert "## How to proceed" in prompt
    assert "NEVER from your self-assessment" in prompt


# ---------------------------------------------------------------------------
# the emission path: weak playbooks are omitted, summaries are still written
# ---------------------------------------------------------------------------


def _call(name: str, args: str, cid: str) -> dict[str, Any]:
    entry: dict[str, Any] = {"function": {"name": name, "arguments": args}}
    return {"role": "assistant", "content": "", "tool_calls": [{**entry, "id": cid}]}


def _result(text: str, cid: str) -> dict[str, Any]:
    return {"role": "tool", "content": text, "tool_call_id": cid}


def _clean_trace(n: int = 4) -> list[dict[str, Any]]:
    """n distinct tool calls with clean results (the structural gate passes)."""
    msgs: list[dict[str, Any]] = []
    for i in range(n):
        msgs.append(_call("tool_" + str(i), '{"arg": ' + str(i) + "}", "c" + str(i)))
        msgs.append(_result("ok " + str(i), "c" + str(i)))
    return msgs


def _doc(obj: dict[str, Any]) -> str:
    body = (
        "[MEMORY INDEX | project: general | type: session-summary | topics: t]\n"
        "\n"
        "## What we did\nwork\n\n## Key decisions\n1. d\n\n## Gotchas\n- g\n\n## How to proceed\n- next\n"
    )
    return body + "\n" + playbook.format_playbook_section(obj) + "\n"


class _Mcp:
    """Stub add_memory MCP call: records every argument dict it is handed."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, args: dict[str, Any]) -> tuple[bool, str]:
        self.calls.append(args)
        return True, "ok"

    def of_kind(self, kind: str) -> list[dict[str, Any]]:
        return [call for call in self.calls if str(call.get("metadata", {}).get("kind") or "") == kind]


def _write(obj: dict[str, Any], **kwargs: Any) -> tuple[bool, str, _Mcp]:
    mcp = _Mcp()
    doc = _doc(obj)
    ok, detail = asyncio.run(memory_write.write_memory(None, mcp, doc, session_id="conv-42", **kwargs))
    return ok, detail, mcp


def test_a_weak_playbook_is_omitted_but_the_stripped_summary_is_written() -> None:
    weak = _with(task_signature="fix a bug", steps=["check logs", "restart it"])
    ok, detail, mcp = _write(weak)
    assert ok is True and detail == "ok"
    assert mcp.of_kind("playbook") == []
    (summary,) = mcp.of_kind("project-summary")
    assert "## Playbook" not in summary["text"]
    assert "## How to proceed" in summary["text"]
    assert summary["text"] == playbook.strip_playbook_section(_doc(weak))


def test_quality_gate_rejects_even_when_the_session_is_structurally_eligible() -> None:
    """The two gates are independent: a clean 4-call session still cannot emit
    a generic 2-step playbook."""
    weak = _with(task_signature="debug the issue", steps=["look at logs", "try again"])
    ok, _detail, mcp = _write(weak, trace_messages=_clean_trace(4))
    assert ok is True
    assert mcp.of_kind("playbook") == []
    assert len(mcp.calls) == 1
    assert "## Playbook" not in mcp.calls[0]["text"]


def test_quality_gate_does_not_change_a_good_playbook_write() -> None:
    ok, detail, mcp = _write(GOOD, trace_messages=_clean_trace(4), request_id="distill-abc")
    assert ok is True and detail == "ok"
    assert len(mcp.calls) == 2
    (written,) = mcp.of_kind("playbook")
    metadata = written["metadata"]
    assert metadata["task_signature"] == GOOD["task_signature"]
    assert metadata["steps"] == GOOD["steps"]
    assert metadata["outcome"] == "success"
    assert metadata["outcome_source"] == "inferred"
    assert metadata["evidence_ref"] == "request:distill-abc"
    assert metadata["prompt_version"] == "dsh-2026-12-17"
    assert playbook.parse_playbook(written["text"]) == GOOD
    (summary,) = mcp.of_kind("project-summary")
    assert summary["metadata"]["prompt_version"] == "dsh-2026-12-17"
    assert "## Playbook" not in summary["text"]


# ---------------------------------------------------------------------------
# project provenance from the [MEMORY INDEX] header (2026-12-18)
# ---------------------------------------------------------------------------


def test_project_from_memory_index_reads_the_summary_header() -> None:
    """The project slug is copied from the summary's first-line header; the
    field may sit anywhere between the pipes; case is normalised."""
    assert (
        playbook.project_from_memory_index(
            "[MEMORY INDEX | project: multimodalrag | type: session-summary | topics: t]\n\n## What we did\n"
        )
        == "multimodalrag"
    )
    assert (
        playbook.project_from_memory_index(
            "[MEMORY INDEX | type: session-summary | project: pcai-llm-gateway | topics: x]"
        )
        == "pcai-llm-gateway"
    )
    # uppercase is lowered; a leading blank line before the header is tolerated
    assert (
        playbook.project_from_memory_index(
            "\n  [MEMORY INDEX | project: PCai-LLM-Gateway | type: session-summary]"
        )
        == "pcai-llm-gateway"
    )


def test_project_from_memory_index_rejects_missing_or_malformed_headers() -> None:
    # no header at all / header not on the first non-blank line
    assert playbook.project_from_memory_index("## What we did\n[MEMORY INDEX | project: general]") == ""
    assert playbook.project_from_memory_index("# Session History - x\n[MEMORY INDEX | project: general]") == ""
    assert playbook.project_from_memory_index("") == ""
    assert playbook.project_from_memory_index(None) == ""  # type: ignore[arg-type]
    # no project field, empty slug, invalid characters
    assert playbook.project_from_memory_index("[MEMORY INDEX | type: session-summary]") == ""
    assert playbook.project_from_memory_index("[MEMORY INDEX | project:  | type: session-summary]") == ""
    assert playbook.project_from_memory_index("[MEMORY INDEX | project: my_project | type: session-summary]") == ""
    assert (
        playbook.project_from_memory_index("[MEMORY INDEX | project: /home/andrew | type: session-summary]") == ""
    )
    # bounded at 64 chars: an over-long slug is truncated, never echoed whole
    slug = "a" * 70
    assert (
        playbook.project_from_memory_index("[MEMORY INDEX | project: " + slug + " | type: session-summary]")
        == "a" * 64
    )


def test_good_playbook_write_carries_the_summary_project_slug() -> None:
    ok, detail, mcp = _write(GOOD, trace_messages=_clean_trace(4), request_id="distill-abc")
    assert ok is True and detail == "ok"
    (written,) = mcp.of_kind("playbook")
    # _doc's summary header says "project: general"
    assert written["metadata"]["project"] == "general"
    # the summary metadata is unchanged: project lives on the playbook write
    (summary,) = mcp.of_kind("project-summary")
    assert "project" not in summary["metadata"]


def test_a_playbook_without_a_project_header_is_written_without_project() -> None:
    """Project is optional provenance: an absent header never blocks the write."""
    mcp = _Mcp()
    doc = (
        "## What we did\nwork\n\n## Key decisions\n1. d\n\n## Gotchas\n- g\n\n## How to proceed\n- next\n"
        + "\n"
        + playbook.format_playbook_section(GOOD)
        + "\n"
    )
    ok, detail = asyncio.run(
        memory_write.write_memory(None, mcp, doc, session_id="conv-42", trace_messages=_clean_trace(4))
    )
    assert ok is True and detail == "ok"
    (written,) = mcp.of_kind("playbook")
    assert "project" not in written["metadata"]


def test_omission_is_not_a_write_failure() -> None:
    """The summary write's verdict and (ok, detail) are untouched by a quality
    omission - a weak playbook is simply not emitted."""
    verdicts: list[str] = []
    weak = _with(steps=["check it", "done"])
    ok, detail, mcp = _write(weak, verdict_out=verdicts)
    assert ok is True and detail == "ok"
    assert verdicts == [memory_write.VERDICT_WRITTEN]
    assert len(mcp.calls) == 1


def test_the_omission_is_logged_without_echoing_a_secret(caplog: pytest.LogCaptureFixture) -> None:
    """Operators can see WHY nothing was written; the reason never repeats a
    matched credential."""
    secret = "sk-" + "a" * 24
    weak = _with(
        task_signature="fix a bug",
        steps=["export " + secret, GOOD["steps"][1], GOOD["steps"][2]],
    )
    with caplog.at_level(logging.INFO, logger=memory_write.__name__):
        ok, _detail, mcp = _write(weak)
    assert ok is True and mcp.of_kind("playbook") == []
    assert "playbook quality gate: omitted weak playbook" in caplog.text
    assert secret not in caplog.text
    assert "credential-like material" in caplog.text
