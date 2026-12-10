"""Configuration parsing — one place, documented, and fail-closed."""

from __future__ import annotations

import pytest

from filer_gate.auth import Authenticator
from filer_gate.config import AUTH_MODE_KEY, AUTH_MODE_OIDC, Settings, oidc_env_name


def test_upstream_url_is_required(monkeypatch):
    monkeypatch.delenv("UPSTREAM_URL", raising=False)
    with pytest.raises(ValueError, match="UPSTREAM_URL is required"):
        Settings.from_env()


def test_upstream_url_must_be_absolute_http(monkeypatch):
    monkeypatch.setenv("UPSTREAM_URL", "filer:8888")
    with pytest.raises(ValueError, match="absolute http"):
        Settings.from_env()


def test_from_env_reads_the_documented_knobs(monkeypatch):
    monkeypatch.setenv("UPSTREAM_URL", "http://seaweedfs-filer-client:8888/")
    monkeypatch.setenv("GATE_AUTH_MODE", "OIDC")
    monkeypatch.setenv("GATE_ADMIN_KEY_FILE", "/var/run/gate/admin-key")
    monkeypatch.setenv("GATE_BRANDING_ENABLED", "yes")
    monkeypatch.setenv("GATE_BRANDING_TITLE", "Example Cloud")
    monkeypatch.setenv("GATE_BRANDING_SUBTITLE", "Object storage")
    monkeypatch.setenv("GATE_BRANDING_LOGO_URL", "https://example.test/logo.svg")
    monkeypatch.setenv("GATE_BRANDING_ACCENT", "#123abc")
    monkeypatch.setenv("GATE_BRANDING_FOOTER", "Managed by Example")
    monkeypatch.setenv("GATE_BRANDING_INJECT_MAX_BYTES", "2048")
    monkeypatch.setenv("GATE_READY_TIMEOUT_SECONDS", "1.5")
    monkeypatch.setenv("GATE_OIDC_ADMIN_GROUPS", " sea , ops ,, sea ")
    monkeypatch.setenv("GATE_OIDC_GROUPS_CLAIM", "roles")

    settings = Settings.from_env()

    assert settings.upstream_url == "http://seaweedfs-filer-client:8888"
    assert settings.auth_mode == AUTH_MODE_OIDC
    assert settings.admin_key_file == "/var/run/gate/admin-key"
    assert settings.branding_enabled is True
    assert settings.branding_title == "Example Cloud"
    assert settings.branding_subtitle == "Object storage"
    assert settings.branding_logo_url == "https://example.test/logo.svg"
    assert settings.branding_accent == "#123abc"
    assert settings.branding_footer == "Managed by Example"
    assert settings.branding_inject_max_bytes == 2048
    assert settings.ready_timeout_seconds == 1.5
    assert settings.oidc_admin_groups == ("sea", "ops")
    assert settings.oidc_groups_claim == "roles"


def test_defaults_match_the_documented_contract(monkeypatch):
    monkeypatch.setenv("UPSTREAM_URL", "http://filer.test")
    settings = Settings.from_env()
    assert settings.auth_mode == AUTH_MODE_KEY
    assert settings.branding_enabled is False
    assert settings.branding_title == "HPE Private Cloud AI"
    assert settings.branding_subtitle == "SeaweedFS object storage"
    assert settings.branding_accent == "#01A982"
    assert settings.branding_inject_max_bytes == 1_048_576
    assert settings.oidc_groups_claim == "groups"
    assert settings.oidc_admin_groups == ()


def test_unknown_auth_mode_is_preserved_and_warns(monkeypatch):
    monkeypatch.setenv("UPSTREAM_URL", "http://filer.test")
    monkeypatch.setenv("GATE_AUTH_MODE", "passthrough")
    settings = Settings.from_env()
    assert settings.auth_mode == "passthrough"
    assert settings.auth_mode_known is False
    assert any("GATE_AUTH_MODE" in line for line in settings.warnings())


def test_key_mode_without_a_key_warns(monkeypatch):
    monkeypatch.setenv("UPSTREAM_URL", "http://filer.test")
    settings = Settings.from_env()
    assert any("refuse to serve" in line for line in settings.warnings())


def test_inline_admin_key_warns_about_secret_rotation(monkeypatch):
    monkeypatch.setenv("UPSTREAM_URL", "http://filer.test")
    monkeypatch.setenv("GATE_ADMIN_KEY", "inline-key")
    settings = Settings.from_env()
    assert any("GATE_ADMIN_KEY_FILE" in line for line in settings.warnings())


def test_invalid_accent_and_logo_are_dropped(monkeypatch):
    monkeypatch.setenv("UPSTREAM_URL", "http://filer.test")
    monkeypatch.setenv("GATE_BRANDING_ACCENT", "#01A982;}</style><script>alert(1)</script>")
    monkeypatch.setenv("GATE_BRANDING_LOGO_URL", "javascript:alert(1)")
    settings = Settings.from_env()
    assert settings.branding_accent == "#01A982"
    assert settings.branding_logo_url == ""


def test_garbage_sizes_fall_back_to_defaults(monkeypatch):
    monkeypatch.setenv("UPSTREAM_URL", "http://filer.test")
    monkeypatch.setenv("GATE_BRANDING_INJECT_MAX_BYTES", "not-a-number")
    monkeypatch.setenv("GATE_READY_TIMEOUT_SECONDS", "-5")
    settings = Settings.from_env()
    assert settings.branding_inject_max_bytes == 1_048_576
    assert settings.ready_timeout_seconds > 0


def test_gate_oidc_names_are_the_primary_source(monkeypatch):
    """The chart sets GATE_OIDC_*: both groups parse and an outsider is refused."""
    monkeypatch.delenv("PCAI_OIDC_ENV_PREFIX", raising=False)
    monkeypatch.setenv("UPSTREAM_URL", "http://filer.test")
    monkeypatch.setenv("GATE_OIDC_ADMIN_GROUPS", "seaweedfs-admins,platform-ops")
    monkeypatch.setenv("GATE_OIDC_GROUPS_CLAIM", "roles")
    monkeypatch.setenv("GATE_AUTH_MODE", "oidc")

    settings = Settings.from_env()

    assert settings.oidc_admin_groups == ("seaweedfs-admins", "platform-ops")
    assert settings.oidc_groups_claim == "roles"
    assert settings.oidc_admin_groups_env == "GATE_OIDC_ADMIN_GROUPS"

    authenticator = Authenticator(settings)
    assert authenticator.groups_allowed(["seaweedfs-admins"]) is True
    assert authenticator.groups_allowed(["platform-ops"]) is True
    assert authenticator.groups_allowed(["some-other-group"]) is False
    assert authenticator.groups_allowed([]) is False


def test_prefixed_oidc_names_work_as_the_fallback(monkeypatch):
    """An operator who sets only FILERGATE_OIDC_* must not be silently denied."""
    monkeypatch.setenv("UPSTREAM_URL", "http://filer.test")
    monkeypatch.setenv("PCAI_OIDC_ENV_PREFIX", "FILERGATE")
    monkeypatch.setenv("FILERGATE_OIDC_ADMIN_GROUPS", "seaweedfs-admins,platform-ops")
    monkeypatch.setenv("FILERGATE_OIDC_GROUPS_CLAIM", "roles")
    monkeypatch.delenv("GATE_OIDC_ADMIN_GROUPS", raising=False)
    monkeypatch.delenv("GATE_OIDC_GROUPS_CLAIM", raising=False)
    monkeypatch.setenv("GATE_AUTH_MODE", "oidc")

    settings = Settings.from_env()

    assert settings.oidc_admin_groups == ("seaweedfs-admins", "platform-ops")
    assert settings.oidc_groups_claim == "roles"
    assert oidc_env_name("OIDC_ADMIN_GROUPS") == "FILERGATE_OIDC_ADMIN_GROUPS"
    assert "GATE_OIDC_ADMIN_GROUPS" in settings.oidc_admin_groups_env
    assert "FILERGATE_OIDC_ADMIN_GROUPS" in settings.oidc_admin_groups_env

    authenticator = Authenticator(settings)
    assert authenticator.groups_allowed(["platform-ops"]) is True
    assert authenticator.groups_allowed(["some-other-group"]) is False


def test_gate_name_wins_when_both_forms_are_set(monkeypatch):
    monkeypatch.setenv("UPSTREAM_URL", "http://filer.test")
    monkeypatch.setenv("PCAI_OIDC_ENV_PREFIX", "FILERGATE")
    monkeypatch.setenv("GATE_OIDC_ADMIN_GROUPS", "primary-group")
    monkeypatch.setenv("GATE_OIDC_GROUPS_CLAIM", "roles")
    monkeypatch.setenv("FILERGATE_OIDC_ADMIN_GROUPS", "prefixed-group")
    monkeypatch.setenv("FILERGATE_OIDC_GROUPS_CLAIM", "prefixed_roles")

    settings = Settings.from_env()

    assert settings.oidc_admin_groups == ("primary-group",)
    assert settings.oidc_groups_claim == "roles"
    authenticator = Authenticator(settings)
    assert authenticator.groups_allowed(["primary-group"]) is True
    assert authenticator.groups_allowed(["prefixed-group"]) is False


def test_gate_names_still_work_without_a_prefix(monkeypatch):
    monkeypatch.delenv("PCAI_OIDC_ENV_PREFIX", raising=False)
    monkeypatch.setenv("UPSTREAM_URL", "http://filer.test")
    monkeypatch.setenv("GATE_OIDC_ADMIN_GROUPS", "a,b")
    monkeypatch.setenv("GATE_OIDC_GROUPS_CLAIM", "roles")
    settings = Settings.from_env()
    assert settings.oidc_admin_groups == ("a", "b")
    assert settings.oidc_groups_claim == "roles"
    assert settings.oidc_admin_groups_env == "GATE_OIDC_ADMIN_GROUPS"


def test_empty_gate_name_falls_through_to_the_prefixed_form(monkeypatch):
    monkeypatch.setenv("UPSTREAM_URL", "http://filer.test")
    monkeypatch.setenv("PCAI_OIDC_ENV_PREFIX", "FILERGATE")
    monkeypatch.setenv("GATE_OIDC_ADMIN_GROUPS", "  ")
    monkeypatch.setenv("FILERGATE_OIDC_ADMIN_GROUPS", "fallback-group")
    settings = Settings.from_env()
    assert settings.oidc_admin_groups == ("fallback-group",)


# ---------------------------------------------------------------------------
# the remediation knobs: OPTIONAL overrides, defaults = today's behaviour
# ---------------------------------------------------------------------------


def test_the_new_security_knobs_default_to_todays_behaviour(monkeypatch):
    monkeypatch.setenv("UPSTREAM_URL", "http://filer.test")
    monkeypatch.delenv("GATE_ALLOW_QUERY_KEY", raising=False)
    monkeypatch.delenv("GATE_LOGIN_MAX_ATTEMPTS", raising=False)
    monkeypatch.delenv("GATE_BREAK_GLASS_USERNAME", raising=False)
    monkeypatch.delenv("OIDC_AUDIENCE", raising=False)
    settings = Settings.from_env()
    assert settings.allow_query_key is True, "the legacy ?key= channel stays on by default"
    assert settings.login_max_attempts == 5
    assert settings.break_glass_username == "", "any Basic username by default"
    assert settings.oidc_audience == ""


def test_the_new_security_knobs_are_read_from_the_environment(monkeypatch):
    monkeypatch.setenv("UPSTREAM_URL", "http://filer.test")
    monkeypatch.setenv("GATE_ALLOW_QUERY_KEY", "0")
    monkeypatch.setenv("GATE_LOGIN_MAX_ATTEMPTS", "9")
    monkeypatch.setenv("GATE_BREAK_GLASS_USERNAME", "operator")
    monkeypatch.setenv("OIDC_AUDIENCE", "filer-gate")
    settings = Settings.from_env()
    assert settings.allow_query_key is False
    assert settings.login_max_attempts == 9
    assert settings.break_glass_username == "operator"
    assert settings.oidc_audience == "filer-gate"
    assert settings.oidc_audience_env.startswith("OIDC_AUDIENCE")
    assert "RAG_OIDC_AUDIENCE" in settings.oidc_audience_env, "the legacy alias is part of the label"


def test_the_attempt_threshold_is_clamped_to_at_least_one(monkeypatch):
    monkeypatch.setenv("UPSTREAM_URL", "http://filer.test")
    monkeypatch.setenv("GATE_LOGIN_MAX_ATTEMPTS", "0")
    assert Settings.from_env().login_max_attempts == 1
    monkeypatch.setenv("GATE_LOGIN_MAX_ATTEMPTS", "not-a-number")
    assert Settings.from_env().login_max_attempts == 5


def test_the_prefixed_audience_is_the_one_the_resolver_reads(monkeypatch):
    monkeypatch.setenv("UPSTREAM_URL", "http://filer.test")
    monkeypatch.setenv("PCAI_OIDC_ENV_PREFIX", "FILERGATE")
    monkeypatch.setenv("FILERGATE_OIDC_AUDIENCE", "seaweedfs-gate")
    settings = Settings.from_env()
    assert settings.oidc_audience == "seaweedfs-gate"
    assert settings.oidc_audience_env == "FILERGATE_OIDC_AUDIENCE"


def test_the_legacy_audience_alias_is_read_when_no_prefix_is_set(monkeypatch):
    """oidc_identity falls back to RAG_OIDC_AUDIENCE; the gate must agree."""
    monkeypatch.delenv("PCAI_OIDC_ENV_PREFIX", raising=False)
    monkeypatch.setenv("UPSTREAM_URL", "http://filer.test")
    monkeypatch.setenv("GATE_AUTH_MODE", "oidc")
    monkeypatch.delenv("OIDC_AUDIENCE", raising=False)
    monkeypatch.setenv("RAG_OIDC_AUDIENCE", "legacy-app")
    settings = Settings.from_env()
    assert settings.oidc_audience == "legacy-app"
    # ... so the gate serves instead of 503-refusing an audience the resolver HAS.
    assert Authenticator(settings).oidc_audience_missing is False


def test_the_canonical_audience_wins_over_the_legacy_alias(monkeypatch):
    monkeypatch.delenv("PCAI_OIDC_ENV_PREFIX", raising=False)
    monkeypatch.setenv("UPSTREAM_URL", "http://filer.test")
    monkeypatch.setenv("OIDC_AUDIENCE", "canonical-app")
    monkeypatch.setenv("RAG_OIDC_AUDIENCE", "legacy-app")
    assert Settings.from_env().oidc_audience == "canonical-app"


def test_a_fleet_prefix_disables_the_legacy_audience_fallback(monkeypatch):
    """Under PCAI_OIDC_ENV_PREFIX the resolver ignores RAG_* - the gate must too."""
    monkeypatch.setenv("UPSTREAM_URL", "http://filer.test")
    monkeypatch.setenv("PCAI_OIDC_ENV_PREFIX", "FILERGATE")
    monkeypatch.delenv("FILERGATE_OIDC_AUDIENCE", raising=False)
    monkeypatch.delenv("OIDC_AUDIENCE", raising=False)
    monkeypatch.setenv("RAG_OIDC_AUDIENCE", "legacy-app")
    settings = Settings.from_env()
    assert settings.oidc_audience == "", "the alias is inert once a prefix is configured"
    assert settings.oidc_audience_env == "FILERGATE_OIDC_AUDIENCE"


def test_oidc_mode_without_an_audience_warns_that_it_refuses_to_serve(monkeypatch):
    monkeypatch.setenv("UPSTREAM_URL", "http://filer.test")
    monkeypatch.setenv("GATE_AUTH_MODE", "oidc")
    settings = Settings.from_env()
    warnings = Authenticator(settings).warnings()
    assert any("OIDC_AUDIENCE" in line and "REFUSES TO SERVE" in line for line in warnings)
