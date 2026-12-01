# filer-gate — the authenticated reverse proxy in front of the SeaweedFS filer
# web UI.  See README.md for the full environment contract.
#
# The image is deliberately boring: a non-root python:3.14.10-slim-trixie with
# the wheel installed, listening on 8080. The base image and its digest are the
# fleet's (see tests/test_image_parity.py) - a different Python runtime here would
# be the one service in the fleet running something else.  The admin key is NOT baked in — the chart
# mounts it as a Secret file (GATE_ADMIN_KEY_FILE) so a rotation reaches a
# running pod without a restart.
FROM python:3.14.10-slim-trixie@sha256:22eafb370920ad8b429e0aec3fff433e0669968519f5d60469d83729c138b28b

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Copy only what the build needs first, so the dependency layer caches across
# source edits.
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir . && rm -rf /app/src /root/.cache /tmp/*

# Fixed, non-root uid/gid 1000 — the PCAI chart's securityContext expects it
# and the container never needs to write anywhere.
RUN groupadd --gid 1000 gate \
    && useradd --uid 1000 --gid 1000 --no-create-home --home-dir /app --shell /usr/sbin/nologin gate

USER 1000:1000
EXPOSE 8080

# /healthz is unauthenticated and never touches the filer, so it is the right
# liveness target for both Docker and the chart's probes.
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=2)"]

# One worker on purpose: every request is a long-lived stream (uploads and
# multi-GB downloads), and the OIDC session is a stateless token cookie, so
# scaling is by REPLICA, not by worker.  uvicorn's default 5s keep-alive is
# fine; there is no --proxy-headers because the gate sets its own forwarding
# headers from the connection and trusts nothing a client sends.
CMD ["uvicorn", "filer_gate.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8080"]
