#!/usr/bin/env bash
# Apply the two item use-after-free fixes to a local AzerothCore checkout.
#
#   fix/castitemcombatspell-item-uaf  -> castitemcombatspell-item-uaf.patch
#   fix/spell-weaponitem-uaf          -> spell-weaponitem-uaf.patch
#
# Usage: apply-uaf-fixes.sh [--dry-run] [<repo-path>]
#   <repo-path> defaults to the current directory.
#
# Behaviour per patch:
#   - already applied            -> skipped
#   - applies cleanly            -> applied
#   - older v1 revision present  -> v1 reverted, current revision applied
#     (castitemcombatspell only; v1 differs solely in log-line wrapping)
#   - otherwise                  -> tries a 3-way merge; leaves conflict
#                                   markers for you to resolve if that fails
#
# Idempotent: safe to re-run. Exit code is non-zero if any patch failed.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DRY=0
REPO="."
for arg in "$@"; do
  case "$arg" in
    --dry-run|-n) DRY=1 ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
    *) REPO="$arg" ;;
  esac
done

cd "$REPO"
if ! git rev-parse --show-toplevel >/dev/null 2>&1; then
  echo "error: $REPO is not a git repository" >&2
  exit 2
fi
cd "$(git rev-parse --show-toplevel)"
echo "repo: $(pwd)"
[ "$DRY" = 1 ] && echo "mode: dry-run (no files will change)"

failed=0

# apply_patch <name> [<legacy-patch-to-upgrade-from>]
apply_patch() {
  local name="$1" legacy="${2:-}"
  local patch="$HERE/$name.patch"
  printf '%-36s ' "$name"

  if git apply --reverse --check "$patch" >/dev/null 2>&1; then
    echo "skipped (already applied)"
    return 0
  fi

  if git apply --check "$patch" >/dev/null 2>&1; then
    [ "$DRY" = 1 ] || git apply "$patch"
    echo "applied"
    return 0
  fi

  if [ -n "$legacy" ] && git apply --reverse --check "$legacy" >/dev/null 2>&1; then
    if [ "$DRY" = 0 ]; then
      git apply --reverse "$legacy"
      if ! git apply --check "$patch" >/dev/null 2>&1; then
        git apply "$legacy"   # put v1 back; do not leave the fix missing
        echo "FAILED (v1 present, current revision still does not apply)"
        return 1
      fi
      git apply "$patch"
    fi
    echo "upgraded (v1 -> current revision)"
    return 0
  fi

  if [ "$DRY" = 1 ]; then
    echo "FAILED (does not apply cleanly; would attempt 3-way merge)"
    return 1
  fi
  if git apply --3way "$patch"; then
    echo "applied (3-way merge)"
    return 0
  fi
  echo "FAILED (3-way merge left conflicts; see 'git status')"
  return 1
}

apply_patch castitemcombatspell-item-uaf "$HERE/legacy/castitemcombatspell-item-uaf.v1.patch" || failed=1
apply_patch spell-weaponitem-uaf || failed=1

if [ "$failed" = 1 ]; then
  echo "one or more patches failed" >&2
  exit 1
fi
echo "done"
