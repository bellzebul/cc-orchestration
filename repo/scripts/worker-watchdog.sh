#!/usr/bin/env bash
# Standalone watchdog check (see scripts/lib/watchdog.sh).
#   scripts/worker-watchdog.sh [all|heartbeat|workers]
#     heartbeat  is the bridge spawner alive (its heartbeat file fresh)?
#     workers    is any worker with an open task stuck at a permission prompt (alert + nudge)?
#     all        both (default)
# One line per finding on stdout. Exit 0 = all fine, 1 = something was stale or alerted, 2 = bad usage.
set -uo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd) || exit 2
repo=$(git -C "$here/.." rev-parse --show-toplevel 2>/dev/null) || repo=""
[ -n "$repo" ] || { echo "worker-watchdog: cannot resolve the repository root — run it from a checkout" >&2; exit 2; }
common=$(git -C "$repo" rev-parse --git-common-dir) || exit 2
case "$common" in /*) ;; *) common="$repo/$common" ;; esac
main=$(cd "$common/.." && pwd) || exit 2
wt_root="$(dirname "$main")/@@WT_DIR@@"
. "$repo/scripts/lib/watchdog.sh"

now=$(date +%s)
rc=0
run_heartbeat() { wd_check_spawner "$main" "$now" || rc=1; }
run_workers() {   # wd_check_all_workers never fails: every finding is a "watchdog:" line on its stdout
  local out
  out=$(wd_check_all_workers "$main" "$wt_root" "$now") || true
  if [ -n "$out" ]; then printf '%s\n' "$out"; rc=1; fi
}
case "${1:-all}" in
  heartbeat) run_heartbeat ;;
  workers)   run_workers ;;
  all)       run_heartbeat; run_workers ;;
  *) echo "usage: worker-watchdog.sh [all|heartbeat|workers]" >&2; exit 2 ;;
esac
exit "$rc"
