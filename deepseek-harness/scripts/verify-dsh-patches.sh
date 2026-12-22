#!/usr/bin/env bash
# Verify the chart's dsh source patches against a published npm release
# BEFORE spending minutes on an image build.
#
# Why this exists: the user image applies guarded source patches to the dsh
# npm tree (docker/user/Dockerfile). Upstream reorganises those files between
# releases, which breaks the build at step 4/9 after a ~145s build. This
# script downloads the tarballs and re-runs the SAME guards in seconds.
#
#   ./scripts/verify-dsh-patches.sh                 # version from values.yaml
#   ./scripts/verify-dsh-patches.sh 0.2.1-rc.2      # explicit version
#   ./scripts/verify-dsh-patches.sh --values values-g2.yaml
#
# Exit 0 = every guard passes (safe to build). Exit 1 = at least one patch no
# longer applies (fix the Dockerfile patch before building).
set -uo pipefail
SELF="$(cd "$(dirname "$0")" 2>/dev/null && pwd)/$(basename "$0")"
cd "$(dirname "$0")/.."

VALUES="values.yaml"
VERSION=""
WORKDIR=""

usage() {
  sed -n '2,16p' "$SELF"
  exit 1
}

while [ $# -gt 0 ]; do
  case "$1" in
    --values) [ $# -ge 2 ] || { echo "error: --values needs a value" >&2; exit 2; }; VALUES="$2"; shift 2 ;;
    -h|--help) usage ;;
    -*) echo "unknown arg: $1" >&2; usage ;;
    *) VERSION="$1"; shift ;;
  esac
done

if [ -z "$VERSION" ]; then
  VERSION="$(grep -E '^  version:' "$VALUES" | head -1 | sed -e 's/^  version:[[:space:]]*//' -e 's/^"//' -e 's/"[[:space:]]*$//')"
fi
if [ -z "$VERSION" ]; then
  echo "ERROR: could not determine dsh.version (pass it as an argument)" >&2
  exit 1
fi

# Temp dir: prefer mktemp, but fall back to a repo-local scratch dir for
# restricted environments (CI sandboxes, locked-down TMPDIR) where mktemp
# cannot create anything.
WORKDIR="$(mktemp -d 2>/dev/null || true)"
if [ -z "$WORKDIR" ] || [ ! -d "$WORKDIR" ]; then
  WORKDIR="$(pwd)/.verify-dsh-patches.$$"
  mkdir -p "$WORKDIR" || { echo "ERROR: cannot create a temp dir" >&2; exit 1; }
fi
cleanup() { rm -rf "$WORKDIR"; }
trap cleanup EXIT

REGISTRY="https://registry.npmjs.org"
FAILED=0
CHECKED=0
SKIPPED=0

say()  { printf '%s\n' "$*"; }
ok()   { printf '  \033[32mPASS\033[0m %s\n' "$*"; CHECKED=$((CHECKED + 1)); }
bad()  { printf '  \033[31mFAIL\033[0m %s\n' "$*"; FAILED=$((FAILED + 1)); }
skip() { SKIPPED=$((SKIPPED + 1)); printf '  \033[33mSKIP\033[0m %s\n' "$*"; }

# fetch <pkg> <version> <destdir> — download and extract one npm tarball.
fetch() {
  local pkg="$1" ver="$2" dest="$3"
  local url="$REGISTRY/$(echo "$pkg" | sed 's#/#%2F#')/-/$(basename "$pkg")-$ver.tgz"
  mkdir -p "$dest"
  if ! curl -fsSL --retry 2 --max-time 120 -o "$dest/pkg.tgz" "$url"; then
    return 1
  fi
  tar -xzf "$dest/pkg.tgz" -C "$dest" || return 1
  return 0
}

say "==> verifying dsh source patches for @deepseek-ai/dsh@${VERSION}"
say ""

# ---------------------------------------------------------------- root pkg --
if ! fetch "@deepseek-ai/dsh" "$VERSION" "$WORKDIR/dsh"; then
  say "ERROR: could not download @deepseek-ai/dsh@${VERSION} from npm" >&2
  exit 1
fi
ROOT="$WORKDIR/dsh/package"
say "==> resolved @deepseek-ai/dsh@${VERSION}"

# Node engine constraint: dsh itself declares none, but commander@15 requires
# >=22.12.0 and the image pins node:22.23.3-bookworm-slim. Report the floor so
# a future dependency bump that outgrows the pinned Node is caught here.
CMDR="$(python3 -c "
import json,sys
d=json.load(open('$ROOT/package.json'))
print(d.get('dependencies',{}).get('commander',''))
")"
say "==> commander requirement: ${CMDR:-<none>}"
NODE_FLOOR="$(python3 - "$CMDR" <<'PY'
import re, sys
spec = sys.argv[1] if len(sys.argv) > 1 else ''
m = re.search(r'(\d+)\.(\d+)\.(\d+)', spec)
print('%s.%s.%s' % m.groups() if m else '')
PY
)"
PINNED_NODE="$(grep -E '^FROM node:[0-9]' docker/user/Dockerfile | head -1 | sed -E 's/^FROM node:([0-9.]+)-.*/\1/')"
if [ -n "$NODE_FLOOR" ] && [ -n "$PINNED_NODE" ]; then
  if python3 -c "
import sys
def t(v): return tuple(int(x) for x in v.split('.')[:3])
sys.exit(0 if t('$PINNED_NODE') >= t('$NODE_FLOOR') else 1)"; then
    ok "node ${PINNED_NODE} satisfies commander >= ${NODE_FLOOR}"
  else
    bad "node ${PINNED_NODE} < commander requirement ${NODE_FLOOR} — bump the FROM line"
  fi
else
  skip "node floor undetermined (commander '${CMDR:-none}', pinned '${PINNED_NODE:-none}')"
fi

# --- dsh's own engine floor -------------------------------------------------
# The commander check above is NOT a substitute: it is a dependency's floor, and
# it PASSED on a Node-22 base for a release that declares engines.node >= 24.9.0.
# Releases without engines (<= 0.2.1-rc.2) report SKIP.
ENGINES_NODE="$(python3 -c "
import json
d=json.load(open('$ROOT/package.json'))
print((d.get('engines') or {}).get('node',''))
")"
say "==> engines.node requirement: ${ENGINES_NODE:-<none>}"
EN_FLOOR="$(printf '%s' "$ENGINES_NODE" | sed -n 's/[^0-9]*\([0-9][0-9]*\.[0-9][0-9]*\.[0-9][0-9]*\).*/\1/p')"
if [ -n "$EN_FLOOR" ] && [ -n "$PINNED_NODE" ]; then
  if python3 -c "
import sys
def t(v): return tuple(int(x) for x in v.split('.')[:3])
sys.exit(0 if t('$PINNED_NODE') >= t('$EN_FLOOR') else 1)"; then
    ok "node ${PINNED_NODE} satisfies engines.node ${ENGINES_NODE}"
  else
    bad "node ${PINNED_NODE} < engines.node ${ENGINES_NODE} - bump the FROM line in docker/user/Dockerfile"
  fi
else
  skip "engines.node undetermined ('${ENGINES_NODE:-none}', pinned '${PINNED_NODE:-none}')"
fi


# --------------------------------------------------- transitive patch target --
# The isLoopback patch targets @deepseek-ai/dsh-client-connection, pulled in by
# @deepseek-ai/dsh-web-app. Resolve it the way the image's node_modules tree
# would: fetch the holder at the SAME version and read its dependency spec.
HOLDER="@deepseek-ai/dsh-web-app"
say ""
say "==> resolving $HOLDER -> @deepseek-ai/dsh-client-connection"
if ! fetch "$HOLDER" "$VERSION" "$WORKDIR/holder"; then
  bad "could not download ${HOLDER}@${VERSION}"
else
  CC_SPEC="$(python3 -c "
import json
d=json.load(open('$WORKDIR/holder/package/package.json'))
print(d.get('dependencies',{}).get('@deepseek-ai/dsh-client-connection',''))
")"
  say "    spec: ${CC_SPEC:-<not a dependency>}"
  CC_VER="$(python3 - "$CC_SPEC" <<'PY'
import re, sys
spec = sys.argv[1] if len(sys.argv) > 1 else ''
# npm ranges are ~x / ^x / exact; dsh pins siblings to one exact version
m = re.search(r'(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?)', spec)
print(m.group(1) if m else '')
PY
)"
  if [ -z "$CC_VER" ]; then
    bad "cannot resolve a concrete version from '${CC_SPEC}'"
  elif ! fetch "@deepseek-ai/dsh-client-connection" "$CC_VER" "$WORKDIR/cc"; then
    bad "could not download @deepseek-ai/dsh-client-connection@${CC_VER}"
  else
    say "    version: ${CC_VER}"

    # ---- PATCH 1: isLoopback forced true (multi-user UI origin) -----------
    # Mirrors the Dockerfile RUN step exactly: EVERY lib/client*.js carrying an
    # `isLoopback:` assignment must end up marked.
    #
    # 0.2.2-rc.2 MINIFIED the browser bundle (client.browser.js 55,175 -> 40,691
    # bytes, lib/*.js.map added): the expression is unchanged, the whitespace is
    # not - `isLoopback:transport?.ownsHost===true||...` in the browser bundle vs
    # the spaced form in client.node.js. A literal match therefore hit
    # client.node.js ONLY and this script still reported PASS, while the bundle
    # that actually decides settings persistence in the UI would ship unpatched.
    EXPR_RE='isLoopback:[[:space:]]*transport\?\.[[:space:]]*ownsHost[[:space:]]*===[[:space:]]*true[[:space:]]*\|\|[[:space:]]*pageLocation[[:space:]]*===[[:space:]]*void[[:space:]]*0[[:space:]]*\|\|[[:space:]]*isLoopbackHostname\([[:space:]]*pageLocation\.hostname[[:space:]]*\)'
    MARKER='isLoopback: true /* dsh-web-helm: session-gated multi-user UI origin */'
    # Discover candidates with a glob (no find, no redirections) so this works
    # in locked-down shells where /dev/null itself is unwritable.
    CANDIDATES=""
    for f in "$WORKDIR/cc/package/lib"/client*.js; do
      [ -f "$f" ] && CANDIDATES="$CANDIDATES $f"
    done
    CANDIDATES="${CANDIDATES# }"
    if [ -z "$CANDIDATES" ]; then
      bad "patch 1 (isLoopback): no lib/client*.js in dsh-client-connection${CC_VER}"
    else
      TARGETS=""
      for f in $CANDIDATES; do
        if grep -Eq "$EXPR_RE" "$f"; then TARGETS="$TARGETS $f"; fi
      done
      TARGETS="${TARGETS# }"
      if [ -z "$TARGETS" ]; then
        bad "patch 1 (isLoopback): expression NOT found in: $(printf '%s ' $CANDIDATES)"
        say "       upstream changed the expression - update the Dockerfile patch"
      else
        say "       expression present in $(printf '%s\n' $TARGETS | wc -l | tr -d ' ') file(s); all must be patched"
      fi
      # Every candidate that decides isLoopback must be patchable, or already marked.
      for f in $CANDIDATES; do
        if grep -Fq 'isLoopback:' "$f"; then
          if grep -Fq "$MARKER" "$f" && grep -Eq "$EXPR_RE" "$f"; then
            bad "patch 1 (isLoopback): $(basename "$f") - partially patched: marker AND upstream expression present"
          elif grep -Eq "$EXPR_RE" "$f"; then
            COUNT="$(grep -Eo "$EXPR_RE" "$f" | wc -l | tr -d ' ')"
            if [ "$COUNT" = "1" ]; then
              ok "patch 1 (isLoopback): $(basename "$f") - exactly 1 occurrence, sed is unambiguous"
            else
              bad "patch 1 (isLoopback): $(basename "$f") - ${COUNT} occurrences - sed would only rewrite the first"
            fi
          elif grep -Fq "$MARKER" "$f"; then
            ok "patch 1 (isLoopback): $(basename "$f") - already marked"
          else
            bad "patch 1 (isLoopback): $(basename "$f") - carries an isLoopback assignment that is not the expected expression shape"
          fi
        fi
      done
    fi
  fi
fi

# ------------------------------------------------- patch 2 target (write mode) --
# v0.3.0-rc.4 MOVED the write path out of @deepseek-ai/dsh-fs-local into the
# shared @deepseek-ai/dsh-util-file-operations package. dsh-fs-local still
# provides the FileSystem and pins the exact version of the package that holds
# fileOperation(); resolve that spec, download it, and guard the write call site.
# New files pass mode=undefined to publish() (staging opens at 0o600), so the
# patch sets the mode from the process umask; an overwrite keeps the target's
# existing mode. Anything an agent writes into a shared PVC must be readable by
# every other platform user.
say ""
say "==> resolving @deepseek-ai/dsh-fs-local -> @deepseek-ai/dsh-util-file-operations (write mode)"
FS_SPEC="$(python3 -c "
import json
d=json.load(open('$ROOT/package.json'))
print(d.get('dependencies',{}).get('@deepseek-ai/dsh-fs-local',''))
")"
say "    fs-local spec: ${FS_SPEC:-<not a dependency>}"
FS_VER="$(printf '%s' "$FS_SPEC" | sed -n 's/.*\([0-9][0-9]*\.[0-9][0-9]*\.[0-9][0-9]*[-0-9A-Za-z.]*\).*/\1/p')"
if [ -z "$FS_VER" ]; then
  bad "patch 2 (write mode): cannot resolve a concrete version from '${FS_SPEC}'"
elif ! fetch "@deepseek-ai/dsh-fs-local" "$FS_VER" "$WORKDIR/fs"; then
  bad "patch 2 (write mode): could not download @deepseek-ai/dsh-fs-local@${FS_VER}"
else
  say "    fs-local version: ${FS_VER}"
  FO_SPEC="$(python3 -c "
import json
d=json.load(open('$WORKDIR/fs/package/package.json'))
print(d.get('dependencies',{}).get('@deepseek-ai/dsh-util-file-operations',''))
")"
  say "    file-operations spec: ${FO_SPEC:-<not a dependency>}"
  FO_VER="$(printf '%s' "$FO_SPEC" | sed -n 's/.*\([0-9][0-9]*\.[0-9][0-9]*\.[0-9][0-9]*[-0-9A-Za-z.]*\).*/\1/p')"
  if [ -z "$FO_VER" ]; then
    bad "patch 2 (write mode): cannot resolve @deepseek-ai/dsh-util-file-operations from '${FO_SPEC}'"
  elif ! fetch "@deepseek-ai/dsh-util-file-operations" "$FO_VER" "$WORKDIR/fo"; then
    bad "patch 2 (write mode): could not download @deepseek-ai/dsh-util-file-operations@${FO_VER}"
  else
    say "    file-operations version: ${FO_VER}"
    FSF="$WORKDIR/fo/package/lib/index.js"
    EXPR2='existing === null [?] void 0 : Number\(existing\.mode & 511n\)'
    MARKER2='dsh-web-helm: new files follow the umask'
    if [ ! -f "$FSF" ]; then
      bad "patch 2 (write mode): lib/index.js missing in dsh-util-file-operations${FO_VER}"
    elif grep -Fq "$MARKER2" "$FSF"; then
      ok "patch 2 (write mode): already marked"
    elif ! grep -Eq "$EXPR2" "$FSF"; then
      bad "patch 2 (write mode): write call-site expression NOT found - upstream changed it"
      say "       update the Dockerfile patch-2 expression"
    else
      COUNT2="$(grep -Eo "$EXPR2" "$FSF" | wc -l | tr -d ' ')"
      if [ "$COUNT2" = "1" ]; then
        ok "patch 2 (write mode): exactly 1 occurrence, sed is unambiguous"
      else
        bad "patch 2 (write mode): ${COUNT2} occurrences - sed would only rewrite the first"
      fi
    fi
  fi
fi

# --------------------------------------------------------------- summary ----
say ""
if [ "$FAILED" -eq 0 ]; then
  say "==> all ${CHECKED} guard(s) passed for dsh ${VERSION} — safe to build the image"
  [ "$SKIPPED" -eq 0 ] || say "    WARNING: ${SKIPPED} guard(s) SKIPPED (missing python3?) — not a clean pass"
  exit 0
fi
say "==> ${FAILED} guard(s) FAILED for dsh ${VERSION} — fix docker/user/Dockerfile before building" >&2
exit 1
