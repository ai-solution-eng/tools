#!/usr/bin/env bash
# =============================================================================
# mirror.sh - generic image mirror for PCAI framework Helm charts -> Harbor
#
# Finds every container image a chart uses, then pulls, re-tags and pushes
# each one into your Harbor project (keeping the original path).
#
# Usage:
#   ./mirror.sh <chart.tgz | chart-dir> [values-override.yaml ...]
#   ./mirror.sh --from-file images.txt
#
# Examples (run from Git Bash, in the frameworks repo; export HARBOR_HOST first):
#   export HARBOR_HOST=harbor.pcai01.customer.com
#   DRY_RUN=1 ./mirror.sh langfuse/langfuse-2.2.4-v4.75.0.tgz   # list only
#   ./mirror.sh langfuse/langfuse-2.2.4-v4.75.0.tgz
#   ./mirror.sh litellm-helm/litellm-helm-0.4.12-main-v1.83.14-stable.tgz
#   ./mirror.sh --from-file images-langfuse.txt                 # push an edited list
#
# Environment variables:
#   HARBOR_HOST     Harbor hostname, e.g. harbor.pcai01.customer.com (required)
#   HARBOR_PROJECT  Harbor project           (default: frameworks)
#   PLATFORM        image platform           (default: linux/amd64)
#   DRY_RUN=1       only write images-<chart>.txt, do not pull/push
#   EXTRA_IMAGES    space-separated images to add (e.g. operator-created ones)
#   SKIP_LOGIN=1    do not run docker login
#   BITNAMI_LEGACY  1 (default) = pull versioned docker.io/bitnami/* images from
#                   docker.io/bitnamilegacy/* instead (Bitnami removed versioned
#                   tags from docker.io/bitnami in 2025); 0 = leave them as they are
#   SKIP_PULL=1     do not pull; use images already in the local docker cache
#                   (e.g. after `docker load` on a machine with no internet)
#
# How images are found:
#   1. If `helm` is installed: `helm template` the chart (with your overrides)
#      and read every image in the rendered manifests. Most accurate: only
#      images of enabled components are listed.
#   2. Without helm (or if helm template fails): scan your override files plus
#      values.yaml of the chart and every sub-chart. A parent chart that only
#      overrides a sub-chart image's repository (e.g. bitnamilegacy/zookeeper)
#      gets the tag from the sub-chart. It may still list images of components
#      that are disabled by default.
#   Review images-<chart>.txt; delete lines you do not need and re-run with
#   --from-file.
# =============================================================================
set -uo pipefail

HARBOR_HOST="${HARBOR_HOST:-}"
HARBOR_PROJECT="${HARBOR_PROJECT:-frameworks}"
HARBOR="${HARBOR_HOST}/${HARBOR_PROJECT}"
PLATFORM="${PLATFORM:-linux/amd64}"
DRY_RUN="${DRY_RUN:-0}"

die() { echo "ERROR: $*" >&2; exit 1; }
[[ -n "$HARBOR_HOST" ]] || die "set HARBOR_HOST to your Harbor hostname, e.g. HARBOR_HOST=harbor.pcai01.customer.com ./mirror.sh <chart>"
[[ "$HARBOR_HOST" != *://* && "$HARBOR_HOST" != */* ]] || die "HARBOR_HOST must be a bare hostname (no https://, no /project); use HARBOR_PROJECT for the project"

# -----------------------------------------------------------------------------
# awk: pull image references out of YAML (values.yaml or rendered manifests).
# Handles:   image: repo/name:tag
#            image: {registry: x, repository: y, tag: z}   (block form)
# Empty tag falls back to DEFAULT_TAG (the chart appVersion).
# -----------------------------------------------------------------------------
read -r -d '' AWK_EXTRACT <<'AWK'
function trim(s){ sub(/^[ \t]+/,"",s); sub(/[ \t]+$/,"",s); return s }
function unq(s){ s=trim(s); sub(/[ \t]+#.*$/,"",s); gsub(/^["']|["']$/,"",s); if (tolower(s)=="null" || s=="~") s=""; return s }
function emit(   r){
  if (blk_repo=="") blk_repo=blk_name
  if (blk_repo=="") { reset(); return }
  r = blk_repo
  if (blk_reg!="" && index(r, blk_reg"/")!=1) r = blk_reg "/" r
  if (blk_dig!="")      r = r "@" blk_dig
  else if (blk_tag!="") r = r ":" blk_tag
  else if (DEFAULT_TAG!="") r = r ":" DEFAULT_TAG
  print r
  reset()
}
function reset(){ in_blk=0; blk_ind=-1; blk_reg=blk_repo=blk_tag=blk_dig=blk_name="" }
BEGIN{ reset() }
{
  line=$0
  sub(/\r$/,"",line)
  if (line ~ /^[ \t]*#/ || line ~ /^[ \t]*$/) next
  if (line ~ /^---/) { if (in_blk) emit(); next }
  # indentation; treat "- " list markers as indentation
  match(line, /^[ -]*/); ind=RLENGTH
  body=substr(line, ind+1)
  if (in_blk && ind<=blk_ind) emit()
  if (body !~ /^[A-Za-z0-9_.-]+:/) next
  key=body; sub(/:.*/,"",key)
  val=body; sub(/^[^:]*:/,"",val); val=unq(val)
  lk=tolower(key)

  if (in_blk) {
    if (lk=="registry")   blk_reg=val
    else if (lk=="repository") blk_repo=val
    else if (lk=="name" && ind==blk_ind+2 && val ~ /\//) blk_name=val
    else if (lk=="tag")   blk_tag=val
    else if (lk=="digest") blk_dig=val
    next
  }
  if (lk ~ /image$/ || lk=="image") {
    if (val=="" || val=="{}" ) { in_blk=1; blk_ind=ind; next }
    if (val ~ /^[A-Za-z0-9]/ && val ~ /[\/:]/ || val ~ /^[a-z0-9-]+$/ && lk=="image") print val
  }
}
END{ if (in_blk) emit() }
AWK

# -----------------------------------------------------------------------------
# awk: resolve values.yaml-scan results across parent chart and sub-charts.
# Input lines: depth<TAB>appVersion<TAB>ref   (ref tag "__DEFAULT__" = no tag set)
# A parent chart often overrides only the repository of a sub-chart image
# (e.g. bitnamilegacy/zookeeper) and leaves the tag to the sub-chart. For each
# image name (last path segment) the shallowest chart wins; a missing tag is
# taken from the nearest sub-chart that sets one, else that chart's appVersion.
# Deeper entries for the same name are dropped (the parent overrides them).
# -----------------------------------------------------------------------------
read -r -d '' AWK_RESOLVE <<'AWK'
function split_ref(ref,   r, at, last, c) {
  R_repo=ref; R_tag=""
  at=index(ref,"@"); if (at>0) { R_repo=substr(ref,1,at-1); R_tag=substr(ref,at); return }
  last=ref; sub(/.*\//,"",last)
  c=index(last,":")
  if (c>0) { R_tag=substr(last,c+1); R_repo=substr(ref,1,length(ref)-length(last)+c-1) }
}
{
  n++; dep[n]=$1+0; av[n]=$2; split_ref($3); repo[n]=R_repo; tag[n]=R_tag
  nm=R_repo; sub(/.*\//,"",nm); name[n]=nm
  if (!(nm in mind) || dep[n]<mind[nm]) mind[nm]=dep[n]
}
END {
  for (i=1;i<=n;i++) {
    nm=name[i]
    if (dep[i]!=mind[nm]) continue
    t=tag[i]
    if (t=="__DEFAULT__" || t=="") {
      best=-1; t=""
      for (j=1;j<=n;j++)
        if (name[j]==nm && dep[j]>dep[i] && tag[j]!="__DEFAULT__" && tag[j]!="" && (best<0 || dep[j]<best)) { best=dep[j]; t=tag[j] }
      if (t=="") t=av[i]
    }
    if (t=="") print repo[i]
    else if (substr(t,1,1)=="@") print repo[i] t
    else print repo[i] ":" t
  }
}
AWK

# Bitnami moved every versioned image to docker.io/bitnamilegacy; only :latest
# is still published under docker.io/bitnami. Rewrite versioned references.
bitnami_legacy() {
  local ref="$1"
  if [[ "${BITNAMI_LEGACY:-1}" == "1" && "$ref" == docker.io/bitnami/* ]]; then
    local tag="${ref##*:}"
    if [[ "$ref" == *@* || ( "$tag" != "latest" && "$tag" != "$ref" ) ]]; then
      ref="docker.io/bitnamilegacy/${ref#docker.io/bitnami/}"
    fi
  fi
  echo "$ref"
}

# Normalise a reference to registry/path:tag
normalise() {
  local ref="$1" first rest
  ref="${ref#docker://}"
  first="${ref%%/*}"
  if [[ "$ref" != */* ]]; then
    ref="docker.io/library/${ref}"
  elif [[ "$first" != *.* && "$first" != *:* && "$first" != "localhost" ]]; then
    ref="docker.io/${ref}"
  fi
  # docker.io/name:tag -> docker.io/library/name:tag
  rest="${ref#docker.io/}"
  if [[ "$ref" == docker.io/* && "$rest" != */* ]]; then ref="docker.io/library/${rest}"; fi
  # registry-1.docker.io is Docker Hub too
  ref="${ref/#registry-1.docker.io\//docker.io/}"
  # add :latest when there is no tag and no digest
  local last="${ref##*/}"
  if [[ "$last" != *:* && "$ref" != *@* ]]; then ref="${ref}:latest"; fi
  bitnami_legacy "$ref"
}

# Keep only plausible, fully-resolved image references
filter_valid() {
  grep -vE '\{\{|\$\{|<|>|^[[:space:]]*$' \
  | grep -E '^[A-Za-z0-9][A-Za-z0-9._/:@-]*$' \
  | grep -vE ':$|/$'
}

collect_images() {
  local chart="$1"; shift
  local work chartdir appver
  work="$(mktemp -d)"
  trap 'rm -rf "$work"' RETURN

  if [[ -f "$chart" ]]; then
    tar xzf "$chart" -C "$work" || die "cannot extract $chart"
    chartdir="$(dirname "$(find "$work" -maxdepth 2 -name Chart.yaml | head -1)")"
  else
    chartdir="$chart"
  fi
  [[ -f "$chartdir/Chart.yaml" ]] || die "no Chart.yaml found in $chart"

  # unpack bundled sub-chart tgz files into a scratch copy so we can scan them
  local scan="$work/scan"; mkdir -p "$scan"
  cp -r "$chartdir" "$scan/main"
  # unpack nested sub-chart archives (sub-charts can bundle their own sub-charts)
  local pass t
  for pass in 1 2 3 4; do
    while IFS= read -r t; do
      tar xzf "$t" -C "$(dirname "$t")" && rm -f "$t"
    done < <(find "$scan/main" -path '*/charts/*.tgz' -type f)
  done

  local rendered_ok=0
  {
    # 1. rendered manifests (needs helm)
    if command -v helm >/dev/null 2>&1; then
      local args=()
      for f in "$@"; do args+=(-f "$f"); done
      if [[ ! -d "$chartdir/charts" ]] && grep -q '^dependencies:' "$chartdir/Chart.yaml"; then
        echo "  (running helm dependency build)" >&2
        helm dependency build "$chartdir" >/dev/null 2>&1 || true
      fi
      appver="$(awk -F': *' '/^appVersion:/{gsub(/["'\'' ]/,"",$2); print $2; exit}' "$chartdir/Chart.yaml")"
      if helm template mirror "$chartdir" "${args[@]}" > "$work/rendered.yaml" 2> "$work/helm.err"; then
        echo "  helm template: OK (images taken from rendered manifests)" >&2
        awk -v DEFAULT_TAG="$appver" "$AWK_EXTRACT" "$work/rendered.yaml"
        rendered_ok=1
      else
        echo "  helm template failed (using values.yaml scan only):" >&2
        sed 's/^/    /' "$work/helm.err" | head -5 >&2
      fi
    else
      echo "  helm not found: using values.yaml scan only" >&2
    fi

    # 2. fallback: values.yaml of chart + every sub-chart (default tag = that chart's appVersion)
    if (( rendered_ok == 0 )); then
    echo "  WARNING: values.yaml scan is a best guess - it may list images of disabled" >&2
    echo "           components or sub-chart defaults the parent overrides. Review the list." >&2
    local mainav; mainav="$(awk -F': *' '/^appVersion:/{gsub(/["'\'' ]/,"",$2); print $2; exit}' "$chartdir/Chart.yaml")"
    {
    # your override files first (depth -1): they win over the chart's own values
    local vf
    for vf in "$@"; do
      awk -v DEFAULT_TAG="__DEFAULT__" "$AWK_EXTRACT" "$vf" \
        | awk -v AV="$mainav" '{print "-1\t" AV "\t" $0}'
    done
    while IFS= read -r cy; do
      local d; d="$(dirname "$cy")"
      [[ -f "$d/values.yaml" ]] || continue
      local av; av="$(awk -F': *' '/^appVersion:/{gsub(/["'\'' ]/,"",$2); print $2; exit}' "$cy")"
      # depth = how many sub-chart levels below the main chart (0 = main chart)
      local rel="${d#"$scan/main"}" depth
      depth="$(printf '%s' "$rel" | grep -o '/charts/' | wc -l | tr -d ' ')"
      awk -v DEFAULT_TAG="__DEFAULT__" "$AWK_EXTRACT" "$d/values.yaml" \
        | awk -v D="$depth" -v AV="$av" '{print D "\t" AV "\t" $0}'
    done < <(find "$scan/main" -name Chart.yaml)
    } | awk -F'\t' "$AWK_RESOLVE"
    fi

    # 3. extra images from the environment
    for e in ${EXTRA_IMAGES:-}; do echo "$e"; done
  } | filter_valid | while IFS= read -r r; do normalise "$r"; done | sort -u
}

mirror_list() {
  local list="$1"
  [[ -s "$list" ]] || die "image list $list is empty"

  echo
  echo "Images to mirror into ${HARBOR}:"
  sed 's/^/  /' "$list"

  [[ "$DRY_RUN" == "1" ]] && { echo; echo "DRY_RUN=1: nothing pulled/pushed. Edit $list, then: ./mirror.sh --from-file $list"; return 0; }

  if [[ "${SKIP_LOGIN:-0}" != "1" ]]; then
    echo; echo "Logging in to ${HARBOR_HOST}..."
    docker login "${HARBOR_HOST}" || die "docker login failed"
  fi

  local failed=() src dst path
  while IFS= read -r src; do
    [[ -z "$src" || "$src" == \#* ]] && continue
    src="$(bitnami_legacy "$src")"
    path="${src#*/}"                # drop source registry
    path="${path%@*}"               # digest refs: push under the tag part
    [[ "${path##*/}" == *:* ]] || path="${path}:latest"
    dst="${HARBOR}/${path}"
    echo
    echo ">>> ${src}"
    echo "    -> ${dst}"
    if { [[ "${SKIP_PULL:-0}" == "1" ]] || docker pull --platform "${PLATFORM}" "${src}"; } \
       && docker tag "${src}" "${dst}" \
       && docker push "${dst}"; then
      echo "    OK"
    else
      echo "    FAILED"
      failed+=("${src}")
    fi
  done < "$list"

  echo
  echo "==================== Summary ===================="
  if (( ${#failed[@]} )); then
    echo "Failed images:"; printf '  %s\n' "${failed[@]}"
    return 1
  fi
  echo "All images pushed to ${HARBOR}"
}

# ----------------------------------- main ------------------------------------
[[ $# -ge 1 ]] || { sed -n '2,40p' "$0" | sed 's/^# \{0,1\}//'; exit 1; }

if [[ "$1" == "--from-file" ]]; then
  [[ -n "${2:-}" ]] || die "--from-file needs a file"
  mirror_list "$2"
  exit $?
fi

CHART="$1"; shift
[[ -e "$CHART" ]] || die "$CHART not found"
for f in "$@"; do [[ -f "$f" ]] || die "values file $f not found"; done

echo "Scanning chart: $CHART"
IMAGES="$(collect_images "$CHART" "$@")"
base="$(basename "${CHART%/}")"; base="${base%.tgz}"; base="${base%.tar.gz}"
LIST="images-${base}.txt"
printf '%s\n' "$IMAGES" > "$LIST"
echo "  wrote $LIST ($(grep -c . "$LIST") images)"

mirror_list "$LIST"
