"""2026-12-16 wave — CONFIG / HELM / DOCS tests (console read cache, off-peak history, 1 h promotion TTL).

The behaviour itself lives in the console-cache and off-peak history route/UI
suites. This file pins the slice the docs/config/helm zone owns:

1. SETTINGS DEFAULTS — the three knobs the wave adds or changes carry the
   documented values in code and parse from their `PCAI_LLM_*` env names:
   `console_cache_refresh_s == 300`, `offpeak_range_tool == "prom_query_range"`,
   `tool_promote_ttl_s == 3600.0`.
2. CHART WIRING — `helm template` renders the three envs with the chart
   defaults; `--set` overrides move them, including the two `0` kill-switches
   (`promoteTtlS=0` must render "0": the template uses `dig`, because Helm's
   `| default` treats 0 as empty and would silently substitute 3600) and a
   custom range tool.
3. VALUES PARITY — tracked `helm/values.yaml` carries
   `cache.console.refreshS: 300`, `relay.promoteTtlS: 3600` and
   `offpeak.rangeTool: prom_query_range`; the active G2 local values set
   `relay.promoteTtlS: 3600`.
4. DOCUMENTATION — FEATURES / API / DEPLOYMENT describe the cached levels,
   live refresh, the on-demand history endpoint and the new env names; the
   the CHANGELOG keeps the 2026-12-16 wave entry (pinned below the newer
   2026-12-17 playbook/freeze entries and the 2026-12-18 tool-pin entry).
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
HELM_CHART = REPO_ROOT / "helm"
VALUES_YAML = HELM_CHART / "values.yaml"
G2_YAML = HELM_CHART / "local" / "values.g2.yaml"

FEATURES_MD = REPO_ROOT / "documentation" / "FEATURES.md"
API_MD = REPO_ROOT / "documentation" / "API.md"
DEPLOYMENT_MD = REPO_ROOT / "documentation" / "DEPLOYMENT.md"
CHANGELOG_MD = REPO_ROOT / "documentation" / "CHANGELOG.md"

CHANGELOG_TOP = "## 2026-12-17 — playbook emission: reusable-procedure prompt + deterministic quality gate"
# The LATER same-day entry (frozen relay prompt prefix + relay TTFT/cache
# observability, 2026-12-17 evening) sits ABOVE the playbook wave entry; the
# changelog is newest-first and multiple same-day entries are normal (see the
# five 2026-12-04 entries).
CHANGELOG_TOP_FREEZE = (
    "## 2026-12-17 — frozen relay prompt prefix, relay TTFT/cache observability, already_present fix (G2)"
)
#: The 2026-12-16 wave is no longer the newest entry (the 2026-12-17 playbook
#: release landed on top of it) but its entry and content pins stay checked so
#: that wave's documentation cannot silently rot.
CHANGELOG_PREVIOUS = "## 2026-12-16 — console read cache, on-demand off-peak history, 1 h promotion TTL"
#: The 2026-12-18 tool-definition pin entry sits on top (admin-console re-approval +
#: cross-replica DB recheck); the two 2026-12-17 entries are directly below it.
CHANGELOG_TOP_PINS_20261218 = (
    "## 2026-12-18 — tool-definition pins: admin-console re-approval and cross-replica DB recheck (G2)"
)

helm_skip = pytest.mark.skipif(
    shutil.which("helm") is None,
    reason="helm binary not on PATH (chart-render tests need it)",
)
# helm/local/ is GITIGNORED (a local site document, not part of the chart), so
# the G2 assertion skips — rather than fails — where that file is absent.
g2_skip = pytest.mark.skipif(
    not G2_YAML.is_file(),
    reason="helm/local/values.g2.yaml is a gitignored local site file",
)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _md(path: Path) -> str:
    """Markdown with table-cell pipe escapes normalised (``\\|`` -> ``|``)."""
    return path.read_text().replace("\\|", "|")


def _norm(text: str) -> str:
    """Collapse hard-wrapped prose to single spaces for phrase assertions."""
    return re.sub(r"\s+", " ", text).strip()


def _row(text: str, prefix: str) -> str:
    """The first line starting with `prefix` (a markdown table row)."""
    for line in text.splitlines():
        if line.startswith(prefix):
            return line
    pytest.fail(f"row starting {prefix!r} not found")


def _render(*extra: str) -> str:
    """`helm template` the chart with optional extra args; assert rc=0."""
    cmd = ["helm", "template", "pcai-llm-gateway", str(HELM_CHART), *extra]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, f"helm template failed: {r.stderr}"
    return r.stdout


def _env(rendered: str) -> dict[str, str]:
    """Container env as {name: value}; valueFrom entries are skipped."""
    for doc in yaml.safe_load_all(rendered):
        if isinstance(doc, dict) and doc.get("kind") == "Deployment":
            env = doc["spec"]["template"]["spec"]["containers"][0]["env"]
            return {e["name"]: str(e["value"]) for e in env if "value" in e}
    pytest.fail("the render carries no Deployment")


def _settings(path: Path) -> dict:
    data = yaml.safe_load(path.read_text())
    assert isinstance(data, dict) and "settings" in data
    return data["settings"]


# ---------------------------------------------------------------------------
# 1. settings defaults (code)
# ---------------------------------------------------------------------------


class TestSettingsDefaults:
    def test_defaults(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in (
            "PCAI_LLM_CONSOLE_CACHE_REFRESH_S",
            "PCAI_LLM_OFFPEAK_RANGE_TOOL",
            "PCAI_LLM_TOOL_PROMOTE_TTL_S",
        ):
            monkeypatch.delenv(name, raising=False)
        from pcai_llm.config import Settings

        s = Settings()
        assert s.console_cache_refresh_s == 300
        assert s.offpeak_range_tool == "prom_query_range"
        assert s.tool_promote_ttl_s == 3600.0

    def test_env_overrides_parse(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The chart emits these exact names; the app must read them."""
        monkeypatch.setenv("PCAI_LLM_CONSOLE_CACHE_REFRESH_S", "0")
        monkeypatch.setenv("PCAI_LLM_OFFPEAK_RANGE_TOOL", "custom_range")
        monkeypatch.setenv("PCAI_LLM_TOOL_PROMOTE_TTL_S", "0")
        from pcai_llm.config import Settings

        s = Settings()
        assert s.console_cache_refresh_s == 0
        assert s.offpeak_range_tool == "custom_range"
        assert s.tool_promote_ttl_s == 0.0


# ---------------------------------------------------------------------------
# 2. chart rendering
# ---------------------------------------------------------------------------


@helm_skip
class TestChartRendering:
    def test_default_render_env(self) -> None:
        env = _env(_render())
        assert env["PCAI_LLM_TOOL_PROMOTE_TTL_S"] == "3600"
        assert env["PCAI_LLM_CONSOLE_CACHE_REFRESH_S"] == "300"
        assert env["PCAI_LLM_OFFPEAK_RANGE_TOOL"] == "prom_query_range"

    @pytest.mark.parametrize(
        ("env_name", "set_flag", "expected"),
        [
            ("PCAI_LLM_TOOL_PROMOTE_TTL_S", "settings.relay.promoteTtlS=0", "0"),
            ("PCAI_LLM_CONSOLE_CACHE_REFRESH_S", "settings.cache.console.refreshS=0", "0"),
            ("PCAI_LLM_OFFPEAK_RANGE_TOOL", "settings.offpeak.rangeTool=custom_range", "custom_range"),
        ],
    )
    def test_set_overrides_move_env(self, env_name: str, set_flag: str, expected: str) -> None:
        env = _env(_render("--set", set_flag))
        assert env[env_name] == expected, f"{env_name} did not follow --set {set_flag}"


# ---------------------------------------------------------------------------
# 3. values parity
# ---------------------------------------------------------------------------


class TestValuesParity:
    def test_tracked_chart_values(self) -> None:
        settings = _settings(VALUES_YAML)
        assert settings["cache"]["console"]["refreshS"] == 300
        assert settings["relay"]["promoteTtlS"] == 3600
        assert settings["offpeak"]["rangeTool"] == "prom_query_range"

    @g2_skip
    def test_g2_site_uses_one_hour_promotion_ttl(self) -> None:
        settings = _settings(G2_YAML)
        assert settings["relay"]["promoteTtlS"] == 3600


# ---------------------------------------------------------------------------
# 4. documentation
# ---------------------------------------------------------------------------


class TestFeaturesDocs:
    def test_console_read_cache_section(self) -> None:
        text = _md(FEATURES_MD)
        section = text.split("## Console read cache (Usage + Traces)", 1)
        assert len(section) == 2, "FEATURES.md is missing the console read cache section"
        body = _norm(section[1].split("\n## ", 1)[0])
        for token in (
            "level=24h|7d|max",
            "refresh=1",
            "console_cache",
            "PCAI_LLM_CONSOLE_CACHE_REFRESH_S",
            "settings.cache.console.refreshS",
            "300 s (5 minutes)",
            "Postgres",
            "cache = {enabled, level, hit, refreshed, cached_at, age_s, ttl_s}",
            "X-PCAI-Cache",
            "X-PCAI-Cache-Age-S",
            "X-PCAI-Cache-TTL-S",
            "X-PCAI-Cache-Level",
            "X-PCAI-Cache-At",
            "hit|miss|refresh|disabled|bypass",
            "What is not cached",
        ):
            assert token in body, f"FEATURES.md console cache section is missing {token!r}"

    def test_offpeak_history_documented(self) -> None:
        text = _md(FEATURES_MD)
        section = text.split("## Off-peak billing", 1)
        assert len(section) == 2, "FEATURES.md is missing the off-peak section"
        body = _norm(section[1].split("\n## ", 1)[0])
        for token in (
            "/admin/offpeak/history",
            "window=24h|7d",
            "step 5m",
            "step 1h",
            "prom_query_range",
            "PCAI_LLM_OFFPEAK_RANGE_TOOL",
            "settings.offpeak.rangeTool",
            "{query, start, end, step}",
            "no background polling",
            "no DB writes",
            "fraction_override",
            "points: [[ISO, float]",
        ):
            assert token in body, f"FEATURES.md off-peak section is missing {token!r}"

    def test_promote_ttl_is_one_hour(self) -> None:
        text = _norm(_md(FEATURES_MD))
        at = text.index("settings.relay.promoteTtlS")
        near = text[at : at + 240]
        assert "3600" in near, "FEATURES.md must state the 3600 s (1 hour) promotion TTL"
        assert "1 hour" in near, "FEATURES.md must spell out the 1 hour default"
        assert "per-request" in near, "FEATURES.md must state that 0 keeps per-request behaviour"
        assert "900" not in near, "the old 900 s default must not be described as current"


class TestApiDocs:
    CACHED_ROWS = (
        "| GET | `/admin/usage` |",
        "| GET | `/admin/usage/summary` |",
        "| GET | `/admin/usage/timeseries` |",
        "| GET | `/admin/traces` |",
        "| GET | `/team_leader/usage/summary` |",
        "| GET | `/team_leader/traces` |",
    )

    def test_cached_rows_document_levels_refresh_and_400(self) -> None:
        text = _md(API_MD)
        for prefix in self.CACHED_ROWS:
            row = _row(text, prefix)
            assert "level=24h|7d|max" in row, f"{prefix} must document level=24h|7d|max"
            assert "refresh=1" in row, f"{prefix} must document refresh=1"
            assert "400" in row, f"{prefix} must document the level+since/until 400"

    def test_array_endpoints_document_cache_headers(self) -> None:
        text = _md(API_MD)
        for prefix in ("| GET | `/admin/usage` |", "| GET | `/admin/traces` |"):
            row = _row(text, prefix)
            for header in (
                "X-PCAI-Cache`",
                "X-PCAI-Cache-Age-S",
                "X-PCAI-Cache-TTL-S",
                "X-PCAI-Cache-Level",
                "X-PCAI-Cache-At",
            ):
                assert header in row, f"{prefix} must document header {header!r}"
            assert "hit|miss|refresh|disabled|bypass" in row

    def test_summary_and_timeseries_document_cache_object(self) -> None:
        text = _md(API_MD)
        for prefix in (
            "| GET | `/admin/usage/summary` |",
            "| GET | `/admin/usage/timeseries` |",
            "| GET | `/team_leader/usage/summary` |",
        ):
            row = _row(text, prefix)
            assert "cache: {enabled, level, hit, refreshed, cached_at, age_s, ttl_s}" in row, (
                f"{prefix} must document the top-level cache object"
            )

    def test_team_leader_usage_stays_live(self) -> None:
        row = _row(_md(API_MD), "| GET | `/team_leader/usage` |")
        assert "always live" in row

    def test_offpeak_history_row(self) -> None:
        text = _md(API_MD)
        row = _row(text, "| GET | `/admin/offpeak/history` |")
        for token in (
            "window=24h|7d",
            "step 5m",
            "step 1h",
            "prom_query_range",
            "PCAI_LLM_OFFPEAK_RANGE_TOOL",
            "{query, start, end, step}",
            "400",
            "available:false",
            "points: [[ISO, float]",
            "fraction_override",
        ):
            assert token in row, f"/admin/offpeak/history row is missing {token!r}"
        offpeak_row = _row(text, "| GET | `/admin/offpeak` |")
        assert "prom_query_range" in offpeak_row, "the /admin/offpeak row should point at the rangeTool"


class TestDeploymentDocs:
    def test_env_table_names_new_knobs(self) -> None:
        text = _md(DEPLOYMENT_MD)
        row = _row(text, "| `PCAI_LLM_CONSOLE_CACHE_REFRESH_S` |")
        for token in ("settings.cache.console.refreshS", "300", "0` disables", "level=24h|7d|max", "refresh=1"):
            assert token in row, f"PCAI_LLM_CONSOLE_CACHE_REFRESH_S row is missing {token!r}"
        range_row = _row(text, "| `PCAI_LLM_OFFPEAK_RANGE_TOOL` |")
        for token in (
            "settings.offpeak.rangeTool",
            "prom_query_range",
            "/admin/offpeak/history",
            "{query, start, end, step}",
        ):
            assert token in range_row, f"PCAI_LLM_OFFPEAK_RANGE_TOOL row is missing {token!r}"

    def test_promote_ttl_row_is_one_hour(self) -> None:
        text = _md(DEPLOYMENT_MD)
        row = _row(text, "| `settings.relay.promoteTtlS` (`PCAI_LLM_TOOL_PROMOTE_TTL_S`) |")
        assert "`3600`" in row, "the promoteTtlS row must show the 3600 s default"
        assert "1 hour" in row
        assert "`0` = per-request" in row, "the row must keep the 0 = per-request kill-switch"
        assert "dig" in row, "the row must explain the 0-safe Helm rendering"

    def test_values_migration_new_keys_are_discoverable(self) -> None:
        text = _md(DEPLOYMENT_MD)
        assert "New keys with no flat predecessor" in _norm(text)
        section = _norm(text.split("New keys with no flat predecessor", 1)[1].split("## Postgres", 1)[0])
        for token in (
            "settings.cache.console.refreshS",
            "settings.offpeak.rangeTool",
            "settings.relay.promoteTtlS",
            "PCAI_LLM_CONSOLE_CACHE_REFRESH_S",
            "PCAI_LLM_OFFPEAK_RANGE_TOOL",
        ):
            assert token in section, f"the values-migration new-keys note is missing {token!r}"

    def test_settings_summary_line_enumerates_the_new_knobs(self) -> None:
        text = _norm(_md(DEPLOYMENT_MD))
        at = text.index("| `settings.*` |")
        # The chart-values row is one long table line; take a generous window
        # from the row start and assert both new knobs are enumerated in it.
        row = text[at : at + 8000]
        assert "console.refreshS" in row, "the settings.* summary row must mention cache.console.refreshS"
        assert "rangeTool" in row, "the settings.* summary row must mention offpeak.rangeTool"


class TestChangelog:
    def test_top_entries_are_the_2026_12_18_pin_entry_then_the_2026_12_17_waves(self) -> None:
        text = _md(CHANGELOG_MD)
        assert CHANGELOG_TOP_PINS_20261218 in text, "CHANGELOG.md is missing the 2026-12-18 tool-pin entry"
        assert CHANGELOG_TOP_FREEZE in text, "CHANGELOG.md is missing the later 2026-12-17 freeze entry"
        assert CHANGELOG_TOP in text, "CHANGELOG.md is missing the 2026-12-17 playbook-wave entry"
        headings = re.findall(r"^## .*$", text, re.MULTILINE)
        # Relative order, not fixed indices: other same-day entries legitimately land
        # between these (e.g. the 2026-12-18 diagram pass), and newest-first still
        # requires the pin entry above the freeze wave above the playbook wave.
        for needed in (CHANGELOG_TOP_PINS_20261218, CHANGELOG_TOP_FREEZE, CHANGELOG_TOP):
            assert needed in headings, f"heading missing from CHANGELOG: {needed!r}"
        assert (
            headings.index(CHANGELOG_TOP_PINS_20261218)
            < headings.index(CHANGELOG_TOP_FREEZE)
            < headings.index(CHANGELOG_TOP)
        ), f"newest-first order broken: {headings[:6]!r}"
        pins = _norm(text.split(CHANGELOG_TOP_PINS_20261218, 1)[1].split("\n## ", 1)[0])
        for token in (
            "/admin/tool-pins",
            "tool_pin.clear",
            "REFRESH_MIN_INTERVAL_S = 2.0",
            "FIRST_SEEN",
        ):
            assert token in pins, f"the 2026-12-18 pin CHANGELOG entry is missing {token!r}"
        top = _norm(text.split(CHANGELOG_TOP_FREEZE, 1)[1].split("\n## ", 1)[0])
        for token in (
            "prefix_freezes",
            "prefixFreeze",
            "gateway_relay_ttft_seconds",
            "gateway_relay_cache_reuse_ratio",
            "already_present",
            "_content_bound_token",
        ):
            assert token in top, f"the freeze CHANGELOG entry is missing {token!r}"
        playbook = _norm(text.split(CHANGELOG_TOP, 1)[1].split("\n## ", 1)[0])
        for token in (
            "playbook_quality_errors",
            "dsh-2026-12-17",
            "PLAYBOOK_KEYS",
            "inherited evidence",
        ):
            assert token in playbook, f"the 2026-12-17 playbook CHANGELOG entry is missing {token!r}"

    def test_2026_12_16_wave_entry_is_retained_below_it(self) -> None:
        """The previous wave's entry stays below the newer 2026-12-18 / 2026-12-17 entries (never deleted)."""
        text = _md(CHANGELOG_MD)
        assert CHANGELOG_PREVIOUS in text, "CHANGELOG.md is missing the 2026-12-16 wave entry"
        headings = re.findall(r"^## .*$", text, re.MULTILINE)
        assert CHANGELOG_PREVIOUS in headings, "the 2026-12-16 entry heading is missing"
        assert headings.index(CHANGELOG_PREVIOUS) > headings.index(CHANGELOG_TOP), (
            f"the 2026-12-16 entry must stay below the newer 2026-12-17/18 entries; got headings {headings[:6]!r}"
        )
        entry = _norm(text.split(CHANGELOG_PREVIOUS, 1)[1].split("\n## ", 1)[0])
        for token in (
            "level=24h|7d|max",
            "refresh=1",
            "/admin/offpeak/history",
            "3600",
            "X-PCAI-Cache",
            "test_feature_20261216_config.py",
        ):
            assert token in entry, f"the 2026-12-16 CHANGELOG entry is missing {token!r}"

    def test_old_900s_mentions_are_left_as_history(self) -> None:
        """Do not rewrite old entries — the 2026-12-01 promotion entry keeps its 900 s text."""
        text = CHANGELOG_MD.read_text()
        older = text.split(CHANGELOG_PREVIOUS, 1)[1].split("\n## ", 1)[1]
        assert "promoteTtlS" in older


class TestDocsCollectiveClaims:
    """The wave's headline terms are documented across the three docs."""

    @pytest.mark.parametrize("token", ("level=24h|7d|max", "refresh=1", "/admin/offpeak/history"))
    def test_every_doc_names_the_shared_terms(self, token: str) -> None:
        for path in (FEATURES_MD, API_MD, DEPLOYMENT_MD):
            assert token in _md(path), f"{path.name} must mention {token!r}"

    @pytest.mark.parametrize("token", ("PCAI_LLM_CONSOLE_CACHE_REFRESH_S", "PCAI_LLM_OFFPEAK_RANGE_TOOL"))
    def test_env_names_documented(self, token: str) -> None:
        for path in (FEATURES_MD, API_MD, DEPLOYMENT_MD):
            assert token in _md(path), f"{path.name} must mention {token!r}"

    def test_promote_ttl_3600_documented_in_features_and_deployment(self) -> None:
        for path in (FEATURES_MD, DEPLOYMENT_MD):
            text = _norm(_md(path))
            at = text.index("promoteTtlS") if "promoteTtlS" in text else text.index("promote_ttl")
            assert "3600" in text[at : at + 500], f"{path.name} must tie promoteTtlS to 3600"
