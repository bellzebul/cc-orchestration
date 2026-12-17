#!/usr/bin/env bash
# Spawn requests from the orchestrator: a file dropped into <main checkout>/.claude/bridge/spawn/<name>
# (optional first line = branch, optional second line = base: the task branch a NEW worker branch is cut
# from, default @@BASE@@; a blank first line keeps the default branch) starts a worker via scripts/worker-up.sh. Results land in
# .claude/bridge/spawn-log/<name>.<status>. Run once, keep it running:  scripts/worker-spawner.sh
# Writers must create the request atomically: write spawn/.<name>.tmp, then mv it to spawn/<name>.
# Files starting with "." or ending in ".tmp" are never picked up.
# WORKER_RC=1 in this script's environment starts every worker with Remote Control (see worker-up.sh).
# Retire requests: a file dropped into .claude/bridge/retire/<name> retires that worker via
# scripts/worker-retire.sh (only if merged, clean and with no open task); result in retire-log/<name>.<status>.
# Recycle requests: a file dropped into .claude/bridge/recycle/<name> restarts that worker in a fresh session
# via scripts/worker-recycle.sh (only if no task is open); result in recycle-log/<name>.done|refused.
# Sweep: every 30 min, a worker whose newest reply is `done`, older than RETIRE_AFTER_H hours (default
# 24; 0 = off), is retired the same way — it is skipped silently while any condition fails.
# Heartbeat: every loop iteration touches spawn-log/.heartbeat; scripts/worker-watchdog.sh (or any monitor)
# alerts when it goes stale. Watchdog: every WATCHDOG_EVERY_S seconds (default 300; 0 = off) workers with an
# open task whose pane waits at a permission prompt get an alert + a nudge task (scripts/lib/watchdog.sh).
set -euo pipefail
repo=$(git -C "$(dirname "${BASH_SOURCE[0]}")/.." rev-parse --show-toplevel 2>/dev/null) || repo=""
[ -n "$repo" ] || { echo "worker-spawner: cannot resolve the repository root — run it from a checkout" >&2; exit 1; }
spawn="$repo/.claude/bridge/spawn"; log="$repo/.claude/bridge/spawn-log"
retire="$repo/.claude/bridge/retire"; rlog="$repo/.claude/bridge/retire-log"
recycle="$repo/.claude/bridge/recycle"; ylog="$repo/.claude/bridge/recycle-log"
mkdir -p "$spawn" "$log" "$retire" "$rlog" "$recycle" "$ylog"
retire_after_h=${RETIRE_AFTER_H:-@@RETIRE_AFTER_H@@}
common=$(git -C "$repo" rev-parse --git-common-dir); case "$common" in /*) ;; *) common="$repo/$common" ;; esac
wt_root="$(dirname "$(cd "$common/.." && pwd)")/@@WT_DIR@@"
last_sweep=0
last_watchdog=0
watchdog_every_s=${WATCHDOG_EVERY_S:-300}
. "$repo/scripts/lib/branch-trust.sh"   # valid_worker_branch, valid_base_branch
. "$repo/scripts/lib/watchdog.sh"       # wd_heartbeat_touch, wd_check_all_workers

# A killed spawner must not lose a request: the one THIS process claimed (and only that one — another
# spawner's .starting is not ours) goes back to spawn/. ln is an atomic no-clobber: it fails if a newer
# request for the same name arrived meanwhile.
claimed=""
requeue_starting() {
  local f n=$claimed
  [ -n "$n" ] || return 0
  f="$log/$n.starting"
  [ -f "$f" ] || return 0
  if ln -- "$f" "$spawn/$n" 2>/dev/null && rm -f -- "$f"; then
    echo "$(date +%T) requeued: $n"
  else
    echo "$(date +%T) could not requeue $n — left at $f" >&2
  fi
}
trap requeue_starting EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

echo "worker-spawner: watching $spawn (Ctrl-C to stop)"
while true; do
  wd_heartbeat_touch "$log" || true
  for req in "$spawn"/*; do
    [ -f "$req" ] || continue
    name=$(basename "$req")
    case "$name" in .*|*.tmp) continue ;; esac            # in-flight writes (.<name>.tmp) and dotfiles
    base=$(sed -n 2p < "$req" 2>/dev/null | tr -d '[:space:]') || continue   # `< file`, not `-- file`: BSD sed has no `--`
    # Every step is guarded (if / ||): under set -e one bad request must never stop the loop.
    branch=$(head -1 -- "$req" 2>/dev/null | tr -d '[:space:]') || continue   # vanished meanwhile
    # The spawner runs as the human, outside every agent guard: refuse any name/branch that is not a
    # plain identifier, so a request file can never smuggle shell syntax or extra arguments; and never
    # a branch a worker must not sit on (@@PROTECTED_SLASH@@) or one that reads as a ref (origin/*, refs/*, HEAD).
    if ! [[ $name =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,40}$ ]] \
       || { [ -n "$branch" ] && ! valid_worker_branch "$branch"; } \
       || { [ -n "$base" ] && ! valid_base_branch "$base"; }; then
      mv -- "$req" "$log/rejected.$(date +%s).$RANDOM" 2>/dev/null || rm -f -- "$req" || true
      echo "$(date +%T) REJECTED: invalid name, branch or base"; continue
    fi
    mv -- "$req" "$log/$name.starting" || continue
    claimed=$name
    wd_heartbeat_touch "$log" || true   # a spawn can take minutes: stay alive for the monitor
    if out=$(bash "$repo/scripts/worker-up.sh" "$name" "$branch" ${base:+"$base"} 2>&1); then
      printf '%s\n' "$out" > "$log/$name.up" || true
      rm -f -- "$log/$name.starting"; claimed=""; echo "$(date +%T) up: $name"
    else
      printf '%s\n' "$out" > "$log/$name.failed" || true
      rm -f -- "$log/$name.starting"; claimed=""; echo "$(date +%T) FAILED: $name — $out"
    fi
  done
  # Retire requests from the orchestrator.
  for req in "$retire"/*; do
    [ -f "$req" ] || continue
    name=$(basename "$req")
    case "$name" in .*|*.tmp) continue ;; esac
    rm -f -- "$req" || continue
    if ! [[ $name =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,40}$ ]]; then echo "$(date +%T) retire REJECTED: invalid name"; continue; fi
    wd_heartbeat_touch "$log" || true
    if out=$(bash "$repo/scripts/worker-retire.sh" "$name" 2>&1); then
      printf '%s\n' "$out" > "$rlog/$name.done" || true; echo "$(date +%T) retired: $name"
    else
      printf '%s\n' "$out" > "$rlog/$name.refused" || true; echo "$(date +%T) retire refused: $name — $out"
    fi
  done
  # Recycle requests from the orchestrator.
  for req in "$recycle"/*; do
    [ -f "$req" ] || continue
    name=$(basename "$req")
    case "$name" in .*|*.tmp) continue ;; esac
    rm -f -- "$req" || continue
    if ! [[ $name =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,40}$ ]]; then echo "$(date +%T) recycle REJECTED: invalid name"; continue; fi
    wd_heartbeat_touch "$log" || true
    if out=$(bash "$repo/scripts/worker-recycle.sh" "$name" 2>&1); then
      printf '%s\n' "$out" > "$ylog/$name.done" || true; echo "$(date +%T) recycled: $name"
    else
      printf '%s\n' "$out" > "$ylog/$name.refused" || true; echo "$(date +%T) recycle refused: $name — $out"
    fi
  done
  # Sweep: finished workers left idle for RETIRE_AFTER_H hours.
  now=$(date +%s)
  if [ "$retire_after_h" -gt 0 ] 2>/dev/null && [ $((now - last_sweep)) -ge 1800 ] && [ -d "$wt_root" ]; then
    last_sweep=$now
    for wt in "$wt_root"/*/; do
      [ ! -L "${wt%/}" ] || continue   # a symlinked entry is never a worker of ours (retire refuses it too)
      name=$(basename "$wt"); out_dir="$wt.claude/bridge/outbox"
      [[ $name =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,40}$ ]] && [ -d "$out_dir" ] || continue
      reply=$(ls -1t "$out_dir"/*.md 2>/dev/null | head -1) || true
      [ -n "$reply" ] && grep -q '^status: done$' "$reply" 2>/dev/null || continue
      mt=$(stat -c %Y "$reply" 2>/dev/null || stat -f %m "$reply" 2>/dev/null || echo "$now")   # GNU first: GNU `stat -f` means filesystem
      case "$mt" in *[!0-9]*|"") mt=$now ;; esac
      age=$(( now - mt ))
      [ "$age" -ge $((retire_after_h * 3600)) ] || continue
      wd_heartbeat_touch "$log" || true
      if out=$(bash "$repo/scripts/worker-retire.sh" "$name" --auto 2>&1); then
        printf '%s\n' "$out" > "$rlog/$name.done" || true; echo "$(date +%T) retired (sweep): $name"
      fi   # a refusal in the sweep is silent: the worker simply stays until the conditions hold
    done
  fi
  # Watchdog: stuck-at-a-prompt workers. Guarded: a failing check must never stop the loop.
  wnow=$(date +%s)
  if [ "$watchdog_every_s" -gt 0 ] 2>/dev/null && [ $((wnow - last_watchdog)) -ge "$watchdog_every_s" ]; then
    last_watchdog=$wnow
    wd_heartbeat_touch "$log" || true
    wd_check_all_workers "$repo" "$wt_root" "$wnow" || true
  fi
  sleep 3
done
