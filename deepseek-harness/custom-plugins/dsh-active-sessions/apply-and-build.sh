#!/usr/bin/env bash
# Apply the ui-workspace virtual-sections patch to the host DSH checkout and
# rebuild it. Run this on the host, not inside the agent sandbox (the sandbox
# has the checkout mounted read-only).
set -euo pipefail

repo="${DSH_REPO:-/home/andrew/Projects/deepseek-harness}"
script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
patch="${1:-$script_dir/ui-workspace-virtual-sections.patch}"

cd "$repo"
version="$(node -p "require('./apps/cli/package.json').version" 2>/dev/null || echo unknown)"
echo "DSH checkout: $repo"
echo "DSH version:  $version (HEAD $(git rev-parse --short HEAD))"
if git apply --reverse --check "$patch" >/dev/null 2>&1; then
  echo "Patch already applied; skipping git apply."
elif git apply --check "$patch" >/dev/null 2>&1; then
  git apply "$patch"
  echo "Applied $(basename "$patch")."
else
  echo "Patch does not apply cleanly to $repo; the checkout has diverged or the patch is already partially applied." >&2
  echo "This bundle targets DSH 0.3.0-rc.4 (see SETUP.md). git apply reports:" >&2
  git apply --check "$patch" >&2 || true
  exit 1
fi

echo "Building DSH (Host + Client + Web); this can take several minutes..."
pnpm run build
echo "Build finished. Restart DSH, then install or reload the Active Sessions bundle."
