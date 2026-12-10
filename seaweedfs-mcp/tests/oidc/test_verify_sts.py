"""verify_sts.py env-contract tests.

The harness used to honour KEYCLOAK_CA_BUNDLE for the token endpoint but only a
boolean for the S3/STS boto3 clients (verify=... != '0'), so a private-CA
endpoint could not be verified without disabling verification entirely. These
tests pin the contract: S3_CA_BUNDLE wins (verify=<bundle path>); otherwise the
explicit S3_VERIFY_TLS=0 opt-out decides; verification is ON by default.

Run: python3 -m pytest tests/oidc/test_verify_sts.py -q
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load_verify_sts():
    spec = importlib.util.spec_from_file_location("verify_sts", ROOT / "tests" / "oidc" / "verify_sts.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def verify_sts(monkeypatch):
    monkeypatch.delenv("S3_CA_BUNDLE", raising=False)
    monkeypatch.delenv("S3_VERIFY_TLS", raising=False)
    monkeypatch.delenv("S3_ENDPOINT", raising=False)
    monkeypatch.delenv("STS_ROLE_ARN", raising=False)
    return _load_verify_sts()


def test_ca_bundle_wins_over_the_opt_out(verify_sts, monkeypatch):
    monkeypatch.setenv("S3_CA_BUNDLE", "/etc/pki/lab-ca.pem")
    monkeypatch.setenv("S3_VERIFY_TLS", "0")
    assert verify_sts.s3_verify() == "/etc/pki/lab-ca.pem"


def test_opt_out_still_supported_without_a_bundle(verify_sts, monkeypatch):
    monkeypatch.setenv("S3_VERIFY_TLS", "0")
    assert verify_sts.s3_verify() is False


def test_verification_is_on_by_default(verify_sts):
    assert verify_sts.s3_verify() is True


def test_s3_verify_tls_values_other_than_zero_keep_verification_on(verify_sts, monkeypatch):
    monkeypatch.setenv("S3_VERIFY_TLS", "1")
    assert verify_sts.s3_verify() is True


class _FakeBoto3:
    """Records client() calls and hands back inert stand-ins."""

    def __init__(self):
        self.calls = []

    def client(self, service, **kwargs):
        self.calls.append((service, kwargs))
        if service == "sts":
            return _FakeStsClient()
        return object()


class _FakeStsClient:
    def assume_role_with_web_identity(self, **kwargs):
        return {
            "Credentials": {
                "AccessKeyId": "ASIATESTPLACEHOLDER",
                "SecretAccessKey": "not-a-real-secret",
                "SessionToken": "not-a-real-token",
                "Expiration": "2030-01-01T00:00:00Z",
            }
        }


def _creds():
    return {"AccessKeyId": "ASIATESTPLACEHOLDER", "SecretAccessKey": "not-a-real-secret", "SessionToken": "not-a-real-token"}


def test_assume_role_passes_bundle_to_boto3(verify_sts, monkeypatch):
    """Reverting verify=s3_verify() to the boolean expression turns this red."""
    pytest.importorskip("boto3")
    monkeypatch.setenv("S3_CA_BUNDLE", "/etc/pki/lab-ca.pem")
    monkeypatch.setenv("STS_ROLE_ARN", "arn:aws:iam::role/S3ReadWrite")
    fake = _FakeBoto3()
    monkeypatch.setattr(verify_sts, "boto3", fake)
    verify_sts.assume_role("token", "http://sts.invalid:8333")
    service, kwargs = fake.calls[0]
    assert service == "sts"
    assert kwargs["endpoint_url"] == "http://sts.invalid:8333"
    assert kwargs["verify"] == "/etc/pki/lab-ca.pem"


def test_assume_role_passes_false_when_verify_tls_zero(verify_sts, monkeypatch):
    pytest.importorskip("boto3")
    monkeypatch.setenv("S3_VERIFY_TLS", "0")
    monkeypatch.setenv("STS_ROLE_ARN", "arn:aws:iam::role/S3ReadWrite")
    fake = _FakeBoto3()
    monkeypatch.setattr(verify_sts, "boto3", fake)
    verify_sts.assume_role("token", "http://sts.invalid:8333")
    _, kwargs = fake.calls[0]
    assert kwargs["verify"] is False


def test_build_s3_client_passes_bundle_to_boto3(verify_sts, monkeypatch):
    pytest.importorskip("boto3")
    monkeypatch.setenv("S3_CA_BUNDLE", "/etc/pki/lab-ca.pem")
    monkeypatch.setenv("S3_ENDPOINT", "http://s3.invalid:8333")
    fake = _FakeBoto3()
    monkeypatch.setattr(verify_sts, "boto3", fake)
    verify_sts.build_s3_client(_creds())
    service, kwargs = fake.calls[0]
    assert service == "s3"
    assert kwargs["endpoint_url"] == "http://s3.invalid:8333"
    assert kwargs["verify"] == "/etc/pki/lab-ca.pem"


def test_build_s3_client_passes_false_when_verify_tls_zero(verify_sts, monkeypatch):
    pytest.importorskip("boto3")
    monkeypatch.setenv("S3_VERIFY_TLS", "0")
    monkeypatch.setenv("S3_ENDPOINT", "http://s3.invalid:8333")
    fake = _FakeBoto3()
    monkeypatch.setattr(verify_sts, "boto3", fake)
    verify_sts.build_s3_client(_creds())
    _, kwargs = fake.calls[0]
    assert kwargs["verify"] is False


def test_docstring_documents_the_bundle_path():
    text = (ROOT / "tests" / "oidc" / "verify_sts.py").read_text(encoding="utf-8")
    assert "S3_CA_BUNDLE" in text
