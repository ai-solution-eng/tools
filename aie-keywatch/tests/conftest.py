from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta

import pytest

from aie_keywatch.keys import ApiKey

NOW = datetime(2027, 1, 10, 12, 0, tzinfo=UTC)


def make_key(
    name: str = "isvc-ep-1",
    days: float = 4.0,
    model: str = "ministral",
    project: str = "models",
    status: str = "Ready",
) -> ApiKey:
    return ApiKey(
        name=name,
        model=model,
        project=project,
        namespace=f"project-{project}",
        status=status,
        created=NOW - timedelta(days=30 - days),
        expires=NOW + timedelta(days=days),
    )


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for k in list(os.environ):
        if k.startswith("KEYWATCH_"):
            monkeypatch.delenv(k)
    monkeypatch.setenv("KEYWATCH_DOMAIN", "aie.example.com")
