"""Fleet-parity guards for the two chart-side images.

These are assertions on the Dockerfile text, not a build: the fleet runs Python
3.14.10 on a digest-pinned Debian trixie base, as uid/gid 1000, on port 8080, and
this chart's securityContext and probes assume exactly that. A silent base-image
drift would ship the one service in the fleet running a different runtime — and
nothing else in the suite would notice.

Run: python3 -m pytest tests/test_image_parity.py -q
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DOCKERFILES = {"gate": ROOT / "gate" / "Dockerfile", "mcp": ROOT / "mcp" / "Dockerfile"}

# The digest the fleet pins for python:3.14.10-slim-trixie (K8S-MCP and the other
# service images). Bump tag AND digest together, here and in both Dockerfiles.
FLEET_BASE = "python:3.14.10-slim-trixie@sha256:22eafb370920ad8b429e0aec3fff433e0669968519f5d60469d83729c138b28b"


@pytest.mark.parametrize("component", sorted(DOCKERFILES))
def test_base_image_matches_the_fleet(component: str) -> None:
    text = DOCKERFILES[component].read_text()
    froms = [line.strip() for line in text.splitlines() if line.startswith("FROM ")]
    assert froms, f"{component}: no FROM line"
    assert froms[0] == f"FROM {FLEET_BASE}", (
        f"{component} builds on {froms[0]!r}; the fleet builds on {FLEET_BASE!r}"
    )


@pytest.mark.parametrize("component", sorted(DOCKERFILES))
def test_base_image_is_digest_pinned(component: str) -> None:
    """A tag alone floats: the runtime could change under a released chart."""
    text = DOCKERFILES[component].read_text()
    for line in text.splitlines():
        if line.startswith("FROM "):
            assert "@sha256:" in line, f"{component}: FROM is not digest-pinned: {line!r}"


@pytest.mark.parametrize("component", sorted(DOCKERFILES))
def test_runs_as_uid_1000_on_port_8080(component: str) -> None:
    """The chart's securityContext (runAsUser 1000) and probes depend on both."""
    text = DOCKERFILES[component].read_text()
    assert re.search(r"^USER 1000:1000$", text, re.M), f"{component}: must run as uid/gid 1000"
    assert "EXPOSE 8080" in text, f"{component}: must expose 8080"
    assert "8080" in text.splitlines()[-1], f"{component}: the CMD must bind 8080"


def test_both_images_agree_on_the_runtime() -> None:
    """Two services, one runtime — divergence is how a fleet rots."""
    froms = {
        component: next(line for line in path.read_text().splitlines() if line.startswith("FROM "))
        for component, path in DOCKERFILES.items()
    }
    assert len(set(froms.values())) == 1, froms
