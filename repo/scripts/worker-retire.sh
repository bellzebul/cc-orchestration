#!/usr/bin/env bash
# Retire a finished worker: close its tmux session, remove its worktree, delete its (merged) branch.
#   scripts/worker-retire.sh <name> [--auto]
# Run by worker-spawner.sh for a retire request (.claude/bridge/retire/<name>, written by the orchestrator)
# or by its periodic sweep (--auto). Runs as the human, so it only ever removes what is provably finished:
#   - ../@@WT_DIR@@/<name> is a real directory (not a symlink) resolving to exactly that path, a worktree
#     of THIS repo on a worker branch (never a protected one), and not locked;
#   - the branch tip is already contained in origin/@@BASE@@ or in origin/<base> (freshly fetched) — merged,
#     nothing to lose. <base> is the task branch recorded when the worker was spawned
#     (<git dir>/cc-worker-base/<name>, written by worker.sh, removed with the worktree; absent = @@BASE@@);
#   - the worktree has no uncommitted or untracked (non-ignored) changes;
#   - its bridge has no undelivered task in inbox/ and no delivered task without a reply — checked first
#     and again right before the session is closed (a task may land during the fetch).
# A failed check refuses (exit 1) with the reason on the last line; nothing is touched. Ignored files
# (node_modules, venvs, gitignored .env copies) are disposable and go with the worktree; untracked
# .env / .env.test copies are deleted just before the removal. The removal is a plain (non-force)
# `git worktree remove`, so git re-checks cleanliness itself: if it refuses there (the tree changed after
# the checks), the tmux session is already closed but the worktree and branch stay. The remote branch is
# left to GitHub's "delete branch on merge" setting.
set -euo pipefail
[ $# -ge 1 ] || { echo "usage: scripts/worker-retire.sh <name> [--auto]" >&2; exit 1; }
name=$1; mode=${2:-}
[[ $name =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,40}$ ]] || { echo "invalid worker name" >&2; exit 1; }
repo=$(git -C "$(dirname "${BASH_SOURCE[0]}")/.." rev-parse --show-toplevel)
. "$repo/scripts/lib/branch-trust.sh"   # bt_git, valid_worker_branch, worktree_branch
refuse() { echo "worker '$name' NOT retired: $*" >&2; exit 1; }
common=$(bt_git -C "$repo" rev-parse --git-common-dir); case "$common" in /*) ;; *) common="$repo/$common" ;; esac
main=$(cd "$common/.." && pwd)
wt="$(dirname "$main")/@@WT_DIR@@/$name"
base_ref=refs/remotes/origin/@@BASE@@
# The branch this worker merges into, as recorded at spawn time in the repo's git dir (never read from the
# worktree). Anything that is not a valid base — or is the worker's own branch — counts as no record: @@BASE@@ only.
task_base=""
if [ -f "$common/cc-worker-base/$name" ]; then
  task_base=$(head -1 -- "$common/cc-worker-base/$name" | tr -d '[:space:]') || task_base=""
  valid_base_branch "$task_base" || task_base=""
  [ "$task_base" != "@@BASE@@" ] || task_base=""
fi

# Path: a symlink here would make `git worktree remove` delete its target (another, maybe dirty, tree).
[ ! -L "$wt" ] || refuse "$wt is a symlink"
[ -d "$wt" ] || refuse "$wt does not exist"
wt_root=$(cd "$(dirname "$main")/@@WT_DIR@@" && pwd -P) || refuse "cannot resolve $(dirname "$main")/@@WT_DIR@@"
wt_real=$(cd "$wt" && pwd -P) || refuse "cannot resolve $wt"
[ "$wt_real" = "$wt_root/$name" ] || refuse "$wt resolves to $wt_real, not $wt_root/$name"
wt=$wt_real   # canonical from here on
branch=$(worktree_branch "$repo" "$wt") || refuse "$wt is not a worktree of $repo"
[ "$branch" != "(detached)" ] || refuse "$wt has a detached HEAD"
valid_worker_branch "$branch" || refuse "'$branch' is not a worker branch"

# Bridge: nothing waiting and nothing delivered without a reply.
bridge="$wt/.claude/bridge"
check_bridge() {
  local newest id
  if [ -d "$bridge/inbox" ] && [ -n "$(find "$bridge/inbox" -maxdepth 1 -type f -name '*.md' ! -name '.*' 2>/dev/null | head -1)" ]; then
    refuse "a task is still waiting in its inbox"
  fi
  newest=$(ls -1 "$bridge/processed" 2>/dev/null | grep -E '\.md$' | sort | tail -1 || true)
  if [ -n "$newest" ]; then
    id=${newest#*-}; id=${id%.md}
    [ -f "$bridge/outbox/$id.md" ] || refuse "task '$id' was delivered but has no reply yet"
  fi
  return 0
}
check_bridge

# Merged: the branch tip must already be in a freshly fetched origin/@@BASE@@ or origin/<base>.
bt_git -C "$repo" fetch --no-tags -q origin "+refs/heads/@@BASE@@:$base_ref" || refuse "could not fetch origin @@BASE@@"
tip=$(bt_git -C "$repo" rev-parse --verify --quiet "refs/heads/$branch^{commit}") || refuse "branch $branch not found"
[ "$task_base" != "$branch" ] || task_base=""   # a record naming the worker's own branch proves nothing
merged_into=""
if bt_git -C "$repo" merge-base --is-ancestor "$tip" "$base_ref"; then
  merged_into=@@BASE@@
elif [ -n "$task_base" ]; then
  # A task branch deleted after its promotion cannot be fetched — then only the @@BASE@@ check above stands.
  task_ref=refs/remotes/origin/$task_base
  if bt_git -C "$repo" fetch --no-tags -q origin "+refs/heads/$task_base:$task_ref" 2>/dev/null \
     && bt_git -C "$repo" merge-base --is-ancestor "$tip" "$task_ref"; then
    merged_into=$task_base
  fi
fi
[ -n "$merged_into" ] \
  || refuse "branch $branch has commits that are not in origin/@@BASE@@${task_base:+ or origin/$task_base} (not merged, or squash-merged)"

# Clean: no tracked changes and no untracked, non-ignored files. Read with fsmonitor and hooks off.
dirty=$(bt_git -C "$wt" status --porcelain --untracked-files=normal 2>/dev/null) || refuse "git status failed in $wt"
env_copies=""   # the untracked env copies seen here — the only files deleted before the removal
for envf in @@ENV_FILES@@; do   # worker.sh's own copies of the env files are disposable even when not gitignored
  if printf '%s\n' "$dirty" | grep -qxF -- "?? $envf"; then env_copies="$env_copies $envf"; fi
  dirty=$(printf '%s\n' "$dirty" | grep -vxF -- "?? $envf" || true)
done
[ -z "$dirty" ] || refuse "uncommitted or untracked changes in $wt: $(printf '%s' "$dirty" | head -3 | tr '\n' ';')"

# Not locked: a plain remove refuses a locked worktree — find out now, before the session is closed.
wt_list=$(bt_git -C "$repo" worktree list --porcelain) || refuse "git worktree list failed"
path=""; locked=""
while IFS= read -r line; do
  case "$line" in
    "worktree "*) path=$(cd "${line#worktree }" 2>/dev/null && pwd -P) || path="${line#worktree }" ;;
    locked|"locked "*) [ "$path" != "$wt" ] || locked=1 ;;
  esac
done <<EOF
$wt_list
EOF
[ -z "$locked" ] || refuse "$wt is locked (git worktree unlock it first)"

# Bridge again: a task may have landed while we fetched.
check_bridge

# Retire.
tmux kill-session -t "=cc-$name" 2>/dev/null || true
for envf in $env_copies; do rm -f -- "$wt/$envf"; done
bt_git -C "$repo" worktree remove "$wt" || refuse "git worktree remove failed for $wt (tmux cc-$name already closed)"
rm -f -- "$common/cc-worker-base/$name"   # the record dies with the worktree: a later worker of this name starts clean
if bt_git -C "$repo" branch -d "$branch" >/dev/null 2>&1; then
  branch_note="branch $branch deleted (merged into origin/$merged_into)"
else
  branch_note="branch $branch kept (git branch -d refused)"
fi
echo "worker '$name' retired${mode:+ ($mode)}: tmux cc-$name closed, $wt removed, $branch_note"
