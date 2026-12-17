# Changelog

## 2026-12 — catch up with the setup as it runs in production

Re-synced the kit with the setup it was extracted from (about two months of changes). Update with
`git pull && ./install.sh <repo>`, PR the diff, then restart the spawner
(`launchctl kickstart -k gui/$(id -u)/<label>`, or re-run `mac/launchd/install.sh --spawner <repo>`).

### Cheaper workers
- **Models.** `implementer`, `test-author` and `code-reviewer` now run on Sonnet; `test-runner` and
  `integration-runner` on Haiku; `pr-reviewer` stays on Opus. The worker's main session defaults to
  `--model sonnet` (`WORKER_MODEL` overrides; a `--model` in the extra flags wins).
- **One worker = one package.** New `scripts/worker-recycle.sh` and a `recycle/<name>` request restart an
  idle worker in a fresh session on the same worktree, branch and base. The spawner handles the request;
  results land in `recycle-log/`.
- **Leaner SOP (`work-package`).** Per step: `implementer` → `test-author` → `test-runner` on the affected
  tests. Once per package: the full suite and `integration-runner` scoped to what the package touched.
  `pr-reviewer` runs once with at most one fix round; the rest become follow-ups. `code-reviewer` is no
  longer in the loop (the agent stays for ad-hoc use). A prompt step (`prompt-engineer` →
  `prompt-evaluator`) applies to repos that keep LLM prompts as files.
- **New agents** `prompt-engineer` and `prompt-evaluator` (generic versions).
- Agents with memory are told to keep `MEMORY.md` under about 120 lines.

### Task branches
- A spawn request's optional second line names a base; a NEW worker branch is cut from `origin/<base>`.
  The base is recorded in `<git-common-dir>/cc-worker-base/<name>` for retire and recycle. New
  `valid_base_branch` in `scripts/lib/branch-trust.sh`; the trust check still compares against `origin/BASE`.
- `worker-retire.sh` accepts a branch merged into `origin/BASE` or into its recorded task base, refuses
  locked worktrees, and removes the base record with the worktree.
- `worker-up.sh <name> [branch] [base]`; `WORKER_BASE` and `WORKER_MODEL` ride through tmux.

### Watchdog
- The spawner touches `spawn-log/.heartbeat` every loop. New `scripts/worker-watchdog.sh` and
  `scripts/lib/watchdog.sh`: a stale heartbeat or a worker with an open task waiting at a permission
  prompt (no file changes for 20 minutes) writes an alert under `.claude/bridge/alerts/`, drops a nudge
  task into the worker's inbox and pushes to the phone through the tracker's ntfy topic
  (`CC_TRACKER_DIR`, `NTFY_TOPIC`, `NTFY=0`). It never kills a session.
- `mac/launchd/install.sh` now also loads a 5-minute `cc-watchdog.<repo>` agent per spawner.

### Guards
- **PRs into the release branch are allowed** (the bash-guard rule and the settings deny entries are gone);
  merging into it stays human-only. The guard self-test and battery follow.
- New rules: workers can only read `.claude/bridge/retire`, `.claude/bridge/recycle` (and their logs) and
  the worker base records. Settings deny `Edit`/`Write` on them.
- Battery: 701 probes (was 686), plus new reference suites `test_worker_retire.py` and
  `test_worker_watchdog.py`. `tests/run-battery.sh` now runs about 1,100 tests.

### Tracker
- Finished workers (newest report `done`) fold into a "Done" group on the board and send no idle push;
  anything idle and silent for a day is hidden. (Board text is Ukrainian.)

### Docs and skills
- `README`, `docs/ARCHITECTURE.md`, `docs/TROUBLESHOOTING.md`, the bridge README and the three skills
  (`work-package`, `cc-orchestrator`, `cc-orchestration-setup`) describe all of the above, plus a list of
  gotchas collected while running the setup.

### Not ported
- Port-offset handling for concurrent integration runs: it lives in the project's own integration runner,
  not in the orchestration files.
- Project-specific skills, rules and agent memory.

## 2026-10 — first public version
Per-repo kit, machine setup, tracker, launchd agents, retire of finished workers.
