#!/usr/bin/env bash
# =============================================================================
# Release automation for the SeaweedFS PCAI package.
#
#   ./automation.sh <version> [options]
#
# Publishes the two chart-side images where the rest of the fleet publishes:
#   ghcr.io/ai-solution-eng/seaweedfs-filer-gate:v<version>
#   ghcr.io/ai-solution-eng/seaweedfs-mcp:v<version>
# The upstream SeaweedFS image is NOT touched (it is chrislusf/seaweedfs:4.55).
#
# Steps, in order:
#   1. bump  — Chart.yaml `version:` and the two CHART-SIDE image refs
#              (filerGate.image.*, mcp.image.*) in values.yaml, the two shipped
#              profiles and any helm/local site file.
#   2. build — docker build both chart-side images.
#   3. push  — docker push them (unless --no-push).
#   4. package — helm package, normalised to seaweedfs-<version>.tar.gz.
#   5. test  — tests/run_all.sh, INCLUDING the check that the packaged tarball
#              matches the tree. A failed test removes the artifact it just made.
#   6. prune — delete older archives of this chart (only after the suite passes).
#
# Options:
#   --no-build      skip docker build (images already published for this version)
#   --no-push       build only; do not push
#   --skip-tests    package without running the suite (not recommended)
#   --no-prune      keep older chart archives (default: prune, like every other
#                   automation.sh in the fleet — prune_charts.py keeps the highest
#                   version per chart name and deletes the rest)
#   --dry-run       show the bump diff, change nothing, build nothing
#   -h | --help     this text
#
# Environment:
#   REGISTRY   registry + org path for the chart-side images.
#              Default: ghcr.io/ai-solution-eng (the fleet's package registry).
#              Override for an air-gapped PCAI unit, e.g.
#                REGISTRY=172.28.1.64/ezmeral-common ./automation.sh 0.3.0
#   TAG_PREFIX tag prefix for the images. Default: v  (fleet style, v0.3.0).
#              Set TAG_PREFIX= for bare tags.
#   PLATFORM   optional docker --platform, e.g. linux/amd64 (building on arm).
#
# Pushing uses `docker buildx build --push`, the same command every other
# automation.sh in the fleet uses. Pushing to GHCR needs a CLASSIC personal access
# token with write:packages, logged in once per machine:
#   echo $GH_PAT | docker login ghcr.io -u <gh-user> --password-stdin
# (fine-grained PATs are not supported by GHCR; a gh CLI token needs
#  `gh auth refresh -h github.com -s write:packages` first)
# The GHCR packages are PUBLIC: pulls are anonymous, so the cluster needs no
# image pull secret. imagePullSecrets in the values is for a private mirror only.
#
# WHY THIS DOES NOT CALL bump_version.sh: this chart's `appVersion` and the
# upstream `image.tag` are the SeaweedFS release (4.55), not the chart version.
# bump_version.sh bumps every top-level tag: and appVersion to the release, which
# would point the chart at a SeaweedFS image that does not exist. Chart version
# and app version move independently here, so the bump is targeted.
# =============================================================================
set -euo pipefail
cd "$(dirname "$0")"

VERSION=""
DO_BUILD=1; DO_PUSH=1; DO_TESTS=1; DO_PRUNE=1; DRY_RUN=0

usage() { sed -n '2,40p' "$0" | sed 's/^# \{0,1\}//'; }

for arg in "$@"; do
  case "$arg" in
    --no-build) DO_BUILD=0 ;;
    --no-push)  DO_PUSH=0 ;;
    --skip-tests) DO_TESTS=0 ;;
    --prune)    DO_PRUNE=1 ;;   # default; accepted for symmetry
    --no-prune) DO_PRUNE=0 ;;
    --dry-run)  DRY_RUN=1 ;;
    -h|--help)  usage; exit 0 ;;
    -*) echo "unknown option: $arg" >&2; usage; exit 2 ;;
    *)  VERSION="$arg" ;;
  esac
done

if [ -z "$VERSION" ]; then usage; exit 2; fi
if ! [[ "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  echo "version must look like X.Y.Z (got: $VERSION)" >&2; exit 2
fi

REGISTRY="${REGISTRY:-ghcr.io/ai-solution-eng}"
TAG_PREFIX="${TAG_PREFIX-v}"
TAG="${TAG_PREFIX}${VERSION}"
PLATFORM="${PLATFORM:-}"
GATE_REPO="seaweedfs-filer-gate"
MCP_REPO="seaweedfs-mcp"
GATE_REF="${REGISTRY}/${GATE_REPO}:${TAG}"
MCP_REF="${REGISTRY}/${MCP_REPO}:${TAG}"

echo "==> SeaweedFS PCAI package ${VERSION} (image tag ${TAG})"
echo "    gate image: ${GATE_REF}"
echo "    mcp  image: ${MCP_REF}"

# ---------------------------------------------------------------------------
# 1. bump
# ---------------------------------------------------------------------------
echo "==> Bumping chart version and chart-side image refs"
# An empty array expands to nothing under "${BUMP_ARGS[@]}" even with set -u
# (bash >= 4.4), so no unquoted expansion is ever needed here.
BUMP_ARGS=()
if [ "$DRY_RUN" -eq 1 ]; then BUMP_ARGS=(--check); fi
python3 - "$VERSION" "$REGISTRY" "$TAG" "${BUMP_ARGS[@]}" <<'PYBUMP'
import re, sys, pathlib

version, registry, tag = sys.argv[1], sys.argv[2], sys.argv[3]
check_only = '--check' in sys.argv

root = pathlib.Path('.')
chart = root / 'helm' / 'Chart.yaml'
changed = []

def rewrite(path, fn):
    text = path.read_text()
    new = fn(text)
    if new != text:
        changed.append(str(path))
        if not check_only:
            path.write_text(new)

# Chart.yaml: the TOP-LEVEL version only. appVersion stays on the SeaweedFS release.
def bump_chart(text):
    return re.sub(r'(?m)^version:\s*.*$', f'version: {version}', text, count=1)

rewrite(chart, bump_chart)

# values files: only inside filerGate.image / mcp.image.
BLOCKS = ('filerGate', 'mcp')

def bump_values(text):
    lines = text.splitlines(keepends=True)
    top = None
    in_image = False
    out = []
    for line in lines:
        stripped = line.rstrip('\n')
        m_top = re.match(r'^([A-Za-z][\w-]*):', stripped)
        if m_top:
            top = m_top.group(1)
            in_image = False
        elif re.match(r'^  image:\s*$', stripped):
            in_image = top in BLOCKS
        elif re.match(r'^  [A-Za-z]', stripped):
            in_image = False
        if in_image:
            m = re.match(r'^(    (registry|repository|tag):\s*)(\S.*)$', stripped)
            if m:
                key, old = m.group(2), m.group(3).strip()
                quoted = old.startswith('"') and old.endswith('"')
                new = {'registry': registry, 'repository': top_repo(top), 'tag': tag}[key]
                new_tok = f'"{new}"' if quoted else new
                if old != new_tok:
                    line = f'{m.group(1)}{new_tok}' + ('\n' if line.endswith('\n') else '')
        out.append(line)
    return ''.join(out)

def top_repo(block):
    return 'seaweedfs-filer-gate' if block == 'filerGate' else 'seaweedfs-mcp'

files = [root / 'helm' / 'values.yaml']
files += sorted((root / 'helm' / 'values-examples').glob('*.yaml'))
files += sorted((root / 'helm' / 'local').glob('values*.yaml'))
for path in files:
    if path.is_file():
        rewrite(path, bump_values)

if changed:
    for name in changed:
        print(('would update  ' if check_only else 'updated  ') + name)
else:
    print('already at ' + version + ' / ' + tag + ' — nothing to change')
PYBUMP

if [ "$DRY_RUN" -eq 1 ]; then
  echo "==> dry run: stopping before build/package"
  exit 0
fi

# ---------------------------------------------------------------------------
# 1c. file modes
# ---------------------------------------------------------------------------
# Tools that create files land them 600, which makes a script unrunnable for
# anyone but its owner and ships odd modes inside the packaged chart. Normalise
# on every release: scripts 755, everything else 644 - EXCEPT helm/local/*, which
# holds site values that may carry credentials and stays 600.
echo "==> Normalising file modes"
find helm documentation tests gate mcp -type f ! -path "helm/local/*" -exec chmod 644 {} + 2>/dev/null || true
find helm/local -type f -name "values*.yaml" -exec chmod 600 {} + 2>/dev/null || true
chmod 644 pytest.ini README.md .gitignore 2>/dev/null || true
# Executables LAST: the blanket pass above must not win over these.
chmod 755 automation.sh tests/run_all.sh tests/oidc/verify_sts.py test_s3_boto3.py 2>/dev/null || true


# ---------------------------------------------------------------------------
# 1b. test toolchain preflight — fail before a build, not after a push
# ---------------------------------------------------------------------------
if [ "$DO_TESTS" -eq 1 ]; then
  PREFLIGHT_PY="${PYTHON:-}"
  if [ -z "$PREFLIGHT_PY" ]; then
    for cand in python3.14 python3.13 python3.12 python3; do
      if command -v "$cand" >/dev/null 2>&1 && "$cand" -c "import pytest" >/dev/null 2>&1; then
        PREFLIGHT_PY="$cand"; break
      fi
    done
  fi
  if [ -z "$PREFLIGHT_PY" ] || ! "$PREFLIGHT_PY" -c "import pytest" >/dev/null 2>&1; then
    cat >&2 <<MSG

The test toolchain is not usable from this shell, so the suite would fail AFTER the
images were built and pushed.

  tried: ${PYTHON:-python3.14, python3.13, python3.12, python3}

Fix one of these, then re-run:
  * activate the env that has the test toolchain (conda activate <env>), or
  * PYTHON=/path/to/python3 ./automation.sh <version>, or
  * <that python> -m pip install pytest pytest-asyncio, or
  * ./automation.sh <version> --skip-tests   (packages without verifying)

MSG
    exit 2
  fi
  echo "==> test interpreter: $PREFLIGHT_PY"
fi

# ---------------------------------------------------------------------------
# 2-3. build and push
# ---------------------------------------------------------------------------
HAVE_BUILDX=0
if command -v docker >/dev/null 2>&1 && docker buildx version >/dev/null 2>&1; then
  HAVE_BUILDX=1
fi

push_denied_hint() {
  local ref="$1"
  local repo="${1#*/}"
  repo="${repo%:*}"
  cat >&2 <<HINT

"$ref" was refused.

A "denied" AFTER the layers were accepted (look for "Pushed"/"Mounted from" lines
above) is a GitHub permission on the PACKAGE, not a login problem: the credential
may write blobs but may not create or finalise this repository.

What the registry actually granted for it:
  curl -s -u "<gh-user>:<pat>" \
    "https://ghcr.io/token?service=ghcr.io&scope=repository:${repo}:push,pull" \
    | python3 -c 'import sys,json,base64 as b; t=json.load(sys.stdin)["token"].split(".")[1]; t+="="*(-len(t)%4); print(json.loads(b.urlsafe_b64decode(t)).get("access"))'
No "push" in the actions => the token is the problem:
  * GHCR needs a CLASSIC PAT with write:packages (+read:packages, +repo if private).
    Fine-grained PATs are not supported by GHCR.
  * If the org enforces SAML SSO the token must be authorised for it:
    GitHub > Settings > Developer settings > Tokens > Configure SSO.
  * A gh CLI token lacks the scope until: gh auth refresh -h github.com -s write:packages
"push" IS granted => the package itself is the problem: it may already exist and be
owned by another repo/account, or be linked to a repository you cannot write.
Ask an org owner for package admin, or push under a name nobody has taken yet.
Workaround that always works: ./automation.sh <version> --no-push
HINT
}

build_image() {
  local ref="$1" ctx="$2"
  local platform_arg=()
  if [ -n "$PLATFORM" ]; then platform_arg=(--platform "$PLATFORM"); fi

  # Fleet shape: every other automation.sh in the fleet pushes with
  # `buildx build --push`. The classic `docker build` + `docker push` pair is what
  # produced "denied" on a brand-new package, so it is only the fallback now.
  if [ "$DO_PUSH" -eq 1 ] && [ "$HAVE_BUILDX" -eq 1 ]; then
    echo "==> docker buildx build --push ${ref}"
    if ! docker buildx build "${platform_arg[@]}" -t "$ref" "$ctx" --push; then
      push_denied_hint "$ref"
      exit 1
    fi
    return
  fi

  echo "==> docker build ${ref}"
  docker build "${platform_arg[@]}" -t "$ref" "$ctx"
  if [ "$DO_PUSH" -eq 1 ]; then
    echo "==> docker push ${ref}"
    if ! docker push "$ref"; then
      push_denied_hint "$ref"
      exit 1
    fi
  fi
}

if [ "$DO_BUILD" -eq 1 ]; then
  command -v docker >/dev/null || { echo "docker is required to build images" >&2; exit 2; }
  docker info >/dev/null 2>&1 || { echo "docker daemon is not reachable" >&2; exit 2; }
  build_image "$GATE_REF" gate
  build_image "$MCP_REF" mcp
else
  echo "==> --no-build: assuming ${GATE_REF} and ${MCP_REF} are already published"
fi

# ---------------------------------------------------------------------------
# 4. package
# ---------------------------------------------------------------------------
echo "==> Packaging helm chart"
helm lint helm
helm package helm -d .
if [ -f "seaweedfs-${VERSION}.tgz" ]; then
  mv "seaweedfs-${VERSION}.tgz" "seaweedfs-${VERSION}.tar.gz"
fi
ARTIFACT="seaweedfs-${VERSION}.tar.gz"
# The import path expects a .tar.gz at mode 775; do not rely on umask or on what
# helm happens to create.
chmod 775 "$ARTIFACT"
ls -l "$ARTIFACT"

# ---------------------------------------------------------------------------
# 5. test (the suite also proves the tarball matches the tree)
# ---------------------------------------------------------------------------
if [ "$DO_TESTS" -eq 1 ]; then
  echo "==> Running the full verification suite"
  if ! bash tests/run_all.sh; then
    echo ""
    echo "!! tests failed — removing the artifact this run produced: ${ARTIFACT}"
    rm -f "$ARTIFACT"
    exit 1
  fi
else
  echo "==> --skip-tests: NOT verified. The artifact test would have checked ${ARTIFACT}."
fi

if [ "$DO_PRUNE" -eq 1 ]; then
  echo "==> Pruning older chart archives (keeping the highest version)"
  python3 prune_charts.py
  ls -1 seaweedfs-*.tar.gz 2>/dev/null | sed 's/^/    kept: /'
else
  echo "==> --no-prune: keeping older archives"
  ls -1 seaweedfs-*.tar.gz 2>/dev/null | sed 's/^/    kept: /'
fi

cat <<EOF

==================== ${VERSION} packaged ====================
artifact   ${ARTIFACT}
gate image ${GATE_REF}
mcp  image ${MCP_REF}

Rollout:
  1. Import ${ARTIFACT} into PCAI (Tools & Frameworks > Import Framework).
  2. Paste the site values file. On PCAI the pasted values REPLACE values.yaml,
     so re-paste the whole file — a stale one now fails the render by design
     (helm/values.schema.json names the missing block).
  3. The GHCR packages are public — anonymous pulls, no pull secret needed.
     Set imagePullSecrets only if you mirror to a registry that authenticates.
  4. Upgrade the release. PVCs and the filer's LevelDB are untouched; see
     documentation/UPGRADE.md for what restarts and what does not.
  5. Run the not-yet-run rows of documentation/VERIFICATION.md section 12.
EOF