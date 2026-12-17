"""Retiring a finished bridge worker: scripts/worker-retire.sh and the spawner's retire paths.

Scratch layout per test (no network — every remote is a local path), the one the scripts derive:
`<root>/origin.git` (bare, `dev`), `<root>/main` (its clone, with worker-retire.sh, worker-spawner.sh and
lib/branch-trust.sh copied in) and `<root>/app-wt/<name>` (worktrees on `feat/<name>`, created from
refs/remotes/origin/dev like worker.sh does). A worker is "merged" when its commit was pushed to origin's
dev BY PATH — the main clone's origin/dev stays stale, so only the script's own fetch can see the merge.
`tmux` is a PATH stub that logs its argv. The spawner's `sleep` is a PATH stub that marks the end of each
tick, so a spawner run is: seed requests/workers → start → wait for the first tick → SIGTERM.
The executable scripts' `bash -n` + index-mode pins live in test_pre_push_hook.py.
"""

import os
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPTS = _REPO_ROOT / "scripts"
_RETIRE = _SCRIPTS / "worker-retire.sh"
_SPAWNER = _SCRIPTS / "worker-spawner.sh"
_RECYCLE = _SCRIPTS / "worker-recycle.sh"
_TRUST_LIB = _SCRIPTS / "lib" / "branch-trust.sh"
_WATCHDOG_LIB = _SCRIPTS / "lib" / "watchdog.sh"  # sourced by the spawner
_TIMEOUT_S = 30
_SPAWNER_DEADLINE_S = 15
_GIT_ENV_PREFIX = "GIT_"
_BASE_REF = "refs/remotes/origin/dev"
_REFUSED = 1
_SIGTERM_EXIT = 143
_WT_DIR = "app-wt"
_BRANCH_PREFIX = "feat/"
_NOT_RETIRED = "NOT retired"
_SECONDS_PER_HOUR = 3600

_BRIDGE = Path(".claude", "bridge")
_INBOX = _BRIDGE / "inbox"
_OUTBOX = _BRIDGE / "outbox"
_PROCESSED = _BRIDGE / "processed"
_RETIRE_REQUESTS = _BRIDGE / "retire"
_RETIRE_LOG = _BRIDGE / "retire-log"
_RECYCLE_REQUESTS = _BRIDGE / "recycle"
_RECYCLE_LOG = _BRIDGE / "recycle-log"
_TASK_BRANCH = "feat/task"
_IGNORED_DIR = Path("build-cache")
_APP = Path("app.py")
# Ignored like in the real repo: the bridge runtime dirs; plus one ordinary ignored dir. `.env` and
# `.env.test` are deliberately NOT ignored here — the script must let those two through by itself.
_GITIGNORE = "\n".join(
    [
        _INBOX.as_posix() + "/",
        _OUTBOX.as_posix() + "/",
        _PROCESSED.as_posix() + "/",
        _IGNORED_DIR.as_posix() + "/",
        "",
    ]
)

_STUB_TMUX = '#!/bin/sh\nprintf \'%s\\n\' "$*" >> "$STUB_TMUX_LOG"\nexit 0\n'
# Marks the end of a spawner tick, then returns quickly so a TERM is handled at once.
_STUB_SLEEP = '#!/bin/sh\n: > "$STUB_TICK"\nexec /bin/sleep 0.05\n'
# Stands in for worker-up.sh in the scratch main: logs its argv (one line per call), fails on demand.
_STUB_UP = (
    "#!/bin/sh\n"
    'printf \'%s|%s|%s\\n\' "$1" "${2-}" "${3-}" >> "$STUB_UP_LOG"\n'
    'if [ -n "${STUB_UP_FAIL-}" ]; then echo "worker-up exploded" >&2; exit 1; fi\n'
    'echo "stub worker-up ok"\n'
)
_REPLY_DONE = "---\nid: t1\nstatus: done\n---\nmerged\n"
_REPLY_BLOCKED = "---\nid: t1\nstatus: blocked\n---\nneeds a key\n"


# ─────────────────────────────────────────────
# Scratch repos
# ─────────────────────────────────────────────


@pytest.fixture(scope="session")
def git_env() -> dict[str, str]:
    """The test env without any GIT_* leaking in, no global/system config, no prompts, a fixed identity."""
    base = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(_GIT_ENV_PREFIX)
        and k
        not in (
            "BASH_ENV",
            "ENV",
            "WORKER_RC",
            "RETIRE_AFTER_H",
            "TMUX",
            "STUB_UP_FAIL",
        )
    }
    return {
        **base,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": "battery",
        "GIT_AUTHOR_EMAIL": "battery@example.invalid",
        "GIT_COMMITTER_NAME": "battery",
        "GIT_COMMITTER_EMAIL": "battery@example.invalid",
    }


def _git(args: list[str], env: dict[str, str], cwd: Path) -> str:
    done = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", *args],
        capture_output=True,
        text=True,
        cwd=cwd,
        env=env,
        timeout=_TIMEOUT_S,
    )
    assert done.returncode == 0, f"git {args}: {done.stderr}"
    return done.stdout


def _write(root: Path, rel: Path, body: str) -> Path:
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_text(body)
    return root / rel


def _install_stub(bin_dir: Path, name: str, body: str) -> None:
    (bin_dir / name).write_text(body)
    (bin_dir / name).chmod(0o755)


@dataclass
class RetireRepo:
    root: Path
    origin: Path
    main: Path
    wt_root: Path
    env: dict[str, str]
    tmux_log: Path
    up_log: Path

    def worker(
        self,
        name: str,
        *,
        merged: bool = True,
        branch: str | None = None,
        path: Path | None = None,
    ) -> Path:
        """A worktree at app-wt/<name> (or `path`) on a new branch from the current origin dev, one
        commit on it. merged: that commit is pushed to origin's dev by path (main's origin/dev stays stale)."""
        branch = branch or f"{_BRANCH_PREFIX}{name}"
        _git(["fetch", "-q", "origin"], self.env, self.main)
        wt = path or self.wt_root / name
        _git(
            ["worktree", "add", "-q", "-b", branch, str(wt), _BASE_REF],
            self.env,
            self.main,
        )
        _write(wt, Path(f"work-{name}.txt"), f"{name}\n")
        _git(["add", "-A"], self.env, wt)
        _git(["commit", "-q", "-m", f"work {name}"], self.env, wt)
        if merged:
            stale = _git(["rev-parse", _BASE_REF], self.env, self.main).strip()
            _git(["push", "-q", str(self.origin), f"{branch}:dev"], self.env, self.main)
            # Newer git also advances the tracking ref when the pushed URL equals a configured
            # remote's; pin it back so main's origin/dev stays stale on every git version.
            _git(["update-ref", _BASE_REF, stale], self.env, self.main)
        return wt

    def retire(
        self, *args: str, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(self.main / "scripts" / _RETIRE.name), *args],
            cwd=self.root,  # the script resolves its repo from its own path, not the cwd
            capture_output=True,
            text=True,
            env=env or self.env,
            timeout=_TIMEOUT_S,
        )

    def push_tip(self, branch: str, remote_branch: str) -> None:
        """Publish `branch`'s tip as origin's `remote_branch` (by path: main's own refs stay stale)."""
        _git(
            ["push", "-q", str(self.origin), f"{branch}:{remote_branch}"],
            self.env,
            self.main,
        )

    def record_base(self, name: str, body: str) -> None:
        """The spawn-time base record worker.sh writes into the repo's git dir."""
        _write(self.main / ".git", Path("cc-worker-base", name), body)

    def recycle(
        self, *args: str, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(self.main / "scripts" / _RECYCLE.name), *args],
            cwd=self.root,
            capture_output=True,
            text=True,
            env=env or self.env,
            timeout=_TIMEOUT_S,
        )

    def up_calls(self) -> list[str]:
        if not self.up_log.exists():
            return []
        return self.up_log.read_text().splitlines()

    def has_branch(self, branch: str) -> bool:
        listed = _git(["branch", "--list", branch], self.env, self.main)
        return bool(listed.strip())

    def is_registered(self, wt: Path) -> bool:
        listed = _git(["worktree", "list", "--porcelain"], self.env, self.main)
        return f"worktree {wt.resolve()}" in listed or f"worktree {wt}" in listed

    def tmux_calls(self) -> list[str]:
        if not self.tmux_log.exists():
            return []
        return self.tmux_log.read_text().splitlines()


def _make_retire_repo(root: Path, git_env: dict[str, str]) -> RetireRepo:
    origin = root / "origin.git"
    seed = root / "seed"
    _git(["init", "-q", "--bare", "-b", "dev", str(origin)], git_env, root)
    _git(["init", "-q", "-b", "dev", str(seed)], git_env, root)
    _write(seed, Path(".gitignore"), _GITIGNORE)
    _write(seed, _APP, "code\n")
    _git(["add", "-A"], git_env, seed)
    _git(["commit", "-q", "-m", "base"], git_env, seed)
    _git(["push", "-q", str(origin), "dev"], git_env, seed)

    main = root / "main"
    _git(["clone", "-q", "-b", "dev", str(origin), str(main)], git_env, root)
    (main / "scripts" / "lib").mkdir(parents=True)
    for src, rel in (
        (_RETIRE, Path("scripts", _RETIRE.name)),
        (_SPAWNER, Path("scripts", _SPAWNER.name)),
        (_RECYCLE, Path("scripts", _RECYCLE.name)),
        (_TRUST_LIB, Path("scripts", "lib", _TRUST_LIB.name)),
        (_WATCHDOG_LIB, Path("scripts", "lib", _WATCHDOG_LIB.name)),
    ):
        shutil.copy2(src, main / rel)

    stubs = root / "bin"
    stubs.mkdir()
    _install_stub(stubs, "tmux", _STUB_TMUX)
    tmux_log = root / "tmux.log"
    up_log = root / "up.log"
    (main / "scripts" / "worker-up.sh").write_text(_STUB_UP)
    env = {
        **git_env,
        "PATH": f"{stubs}{os.pathsep}{git_env.get('PATH', '')}",
        "STUB_TMUX_LOG": str(tmux_log),
        "STUB_UP_LOG": str(up_log),
    }
    return RetireRepo(
        root=root,
        origin=origin,
        main=main,
        wt_root=root / _WT_DIR,
        env=env,
        tmux_log=tmux_log,
        up_log=up_log,
    )


@pytest.fixture
def repo(tmp_path: Path, git_env: dict[str, str]) -> RetireRepo:
    return _make_retire_repo(tmp_path, git_env)


def _kill_call(name: str) -> str:
    return f"kill-session -t =cc-{name}"


def _assert_retired(
    repo: RetireRepo, result: subprocess.CompletedProcess[str], name: str
) -> None:
    assert result.returncode == 0, result.stdout + result.stderr
    wt = repo.wt_root / name
    assert not wt.exists(), f"{wt} is still on disk"
    assert not repo.is_registered(wt), "the worktree is still registered"
    assert not repo.has_branch(f"{_BRANCH_PREFIX}{name}"), "the local branch was kept"
    assert repo.tmux_calls() == [_kill_call(name)]


def _assert_untouched(
    repo: RetireRepo,
    result: subprocess.CompletedProcess[str],
    name: str,
    reason: str,
) -> None:
    assert result.returncode == _REFUSED, result.stdout + result.stderr
    assert _NOT_RETIRED in result.stderr and reason in result.stderr, result.stderr
    wt = repo.wt_root / name
    assert wt.is_dir(), f"{wt} was removed"
    assert repo.is_registered(wt), "the worktree was unregistered"
    assert repo.has_branch(f"{_BRANCH_PREFIX}{name}"), "the local branch was deleted"
    assert repo.tmux_calls() == [], "tmux was called on a refusal"


# ─────────────────────────────────────────────
# worker-retire.sh
# ─────────────────────────────────────────────


def test_retire_removes_a_merged_clean_worker_seen_only_through_a_fresh_fetch(
    repo: RetireRepo,
) -> None:
    repo.worker("w1")
    stale = _git(["rev-parse", _BASE_REF], repo.env, repo.main).strip()
    tip = _git(["rev-parse", f"{_BRANCH_PREFIX}w1"], repo.env, repo.main).strip()
    assert stale != tip, "setup: main's origin/dev already holds the merge"

    result = repo.retire("w1")

    _assert_retired(repo, result, "w1")
    assert "retired" in result.stdout, result.stdout


def test_retire_tags_the_auto_mode_in_its_report(repo: RetireRepo) -> None:
    repo.worker("w1")

    result = repo.retire("w1", "--auto")

    _assert_retired(repo, result, "w1")
    assert "retired (--auto)" in result.stdout, result.stdout


def test_retire_refuses_an_unmerged_worker(repo: RetireRepo) -> None:
    repo.worker("w1", merged=False)

    _assert_untouched(repo, repo.retire("w1"), "w1", "not in origin/dev")


def test_retire_refuses_a_tracked_edit(repo: RetireRepo) -> None:
    wt = repo.worker("w1")
    (wt / _APP).write_text("edited\n")

    _assert_untouched(repo, repo.retire("w1"), "w1", "uncommitted or untracked")
    assert (wt / _APP).read_text() == "edited\n"


def test_retire_refuses_an_untracked_non_ignored_file(repo: RetireRepo) -> None:
    wt = repo.worker("w1")
    _write(wt, Path("notes.txt"), "draft\n")

    _assert_untouched(repo, repo.retire("w1"), "w1", "notes.txt")


def test_retire_refuses_an_env_lookalike_copy(repo: RetireRepo) -> None:
    # Only `.env` and `.env.test` themselves are disposable: the exemption is an exact-line match.
    wt = repo.worker("w1")
    _write(wt, Path(".env.backup"), "K=V\n")

    _assert_untouched(repo, repo.retire("w1"), "w1", ".env.backup")


def test_retire_ignores_ignored_files_and_untracked_env_copies(
    repo: RetireRepo,
) -> None:
    wt = repo.worker("w1")
    _write(wt, _IGNORED_DIR / "blob.bin", "cache\n")
    _write(wt, Path(".env"), "K=V\n")
    _write(wt, Path(".env.test"), "K=T\n")
    _write(wt, _OUTBOX / "t1.md", _REPLY_DONE)

    _assert_retired(repo, repo.retire("w1"), "w1")


def test_retire_refuses_a_pending_inbox_task(repo: RetireRepo) -> None:
    wt = repo.worker("w1")
    _write(wt, _INBOX / "x.md", "task\n")

    _assert_untouched(repo, repo.retire("w1"), "w1", "waiting in its inbox")


def test_retire_refuses_a_delivered_task_without_a_reply(repo: RetireRepo) -> None:
    # The NEWEST delivered task decides: t1 has a reply, the later t2 does not.
    wt = repo.worker("w1")
    _write(wt, _PROCESSED / "1700000000000-t1.md", "task 1\n")
    _write(wt, _PROCESSED / "1700000000001-t2.md", "task 2\n")
    _write(wt, _OUTBOX / "t1.md", _REPLY_DONE)

    _assert_untouched(repo, repo.retire("w1"), "w1", "task 't2'")


def test_retire_accepts_a_delivered_task_with_its_reply(repo: RetireRepo) -> None:
    wt = repo.worker("w1")
    _write(wt, _PROCESSED / "1700000000000-t1.md", "task 1\n")
    _write(wt, _PROCESSED / "1700000000001-t2.md", "task 2\n")
    _write(wt, _OUTBOX / "t2.md", _REPLY_DONE)

    _assert_retired(repo, repo.retire("w1"), "w1")


@pytest.mark.parametrize("name", ["../x", "-x", "a b", "a/b", "x" * 42, ""], ids=repr)
def test_retire_refuses_an_invalid_name(name: str, repo: RetireRepo) -> None:
    repo.worker("x")

    result = repo.retire(name)

    assert result.returncode == _REFUSED, result.stderr
    assert "invalid worker name" in result.stderr, result.stderr
    assert (repo.wt_root / "x").is_dir()
    assert repo.tmux_calls() == []


def test_retire_refuses_without_arguments(repo: RetireRepo) -> None:
    result = repo.retire()

    assert result.returncode == _REFUSED, result.stderr
    assert "usage:" in result.stderr, result.stderr


def test_retire_refuses_an_unknown_worker(repo: RetireRepo) -> None:
    result = repo.retire("ghost")

    assert result.returncode == _REFUSED, result.stderr
    assert "does not exist" in result.stderr, result.stderr
    assert repo.tmux_calls() == []


def test_retire_refuses_a_directory_that_is_not_a_worktree(repo: RetireRepo) -> None:
    (repo.wt_root / "loose").mkdir(parents=True)

    result = repo.retire("loose")

    assert result.returncode == _REFUSED, result.stderr
    assert "is not a worktree of" in result.stderr, result.stderr
    assert (repo.wt_root / "loose").is_dir()
    assert repo.tmux_calls() == []


def test_retire_refuses_a_worktree_on_a_protected_branch(repo: RetireRepo) -> None:
    repo.worker("onmain", branch="main")

    result = repo.retire("onmain")

    assert result.returncode == _REFUSED, result.stderr
    assert "is not a worker branch" in result.stderr, result.stderr
    assert (repo.wt_root / "onmain").is_dir()
    assert repo.has_branch("main")
    assert repo.tmux_calls() == []


def test_retire_refuses_a_detached_worktree(repo: RetireRepo) -> None:
    wt = repo.worker("w1")
    _git(["checkout", "-q", "--detach"], repo.env, wt)

    result = repo.retire("w1")

    assert result.returncode == _REFUSED, result.stderr
    assert "detached HEAD" in result.stderr, result.stderr
    assert wt.is_dir()
    assert repo.tmux_calls() == []


def test_retire_refuses_when_origin_dev_cannot_be_fetched(repo: RetireRepo) -> None:
    repo.worker("w1")
    repo.origin.rename(repo.root / "origin.gone")

    _assert_untouched(repo, repo.retire("w1"), "w1", "could not fetch origin dev")


@pytest.mark.parametrize("target_at", ["outside", "inside"])
def test_retire_refuses_a_symlink_to_another_dirty_worktree(
    target_at: str, repo: RetireRepo
) -> None:
    # `git worktree remove` on the link would delete its target: another registered, dirty tree.
    repo.wt_root.mkdir(parents=True, exist_ok=True)
    if target_at == "outside":
        target = repo.worker("ext", path=repo.root / "elsewhere" / "ext")
    else:
        target = repo.worker("real")
    _write(target, Path("notes.txt"), "draft\n")
    link = repo.wt_root / "lnk"
    link.symlink_to(target, target_is_directory=True)

    result = repo.retire("lnk")

    assert result.returncode == _REFUSED, result.stdout + result.stderr
    assert "is a symlink" in result.stderr, result.stderr
    assert link.is_symlink(), "the symlink was removed or replaced"
    assert (target / "notes.txt").read_text() == "draft\n"
    assert repo.is_registered(target), "the target worktree was unregistered"
    assert repo.has_branch(f"{_BRANCH_PREFIX}{target.name}")
    assert repo.tmux_calls() == []


@pytest.mark.parametrize("reason", [None, "on a usb disk"], ids=["bare", "with-reason"])
def test_retire_refuses_a_locked_worktree_before_closing_its_session(
    reason: str | None, repo: RetireRepo
) -> None:
    wt = repo.worker("w1")
    lock = ["worktree", "lock", *(["--reason", reason] if reason else []), str(wt)]
    _git(lock, repo.env, repo.main)

    _assert_untouched(repo, repo.retire("w1"), "w1", "is locked")


def test_retire_refuses_a_modified_tracked_env_file(repo: RetireRepo) -> None:
    # The .env exemption is for worker.sh's untracked copies only: a committed .env is ordinary code.
    wt = repo.worker("w1", merged=False)
    _write(wt, Path(".env"), "K=V\n")
    _git(["add", ".env"], repo.env, wt)
    _git(["commit", "-q", "-m", "env"], repo.env, wt)
    _git(
        ["push", "-q", str(repo.origin), f"{_BRANCH_PREFIX}w1:dev"], repo.env, repo.main
    )
    (wt / ".env").write_text("K=changed\n")

    _assert_untouched(repo, repo.retire("w1"), "w1", ".env")
    assert (wt / ".env").read_text() == "K=changed\n"


def test_retire_reports_a_kept_branch_when_branch_delete_refuses(
    repo: RetireRepo,
) -> None:
    # No upstream: `branch -d` checks against main's HEAD (the stale local dev), not origin/dev.
    repo.worker("w1")
    _git(["branch", "--unset-upstream", f"{_BRANCH_PREFIX}w1"], repo.env, repo.main)

    result = repo.retire("w1")

    assert result.returncode == 0, result.stdout + result.stderr
    assert not (repo.wt_root / "w1").exists()
    assert repo.has_branch(f"{_BRANCH_PREFIX}w1"), "setup: branch -d did not refuse"
    last = result.stdout.strip().splitlines()[-1]
    assert last.endswith(f"branch {_BRANCH_PREFIX}w1 kept (git branch -d refused)"), (
        last
    )
    assert repo.tmux_calls() == [_kill_call("w1")]


# Runs the real git, but first drops a bridge file when a fetch starts — after the first bridge check.
_STUB_GIT_LATE_TASK = """#!/bin/sh
for a in "$@"; do
  if [ "$a" = fetch ]; then mkdir -p "$LATE_DIR" && printf 'task\\n' > "$LATE_DIR/$LATE_FILE"; break; fi
done
exec "$REAL_GIT" "$@"
"""


@pytest.mark.parametrize(
    ("late_dir", "late_file", "reason"),
    [
        pytest.param(_INBOX, "late.md", "waiting in its inbox", id="inbox-task"),
        pytest.param(
            _PROCESSED, "1700000000009-late.md", "task 'late'", id="delivered-no-reply"
        ),
    ],
)
def test_retire_rechecks_the_bridge_after_the_fetch(
    late_dir: Path, late_file: str, reason: str, repo: RetireRepo
) -> None:
    wt = repo.worker("w1")
    real_git = shutil.which("git", path=repo.env["PATH"])
    assert real_git is not None
    stubs = repo.root / "git-bin"
    stubs.mkdir()
    _install_stub(stubs, "git", _STUB_GIT_LATE_TASK)
    env = {
        **repo.env,
        "PATH": f"{stubs}{os.pathsep}{repo.env['PATH']}",
        "REAL_GIT": real_git,
        "LATE_DIR": str(wt / late_dir),
        "LATE_FILE": late_file,
    }

    result = repo.retire("w1", env=env)

    assert (wt / late_dir / late_file).is_file(), "setup: the fetch hook never ran"
    _assert_untouched(repo, result, "w1", reason)


def test_retire_ignores_shadowing_refs_named_like_its_full_refs(
    repo: RetireRepo,
) -> None:
    # Every short name the script could mean resolves to the unmerged tip (or, for the worker branch, to
    # a merged commit): only refs/heads/<branch> vs a freshly fetched refs/heads/dev may decide.
    wt = repo.worker("w1", merged=False)
    tip = f"{_BRANCH_PREFIX}w1"
    _git(["branch", "origin/dev", tip], repo.env, repo.main)
    _git(["tag", "origin/dev", tip], repo.env, repo.main)
    _git(["tag", tip, _BASE_REF], repo.env, repo.main)
    _git(
        ["push", "-q", str(repo.origin), f"refs/heads/{tip}:refs/tags/dev"],
        repo.env,
        repo.main,
    )
    assert _git(["rev-parse", "refs/tags/origin/dev"], repo.env, repo.main) == _git(
        ["rev-parse", "HEAD"], repo.env, wt
    ), "setup: the shadow tag misses the tip"

    _assert_untouched(repo, repo.retire("w1"), "w1", "not in origin/dev")


def test_retire_accepts_a_41_character_name_at_the_name_check(
    repo: RetireRepo,
) -> None:
    result = repo.retire("x" * 41)

    assert result.returncode == _REFUSED, result.stderr
    assert "invalid worker name" not in result.stderr, result.stderr
    assert "does not exist" in result.stderr, result.stderr


# ─────────────────────────────────────────────
# worker-retire.sh: merged into the recorded base
# ─────────────────────────────────────────────


def test_retire_accepts_a_worker_merged_into_its_recorded_base(
    repo: RetireRepo,
) -> None:
    repo.worker("w1", merged=False)
    repo.push_tip(f"{_BRANCH_PREFIX}w1", _TASK_BRANCH)
    _git(["fetch", "-q", "origin"], repo.env, repo.main)
    _git(
        ["branch", f"--set-upstream-to=origin/{_TASK_BRANCH}", f"{_BRANCH_PREFIX}w1"],
        repo.env,
        repo.main,
    )
    repo.record_base("w1", f"{_TASK_BRANCH}\n")

    result = repo.retire("w1")

    _assert_retired(repo, result, "w1")
    assert f"merged into origin/{_TASK_BRANCH}" in result.stdout, result.stdout


def test_retire_reports_dev_when_the_worker_is_merged_into_dev_despite_a_base(
    repo: RetireRepo,
) -> None:
    repo.worker("w1")
    repo.record_base("w1", f"{_TASK_BRANCH}\n")

    result = repo.retire("w1")

    _assert_retired(repo, result, "w1")
    assert "merged into origin/dev" in result.stdout, result.stdout


def test_retire_refuses_an_unmerged_worker_and_names_the_recorded_base(
    repo: RetireRepo,
) -> None:
    repo.worker("w1", merged=False)
    repo.push_tip(
        "dev", _TASK_BRANCH
    )  # the base exists on the remote, without the worker's commit
    repo.record_base("w1", f"{_TASK_BRANCH}\n")

    _assert_untouched(
        repo, repo.retire("w1"), "w1", f"not in origin/dev or origin/{_TASK_BRANCH}"
    )


def test_retire_falls_back_to_dev_only_when_the_base_cannot_be_fetched(
    repo: RetireRepo,
) -> None:
    repo.worker("w1")  # merged into dev
    repo.record_base("w1", "feat/deleted-after-promotion\n")

    result = repo.retire("w1")

    _assert_retired(repo, result, "w1")
    assert "merged into origin/dev" in result.stdout, result.stdout


def test_retire_refuses_an_unmerged_worker_whose_recorded_base_cannot_be_fetched(
    repo: RetireRepo,
) -> None:
    repo.worker("w1", merged=False)
    repo.record_base("w1", "feat/deleted-after-promotion\n")

    _assert_untouched(repo, repo.retire("w1"), "w1", "not in origin/dev")


@pytest.mark.parametrize(
    "record",
    [
        "main\n",
        "origin/dev\n",
        "refs/heads/x\n",
        "x;y\n",
        "feat/w1\n",
        "dev\n",
        "\n",
        "",
    ],
    ids=repr,
)
def test_retire_ignores_an_invalid_or_self_referencing_base_record(
    record: str, repo: RetireRepo
) -> None:
    # Every poisoned base holds the worker's tip on the remote, so honouring it would accept the worker.
    repo.worker("w1", merged=False)
    for remote_branch in ("main", "feat/w1", "x"):
        repo.push_tip(f"{_BRANCH_PREFIX}w1", remote_branch)
    repo.record_base("w1", record)

    result = repo.retire("w1")

    _assert_untouched(repo, result, "w1", "not in origin/dev")
    if (
        record != f"{_BRANCH_PREFIX}w1\n"
    ):  # a self-reference is skipped, though the message still names it
        assert " or origin/" not in result.stderr, result.stderr


def test_retire_refusal_for_a_self_naming_base_record_does_not_mention_a_base(
    repo: RetireRepo,
) -> None:
    repo.worker("w1", merged=False)
    repo.push_tip(
        f"{_BRANCH_PREFIX}w1", f"{_BRANCH_PREFIX}w1"
    )  # honouring it would accept
    repo.record_base("w1", f"{_BRANCH_PREFIX}w1\n")

    result = repo.retire("w1")

    _assert_untouched(repo, result, "w1", "not in origin/dev")
    assert " or origin/" not in result.stderr, result.stderr


def test_retire_removes_the_base_record_with_the_worktree(repo: RetireRepo) -> None:
    repo.worker("w1")
    repo.record_base("w1", f"{_TASK_BRANCH}\n")
    record = repo.main / ".git" / "cc-worker-base" / "w1"
    assert record.is_file()

    _assert_retired(repo, repo.retire("w1"), "w1")

    assert not record.exists(), "the base record outlived the worker"


def test_retire_keeps_the_base_record_on_a_refusal(repo: RetireRepo) -> None:
    repo.worker("w1", merged=False)
    repo.record_base("w1", f"{_TASK_BRANCH}\n")
    record = repo.main / ".git" / "cc-worker-base" / "w1"

    _assert_untouched(repo, repo.retire("w1"), "w1", "not in origin/dev")

    assert record.read_text() == f"{_TASK_BRANCH}\n"


def test_retire_reads_only_the_first_line_of_the_base_record(repo: RetireRepo) -> None:
    repo.worker("w1", merged=False)
    repo.push_tip(f"{_BRANCH_PREFIX}w1", "main")
    repo.record_base("w1", "dev\nmain\n")

    _assert_untouched(repo, repo.retire("w1"), "w1", "not in origin/dev")


# ─────────────────────────────────────────────
# worker-recycle.sh
# ─────────────────────────────────────────────

_NOT_RECYCLED = "NOT recycled"


def _assert_recycle_refused(
    repo: RetireRepo, result: subprocess.CompletedProcess[str], reason: str
) -> None:
    assert result.returncode == _REFUSED, result.stdout + result.stderr
    assert _NOT_RECYCLED in result.stderr and reason in result.stderr, result.stderr
    assert repo.tmux_calls() == [], "tmux was called on a refusal"
    assert repo.up_calls() == [], "worker-up.sh was called on a refusal"


def test_recycle_closes_the_session_and_restarts_on_the_same_branch(
    repo: RetireRepo,
) -> None:
    wt = repo.worker("w1", merged=False)
    _write(wt, _PROCESSED / "1700000000000-t1.md", "task 1\n")
    _write(wt, _OUTBOX / "t1.md", _REPLY_DONE)

    result = repo.recycle("w1")

    assert result.returncode == 0, result.stdout + result.stderr
    assert repo.tmux_calls() == [_kill_call("w1")]
    assert repo.up_calls() == [f"w1|{_BRANCH_PREFIX}w1|"]
    assert f"recycled: fresh session on {_BRANCH_PREFIX}w1" in result.stdout, (
        result.stdout
    )
    assert "stub worker-up ok" in result.stdout, result.stdout
    assert wt.is_dir() and repo.has_branch(f"{_BRANCH_PREFIX}w1")


def test_recycle_hands_the_recorded_base_to_worker_up(repo: RetireRepo) -> None:
    repo.worker("w1", merged=False)
    repo.push_tip(
        "dev", _TASK_BRANCH
    )  # recycle now requires the base to exist on origin
    repo.record_base("w1", f"{_TASK_BRANCH}\n")

    result = repo.recycle("w1")

    assert result.returncode == 0, result.stdout + result.stderr
    assert repo.up_calls() == [f"w1|{_BRANCH_PREFIX}w1|{_TASK_BRANCH}"]


def test_recycle_refuses_a_recorded_base_that_cannot_be_fetched_before_closing_the_session(
    repo: RetireRepo,
) -> None:
    repo.worker("w1", merged=False)
    repo.record_base("w1", "feat/deleted-after-promotion\n")

    result = repo.recycle("w1")

    _assert_recycle_refused(repo, result, "feat/deleted-after-promotion")
    assert "session left running" in result.stderr, result.stderr


def test_recycle_restarts_with_a_fetchable_recorded_base(repo: RetireRepo) -> None:
    repo.worker("w1", merged=False)
    repo.push_tip("dev", _TASK_BRANCH)  # the base exists on the remote
    repo.record_base("w1", f"{_TASK_BRANCH}\n")

    result = repo.recycle("w1")

    assert result.returncode == 0, result.stdout + result.stderr
    assert repo.tmux_calls() == [_kill_call("w1")]
    assert repo.up_calls() == [f"w1|{_BRANCH_PREFIX}w1|{_TASK_BRANCH}"]


@pytest.mark.parametrize(
    "record", ["main\n", "x;y\n", f"{_BRANCH_PREFIX}w1\n", ""], ids=repr
)
def test_recycle_ignores_an_invalid_or_self_referencing_base_record(
    record: str, repo: RetireRepo
) -> None:
    repo.worker("w1", merged=False)
    repo.record_base("w1", record)

    result = repo.recycle("w1")

    assert result.returncode == 0, result.stdout + result.stderr
    assert repo.up_calls() == [f"w1|{_BRANCH_PREFIX}w1|"]


def test_recycle_refuses_a_pending_inbox_task(repo: RetireRepo) -> None:
    wt = repo.worker("w1", merged=False)
    _write(wt, _INBOX / "x.md", "task\n")

    _assert_recycle_refused(repo, repo.recycle("w1"), "waiting in its inbox")


def test_recycle_refuses_when_any_delivered_task_lacks_a_reply_not_only_the_newest(
    repo: RetireRepo,
) -> None:
    wt = repo.worker("w1", merged=False)
    _write(wt, _PROCESSED / "1700000000000-t1.md", "task 1\n")  # no reply
    _write(wt, _PROCESSED / "1700000000001-t2.md", "task 2\n")
    _write(wt, _OUTBOX / "t2.md", _REPLY_DONE)  # the newest IS answered

    _assert_recycle_refused(repo, repo.recycle("w1"), "task 't1'")


def test_recycle_accepts_when_every_delivered_task_has_a_reply(
    repo: RetireRepo,
) -> None:
    wt = repo.worker("w1", merged=False)
    for i in (1, 2, 3):
        _write(wt, _PROCESSED / f"170000000000{i}-t{i}.md", "task\n")
        _write(wt, _OUTBOX / f"t{i}.md", _REPLY_DONE)

    assert repo.recycle("w1").returncode == 0
    assert repo.up_calls() == [f"w1|{_BRANCH_PREFIX}w1|"]


def test_recycle_keeps_uncommitted_work(repo: RetireRepo) -> None:
    wt = repo.worker("w1", merged=False)
    (wt / _APP).write_text("edited\n")

    assert repo.recycle("w1").returncode == 0
    assert (wt / _APP).read_text() == "edited\n"


@pytest.mark.parametrize("name", ["../x", "-x", "a b", "a/b", "x" * 42, ""], ids=repr)
def test_recycle_refuses_an_invalid_name(name: str, repo: RetireRepo) -> None:
    result = repo.recycle(name)

    assert result.returncode == _REFUSED, result.stdout + result.stderr
    assert "invalid worker name" in result.stderr, result.stderr
    assert repo.tmux_calls() == [] and repo.up_calls() == []


def test_recycle_refuses_without_arguments(repo: RetireRepo) -> None:
    result = repo.recycle()

    assert result.returncode == _REFUSED
    assert "usage" in result.stderr


def test_recycle_refuses_an_unknown_worker(repo: RetireRepo) -> None:
    repo.wt_root.mkdir(parents=True, exist_ok=True)

    _assert_recycle_refused(repo, repo.recycle("ghost"), "does not exist")


def test_recycle_refuses_a_directory_that_is_not_a_worktree(repo: RetireRepo) -> None:
    (repo.wt_root / "loose").mkdir(parents=True)

    _assert_recycle_refused(repo, repo.recycle("loose"), "is not a worktree of")


def test_recycle_refuses_a_symlinked_worker_dir(repo: RetireRepo) -> None:
    real = repo.worker("real", merged=False)
    (repo.wt_root / "alias").symlink_to(real)

    _assert_recycle_refused(repo, repo.recycle("alias"), "is a symlink")


def test_recycle_refuses_a_worktree_on_a_protected_branch(repo: RetireRepo) -> None:
    repo.worker("onmain", branch="main", merged=False)

    _assert_recycle_refused(repo, repo.recycle("onmain"), "is not a worker branch")


def test_recycle_refuses_a_detached_worktree(repo: RetireRepo) -> None:
    wt = repo.worker("w1", merged=False)
    _git(["checkout", "-q", "--detach"], repo.env, wt)

    _assert_recycle_refused(repo, repo.recycle("w1"), "detached HEAD")


def test_recycle_reports_a_failed_restart_after_closing_the_session(
    repo: RetireRepo,
) -> None:
    repo.worker("w1", merged=False)

    result = repo.recycle("w1", env={**repo.env, "STUB_UP_FAIL": "1"})

    assert result.returncode == _REFUSED, result.stdout + result.stderr
    assert "worker-up exploded" in result.stderr, result.stderr
    last = result.stderr.strip().splitlines()[-1]
    assert _NOT_RECYCLED in last and "restart failed" in last and "cc-w1" in last, last
    assert repo.tmux_calls() == [_kill_call("w1")]
    assert "recycled: fresh session" not in result.stdout


# ─────────────────────────────────────────────
# worker-spawner.sh: retire requests and the sweep
# ─────────────────────────────────────────────


@dataclass
class SpawnerRun:
    repo: RetireRepo
    returncode: int
    output: str

    @property
    def requests(self) -> Path:
        return self.repo.main / _RETIRE_REQUESTS

    @property
    def rlog(self) -> Path:
        return self.repo.main / _RETIRE_LOG

    @property
    def recycle_requests(self) -> Path:
        return self.repo.main / _RECYCLE_REQUESTS

    @property
    def ylog(self) -> Path:
        return self.repo.main / _RECYCLE_LOG


def _wait_for(path: Path, deadline: float) -> None:
    while not path.exists():
        assert time.monotonic() < deadline, f"timed out waiting for {path}"
        time.sleep(0.02)


def _run_spawner_one_tick(
    repo: RetireRepo,
    retire_after_h: int | str,
    requests: dict[str, str] | None = None,
    recycle_requests: dict[str, str] | None = None,
) -> SpawnerRun:
    """Seed retire (and recycle) requests, run the spawner until its first tick has ended, then SIGTERM it."""
    (repo.main / _RETIRE_REQUESTS).mkdir(parents=True, exist_ok=True)
    for name, body in (requests or {}).items():
        (repo.main / _RETIRE_REQUESTS / name).write_text(body)
    (repo.main / _RECYCLE_REQUESTS).mkdir(parents=True, exist_ok=True)
    for name, body in (recycle_requests or {}).items():
        (repo.main / _RECYCLE_REQUESTS / name).write_text(body)
    stubs = repo.root / "spawner-bin"
    stubs.mkdir()
    _install_stub(stubs, "sleep", _STUB_SLEEP)
    tick = repo.root / "tick"
    env = {
        **repo.env,
        "PATH": f"{stubs}{os.pathsep}{repo.env['PATH']}",
        "STUB_TICK": str(tick),
        "RETIRE_AFTER_H": str(retire_after_h),
    }
    deadline = time.monotonic() + _SPAWNER_DEADLINE_S
    proc = subprocess.Popen(
        ["bash", str(repo.main / "scripts" / _SPAWNER.name)],
        cwd=repo.root,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=env,
        start_new_session=True,
    )
    try:
        _wait_for(tick, deadline)
        proc.send_signal(signal.SIGTERM)
        output, _ = proc.communicate(timeout=_SPAWNER_DEADLINE_S)
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate(timeout=_TIMEOUT_S)
    return SpawnerRun(repo=repo, returncode=proc.returncode, output=output)


def _reply(wt: Path, body: str, age_h: float) -> None:
    reply = _write(wt, _OUTBOX / "t1.md", body)
    mtime = time.time() - age_h * _SECONDS_PER_HOUR
    os.utime(reply, (mtime, mtime))


@pytest.fixture(scope="module")
def request_run(
    tmp_path_factory: pytest.TempPathFactory, git_env: dict[str, str]
) -> SpawnerRun:
    repo = _make_retire_repo(tmp_path_factory.mktemp("retire-requests"), git_env)
    repo.worker("reqmerged")
    repo.worker("requnmerged", merged=False)
    # The sweep is off: only the requests can retire anything here.
    return _run_spawner_one_tick(
        repo,
        retire_after_h=0,
        requests={
            "reqmerged": "",
            "requnmerged": "",
            "-bad": "",  # invalid name: rejected, never passed to worker-retire.sh
            "later.tmp": "",  # in-flight write: skipped
        },
    )


def test_spawner_exits_on_term_after_a_retire_tick(request_run: SpawnerRun) -> None:
    assert request_run.returncode == _SIGTERM_EXIT, request_run.output


def test_spawner_retires_a_requested_merged_worker(request_run: SpawnerRun) -> None:
    repo = request_run.repo
    done = request_run.rlog / "reqmerged.done"
    assert done.is_file(), request_run.output
    assert "retired" in done.read_text()
    assert not (repo.wt_root / "reqmerged").exists()
    assert not repo.has_branch(f"{_BRANCH_PREFIX}reqmerged")
    assert _kill_call("reqmerged") in repo.tmux_calls()
    assert "retired: reqmerged" in request_run.output, request_run.output


def test_spawner_records_a_refused_retire_request(request_run: SpawnerRun) -> None:
    repo = request_run.repo
    refused = request_run.rlog / "requnmerged.refused"
    assert refused.is_file(), request_run.output
    assert "not in origin/dev" in refused.read_text()
    assert not (request_run.rlog / "requnmerged.done").exists()
    assert (repo.wt_root / "requnmerged").is_dir()
    assert repo.has_branch(f"{_BRANCH_PREFIX}requnmerged")
    assert _kill_call("requnmerged") not in repo.tmux_calls()


def test_spawner_consumes_handled_retire_requests(request_run: SpawnerRun) -> None:
    for name in ("reqmerged", "requnmerged", "-bad"):
        assert not (request_run.requests / name).exists(), name


def test_spawner_rejects_an_invalid_retire_name(request_run: SpawnerRun) -> None:
    assert "retire REJECTED: invalid name" in request_run.output, request_run.output
    assert not any("bad" in p.name for p in request_run.rlog.iterdir())


def test_spawner_skips_a_tmp_retire_request(request_run: SpawnerRun) -> None:
    assert (request_run.requests / "later.tmp").exists()
    assert not any("later" in p.name for p in request_run.rlog.iterdir())


@pytest.fixture(scope="module")
def sweep_run(
    tmp_path_factory: pytest.TempPathFactory, git_env: dict[str, str]
) -> SpawnerRun:
    repo = _make_retire_repo(tmp_path_factory.mktemp("retire-sweep"), git_env)
    old_h, threshold_h = 2, 1
    _reply(repo.worker("oldmerged"), _REPLY_DONE, age_h=old_h)
    _reply(repo.worker("freshdone"), _REPLY_DONE, age_h=0)
    _reply(repo.worker("oldunmerged", merged=False), _REPLY_DONE, age_h=old_h)
    dirty = repo.worker("olddirty")
    _write(dirty, Path("notes.txt"), "draft\n")
    _reply(dirty, _REPLY_DONE, age_h=old_h)
    _reply(repo.worker("oldblocked"), _REPLY_BLOCKED, age_h=old_h)
    return _run_spawner_one_tick(repo, retire_after_h=threshold_h)


def test_sweep_retires_an_old_done_merged_worker(sweep_run: SpawnerRun) -> None:
    repo = sweep_run.repo
    assert sweep_run.returncode == _SIGTERM_EXIT, sweep_run.output
    done = sweep_run.rlog / "oldmerged.done"
    assert done.is_file(), sweep_run.output
    assert "retired (--auto)" in done.read_text()
    assert not (repo.wt_root / "oldmerged").exists()
    assert not repo.has_branch(f"{_BRANCH_PREFIX}oldmerged")
    assert repo.tmux_calls() == [_kill_call("oldmerged")]
    assert "retired (sweep): oldmerged" in sweep_run.output, sweep_run.output


@pytest.mark.parametrize(
    "name",
    [
        pytest.param("freshdone", id="reply-younger-than-threshold"),
        pytest.param("oldunmerged", id="unmerged"),
        pytest.param("olddirty", id="dirty"),
        pytest.param("oldblocked", id="reply-not-done"),
    ],
)
def test_sweep_keeps_a_worker_that_is_not_retirable(
    name: str, sweep_run: SpawnerRun
) -> None:
    repo = sweep_run.repo
    assert (repo.wt_root / name).is_dir()
    assert repo.has_branch(f"{_BRANCH_PREFIX}{name}")
    assert _kill_call(name) not in repo.tmux_calls()
    # A sweep refusal is silent: no retire-log entry, no output line.
    assert not any(p.name.startswith(f"{name}.") for p in sweep_run.rlog.iterdir())
    assert name not in sweep_run.output, sweep_run.output


@pytest.fixture(scope="module")
def sweep_off_run(
    tmp_path_factory: pytest.TempPathFactory, git_env: dict[str, str]
) -> SpawnerRun:
    repo = _make_retire_repo(tmp_path_factory.mktemp("retire-sweep-off"), git_env)
    _reply(repo.worker("oldmerged"), _REPLY_DONE, age_h=48)
    return _run_spawner_one_tick(repo, retire_after_h=0)


def test_sweep_is_off_when_retire_after_h_is_zero(sweep_off_run: SpawnerRun) -> None:
    repo = sweep_off_run.repo
    assert sweep_off_run.returncode == _SIGTERM_EXIT, sweep_off_run.output
    assert (repo.wt_root / "oldmerged").is_dir()
    assert repo.has_branch(f"{_BRANCH_PREFIX}oldmerged")
    assert repo.tmux_calls() == []
    assert list(sweep_off_run.rlog.iterdir()) == []


@pytest.mark.parametrize("value", ["abc", "1h"])
def test_sweep_is_off_when_retire_after_h_is_not_an_integer(
    value: str, tmp_path: Path, git_env: dict[str, str]
) -> None:
    repo = _make_retire_repo(tmp_path, git_env)
    _reply(repo.worker("oldmerged"), _REPLY_DONE, age_h=48)

    run = _run_spawner_one_tick(repo, retire_after_h=value)

    assert run.returncode == _SIGTERM_EXIT, run.output
    assert (repo.wt_root / "oldmerged").is_dir()
    assert repo.has_branch(f"{_BRANCH_PREFIX}oldmerged")
    assert repo.tmux_calls() == []
    assert list(run.rlog.iterdir()) == []


# Logs every worker-retire.sh call the spawner makes, then runs the real script beside it.
_RETIRE_REAL = "worker-retire-real.sh"


@pytest.fixture(scope="module")
def sweep_symlink_run(
    tmp_path_factory: pytest.TempPathFactory, git_env: dict[str, str]
) -> tuple[SpawnerRun, Path, Path]:
    repo = _make_retire_repo(tmp_path_factory.mktemp("retire-sweep-link"), git_env)
    old_h = 48
    # An old-done merged worker OUTSIDE app-wt, reachable from it only through a symlink.
    ext = repo.worker("ext", path=repo.root / "elsewhere" / "ext")
    _reply(ext, _REPLY_DONE, age_h=old_h)
    # Control: an ordinary old-done merged worker the same sweep must retire.
    _reply(repo.worker("oldmerged"), _REPLY_DONE, age_h=old_h)
    (repo.wt_root / "extlink").symlink_to(ext, target_is_directory=True)

    scripts = repo.main / "scripts"
    calls = repo.root / "retire-calls.log"
    (scripts / _RETIRE.name).rename(scripts / _RETIRE_REAL)
    _install_stub(
        scripts,
        _RETIRE.name,
        f'#!/usr/bin/env bash\nprintf \'%s\\n\' "$*" >> "{calls}"\n'
        f'exec bash "$(dirname "$0")/{_RETIRE_REAL}" "$@"\n',
    )
    return _run_spawner_one_tick(repo, retire_after_h=1), ext, calls


def test_sweep_skips_a_symlinked_entry_to_a_finished_worker(
    sweep_symlink_run: tuple[SpawnerRun, Path, Path],
) -> None:
    run, ext, calls = sweep_symlink_run
    repo = run.repo
    assert run.returncode == _SIGTERM_EXIT, run.output
    logged = calls.read_text().splitlines() if calls.exists() else []
    # Control: the sweep ran and reached worker-retire.sh for the real worker.
    assert "oldmerged --auto" in logged, (logged, run.output)
    assert not (repo.wt_root / "oldmerged").exists()
    # The link was never handed to worker-retire.sh, and its target worker stays whole.
    assert not any(line.startswith("extlink") for line in logged), logged
    assert (repo.wt_root / "extlink").is_symlink()
    assert ext.is_dir() and repo.is_registered(ext)
    assert repo.has_branch(f"{_BRANCH_PREFIX}ext")
    assert _kill_call("extlink") not in repo.tmux_calls()
    assert _kill_call("ext") not in repo.tmux_calls()


# ─────────────────────────────────────────────
# worker-spawner.sh: recycle requests
# ─────────────────────────────────────────────


@pytest.fixture(scope="module")
def recycle_request_run(
    tmp_path_factory: pytest.TempPathFactory, git_env: dict[str, str]
) -> SpawnerRun:
    repo = _make_retire_repo(tmp_path_factory.mktemp("recycle-requests"), git_env)
    repo.worker("idle", merged=False)
    busy = repo.worker("busy", merged=False)
    _write(busy, _INBOX / "x.md", "task\n")
    return _run_spawner_one_tick(
        repo,
        retire_after_h=0,
        recycle_requests={
            "idle": "",
            "busy": "",
            "-bad": "",  # invalid name: rejected, never passed to worker-recycle.sh
            "later.tmp": "",  # in-flight write: skipped
        },
    )


def test_spawner_recycles_a_requested_idle_worker(
    recycle_request_run: SpawnerRun,
) -> None:
    run = recycle_request_run
    done = run.ylog / "idle.done"
    assert done.is_file(), run.output
    assert "recycled: fresh session" in done.read_text()
    assert f"idle|{_BRANCH_PREFIX}idle|" in run.repo.up_calls()
    assert _kill_call("idle") in run.repo.tmux_calls()
    assert "recycled: idle" in run.output, run.output


def test_spawner_records_a_refused_recycle_request(
    recycle_request_run: SpawnerRun,
) -> None:
    run = recycle_request_run
    refused = run.ylog / "busy.refused"
    assert refused.is_file(), run.output
    assert "waiting in its inbox" in refused.read_text()
    assert not (run.ylog / "busy.done").exists()
    assert _kill_call("busy") not in run.repo.tmux_calls()
    assert not any(c.startswith("busy|") for c in run.repo.up_calls())


def test_spawner_consumes_handled_recycle_requests(
    recycle_request_run: SpawnerRun,
) -> None:
    for name in ("idle", "busy", "-bad"):
        assert not (recycle_request_run.recycle_requests / name).exists(), name


def test_spawner_rejects_an_invalid_recycle_name(
    recycle_request_run: SpawnerRun,
) -> None:
    run = recycle_request_run
    assert "recycle REJECTED: invalid name" in run.output, run.output
    assert not any("bad" in p.name for p in run.ylog.iterdir())


def test_spawner_skips_a_tmp_recycle_request(recycle_request_run: SpawnerRun) -> None:
    run = recycle_request_run
    assert (run.recycle_requests / "later.tmp").exists()
    assert not any("later" in p.name for p in run.ylog.iterdir())
