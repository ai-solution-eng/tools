# syntax=docker/dockerfile:1
# Baked OpenCode user image.
#
# Everything that used to be installed at user-pod-creation time — the apt
# toolchain, the opencode-ai npm package, the @openchamber/web npm package,
# uv and ttyd — is baked into this image so a fresh user pod reaches Ready in
# seconds instead of minutes (and the apt stages stop re-running on every
# restart: apt state lives in the container layer, not on the PVCs).
# The Helm CLI is baked as well (a new addition, not a legacy pod-boot
# install) so charts can be packaged/linted from inside the pod, and the
# docker CLI + buildx plugin so the terminal can drive the chart's optional
# Docker-in-Docker sidecar (`docker:` values; see the dockerbuild wrapper
# below).
#
# Build (canonical invocation, also wrapped by scripts/build-user-image.sh
# which reads the versions + apt list from the values file):
#   docker buildx build --platform linux/amd64 \
#     -t ghcr.io/ai-solution-eng/opencode-openchamber:1.19.4-1.24.2-dind --push docker/user
#
# The repo name is fixed; the tag encodes BOTH app versions plus the image
# flavour (-dind), so `opencode.version` / `openchamber.version` and
# `images.user` / `images.init` in values.yaml always move together.
#
# IMPORTANT — the chart's runtime install steps remain in place as GUARDED
# FALLBACKS: on this image they no-op (everything they look for is present),
# and on the vanilla node:22-bookworm-slim image they still work. Two rules
# keep the two layers consistent:
#   1. Baked artifacts live under /opt/opencode — NEVER under /var/opencode.
#      The state PVC mounts at /var/opencode and would shadow any image
#      content there. The router's init container points /var/opencode/data/npm
#      and /var/opencode/bin/{uv,uvx,ttyd} at the baked copies with guarded
#      symlinks on the PVC.
#   2. APT_PACKAGES / OPENCODE_VERSION / OPENCHAMBER_VERSION / TTYD_VERSION /
#      HELM_VERSION here must mirror values.yaml (provisioning.aptPackages,
#      opencode.version, openchamber.version, provisioning.helmVersion) and
#      the ttyd version hardcoded in templates/configmap-router.yaml. The
#      build script reads values.yaml so there is a single source of truth.
FROM node:22-bookworm-slim

ARG OPENCODE_VERSION=1.19.4
ARG OPENCHAMBER_VERSION=1.24.2
ARG TTYD_VERSION=1.7.7
ARG HELM_VERSION=3.22.0
ARG APT_PACKAGES="bash ca-certificates curl dnsutils fd-find gh git jq less make nano ncurses-term openssh-client python3 python3-pip python3-venv procps ripgrep tini tmux tree unzip util-linux vim-tiny zip zstd xz-utils lsof"

SHELL ["/bin/bash", "-o", "pipefail", "-c"]

LABEL org.opencontainers.image.title="opencode user unit" \
     org.opencontainers.image.description="Baked user-pod image for the opencode-web-helm chart: apt toolchain + opencode-ai + @openchamber/web + uv + ttyd + helm + docker CLI/buildx preinstalled" \
     org.opencontainers.image.base.name="node:22-bookworm-slim"

# --- apt toolchain + the /usr/local/bin aliases opencode-startup.sh recreates ---
# Mirrors the opencode-startup.sh toolchain block: same package list, same
# EXTERNALLY-MANAGED removal, same symlinks. With these present, the
# startup's `command -v` guard short-circuits and no apt runs at boot.
RUN apt-get update -qq \
     && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends ${APT_PACKAGES} \
     && rm -rf /var/lib/apt/lists/* \
     && rm -f /usr/lib/python*/EXTERNALLY-MANAGED \
     && ln -sf /usr/bin/vi /usr/local/bin/vim \
     && ln -sf /usr/bin/fdfind /usr/local/bin/fd \
     && ln -sf /usr/bin/python3 /usr/local/bin/python \
     && ln -sf /usr/bin/pip3 /usr/local/bin/pip \
     && printf '#!/bin/sh\nexit 0\n' > /usr/local/bin/xdg-open \
     && chmod 0755 /usr/local/bin/xdg-open

# --- opencode-ai + @openchamber/web under /opt/opencode/npm (image side) ---
# Both UI packages are baked unconditionally so one image serves
# ui.mode: opencode AND ui.mode: openchamber. Version markers let the
# router's init container verify the baked copy matches the requested
# versions before aliasing the state-PVC npm prefix to it.
RUN mkdir -p /opt/opencode/bin /opt/opencode/npm \
     && npm install -g --silent "opencode-ai@${OPENCODE_VERSION}" --prefix /opt/opencode/npm \
     && echo "${OPENCODE_VERSION}" > /opt/opencode/npm/.opencode-version \
     && npm install -g --silent "@openchamber/web@${OPENCHAMBER_VERSION}" --prefix /opt/opencode/npm \
     && echo "${OPENCHAMBER_VERSION}" > /opt/opencode/npm/.openchamber-version \
     && npm cache clean --force \
     && ln -sf /opt/opencode/npm/bin/opencode /usr/local/bin/opencode \
     && ln -sf /opt/opencode/npm/bin/openchamber /usr/local/bin/openchamber

# --- uv + ttyd under /opt/opencode/bin ---
# Same ttyd asset selection as the router's init container (x86_64/aarch64/
# armv7/arm; the fleet is amd64). ttyd version mirrors
# templates/configmap-router.yaml.
RUN curl -LsSf https://astral.sh/uv/install.sh | UV_INSTALL_DIR=/opt/opencode/bin sh \
     && arch="$(uname -m)" \
     && case "$arch" in \
     x86_64|amd64) ttyd_asset=ttyd.x86_64 ;; \
     aarch64|arm64) ttyd_asset=ttyd.aarch64 ;; \
     armv7l|armhf) ttyd_asset=ttyd.armhf ;; \
     arm*) ttyd_asset=ttyd.arm ;; \
     *) echo "unsupported architecture for ttyd: $arch" >&2; exit 1 ;; \
     esac \
     && curl -fsSL --retry 3 -o /opt/opencode/bin/ttyd \
     "https://github.com/tsl0922/ttyd/releases/download/${TTYD_VERSION}/${ttyd_asset}" \
     && chmod 0755 /opt/opencode/bin/ttyd \
     && ln -sf /opt/opencode/bin/uv /usr/local/bin/uv \
     && ln -sf /opt/opencode/bin/uvx /usr/local/bin/uvx

# --- helm under /opt/opencode/bin ---
# Official static binaries from get.helm.sh so charts can be packaged,
# linted and templated from inside the pod (helm package / lint / template).
# HELM_VERSION mirrors provisioning.helmVersion in values.yaml. The fleet is
# amd64; arm64 is covered for local arm builds.
RUN arch="$(uname -m)" \
     && case "$arch" in \
     x86_64|amd64) helm_asset=amd64 ;; \
     aarch64|arm64) helm_asset=arm64 ;; \
     *) echo "unsupported architecture for helm: $arch" >&2; exit 1 ;; \
     esac \
     && curl -fsSL --retry 3 -o /tmp/helm.tgz \
     "https://get.helm.sh/helm-v${HELM_VERSION}-linux-${helm_asset}.tar.gz" \
     && tar -xzf /tmp/helm.tgz -C /tmp \
     && install -m 0755 "/tmp/linux-${helm_asset}/helm" /opt/opencode/bin/helm \
     && rm -rf /tmp/helm.tgz "/tmp/linux-${helm_asset}" \
     && ln -sf /opt/opencode/bin/helm /usr/local/bin/helm \
     && /opt/opencode/bin/helm version --short

# --- docker CLI + buildx plugin under /opt/opencode/bin (DinD client) -------
# The chart can add a docker-in-docker SIDECAR to user pods (values `docker:`);
# this client is the terminal half: it talks to the sidecar over
# DOCKER_HOST=tcp://127.0.0.1:2375 (set by the chart). Static binaries from
# download.docker.com — there is NO Debian `docker-cli` package ("Unable to
# locate package docker-cli"; the distro `docker.io` would drag the daemon
# in). Versions pinned to the clearwing-proven pair (client 27.5.1 against
# the docker:28-dind daemon). Plugin path: the CLI scans
# /usr/local/libexec/docker/cli-plugins (system path, not $HOME — the state
# PVC would shadow it); the artifact itself lives under /opt/opencode per the
# baked-artifacts rule.
# --- Monaco (the editor inside VS Code) ---
# The Data Manager's file editor and the notebook cell editor are Monaco. Baking
# it here instead of pulling it from jsdelivr makes the unit work air-gapped and
# stops the first notebook open from waiting on a CDN. The page probes
# /data-manager/vendor/monaco/min/vs/loader.js and falls back to the CDN only
# when this directory is missing (i.e. an older image).
# NOTE: /opt/openwork/vendor is the data manager's default vendor root; the path
# is deliberately identical across the openwork / opencode / dsh charts so the
# page code is shared verbatim.
ARG MONACO_VERSION=0.45.0
RUN mkdir -p /opt/openwork/vendor/monaco      && npm pack "monaco-editor@${MONACO_VERSION}" --pack-destination /tmp >/dev/null      && tar -xzf "/tmp/monaco-editor-${MONACO_VERSION}.tgz" -C /opt/openwork/vendor/monaco --strip-components=1      && rm -f "/tmp/monaco-editor-${MONACO_VERSION}.tgz"      && test -f /opt/openwork/vendor/monaco/min/vs/loader.js      && echo "${MONACO_VERSION}" > /opt/openwork-monaco-version

# --- Jupyter kernel for the Data Manager notebooks (Tier B) ---
# nbkernel.py (Tier A) needs nothing; nbjupyter.py drives a real ipykernel and
# therefore needs jupyter_client + pyzmq, and the KERNEL needs ipykernel in the
# interpreter it runs under. numpy/pandas/matplotlib are here so a notebook is
# useful out of the box; extra packages belong in a venv, which the notebook
# environment picker offers.
ARG JUPYTER_PACKAGES="jupyter_client ipykernel pyzmq numpy pandas matplotlib"
RUN rm -f /usr/lib/python*/EXTERNALLY-MANAGED      && python3 -m pip install --no-cache-dir --break-system-packages ${JUPYTER_PACKAGES}      && python3 -c "import jupyter_client, ipykernel, zmq, numpy, pandas, matplotlib; print('jupyter stack ok')"      && echo "${JUPYTER_PACKAGES}" > /opt/openwork-jupyter-version

# --- Docker CLI + buildx (dind sidecar) ---
ARG DOCKER_VERSION=27.5.1
ARG BUILDX_VERSION=0.37.1
RUN arch="$(uname -m)" \
     && case "$arch" in \
     x86_64|amd64) docker_arch=x86_64 ;; \
     aarch64|arm64) docker_arch=aarch64 ;; \
     *) echo "unsupported architecture for docker: $arch" >&2; exit 1 ;; \
     esac \
     && curl -fsSL --retry 3 \
     "https://download.docker.com/linux/static/stable/${docker_arch}/docker-${DOCKER_VERSION}.tgz" \
     | tar -xz -C /tmp docker/docker \
     && install -m 0755 /tmp/docker/docker /opt/opencode/bin/docker \
     && rm -rf /tmp/docker \
     && ln -sf /opt/opencode/bin/docker /usr/local/bin/docker \
     && mkdir -p /usr/local/libexec/docker/cli-plugins \
     && case "$docker_arch" in \
     x86_64) buildx_asset=buildx-v${BUILDX_VERSION}.linux-amd64 ;; \
     aarch64) buildx_asset=buildx-v${BUILDX_VERSION}.linux-arm64 ;; \
     esac \
     && curl -fsSL --retry 3 \
     "https://github.com/docker/buildx/releases/download/v${BUILDX_VERSION}/${buildx_asset}" \
     -o /opt/opencode/bin/docker-buildx \
     && chmod 0755 /opt/opencode/bin/docker-buildx \
     && ln -sf /opt/opencode/bin/docker-buildx /usr/local/libexec/docker/cli-plugins/docker-buildx \
     && /opt/opencode/bin/docker --version \
     && /opt/opencode/bin/docker buildx version

# Belt-and-braces: route plain `docker build` in the terminal through
# BuildKit too (CLI 27 defaults to it; plugin discovery uses the system
# /usr/local/libexec/docker/cli-plugins path, independent of HOME).
ENV DOCKER_BUILDKIT=1

# --- dockerbuild: DinD-aware buildx wrapper ----------------------------------
# On proxied clusters two adjustments are REQUIRED for `docker build` inside
# DinD (proven live on the g2 cluster via clearwing + container-builder-mcp):
#   1. --network host — the daemon's default bridge network cannot reach the
#      corporate proxy; sharing the pod network makes proxy-dependent RUN
#      steps (apt/pip/curl) work.
#   2. explicit proxy build-args — Docker's implicit forwarding of the
#      HTTP_PROXY family does NOT reach the RUN steps' environment inside
#      DinD (observed: pip Errno 101 / TLS failures; daemon-level pulls kept
#      working because the daemon env carries the proxy).
# NO_PROXY additionally gains 127.0.0.1,::1,localhost so buildx's own gRPC
# dial to the daemon is never proxied. Without a proxy configured the
# wrapper is a plain passthrough to `docker buildx build`.
COPY <<'EOF' /opt/opencode/bin/dockerbuild
#!/usr/bin/env bash
# DinD-aware `docker buildx build` wrapper (see the Dockerfile header for the
# why). Usage: dockerbuild [buildx args] <context-dir>
set -euo pipefail
args=()
http="${HTTP_PROXY:-${http_proxy:-}}"
https="${HTTPS_PROXY:-${https_proxy:-}}"
if [ -n "$http" ] || [ -n "$https" ]; then
  np="${NO_PROXY:-${no_proxy:-}}"
  for extra in 127.0.0.1 ::1 localhost; do
    case ",${np}," in
      *",${extra},"*) ;;                          # already listed
      *) np="${np:+${np},}${extra}" ;;
    esac
  done
  if [ -n "$http" ]; then
    args+=(--build-arg "HTTP_PROXY=${http}" --build-arg "http_proxy=${http}")
  fi
  if [ -n "$https" ]; then
    args+=(--build-arg "HTTPS_PROXY=${https}" --build-arg "https_proxy=${https}")
  fi
  args+=(--build-arg "NO_PROXY=${np}" --build-arg "no_proxy=${np}")
  args+=(--network host)
fi
exec docker buildx build "${args[@]}" "$@"
EOF
RUN chmod 0755 /opt/opencode/bin/dockerbuild \
     && ln -sf /opt/opencode/bin/dockerbuild /usr/local/bin/dockerbuild
