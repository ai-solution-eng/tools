"""Configuration from environment variables (prefix KEYWATCH_)."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any, Literal, Self
from zoneinfo import ZoneInfo

from pydantic import SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .evaluate import parse_list, parse_thresholds

_NS_FILE = Path("/var/run/secrets/kubernetes.io/serviceaccount/namespace")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="KEYWATCH_", extra="ignore")

    # --- Where AIE lives -------------------------------------------------------------------
    # DOMAIN gives https://mlis.<d>, https://home.<d>, https://api.<d>; each can be overridden.
    domain: str = ""  # e.g. aie-d1.dmo.ctc.int.hpe.com
    mlis_url: str = ""
    home_url: str = ""
    api_url: str = ""
    ca_bundle: str = ""  # PEM file to trust (private CA); empty = system CAs
    insecure_skip_verify: bool = False  # last resort; disables TLS verification

    # --- Whose identity is used ------------------------------------------------------------
    # The token of this AIE user (an admin, to see every user's keys) is read from the Secret
    # `access-token` in `project-user-<aie_user>` on every run. Or, outside a cluster, from a file.
    aie_user: str = ""
    token_secret_namespace: str = ""  # default: project-user-<aie_user>
    token_secret_name: str = "access-token"  # noqa: S105  (a Secret's name, not a secret)
    token_file: str = ""

    # --- What to watch ---------------------------------------------------------------------
    thresholds_days: str = "5,3,1,0"  # notify at these days-left values; 0 = expired
    projects: str = ""  # comma-separated globs on the AIE project name; empty = all
    models: str = ""  # comma-separated globs on the deployment name; empty = all
    expired_grace_hours: int = 24  # keys expired longer ago are ignored
    timezone: str = "UTC"
    ui_url: str = ""  # optional link in the email

    # --- Who gets told ---------------------------------------------------------------------
    fallback_to: str = ""  # used when a project has no owner, or the owner has no email
    redirect_to: str = ""  # TESTING: send every mail here instead of to the owners

    # --- Status page (`aie-keywatch serve`; no login in front of it, so totals only by default)
    status_detail: bool = False  # also store and show per-key rows (model, project, days left)
    status_stale_hours: int = 36  # the page warns when the last check is older than this
    web_port: int = 8080

    # --- State ("already notified") --------------------------------------------------------
    state_backend: Literal["configmap", "file"] = "configmap"
    state_file: str = "/data/state.json"
    state_namespace: str = ""  # default: the pod's own namespace
    state_configmap: str = "aie-keywatch-state"

    # --- Microsoft Teams (Workflows webhook; the URL is a secret) --------------------------
    teams_webhook_url: SecretStr | None = None
    teams_mode: Literal["channel", "direct"] = "channel"

    # --- SMTP (optional) -------------------------------------------------------------------
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_security: Literal["starttls", "ssl", "none"] = "starttls"
    smtp_username: str = ""
    smtp_password: SecretStr | None = None
    smtp_from: str = ""
    http_timeout_seconds: float = 20.0

    @field_validator("smtp_password", "teams_webhook_url", mode="before")
    @classmethod
    def _empty_is_none(cls, v: Any) -> Any:
        return None if isinstance(v, str) and not v.strip() else v

    @field_validator("thresholds_days")
    @classmethod
    def _thresholds(cls, v: str) -> str:
        if not parse_thresholds(v):
            raise ValueError("at least one threshold is required")
        return v

    @field_validator("timezone")
    @classmethod
    def _tz(cls, v: str) -> str:
        ZoneInfo(v)  # raises for an unknown zone
        return v

    @model_validator(mode="after")
    def _urls(self) -> Self:
        if not self.domain and not (self.mlis_url and self.home_url and self.api_url):
            raise ValueError("domain (or mlis_url, home_url and api_url) is required")
        return self

    # ---- derived ----
    def _base(self, explicit: str, prefix: str) -> str:
        return (explicit or f"https://{prefix}.{self.domain}").rstrip("/")

    @property
    def mlis_base(self) -> str:
        return self._base(self.mlis_url, "mlis")

    @property
    def home_base(self) -> str:
        return self._base(self.home_url, "home")

    @property
    def api_base(self) -> str:
        return self._base(self.api_url, "api")

    @property
    def token_namespace(self) -> str:
        return self.token_secret_namespace or f"project-user-{self.aie_user}"

    @property
    def thresholds(self) -> list[int]:
        return parse_thresholds(self.thresholds_days)

    @property
    def project_filter(self) -> list[str]:
        return parse_list(self.projects)

    @property
    def model_filter(self) -> list[str]:
        return parse_list(self.models)

    @property
    def grace(self) -> timedelta:
        return timedelta(hours=self.expired_grace_hours)

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @property
    def tls_verify(self) -> bool | str:
        if self.insecure_skip_verify:
            return False
        return self.ca_bundle or True

    @property
    def effective_state_namespace(self) -> str:
        if self.state_namespace:
            return self.state_namespace
        try:
            return _NS_FILE.read_text().strip() or "default"
        except OSError:
            return "default"
