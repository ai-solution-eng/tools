"""Security-hardening regression tests (AEGIS scan_d4e013ee9c09).

Two fixes have no natural home in an existing module test, so they are pinned
here:

* ``memory_model.configs._https_fetch_json`` -- the unverified-TLS last resort
  must NEVER carry credentials (the HF token used to ride it), and
  ``MB_TLS_STRICT=1`` must remove the rung entirely.
* ``docker/Dockerfile`` -- the image must drop root (``USER 1000:1000``) after
  it creates/chowns ``/data``, so a later edit cannot silently restore the
  root posture the scanner flagged (dockerfile.security.missing-user).
"""

from __future__ import annotations

import email.message
import re
import ssl
import sys
import urllib.request
from pathlib import Path
from typing import Self

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from model_benchmarker.memory_model import configs as C  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# HF metadata trust ladder: credentials only on verified TLS
# ---------------------------------------------------------------------------


class _Resp:
    """Minimal urlopen() response: JSON body, empty headers."""

    def __init__(self, payload: bytes) -> None:
        self._payload = payload
        self.headers = email.message.Message()

    def read(self) -> bytes:
        return self._payload

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


def _is_unverified(ctx: object) -> bool:
    """True when the SSL context is the CERT_NONE one from the last rung."""
    return ctx is not None and getattr(ctx, "verify_mode", None) == ssl.CERT_NONE


def test_unverified_rung_never_carries_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HF_TOKEN", "hf_secret_value")
    seen: dict[str, dict[str, str]] = {}

    def fake_urlopen(req, timeout=None, context=None):
        if _is_unverified(context):
            seen["headers"] = dict(req.header_items())
            return _Resp(b'{"ok": true}')
        raise ssl.SSLError("certificate verify failed")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    data, source, err = C._https_fetch_json("https://huggingface.co/x/y/resolve/main/config.json")
    assert err == ""
    assert data == {"ok": True}
    assert source.endswith("(unverified TLS)")
    assert "Authorization" not in seen["headers"], "the HF token rode an unverified TLS connection"
    assert seen["headers"]["User-agent"] == "model-benchmarker/0.4"


def test_verified_rung_still_carries_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HF_TOKEN", "hf_secret_value")
    seen: dict[str, dict[str, str]] = {}

    def fake_urlopen(req, timeout=None, context=None):
        assert not _is_unverified(context), "a verified rung failed, so the unverified one was reached"
        seen["headers"] = dict(req.header_items())
        return _Resp(b'{"ok": true}')

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    data, source, err = C._https_fetch_json("https://huggingface.co/x")
    assert err == ""
    assert data == {"ok": True}
    assert not source.endswith("(unverified TLS)")
    assert seen["headers"]["Authorization"] == "Bearer hf_secret_value"


def test_strict_tls_removes_the_unverified_rung(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HF_TOKEN", "hf_secret_value")
    monkeypatch.setenv("MB_TLS_STRICT", "1")
    calls = {"unverified": 0}

    def fake_urlopen(req, timeout=None, context=None):
        if _is_unverified(context):
            calls["unverified"] += 1
            return _Resp(b'{"ok": true}')
        raise ssl.SSLError("certificate verify failed")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    data, _source, err = C._https_fetch_json("https://huggingface.co/x")
    assert data is None
    assert calls["unverified"] == 0
    assert "SSLError" in err


@pytest.mark.parametrize("value,expected", [("1", True), ("true", True), ("YES", True), ("on", True),
                                            ("", False), ("0", False), ("no", False)])
def test_strict_tls_env_parsing(monkeypatch: pytest.MonkeyPatch, value: str, expected: bool) -> None:
    monkeypatch.setenv("MB_TLS_STRICT", value)
    assert C._strict_tls() is expected


# ---------------------------------------------------------------------------
# Container posture: the image must not run as root
# ---------------------------------------------------------------------------


def test_dockerfile_drops_root_after_creating_data() -> None:
    text = (ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")
    users = re.findall(r"^USER\s+(\S+)", text, re.MULTILINE)
    assert users, "docker/Dockerfile declares no USER -- the container runs as root"
    assert users[-1] == "1000:1000", f"the final USER is {users[-1]!r}, not the chart uid/gid 1000"
    assert not re.search(r"^USER\s+root\b", text, re.MULTILINE)
    user_pos = text.rindex("USER 1000:1000")
    assert text.index("chown 1000:1000 /data") < user_pos, "USER must come after /data is handed to uid 1000"
    assert user_pos < text.index('CMD ["python"'), "USER must be set before CMD"
    assert "ENV HOME=/data" in text, "uid 1000 cannot write the base image HOME (/root)"
