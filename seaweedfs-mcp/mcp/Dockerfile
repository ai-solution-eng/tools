# =============================================================================
# seaweedfs-mcp — MCP 2.0 server for a SeaweedFS S3-compatible object store.
#
# Build:  docker build -t seaweedfs-mcp:local .
# Run:    docker run --rm -p 8080:8080 -e S3_ENDPOINT=http://seaweedfs-s3:8333 \
#           -e S3_ACCESS_KEY=... -e S3_SECRET_KEY=... -e MCP_API_KEYS=... \
#           seaweedfs-mcp:local
#
# Chart contract: the chart runs this image as uid/gid 1000 (runAsUser /
# runAsGroup / fsGroup), mounts the API-key Secret at /etc/mcp-keys/api-keys
# (MCP_API_KEYS_FILE) and serves streamable-HTTP on port 8080.
#
# Build network: the base image plus the PyPI install of the declared
# dependencies below — no apt-get, no compiler toolchain, no curl/uv
# bootstrap, no extra package index. For an air-gapped PCAI build, mirror
# those five distributions into a local wheelhouse and add
# --no-index --find-links=/wheels to both pip commands.
# =============================================================================
# Fleet base image, digest-pinned: Python 3.14.10 on Debian trixie-slim, the same
# runtime every other service in the fleet ships (tests/test_image_parity.py guards
# it). Keep the digest when bumping the tag.
FROM python:3.14.10-slim-trixie@sha256:22eafb370920ad8b429e0aec3fff433e0669968519f5d60469d83729c138b28b

# PYTHONDONTWRITEBYTECODE keeps .pyc files out of the container. Nothing in this
# image writes outside /tmp, so it is compatible with readOnlyRootFilesystem
# (the chart currently leaves that false for every component, not just this one).
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV PIP_NO_CACHE_DIR=1
ENV PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Dependency layer keyed on pyproject.toml ONLY, so a code-only edit rebuilds
# just the cheap COPY/install layers below. KEEP IN SYNC with the
# [project].dependencies list in pyproject.toml — the import gate at the
# bottom of this file catches drift at build time.
COPY pyproject.toml ./
# starlette floor 0.40.0 is CVE-2024-47874 (GHSA-f96h-pmfr-66vw): multipart
# form fields were buffered in memory without a size bound. Bump it in
# pyproject.toml in the SAME change - two hardcoded floors drifting apart is
# exactly what the import gate below exists to catch.
RUN pip install --no-cache-dir "mcp>=2.0.0,<3" "boto3>=1.34.0" "starlette>=0.40.0" "uvicorn>=0.27.0" "httpx>=0.27.0"

# App code: the src-layout package plus the fleet mcp_auth hardlink. mcp_auth
# is a TOP-LEVEL py-module (imported as `import mcp_auth`, never relative),
# and the non-editable `pip install --no-deps .` below silently omits a
# declared module whose file is not in the build context — either omission
# makes the container crash-loop at startup with ModuleNotFoundError.
COPY src/ ./src/
COPY mcp_auth.py ./
RUN pip install --no-cache-dir --no-deps .

# Non-root runtime: uid/gid 1000 (the chart securityContext), no login shell,
# no home directory, no writes needed. World-readable app tree so the
# unprivileged user can import it under any mount layout.
RUN groupadd --gid 1000 app && useradd --uid 1000 --gid 1000 --no-create-home --shell /usr/sbin/nologin app && chown -R 1000:1000 /app && chmod -R a+rX /app

USER 1000:1000

# Build-time import gate: the INSTALLED code (site-packages, not the source
# copy in the build directory) must import with every declared dependency —
# the drift-catcher for "dependency added to pyproject but not to the RUN
# above".
# WORKDIR rather than "RUN cd /tmp && ...": both put the interpreter in
# /tmp for this one command, but WORKDIR is the documented form the Dockerfile
# linter asks for and it states the intent for the instruction that follows.
# /app is restored immediately after, so the CMD keeps its working directory.
WORKDIR /tmp
RUN python -c "from seaweedfs_mcp import server, s3store, health; import mcp_auth, boto3, botocore, mcp, starlette, uvicorn, httpx; from importlib.metadata import version; print('seaweedfs-mcp', version('seaweedfs-mcp'), 'imports clean')"
WORKDIR /app

EXPOSE 8080

# streamable-HTTP on 0.0.0.0:8080: the CLI assembles the auth-wrapped
# Starlette app and hands it to uvicorn.
CMD ["seaweedfs-mcp", "--transport", "streamable-http", "--host", "0.0.0.0", "--port", "8080"]
