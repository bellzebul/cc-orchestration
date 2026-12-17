#!/usr/bin/env bash
# Recycle an IDLE worker: close its tmux session and start it again on the same worktree and branch, so the
# next package runs in a fresh session (no accumulated context to re-read on every turn).
#   scripts/worker-recycle.sh <name>
# Run by worker-spawner.sh for a recycle request (.claude/bridge/recycle/<name>, written by the orchestrator).
# Runs as the human, so it only touches a worker that is provably idle:
#   - ../@@WT_DIR@@/<name> is a real directory (not a symlink) resolving to exactly that path and a worktree
#     of THIS repo on a worker branch (never a protected one);
#   - its bridge has no undelivered task in inbox/ and EVERY delivered task in processed/ has an outbox reply.
# A failed check refuses (exit 1) with the reason on the last line; nothing is touched. The bridge is checked
# again right before the session is closed (a task may land meanwhile). The restart goes through
# worker-up.sh with the branch and the base recorded at spawn time (<git dir>/cc-worker-base/<name>), so
# the trust check, the start-up dialogs and the branch comparison are exactly the ones of a first start.
# Uncommitted work stays in the worktree; only the session is new.
set -euo pipefail
[ $# -ge 1 ] || { echo "usage: scripts/worker-recycle.sh <name>" >&2; exit 1; }
name=$1
[[ $name =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,40}$ ]] || { echo "invalid worker name" >&2; exit 1; }
repo=$(git -C "$(dirname "${BASH_SOURCE[0]}")/.." rev-parse --show-toplevel)
. "$repo/scripts/lib/branch-trust.sh"   # bt_git, valid_worker_branch, valid_base_branch, worktree_branch
refuse() { echo "worker '$name' NOT recycled: $*" >&2; exit 1; }
common=$(bt_git -C "$repo" rev-parse --git-common-dir); case "$common" in /*) ;; *) common="$repo/$common" ;; esac
main=$(cd "$common/.." && pwd)
wt="$(dirname "$main")/@@WT_DIR@@/$name"

[ ! -L "$wt" ] || refuse "$wt is a symlink"
[ -d "$wt" ] || refuse "$wt does not exist"
wt_root=$(cd "$(dirname "$main")/@@WT_DIR@@" && pwd -P) || refuse "cannot resolve $(dirname "$main")/@@WT_DIR@@"
wt_real=$(cd "$wt" && pwd -P) || refuse "cannot resolve $wt"
[ "$wt_real" = "$wt_root/$name" ] || refuse "$wt resolves to $wt_real, not $wt_root/$name"
wt=$wt_real
branch=$(worktree_branch "$repo" "$wt") || refuse "$wt is not a worktree of $repo"
[ "$branch" != "(detached)" ] || refuse "$wt has a detached HEAD"
valid_worker_branch "$branch" || refuse "'$branch' is not a worker branch"

base=""
if [ -f "$common/cc-worker-base/$name" ]; then
  base=$(head -1 -- "$common/cc-worker-base/$name" | tr -d '[:space:]') || base=""
  valid_base_branch "$base" || base=""
  [ "$base" != "$branch" ] || base=""
fi

# Idle: nothing waiting, and every delivered task answered (not only the newest — a recycle drops the session).
bridge="$wt/.claude/bridge"
check_idle() {
  local f id
  if [ -d "$bridge/inbox" ] && [ -n "$(find "$bridge/inbox" -maxdepth 1 -type f -name '*.md' ! -name '.*' 2>/dev/null | head -1)" ]; then
    refuse "a task is still waiting in its inbox"
  fi
  for f in "$bridge/processed"/*.md; do
    [ -f "$f" ] || continue
    id=$(basename "$f" .md); id=${id#*-}
    [ -f "$bridge/outbox/$id.md" ] || refuse "task '$id' was delivered but has no reply yet"
  done
  return 0
}
# A recorded base that is gone from the remote (task branch promoted and deleted) would make the restart
# fail AFTER the session was closed: refuse now, while the idle worker is still up.
if [ -n "$base" ]; then
  bt_git -C "$repo" fetch --no-tags -q origin "+refs/heads/$base:refs/remotes/origin/$base" 2>/dev/null \
    || refuse "its recorded base '$base' cannot be fetched from origin (promoted and deleted?) — session left running"
fi
check_idle   # right before the session is closed: a task may have landed while the paths were resolved
tmux kill-session -t "=cc-$name" 2>/dev/null || true
if out=$(bash "$repo/scripts/worker-up.sh" "$name" "$branch" ${base:+"$base"} 2>&1); then
  printf '%s\n' "$out"
  echo "worker '$name' recycled: fresh session on $branch"
else
  printf '%s\n' "$out" >&2
  echo "worker '$name' NOT recycled: its tmux session cc-$name was closed but the restart failed (see above)" >&2
  exit 1
fi
