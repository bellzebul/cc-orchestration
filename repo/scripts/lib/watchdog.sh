# shellcheck shell=bash
# Watchdog for the bridge spawner and its workers (bash 3.2-compatible: macOS /bin/bash runs it).
# Source it: it defines functions only and has no side effects. Every function takes explicit arguments
# so a test can drive it; NOW is epoch seconds (default: the current time). None of them may stop a
# caller running under `set -e` when used as `wd_x ... || true`.
#
#   wd_mtime FILE                          mtime in epoch seconds (GNU stat first, then BSD), exit 1 if unreadable
#   wd_heartbeat_touch DIR                 mkdir -p DIR; touch DIR/.heartbeat
#   wd_heartbeat_age DIR [NOW]             prints the heartbeat age in seconds, or "missing"
#   wd_open_task_ids WT                    ids in WT/.claude/bridge/processed with no outbox reply (oldest first)
#   wd_recent_change WT MINUTES            0 = some regular file under WT changed within MINUTES
#   wd_pane_waiting TEXT                   0 = the pane tail looks like a permission / confirm prompt
#   wd_throttled STATE_FILE [NOW] GAP_S    0 = STATE_FILE was marked within GAP_S seconds
#   wd_mark STATE_FILE                     touch STATE_FILE (mkdir -p)
#   wd_push TITLE MESSAGE                  ntfy push like the agent tracker; 1 (silent) when off or no topic
#   wd_write_alert ALERTS_DIR NAME BODY    atomically write ALERTS_DIR/NAME-<ts>.md, print its path
#   wd_check_spawner MAIN_REPO [NOW]       1 = spawner heartbeat stale (alerts, throttled)
#   wd_check_worker NAME WT MAIN_REPO [NOW]  1 = a stuck-at-prompt worker was alerted and nudged
#   wd_check_all_workers MAIN_REPO WT_ROOT [NOW]  runs wd_check_worker for every worktree; never fails
# Tunables (env): WATCHDOG_HEARTBEAT_MAX_S (600: one spawn = worktree add + npm install + up to 120 s banner wait), WATCHDOG_ALERT_GAP_S (1800), WATCHDOG_IDLE_MIN (20),
# WATCHDOG_NUDGE_GAP_S (1800), NTFY=0 (off), NTFY_TOPIC, NTFY_SERVER, CC_TRACKER_DIR.
# Alerts and throttle state are runtime files under MAIN_REPO/.claude/bridge/alerts (gitignored).

_WD_NAME_RE='^[A-Za-z0-9][A-Za-z0-9_-]{0,40}$'
_WD_PROMPT_RE='Do you want to|❯ ?[0-9]+\. Yes|Esc to cancel|\(y/n\)|Allow (once|this|always)|Enter to confirm|Press Enter to continue'

wd_mtime() {
  local mt
  mt=$(stat -c %Y "$1" 2>/dev/null || stat -f %m "$1" 2>/dev/null) || return 1   # GNU first: GNU `stat -f` means filesystem
  case "$mt" in *[!0-9]*|"") return 1 ;; esac
  printf '%s\n' "$mt"
}

wd_heartbeat_touch() {
  mkdir -p -- "$1" 2>/dev/null && touch -- "$1/.heartbeat" 2>/dev/null
}

wd_heartbeat_age() {
  local dir=$1 now=${2:-$(date +%s)} mt
  mt=$(wd_mtime "$dir/.heartbeat") || { printf 'missing\n'; return 0; }
  printf '%s\n' $(( now - mt ))
}

wd_open_task_ids() {
  local wt=${1%/} f base id
  [ -d "$wt/.claude/bridge/processed" ] || return 0
  # Names start with a timestamp, so the glob order (sorted) is oldest -> newest; the id follows the first "-".
  for f in "$wt/.claude/bridge/processed"/*.md; do
    [ -f "$f" ] || continue
    base=${f##*/}; base=${base%.md}
    id=${base#*-}
    case "$id" in ""|*-nudge) continue ;; esac
    [ -f "$wt/.claude/bridge/outbox/$id.md" ] || printf '%s\n' "$id"
  done
  return 0
}

wd_recent_change() {
  local wt=${1%/} minutes=${2:-20} hit
  [ -d "$wt" ] || return 1
  hit=$(find "$wt" \
      \( -name .git -o -name node_modules -o -name .venv -o -name __pycache__ \
         -o -name .pytest_cache -o -name .ruff_cache -o -name .mypy_cache -o -path "$wt/.claude/bridge" \) -prune \
      -o -type f -mmin "-$minutes" -print -quit 2>/dev/null) || true
  [ -n "$hit" ]
}

wd_pane_waiting() {
  printf '%s\n' "${1:-}" | grep -v '^[[:space:]]*$' | tail -n 15 | grep -Eq -e "$_WD_PROMPT_RE"
}

wd_throttled() {  # wd_throttled STATE_FILE [NOW] GAP_S  (NOW may be omitted: 2 args = STATE_FILE GAP_S)
  local f=$1 now gap mt
  if [ $# -ge 3 ]; then now=$2; gap=$3; else now=$(date +%s); gap=${2:-1800}; fi
  mt=$(wd_mtime "$f") || return 1
  [ $(( now - mt )) -lt "$gap" ]
}

wd_mark() {
  mkdir -p -- "$(dirname "$1")" 2>/dev/null && touch -- "$1" 2>/dev/null
}

# Pure-bash JSON string escaper (no jq / python guaranteed): \ " newline CR tab; other control bytes dropped.
_wd_json_escape() {
  local s=$1
  s=$(printf '%s' "$s" | tr -d '\000-\010\013\014\016-\037')   # keeps \t \n \r for the escapes below
  s=${s//\\/\\\\}
  s=${s//\"/\\\"}
  s=${s//$'\n'/\\n}
  s=${s//$'\r'/\\r}
  s=${s//$'\t'/\\t}
  printf '%s' "$s"
}

wd_push() {
  local title=${1:-} msg=${2:-} topic="" server=${NTFY_SERVER:-https://ntfy.sh} tfile
  [ "${NTFY:-1}" != "0" ] || return 1
  command -v curl >/dev/null 2>&1 || return 1
  topic=${NTFY_TOPIC:-}
  if [ -z "$topic" ]; then
    tfile="${CC_TRACKER_DIR:-$HOME/cc-orchestration/mac/tracker}/ntfy-topic"
    [ -f "$tfile" ] && topic=$(tr -d '[:space:]' < "$tfile" 2>/dev/null) || true
  fi
  [ -n "$topic" ] || return 1
  [ -n "$msg" ] || msg=" "
  # The body goes over stdin, never argv: the topic is the only secret and must not show up in `ps`.
  printf '{"topic":"%s","title":"%s","message":"%s","priority":5,"tags":["rotating_light"]}' \
    "$(_wd_json_escape "$topic")" "$(_wd_json_escape "$title")" "$(_wd_json_escape "$msg")" \
    | curl -sf -m 10 -H 'Content-Type: application/json' --data-binary @- "$server" >/dev/null 2>&1 || return 1
  return 0
}

wd_write_alert() {
  local dir=$1 name=$2 body=${3:-} ts out tmp
  ts=$(date +%Y%m%dT%H%M%S)
  out="$dir/$name-$ts.md"; tmp="$dir/.$name-$ts.md.tmp"
  mkdir -p -- "$dir" || return 1
  if [ -f "$body" ]; then cat -- "$body" > "$tmp" || return 1
  else printf '%s\n' "$body" > "$tmp" || return 1
  fi
  mv -- "$tmp" "$out" || { rm -f -- "$tmp"; return 1; }
  printf '%s\n' "$out"
}

wd_check_spawner() {
  local main=$1 now=${2:-$(date +%s)} alerts age max gap body path
  alerts="$main/.claude/bridge/alerts"
  max=${WATCHDOG_HEARTBEAT_MAX_S:-600}; gap=${WATCHDOG_ALERT_GAP_S:-1800}
  age=$(wd_heartbeat_age "$main/.claude/bridge/spawn-log" "$now")
  case "$age" in
    missing) ;;
    *) [ "$age" -gt "$max" ] || return 0 ;;
  esac
  if wd_throttled "$alerts/.state/spawner" "$now" "$gap"; then
    echo "watchdog: spawner stale (heartbeat age=$age) — alert throttled"
    return 1
  fi
  body="# Spawner heartbeat is stale

The bridge spawner has not touched its heartbeat (heartbeat age: $age s, limit: $max s).
Spawn, retire and recycle requests are NOT being processed.

Restart it:

    launchctl kickstart -k gui/\$(id -u)/<label from: launchctl list | grep cc-spawner>"
  path=$(wd_write_alert "$alerts" spawner "$body") || path=""
  wd_push "Spawner stalled" "bridge spawner heartbeat age=$age s — restart: launchctl kickstart -k gui/\$(id -u)/<label from: launchctl list | grep cc-spawner>" || true
  wd_mark "$alerts/.state/spawner" || true
  echo "watchdog: spawner stale (heartbeat age=$age) alert=$path"
  return 1
}

wd_check_worker() {
  local name=$1 wt=${2%/} main=$3 now=${4:-$(date +%s)} alerts ids id pane gap idle state body path inbox tmp
  alerts="$main/.claude/bridge/alerts"
  idle=${WATCHDOG_IDLE_MIN:-20}; gap=${WATCHDOG_NUDGE_GAP_S:-1800}
  ids=$(wd_open_task_ids "$wt")
  [ -n "$ids" ] || return 0
  if wd_recent_change "$wt" "$idle"; then return 0; fi
  command -v tmux >/dev/null 2>&1 || return 0
  pane=$(tmux capture-pane -p -S -30 -t "=cc-$name:" 2>/dev/null) || return 0
  wd_pane_waiting "$pane" || return 0
  id=$(printf '%s\n' "$ids" | tail -n 1)
  state="$alerts/.state/$name.$id"
  if wd_throttled "$state" "$now" "$gap"; then return 0; fi
  body="# Worker looks stuck at a prompt: $name

- worker: $name
- open task id: $id
- no file changes in the worktree for at least $idle min
- the pane tail matches a permission / confirm prompt

Last 30 pane lines:

\`\`\`
$(printf '%s\n' "$pane" | tail -n 30)
\`\`\`"
  path=$(wd_write_alert "$alerts" "$name" "$body") || path=""
  inbox="$wt/.claude/bridge/inbox"; tmp="$inbox/.$id-nudge.md.tmp"
  if mkdir -p -- "$inbox" 2>/dev/null \
     && printf 'Automatic nudge from the watchdog: the pane looks stuck at a prompt. Continue the task `%s`. If you are blocked, call bridge_reply status=blocked with the exact reason. Then reply once to this nudge id (%s-nudge) with bridge_reply status=done and report "ack".\n' "$id" "$id" > "$tmp" 2>/dev/null; then
    mv -- "$tmp" "$inbox/$id-nudge.md" 2>/dev/null || rm -f -- "$tmp"
  fi
  wd_push "Worker stuck · $name" "task $id: pane waits at a prompt, no file changes for ${idle}+ min (nudge sent)" || true
  wd_mark "$state" || true
  echo "watchdog: worker $name stuck task=$id alert=$path"
  return 1
}

wd_check_all_workers() {
  local main=$1 root=${2%/} now=${3:-$(date +%s)} wt name
  [ -d "$root" ] || return 0
  for wt in "$root"/*/; do
    [ -d "$wt" ] || continue
    [ ! -L "${wt%/}" ] || continue
    name=$(basename "$wt")
    [[ $name =~ $_WD_NAME_RE ]] || continue
    wd_check_worker "$name" "${wt%/}" "$main" "$now" || true
  done
  return 0
}
