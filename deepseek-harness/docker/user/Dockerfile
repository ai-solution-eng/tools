# syntax=docker/dockerfile:1
# Baked DeepSeek Harness user image.
#
# Everything that used to be installed at user-pod-creation time — the apt
# toolchain, the @deepseek-ai/dsh npm package, pnpm, uv, ttyd and helm — is
# baked into this image so a fresh user pod reaches Ready in seconds instead
# of minutes. There is NO Docker daemon/client and no image-build tooling in
# this image: the Docker CLI/buildx plugin and the dockerbuild wrapper were
# removed in the 0.2.2-rc.5-r2 security-hardening release (the DinD sidecar
# and broker are retired). Build images on a build host or in CI, not from
# inside an agent pod.
#
# Build (canonical invocation, also wrapped by scripts/build-user-image.sh
# which defaults the tag to <dsh.version>-r<rev> from values.yaml):
#   docker buildx build --platform linux/amd64 \
#     -t ghcr.io/ai-solution-eng/deepseek-harness:0.3.0-rc.4-r2 --push docker/user
#
# The repo name is fixed; the tag encodes the dsh version and the image
# revision (the old `-dind` flavour is gone), so `dsh.version` / the `-rN`
# image revision and `images.user` / `images.init` in values.yaml always move
# together.
#
# IMPORTANT — the chart's runtime install steps remain in place as GUARDED
# FALLBACKS: on this image they no-op (everything they look for is present),
# and on a vanilla node:24-bookworm-slim image they still work. Two rules
# keep the two layers consistent:
#   1. Baked artifacts live under /opt/dsh — NEVER under /var/dsh. The state
#      PVC mounts at /var/dsh and would shadow any image content there. The
#      router's init container points /var/dsh/bin and /var/dsh/data/npm at
#      the baked copies with guarded symlinks on the PVC.
#   2. APT_PACKAGES / DSH_VERSION / TTYD_VERSION here must mirror
#      values.yaml (provisioning.aptPackages, dsh.version) and the ttyd
#      version hardcoded in templates/configmap-router.yaml. The build
#      script reads values.yaml so there is a single source of truth.
#      HELM_VERSION is intentionally NOT mirrored anywhere: helm has no
#      runtime-install fallback (offline packaging tool only), so its pin
#      lives here alone.
# Pinned Node minor: dsh 0.3.0 declares engines.node ^24.22.3 || >=26.13.1
# (0.2.2 declared >= 24.9.0, and 0.2.1 declared none). Pinned rather than
# floating so a rebuild cannot silently land on another patch.
# 24.24.0 = latest 24.x LTS at the 0.3.0-rc.4 bump (0.2.2-rc.1 bumped to 24.22.2).
FROM node:24.24.0-bookworm-slim

ARG DSH_VERSION=0.3.0-rc.4
ARG TTYD_VERSION=1.7.7
# helm: OFFLINE ONLY (package/template/lint) — user pods carry no
# kubeconfig/ServiceAccount, so helm upgrade stays on the deploy host.
# Pinned to the helm 3 line: v4 went stable 2026-09-09 and its packaging
# changes should not precede the deploy pipeline's own v3→v4 upgrade.
ARG HELM_VERSION=3.22.0
ARG APT_PACKAGES="bash ca-certificates curl dnsutils fd-find gh git jq less make nano ncurses-term openssh-client python3 python3-pip python3-venv procps ripgrep tini tmux tree unzip util-linux vim-tiny zip zstd xz-utils lsof"

SHELL ["/bin/bash", "-o", "pipefail", "-c"]

LABEL org.opencontainers.image.title="deepseek-harness user unit" \
      org.opencontainers.image.description="Baked user-pod image for the dsh-web-helm chart: apt toolchain + @deepseek-ai/dsh + pnpm + uv + ttyd + helm + Monaco + Jupyter; no Docker daemon/client" \
      org.opencontainers.image.base.name="node:24.24.0-bookworm-slim"

# --- apt toolchain + the /usr/local/bin aliases dsh-startup.sh recreates ---
# Mirrors the dsh-startup.sh toolchain block: same package list, same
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

# --- @deepseek-ai/dsh under /opt/dsh/npm (image side, version-marked) ---
RUN mkdir -p /opt/dsh/bin /opt/dsh/npm \
 && npm install -g --silent "@deepseek-ai/dsh@${DSH_VERSION}" --prefix /opt/dsh/npm \
 && echo "${DSH_VERSION}" > /opt/dsh/npm/.dsh-version \
 && npm cache clean --force \
 && ln -sf /opt/dsh/npm/bin/dsh /usr/local/bin/dsh

# --- pnpm (plugin manager runtime) -------------------------------------------
# dsh-plugin-manager shells out to the bare `pnpm` command (execa("pnpm")) to
# install, update and inspect plugins, and has an explicit pnpm-missing error
# path. Nothing in the base image provided it, so every plugin install failed
# unless the user hand-installed pnpm into their PVC (and then had to symlink it
# onto PATH, because /var/dsh/data/pnpm/bin is not on the dsh PATH).
# Baked into the same prefix as dsh; /usr/local/bin is on the supervisor PATH.
ARG PNPM_VERSION=9.15.9
RUN npm install -g --silent "pnpm@${PNPM_VERSION}" --prefix /opt/dsh/npm \
 && ln -sf /opt/dsh/npm/bin/pnpm /usr/local/bin/pnpm \
 && pnpm --version


# --- dsh-web-helm multi-user patch: settings mirror --------------------------
# dsh web assumes a laptop deployment: the browser-side settings mirror only
# syncs with the host for "loopback" pages — its persistence is chosen as
#   persistence = connection.isLoopback ? "host" : "memory"
# where (dsh-client-connection/lib/client.js)
#   isLoopback = transport?.ownsHost === true || pageLocation === void 0
#              || isLoopbackHostname(pageLocation.hostname)
# and ownsHost is only ever true inside the desktop shell. On ANY multi-user
# deployment (public domain through the in-pod nginx + router) the mirror
# stays memory-only and every Settings surface fails with "settings are
# unavailable in this browser" (observed live on the Models page, 0.1.6-alpha.2).
# In THIS chart the UI origin is already session-gated three layers deep
# (router session cookie, in-pod validator, dsh launch cookie), so the origin
# IS the trusted origin: force the connection's isLoopback true. GUARDED —
# the build fails if upstream changes the expression, so the patch can never
# silently stop applying.
# 2026-09-25 (0.1.7-rc.2 prep): resolve the package path dynamically. The
# 0.1.7 line pins every @deepseek-ai dep to one exact version, so npm may
# hoist dsh-client-connection to the tree root instead of nesting it under
# @deepseek-ai/dsh/node_modules (the 0.1.6-alpha.2 layout the old hardcoded
# path assumed).
# 2026-10-18 (0.2.1-rc.2 prep): upstream SPLIT lib/client.js into
# lib/client.browser.js + lib/client.node.js. The isLoopback expression itself
# is UNCHANGED (verified against the published 0.2.1-rc.2 tarball:
# client.browser.js carries the identical line), so the patch now matches any
# lib/client*.js and applies to whichever file still contains the expression.
# Guards unchanged: no matching file, or a changed upstream expression, still
# fails the build loudly.
# 2026-11-12 (0.2.2-rc.1 prep): the package ships the expression in BOTH
# lib/client.browser.js and lib/client.node.js, and the previous version of this
# step patched only the first one found ("| head -1"). find order is not stable
# across builds: the 0.2.1-rc.2-dind image ended up with the marker in
# client.node.js and the UNPATCHED expression still in client.browser.js, so the
# browser bundle never got the multi-user settings fix — and both the build guard
# and scripts/verify-dsh-patches.sh passed anyway. Patch EVERY matching file and
# assert the marker in each; a changed upstream expression still fails loudly.
# 2026-11-16 (0.2.2-rc.3 prep): 0.2.2-rc.2 SHIPPED A MINIFIED BROWSER BUNDLE
# (client.browser.js 55,175 -> 40,691 bytes; `files` now ships lib/*.js.map). The
# expression is unchanged, the whitespace is not:
#   client.node.js     isLoopback: transport?.ownsHost === true || ...
#   client.browser.js  isLoopback:transport?.ownsHost===true||...
# The old spaced literal therefore matched client.node.js ONLY; the build still
# passed (TARGETS non-empty) and the browser bundle would have shipped unpatched
# - re-introducing the "settings are unavailable in this browser" regression.
# The match is now whitespace-insensitive, and the guard is inverted: EVERY
# lib/client*.js carrying an `isLoopback:` assignment must end up marked.
# 2026-12-08 (0.2.2-rc.5 prep): bundle shape UNCHANGED from rc.3 — still the
# minified browser bundle, same expression, exactly one occurrence per
# client*.js. scripts/verify-dsh-patches.sh 0.2.2-rc.5 passes 5/5. The
# whitespace-insensitive match above is what keeps that true across releases.
# 2026-12-21 (0.3.0-rc.4 prep): UNCHANGED again — same expression, exactly one
# occurrence in both client.browser.js and client.node.js.
RUN FILES="$(find /opt/dsh/npm/lib/node_modules -path '*@deepseek-ai/dsh-client-connection/lib/client*.js' -print)" \
 && { test -n "$FILES" || { echo "dsh-web-helm: no client*.js under /opt/dsh/npm" >&2; exit 1; }; } \
 && EXPR_RE='isLoopback:[[:space:]]*transport\?\.[[:space:]]*ownsHost[[:space:]]*===[[:space:]]*true[[:space:]]*\|\|[[:space:]]*pageLocation[[:space:]]*===[[:space:]]*void[[:space:]]*0[[:space:]]*\|\|[[:space:]]*isLoopbackHostname\([[:space:]]*pageLocation\.hostname[[:space:]]*\)' \
 && MARKER='isLoopback: true /* dsh-web-helm: session-gated multi-user UI origin */' \
 && PATCHED="" \
 && for f in $FILES; do \
      if grep -Eq "$EXPR_RE" "$f"; then \
        N="$(grep -Eo "$EXPR_RE" "$f" | wc -l | tr -d ' ')"; \
        [ "$N" = "1" ] || { echo "dsh-web-helm: $N isLoopback expressions in $f (expected 1)" >&2; exit 1; }; \
        sed -E -i "s#$EXPR_RE#$MARKER#" "$f"; \
        PATCHED="$PATCHED $f"; \
      fi; \
      if grep -Fq 'isLoopback:' "$f"; then \
        grep -Fq "$MARKER" "$f" \
          || { echo "dsh-web-helm: $f carries an isLoopback assignment that is neither the expected expression nor the marker - upstream changed it" >&2; exit 1; }; \
      fi; \
    done \
 && for f in $FILES; do \
      case "$f" in \
        *client.browser.js) \
          grep -Fq "$MARKER" "$f" \
            || { echo "dsh-web-helm: browser bundle left unmarked: $f" >&2; exit 1; } ;; \
      esac; \
    done \
 && grep -Fq "$MARKER" $FILES \
 && echo "dsh-web-helm: isLoopback patched in:${PATCHED:- (already marked)}"

# --- dsh-web-helm patch 2: new files follow the umask ------------------------
# The Data Manager's shared workspace (/mnt/shared, /workspace/shared) is mounted
# into EVERY user pod, so a file one colleague writes must be readable by the
# others. Directories already are (mkdir -> 0755 at umask 022), but FILES the
# agent writes are 0600: dsh-fs-local's atomic writer opens its private staging
# file with 0o600 and only chmods when a mode is supplied, and writeText passes
# `existing?.mode` — which is undefined for a NEW file. Result: anything the
# agent creates in a shared folder is invisible to every other platform user
# (observed: a colleague could not install a dsh plugin that lived under
# /mnt/shared/califra-dsh).
# The patch makes a new file follow the process umask — the same rule as
# fs.writeFile, a shell redirect, or the Data Manager's own uploads — while an
# overwrite keeps the target's existing mode. With the fleet's umask 022 that is
# 0644 (readable, not writable, by others); an operator who wants private files
# sets umask 077 and gets 0600 back. GUARDED: a missing expression, a second
# occurrence, or a file that still lacks the marker fails the build.
# 2026-12-21 (0.3.0-rc.4 prep): upstream MOVED the write path out of
# @deepseek-ai/dsh-fs-local/lib/index.js into the shared
# @deepseek-ai/dsh-util-file-operations/lib/index.js. Its fileOperation()
# `case "write"` calls publish() with mode=undefined for a NEW file, and
# publish() only chmods when mode is defined — so the staging file's 0o600
# would survive. Patch that call site instead: new files get the umask-derived
# 0o666 & ~umask, overwrites keep the target's existing mode.
RUN FS="$(find /opt/dsh/npm/lib/node_modules -path '*@deepseek-ai/dsh-util-file-operations/lib/index.js' -print)" \
 && { test -n "$FS" || { echo "dsh-web-helm: no dsh-util-file-operations/lib/index.js under /opt/dsh/npm" >&2; exit 1; }; } \
 && EXPR='existing === null [?] void 0 : Number\(existing\.mode & 511n\)' \
 && MARKER='existing === null ? (0o666 \& ~process.umask()) : Number(existing.mode \& 511n) /* dsh-web-helm: new files follow the umask */' \
 && for f in $FS; do \
      if grep -Eq "$EXPR" "$f"; then \
        N="$(grep -Eo "$EXPR" "$f" | wc -l | tr -d ' ')"; \
        [ "$N" = "1" ] || { echo "dsh-web-helm: $N write-mode expressions in $f (expected 1)" >&2; exit 1; }; \
        sed -E -i "s#$EXPR#$MARKER#" "$f"; \
      fi; \
      grep -Fq 'dsh-web-helm: new files follow the umask' "$f" \
        || { echo "dsh-web-helm: write-mode patch missing in $f - upstream changed the expression" >&2; exit 1; }; \
    done \
 && echo "dsh-web-helm: new files follow the umask"

# --- uv + ttyd under /opt/dsh/bin ---
# Same ttyd asset selection as the router's init container (x86_64/aarch64;
# the g2 fleet is amd64). ttyd version mirrors templates/configmap-router.yaml.
RUN curl -LsSf https://astral.sh/uv/install.sh | UV_INSTALL_DIR=/opt/dsh/bin sh \
 && arch="$(uname -m)" \
 && case "$arch" in \
      x86_64|amd64) ttyd_asset=ttyd.x86_64 ;; \
      aarch64|arm64) ttyd_asset=ttyd.aarch64 ;; \
      *) echo "unsupported architecture for ttyd: $arch" >&2; exit 1 ;; \
    esac \
 && curl -fsSL --retry 3 -o /opt/dsh/bin/ttyd \
      "https://github.com/tsl0922/ttyd/releases/download/${TTYD_VERSION}/${ttyd_asset}" \
 && chmod 0755 /opt/dsh/bin/ttyd \
 && ln -sf /opt/dsh/bin/uv /usr/local/bin/uv \
 && ln -sf /opt/dsh/bin/uvx /usr/local/bin/uvx

# --- helm under /opt/dsh/bin (chart packaging from the pod terminal) ---------
# OFFLINE scope only: `helm package` / `helm template` / `helm lint`. User
# pods carry no kubeconfig/ServiceAccount (only the router and the cleanup
# hook do), so there is nothing for `helm upgrade` to authenticate with —
# deploys stay on the deploy host. Pinned to the helm 3 line (see the
# HELM_VERSION ARG comment). Same guarded asset selection as ttyd above
# (the g2 fleet is amd64).
RUN arch="$(uname -m)" \
 && case "$arch" in \
      x86_64|amd64) helm_asset=linux-amd64 ;; \
      aarch64|arm64) helm_asset=linux-arm64 ;; \
      *) echo "unsupported architecture for helm: $arch" >&2; exit 1 ;; \
    esac \
 && curl -fsSL --retry 3 -o /tmp/helm.tgz \
      "https://get.helm.sh/helm-v${HELM_VERSION}-${helm_asset}.tar.gz" \
 && tar -xzf /tmp/helm.tgz -C /tmp \
 && install -m 0755 "/tmp/${helm_asset}/helm" /opt/dsh/bin/helm \
 && rm -rf /tmp/helm.tgz "/tmp/${helm_asset}" \
 && ln -sf /opt/dsh/bin/helm /usr/local/bin/helm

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
RUN mkdir -p /opt/openwork/vendor/monaco \
     && npm pack "monaco-editor@${MONACO_VERSION}" --pack-destination /tmp >/dev/null \
     && tar -xzf "/tmp/monaco-editor-${MONACO_VERSION}.tgz" -C /opt/openwork/vendor/monaco --strip-components=1 \
     && rm -f "/tmp/monaco-editor-${MONACO_VERSION}.tgz" \
     && test -f /opt/openwork/vendor/monaco/min/vs/loader.js \
     && echo "${MONACO_VERSION}" > /opt/openwork-monaco-version

# --- Jupyter kernel for the Data Manager notebooks (Tier B) ---
# nbkernel.py (Tier A) needs nothing; nbjupyter.py drives a real ipykernel and
# therefore needs jupyter_client + pyzmq, and the KERNEL needs ipykernel in the
# interpreter it runs under. numpy/pandas/matplotlib make a notebook useful out
# of the box; extra packages belong in a venv, which the picker offers.
ARG JUPYTER_PACKAGES="jupyter_client ipykernel pyzmq numpy pandas matplotlib"
RUN rm -f /usr/lib/python*/EXTERNALLY-MANAGED \
     && python3 -m pip install --no-cache-dir --break-system-packages ${JUPYTER_PACKAGES} \
     && python3 -c "import jupyter_client, ipykernel, zmq, numpy, pandas, matplotlib; print('jupyter stack ok')" \
     && echo "${JUPYTER_PACKAGES}" > /opt/openwork-jupyter-version
