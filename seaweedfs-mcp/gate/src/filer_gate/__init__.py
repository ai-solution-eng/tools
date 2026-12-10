"""filer-gate — the authenticated reverse proxy in front of the SeaweedFS filer.

The package vendors the fleet's audited OIDC modules
(:mod:`filer_gate.oidc_identity` — RS256/JWKS access-token verification, and
:mod:`filer_gate.oidc_sso` — the browser authorization-code flow with PKCE).
Their canonical copy lives in ``pcai_utils`` and the consumers are hardlinked
to it, so a change belongs UPSTREAM first (promote, then relink) — this tree is
a delivery copy, not the source of truth. The 2026-12 security wave (AEGIS scan
scan_640031827a9e) hardened both modules here; until that work is promoted the
local bytes differ from ``pcai_utils`` and the hardlink is detached. Everything
else in the package is gate-specific.

Layers:

* :mod:`filer_gate.config`          — every environment variable, read in one place.
* :mod:`filer_gate.identity_policy` — the shared group -> bucket/prefix policy
  (a byte-identical copy of the MCP server's module; no third-party imports).
* :mod:`filer_gate.auth`            — admin key (file-backed) + OIDC group
  enforcement, and policy-based admission when the policy is configured.
* :mod:`filer_gate.access`          — per-request path scoping: which bucket or
  prefix an authenticated caller may reach (pure functions, no I/O).
* :mod:`filer_gate.branding`        — the injected HPE top bar, including the
  "Signed in as <identity>" label of a policy deployment.
* :mod:`filer_gate.app`             — app factory, auth + access middleware,
  streaming proxy.
"""

__version__ = "0.1.0"

__all__ = ["__version__"]
