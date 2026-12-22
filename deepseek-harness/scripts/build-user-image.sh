#!/usr/bin/env bash
# Build (and optionally push) the baked DeepSeek Harness user image.
#
# The image bakes the apt toolchain, @deepseek-ai/dsh, pnpm, uv, ttyd, helm,
# Monaco and the Jupyter stack so user pods stop installing everything at boot.
# See docker/user/Dockerfile for the design contract (artifacts under /opt/dsh,
# guarded fallbacks). There is NO Docker daemon/client and no image-build
# tooling in this image: the Docker CLI/buildx plugin and the dockerbuild
# wrapper were removed in the 0.2.2-rc.5-r2 security-hardening release. Build
# images on a build host (this script) or in CI, not from inside an agent pod.
#
# Usage:
#   scripts/build-user-image.sh                            # build for linux/amd64,
#                                                          # tag <dsh.version>-r2
#   scripts/build-user-image.sh --rev 3 --push             # bump image revision
#   scripts/build-user-image.sh --tag 0.3.0-rc.4-r2 --push # explicit tag
#   scripts/build-user-image.sh --values values-g2.yaml --push
#
# Sources of truth (kept in sync automatically):
#   - apt package list:  provisioning.aptPackages in the selected values file
#   - dsh npm version:   dsh.version in the selected values file — ALSO the
#                        base of the default image tag (tag == dsh.version-r<rev>,
#                        so a dsh.version bump and an image rebuild stay coupled)
#   - pnpm version:      provisioning.pnpmVersion in the selected values file
#                        (default 9.15.9)
#   - helm version:      --helm-version flag, else provisioning.helmVersion in
#                        the selected values file, else 3.22.0
#   - ttyd version:      --ttyd-version flag (default 1.7.7; must mirror the
#                        ttydVersion const in templates/configmap-router.yaml)
#   - image tag:         <dsh.version>-r<rev> (no -dind flavour); override with
#                        --tag or bump --rev — an app version or image change
#                        mints a new tag; keep images.user / images.init in
#                        values.yaml in step with it
#
# PROXY SUPPORT (behind a corporate proxy / remote or DinD daemon):
#   Nothing proxy-related is stored in this repo. The script reads the standard
#   HTTP_PROXY / HTTPS_PROXY / NO_PROXY (or lowercase) variables FROM THE
#   ENVIRONMENT at run time and forwards them as build-args — Docker's implicit
#   proxy forwarding does not reliably reach RUN steps when the daemon is remote
#   or Docker-in-Docker (symptom: daemon-level pulls work, apt/npm/curl time
#   out). Values are NEVER echoed, so a proxy URL carrying credentials cannot
#   leak into CI logs or a committed file. NO_PROXY is always extended with
#   127.0.0.1, ::1 and localhost so buildx's own gRPC dial to the daemon is
#   never proxied.
#
#   When a proxy is set the script also adds `--network host`, because the
#   build container's default bridge cannot reach the corporate proxy. Pass
#   --no-network-host to suppress it (e.g. on Docker Desktop/macOS, where it is
#   unsupported).
#
#     export HTTP_PROXY=http://hpeproxy.its.hpecorp.net:8080
#     export HTTPS_PROXY=http://hpeproxy.its.hpecorp.net:8080
#     export NO_PROXY='.cluster.local,.svc,10.0.0.0/8,172.0.0.0/8,127.0.0.1,localhost'
#     scripts/build-user-image.sh --values values-g2.yaml --push
#
#   Build without --push loads the image into the docker daemon, so it can be
#   smoke-tested with scripts/test-user-image.sh and pushed separately.
set -euo pipefail

# Resolve the script path BEFORE cd: usage()/--help prints the header block
# from this file, and a relative $0 would no longer resolve after the cd.
SCRIPT_PATH="$(cd "$(dirname "$0")" && pwd)/$(basename "$0")"
cd "$(dirname "$0")/.."

VALUES="values.yaml"
TAG=""
IMAGE_REV="2"
TTYD_VERSION="1.7.7"
HELM_VERSION=""
PLATFORM="linux/amd64"
IMAGE_REPO="ghcr.io/ai-solution-eng/deepseek-harness"
PUSH=0
LOAD=0
# 1 = allow '--network host' when a proxy is configured (default). Set 0 with
# --no-network-host on Docker Desktop/macOS, which does not support it.
NETWORK_HOST=1

usage() {
  # Print the header comment block (everything above 'set -euo pipefail'),
  # so the proxy section is included automatically as the header grows.
  sed -n '2,/^set -euo pipefail$/p' "$SCRIPT_PATH" | sed '$d' | sed 's/^# \{0,1\}//'
  exit 1
}

while [ $# -gt 0 ]; do
  case "$1" in
    --tag) TAG="$2"; shift 2 ;;
    --rev) IMAGE_REV="$2"; shift 2 ;;
    --values) VALUES="$2"; shift 2 ;;
    --ttyd-version) TTYD_VERSION="$2"; shift 2 ;;
    --helm-version) HELM_VERSION="$2"; shift 2 ;;
    --platform) PLATFORM="$2"; shift 2 ;;
    --repo) IMAGE_REPO="$2"; shift 2 ;;
    --push) PUSH=1; shift ;;
    --load) LOAD=1; shift ;;
    --no-network-host) NETWORK_HOST=0; shift ;;
    -h|--help) usage ;;
    *) echo "unknown arg: $1" >&2; usage ;;
  esac
done

if [ ! -f "$VALUES" ]; then
  echo "ERROR: values file not found: $VALUES" >&2
  exit 1
fi

# Resolve the docker CLI (non-interactive shells often have a minimal PATH —
# on macOS Docker Desktop installs to /usr/local/bin/docker).
DOCKER="$(command -v docker || true)"
if [ -z "$DOCKER" ]; then
  for candidate in /usr/local/bin/docker /opt/homebrew/bin/docker "$HOME/.docker/bin/docker"; do
    if [ -x "$candidate" ]; then DOCKER="$candidate"; break; fi
  done
fi
if [ -z "$DOCKER" ]; then
  echo "ERROR: docker CLI not found (install Docker Desktop or add docker to PATH)" >&2
  exit 1
fi
# Credential helpers (docker-credential-*) live next to the CLI and in
# Homebrew — non-interactive PATHs miss them, which breaks registry auth
# during metadata pulls. Export a PATH that can resolve them.
DOCKER_BIN_DIR="$(dirname "$DOCKER")"
export PATH="$DOCKER_BIN_DIR:/usr/local/bin:/opt/homebrew/bin:$PATH"

# Section-aware values parsing: `version:` also appears in other sections, so
# grab the first two-space-indented key AFTER the section header. Handles
# surrounding quotes and inline YAML comments.
read_section_value() {
  local section="$1" key="$2"
  awk -v section="$section" -v key="$key" '
    $0 ~ "^" section ":" { insec = 1; next }
    insec && /^[^ ]/   { insec = 0 }
    insec && $0 ~ "^  " key ":" {
      sub("^  " key ":[[:space:]]*", "")
      sub(/[[:space:]]+#.*$/, "")
      gsub(/^[[:space:]]+|[[:space:]]+$/, "")
      gsub(/^"/, ""); gsub(/"[[:space:]]*$/, "")
      print; exit
    }
  ' "$VALUES"
}

# provisioning.aptPackages — the single source of truth for the apt list
# (quoted single-line string in values.yaml / values-g2.yaml).
APT_PACKAGES="$(read_section_value provisioning aptPackages)"
if [ -z "$APT_PACKAGES" ]; then
  echo "ERROR: could not parse provisioning.aptPackages from $VALUES" >&2
  exit 1
fi

# dsh.version — npm package version baked into the image, and the base of the
# default image tag (tag == dsh.version-r<rev> keeps rebuilds + bumps coupled).
DSH_VERSION="$(read_section_value dsh version)"
if [ -z "$DSH_VERSION" ]; then
  echo "ERROR: could not parse dsh.version from $VALUES" >&2
  exit 1
fi
# provisioning.pnpmVersion — mirrors docker/user/Dockerfile's ARG PNPM_VERSION
# and the router's init-container fallback, so all three stay on one version.
PNPM_VERSION="$(read_section_value provisioning pnpmVersion)"
PNPM_VERSION="${PNPM_VERSION:-9.15.9}"
# helm: --helm-version wins, else provisioning.helmVersion from values, else
# the script default (mirrors Dockerfile ARG HELM_VERSION).
if [ -z "$HELM_VERSION" ]; then
  HELM_VERSION="$(read_section_value provisioning helmVersion)"
fi
HELM_VERSION="${HELM_VERSION:-3.22.0}"

TAG="${TAG:-${DSH_VERSION}-r${IMAGE_REV}}"

echo "==> values:        $VALUES"
echo "==> dsh.version:   $DSH_VERSION"
echo "==> image revision: r$IMAGE_REV"
echo "==> ttyd version:  $TTYD_VERSION"
echo "==> helm version:  $HELM_VERSION"
echo "==> pnpm version:  $PNPM_VERSION"
echo "==> apt packages:  $APT_PACKAGES"
echo "==> image:         ${IMAGE_REPO}:${TAG} (${PLATFORM})"

# --- Proxy (environment only; never stored in the repo) ---------------------
# Forward the whole family EXPLICITLY as build args. BuildKit's implicit
# forwarding does not reliably reach RUN steps when the daemon is remote or
# Docker-in-Docker — the symptom is exactly "image pulls work, apt/npm/curl time
# out": the apt step dials deb.debian.org directly and fails with
# "Failed to fetch ... connection timed out", then "Unable to locate package".
# Only explicit --build-arg values are guaranteed to be in the RUN environment.
# The VALUES ARE NEVER ECHOED: a proxy URL may carry credentials
# (http://user:pass@host) and this script's output routinely lands in CI logs
# and chat transcripts.
PROXY_HTTP="${HTTP_PROXY:-${http_proxy:-}}"
PROXY_HTTPS="${HTTPS_PROXY:-${https_proxy:-}}"
PROXY_BYPASS="${NO_PROXY:-${no_proxy:-}}"
# Remember which variables the CALLER actually set, so the status line does not
# claim NO_PROXY came "from environment" when the script merely synthesised it.
PROXY_FROM_ENV=""
[ -n "$PROXY_HTTP" ] && PROXY_FROM_ENV="${PROXY_FROM_ENV}HTTP_PROXY "
[ -n "$PROXY_HTTPS" ] && PROXY_FROM_ENV="${PROXY_FROM_ENV}HTTPS_PROXY "
[ -n "$PROXY_BYPASS" ] && PROXY_FROM_ENV="${PROXY_FROM_ENV}NO_PROXY "

PROXY_ARGS=()
if [ -n "$PROXY_HTTP" ] || [ -n "$PROXY_HTTPS" ]; then
  # buildx dials the daemon itself; that dial must never go through the proxy.
  for _extra in 127.0.0.1 ::1 localhost; do
    case ",${PROXY_BYPASS}," in
      *",${_extra},"*) ;;
      *) PROXY_BYPASS="${PROXY_BYPASS:+${PROXY_BYPASS},}${_extra}" ;;
    esac
  done
  if [ -n "$PROXY_HTTP" ]; then
    PROXY_ARGS+=(--build-arg "HTTP_PROXY=$PROXY_HTTP" --build-arg "http_proxy=$PROXY_HTTP")
  fi
  if [ -n "$PROXY_HTTPS" ]; then
    PROXY_ARGS+=(--build-arg "HTTPS_PROXY=$PROXY_HTTPS" --build-arg "https_proxy=$PROXY_HTTPS")
  fi
  PROXY_ARGS+=(--build-arg "NO_PROXY=$PROXY_BYPASS" --build-arg "no_proxy=$PROXY_BYPASS")
  if [ "$NETWORK_HOST" = 1 ]; then
    PROXY_ARGS+=(--network host)
  fi
  # Report only WHICH variables the caller set — never their values.
  echo "==> proxy:         enabled from environment (${PROXY_FROM_ENV% }) — values not printed"
  if [ -z "${NO_PROXY:-${no_proxy:-}}" ]; then
    echo "                   NO_PROXY was unset; forwarding only the loopback bypass list"
  fi
  if [ "$NETWORK_HOST" = 1 ]; then
    echo "                   --network host added (remote/DinD bridge cannot reach the proxy)"
  else
    echo "                   --network host NOT added (--no-network-host)"
  fi
else
  echo "==> proxy:         none (HTTP_PROXY/HTTPS_PROXY unset) — direct build"
  if [ -n "$PROXY_BYPASS" ]; then
    echo "                   NO_PROXY is set but no proxy is; not forwarding it"
  fi
fi
echo

BUILD_ARGS=(
  --platform "$PLATFORM"
  --build-arg "DSH_VERSION=${DSH_VERSION}"
  --build-arg "TTYD_VERSION=${TTYD_VERSION}"
  --build-arg "HELM_VERSION=${HELM_VERSION}"
  --build-arg "APT_PACKAGES=${APT_PACKAGES}"
  --build-arg "PNPM_VERSION=${PNPM_VERSION}"
  -t "${IMAGE_REPO}:${TAG}"
)
[ "${#PROXY_ARGS[@]}" -gt 0 ] && BUILD_ARGS+=("${PROXY_ARGS[@]}")
[ "$PUSH" = 1 ] && BUILD_ARGS+=(--push)
[ "$LOAD" = 1 ] && BUILD_ARGS+=(--load)

"$DOCKER" buildx build "${BUILD_ARGS[@]}" docker/user

if [ "$PUSH" != 1 ]; then
  echo
  echo "==> Built ${IMAGE_REPO}:${TAG} locally. Push with:"
  # Point at the script rather than printing a raw docker command that would
  # silently omit the proxy build-args above (and must never echo a proxy URL).
  echo "    scripts/build-user-image.sh --values ${VALUES} --rev ${IMAGE_REV} --push"
  echo "    (same versions/apt list; re-runs the build and pushes it)"
  echo "    or push the already-built image: docker push ${IMAGE_REPO}:${TAG}"
fi
