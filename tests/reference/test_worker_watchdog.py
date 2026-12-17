"""The bridge watchdog: scripts/lib/watchdog.sh, scripts/worker-watchdog.sh and the spawner's heartbeat + tick.

Scratch layout per test (no network, never the real tracker folder): `<root>/main` is the repo
(its `.claude/bridge/{spawn-log,alerts}` hold the heartbeat and the alerts) and `<root>/app-wt/<name>` are
fake worktrees with `.claude/bridge/{processed,outbox,inbox}`. `tmux` and `curl` are PATH stubs: tmux prints
the pane text kept in `<root>/panes/<name>` (no file = no such session), curl logs its argv and stdin.
The lib is driven with `bash -c 'source scripts/lib/watchdog.sh; wd_x ...'` and an explicit NOW.
HOME, CC_TRACKER_DIR and NTFY_TOPIC point at scratch and NTFY=0 unless push is what is under test.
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
_LIB = _SCRIPTS / "lib" / "watchdog.sh"
_TRUST_LIB = _SCRIPTS / "lib" / "branch-trust.sh"
_WATCHDOG = _SCRIPTS / "worker-watchdog.sh"
_SPAWNER = _SCRIPTS / "worker-spawner.sh"
_TIMEOUT_S = 30
_SPAWNER_DEADLINE_S = 15
_SIGTERM_EXIT = 143
_GIT_ENV_PREFIX = "GIT_"
_DAY_S = 86400
_NUDGE_GAP_S = 1800
_TOPIC = "s3cret-topic-0f9a"

_BRIDGE = Path(".claude", "bridge")
_PROCESSED = _BRIDGE / "processed"
_OUTBOX = _BRIDGE / "outbox"
_INBOX = _BRIDGE / "inbox"
_SPAWN_LOG = _BRIDGE / "spawn-log"
_ALERTS = _BRIDGE / "alerts"

_PROMPT = "Do you want to proceed?"
_STUB_TMUX = (
    "#!/bin/sh\n"
    "for a; do t=$a; done\n"
    'n=${t#=cc-}; n=${n%:}\n'
    '[ -f "$STUB_PANE_DIR/$n" ] || exit 1\n'
    'cat "$STUB_PANE_DIR/$n"\n'
)
_STUB_CURL = (
    "#!/bin/sh\n"
    'printf \'%s\\n\' "$*" >> "$STUB_CURL_LOG"\n'
    'cat >> "$STUB_CURL_STDIN"\n'
    "exit 0\n"
)
_STUB_SLEEP = '#!/bin/sh\necho t >> "$STUB_TICKS"\nexec /bin/sleep 0.05\n'


# ─────────────────────────────────────────────
# Scratch world
# ─────────────────────────────────────────────


@dataclass
class World:
    root: Path
    main: Path
    wt_root: Path
    panes: Path
    env: dict[str, str]
    curl_log: Path
    curl_stdin: Path

    @property
    def alerts(self) -> Path:
        return self.main / _ALERTS

    def alert_files(self, prefix: str = "") -> list[Path]:
        if not self.alerts.is_dir():
            return []
        return sorted(
            p for p in self.alerts.glob(f"{prefix}*.md") if not p.name.startswith(".")
        )

    def clear_alerts(self) -> None:
        for p in self.alerts.glob("*.md"):
            p.unlink()

    def worker(self, name: str, open_ids: tuple[str, ...] = ("t1",)) -> Path:
        """A fake worktree whose files are all old, with `open_ids` delivered and unanswered."""
        wt = self.wt_root / name
        for rel in (_PROCESSED, _OUTBOX, _INBOX):
            (wt / rel).mkdir(parents=True, exist_ok=True)
        old = wt / "app.py"
        old.write_text("code\n")
        _age(old, _DAY_S)
        for i, task in enumerate(open_ids):
            (wt / _PROCESSED / f"17000000000{i:02d}-{task}.md").write_text("task\n")
        return wt

    def pane(self, name: str, text: str) -> None:
        self.panes.mkdir(exist_ok=True)
        (self.panes / name).write_text(text)

    def stuck_pane(self, name: str) -> None:
        self.pane(name, "\n".join([*(f"out {i}" for i in range(1, 40)), _PROMPT]) + "\n")

    def heartbeat(self, age_s: float | None) -> Path:
        """spawn-log/.heartbeat aged `age_s` seconds (None = no heartbeat at all)."""
        log = self.main / _SPAWN_LOG
        log.mkdir(parents=True, exist_ok=True)
        beat = log / ".heartbeat"
        beat.unlink(missing_ok=True)
        if age_s is not None:
            beat.write_text("")
            _age(beat, age_s)
        return beat

    def lib(
        self, script: str, extra_env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", "-c", f'source "{_LIB}"; {script}'],
            capture_output=True,
            text=True,
            cwd=self.root,
            env={**self.env, **(extra_env or {})},
            timeout=_TIMEOUT_S,
        )

    def curl_calls(self) -> list[str]:
        return self.curl_log.read_text().splitlines() if self.curl_log.exists() else []


def _age(path: Path, seconds: float) -> None:
    mt = time.time() - seconds
    os.utime(path, (mt, mt))


def _install_stub(bin_dir: Path, name: str, body: str) -> None:
    (bin_dir / name).write_text(body)
    (bin_dir / name).chmod(0o755)


def _clean_env() -> dict[str, str]:
    drop = {"BASH_ENV", "ENV", "TMUX", "NTFY_SERVER", "NTFY_TOPIC"}
    return {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(_GIT_ENV_PREFIX)
        and not k.startswith("WATCHDOG_")
        and k not in drop
    }


@pytest.fixture
def world(tmp_path: Path) -> World:
    main = tmp_path / "main"
    (main / _SPAWN_LOG).mkdir(parents=True)
    stubs = tmp_path / "bin"
    stubs.mkdir()
    _install_stub(stubs, "tmux", _STUB_TMUX)
    _install_stub(stubs, "curl", _STUB_CURL)
    home = tmp_path / "home"
    home.mkdir()
    curl_log, curl_stdin = tmp_path / "curl.log", tmp_path / "curl.stdin"
    env = {
        **_clean_env(),
        "PATH": f"{stubs}{os.pathsep}{os.environ.get('PATH', '')}",
        "HOME": str(home),
        "CC_TRACKER_DIR": str(tmp_path / "tracker"),
        "NTFY": "0",
        "STUB_PANE_DIR": str(tmp_path / "panes"),
        "STUB_CURL_LOG": str(curl_log),
        "STUB_CURL_STDIN": str(curl_stdin),
    }
    return World(
        root=tmp_path,
        main=main,
        wt_root=tmp_path / "app-wt",
        panes=tmp_path / "panes",
        env=env,
        curl_log=curl_log,
        curl_stdin=curl_stdin,
    )


def _now() -> int:
    return int(time.time())


# ─────────────────────────────────────────────
# Open task ids
# ─────────────────────────────────────────────


def test_open_task_ids_lists_delivered_tasks_without_a_reply_oldest_first(
    world: World,
) -> None:
    wt = world.worker("w1", open_ids=("t1", "t2", "t3"))
    (wt / _OUTBOX / "t2.md").write_text("reply\n")

    result = world.lib(f'wd_open_task_ids "{wt}"')

    assert result.stdout.split() == ["t1", "t3"], result.stderr


def test_open_task_ids_ignores_a_nudge_file(world: World) -> None:
    wt = world.worker("w1", open_ids=("t1",))
    (wt / _PROCESSED / "1700000000009-t1-nudge.md").write_text("nudge\n")

    result = world.lib(f'wd_open_task_ids "{wt}"')

    assert result.stdout.split() == ["t1"], result.stderr


def test_open_task_ids_is_empty_when_every_task_has_a_reply(world: World) -> None:
    wt = world.worker("w1", open_ids=("t1",))
    (wt / _OUTBOX / "t1.md").write_text("reply\n")

    result = world.lib(f'wd_open_task_ids "{wt}"')

    assert result.returncode == 0 and result.stdout == ""


def test_open_task_ids_succeeds_without_a_processed_dir(world: World) -> None:
    (world.wt_root / "bare").mkdir(parents=True)

    result = world.lib(f'wd_open_task_ids "{world.wt_root / "bare"}"')

    assert result.returncode == 0 and result.stdout == ""


# ─────────────────────────────────────────────
# Recent change
# ─────────────────────────────────────────────


def test_recent_change_is_true_for_a_freshly_written_file(world: World) -> None:
    wt = world.worker("w1")
    (wt / "src").mkdir()
    (wt / "src" / "new.py").write_text("x\n")

    assert world.lib(f'wd_recent_change "{wt}" 20').returncode == 0


def test_recent_change_is_false_when_every_file_is_older_than_the_window(
    world: World,
) -> None:
    wt = world.worker("w1")

    assert world.lib(f'wd_recent_change "{wt}" 20').returncode == 1


def test_recent_change_is_false_for_a_missing_worktree(world: World) -> None:
    assert world.lib(f'wd_recent_change "{world.wt_root / "ghost"}" 20').returncode == 1


@pytest.mark.parametrize(
    "rel",
    [
        ".git/index",
        "node_modules/pkg/index.js",
        ".claude/bridge/outbox/t1.md",
        ".claude/bridge/inbox/x.md",
        ".venv/lib/x.py",
        "__pycache__/m.pyc",
    ],
)
def test_recent_change_ignores_noise_directories(rel: str, world: World) -> None:
    wt = world.worker("w1")
    noisy = wt / rel
    noisy.parent.mkdir(parents=True, exist_ok=True)
    noisy.write_text("churn\n")

    assert world.lib(f'wd_recent_change "{wt}" 20').returncode == 1


# ─────────────────────────────────────────────
# Pane prompt detection
# ─────────────────────────────────────────────


@pytest.mark.parametrize(
    "line",
    [
        "Do you want to proceed?",
        "❯ 1. Yes",
        "  ❯1. Yes, and don't ask again",
        "Esc to cancel · Tab to add notes",
        "Continue? (y/n)",
        "Allow once",
        "Allow this command",
        "Allow always",
        "Enter to confirm",
        "Press Enter to continue",
    ],
)
def test_pane_waiting_matches_every_prompt_pattern(line: str, world: World) -> None:
    pane = f"working...\nrunning tool\n{line}\n\n"

    result = world.lib('wd_pane_waiting "$PANE"', {"PANE": pane})

    assert result.returncode == 0, result.stderr


def test_pane_waiting_is_false_for_a_normal_idle_pane(world: World) -> None:
    pane = "● Done. Tests are green.\n\n❯ \n  ? for shortcuts\n"

    assert world.lib('wd_pane_waiting "$PANE"', {"PANE": pane}).returncode == 1


def test_pane_waiting_is_false_for_an_empty_pane(world: World) -> None:
    assert world.lib('wd_pane_waiting ""').returncode == 1


def test_pane_waiting_ignores_a_prompt_that_scrolled_out_of_the_last_15_lines(
    world: World,
) -> None:
    lines = [_PROMPT, *(f"output {i}" for i in range(15))]
    stale = "\n".join(lines) + "\n"
    fresh = "\n".join([_PROMPT, *(f"output {i}" for i in range(14))]) + "\n"

    assert world.lib('wd_pane_waiting "$PANE"', {"PANE": stale}).returncode == 1
    # Control: one line fewer and the prompt is still inside the window.
    assert world.lib('wd_pane_waiting "$PANE"', {"PANE": fresh}).returncode == 0


def test_pane_waiting_does_not_count_blank_lines_against_the_window(
    world: World,
) -> None:
    pane = _PROMPT + "\n" + "\n" * 30 + "\n".join(f"o{i}" for i in range(5)) + "\n"

    assert world.lib('wd_pane_waiting "$PANE"', {"PANE": pane}).returncode == 0


# ─────────────────────────────────────────────
# Heartbeat
# ─────────────────────────────────────────────


def test_heartbeat_touch_creates_the_file_and_its_directory(world: World) -> None:
    target = world.root / "fresh" / "log"

    result = world.lib(f'wd_heartbeat_touch "{target}"')

    assert result.returncode == 0 and (target / ".heartbeat").is_file()


def test_heartbeat_age_is_the_distance_from_now(world: World) -> None:
    beat = world.heartbeat(0)
    mt = int(beat.stat().st_mtime)

    result = world.lib(f'wd_heartbeat_age "{beat.parent}" {mt + 77}')

    assert result.stdout.strip() == "77"


def test_heartbeat_age_says_missing_without_a_heartbeat(world: World) -> None:
    world.heartbeat(None)

    result = world.lib(f'wd_heartbeat_age "{world.main / _SPAWN_LOG}" {_now()}')

    assert result.stdout.strip() == "missing"


def test_check_spawner_default_limit_tolerates_a_slow_spawn(world: World) -> None:
    world.heartbeat(200)

    fresh = world.lib(f'wd_check_spawner "{world.main}" {_now()}')

    assert fresh.returncode == 0 and world.alert_files() == []

    world.heartbeat(700)

    stale = world.lib(f'wd_check_spawner "{world.main}" {_now()}')

    assert stale.returncode == 1 and len(world.alert_files("spawner-")) == 1


def test_check_spawner_passes_on_a_fresh_heartbeat(world: World) -> None:
    world.heartbeat(10)

    result = world.lib(f'wd_check_spawner "{world.main}" {_now()}')

    assert result.returncode == 0 and result.stdout == ""
    assert world.alert_files() == []


@pytest.mark.parametrize("age_s", [None, 700], ids=["missing", "stale"])
def test_check_spawner_alerts_on_a_missing_or_stale_heartbeat(
    age_s: float | None, world: World
) -> None:
    world.heartbeat(age_s)

    result = world.lib(f'wd_check_spawner "{world.main}" {_now()}')

    assert result.returncode == 1, result.stderr
    (alert,) = world.alert_files("spawner-")
    text = alert.read_text()
    assert "launchctl kickstart -k gui/" in text and "cc-spawner" in text
    assert "alert=" in result.stdout
    assert (world.alerts / ".state" / "spawner").is_file()


def test_check_spawner_writes_the_alert_once_and_throttles_the_second_call(
    world: World,
) -> None:
    world.heartbeat(700)
    now = _now()
    assert world.lib(f'wd_check_spawner "{world.main}" {now}').returncode == 1
    world.clear_alerts()

    second = world.lib(f'wd_check_spawner "{world.main}" {now + 60}')

    assert second.returncode == 1
    assert "throttled" in second.stdout
    assert world.alert_files() == [], "a throttled call wrote another alert"


def test_check_spawner_alerts_again_after_the_throttle_gap(world: World) -> None:
    world.heartbeat(700)
    now = _now()
    assert world.lib(f'wd_check_spawner "{world.main}" {now}').returncode == 1
    world.clear_alerts()

    again = world.lib(f'wd_check_spawner "{world.main}" {now + _NUDGE_GAP_S + 65}')

    assert again.returncode == 1 and "throttled" not in again.stdout
    assert len(world.alert_files("spawner-")) == 1


# ─────────────────────────────────────────────
# Push
# ─────────────────────────────────────────────


def test_push_sends_the_topic_over_stdin_and_never_in_argv(world: World) -> None:
    result = world.lib(
        'wd_push "Spawner stalled" "msg here"', {"NTFY": "1", "NTFY_TOPIC": _TOPIC}
    )

    assert result.returncode == 0, result.stderr
    argv = world.curl_calls()
    assert len(argv) == 1
    assert _TOPIC not in argv[0]
    body = world.curl_stdin.read_text()
    assert _TOPIC in body and "Spawner stalled" in body and "msg here" in body


def test_push_reads_the_topic_from_the_tracker_file(world: World) -> None:
    topic_dir = Path(world.env["CC_TRACKER_DIR"])
    topic_dir.mkdir()
    (topic_dir / "ntfy-topic").write_text(f"{_TOPIC}\n")

    result = world.lib('wd_push "t" "m"', {"NTFY": "1"})

    assert result.returncode == 0, result.stderr
    assert _TOPIC in world.curl_stdin.read_text()
    assert _TOPIC not in world.curl_calls()[0]


def test_push_is_silent_when_off_or_without_a_topic(world: World) -> None:
    off = world.lib('wd_push "t" "m"', {"NTFY": "0", "NTFY_TOPIC": _TOPIC})
    no_topic = world.lib('wd_push "t" "m"', {"NTFY": "1"})

    assert off.returncode == 1 and no_topic.returncode == 1
    assert world.curl_calls() == []


def test_push_escapes_quotes_and_newlines_in_the_json_body(world: World) -> None:
    world.lib(
        'wd_push "a \\"b\\"" "$MSG"',
        {"NTFY": "1", "NTFY_TOPIC": _TOPIC, "MSG": "line1\nline2\ttab"},
    )

    body = world.curl_stdin.read_text()
    assert 'a \\"b\\"' in body and "line1\\nline2\\ttab" in body


def test_check_spawner_pushes_the_alert_without_leaking_the_topic_in_argv(
    world: World,
) -> None:
    world.heartbeat(700)

    result = world.lib(
        f'wd_check_spawner "{world.main}" {_now()}',
        {"NTFY": "1", "NTFY_TOPIC": _TOPIC},
    )

    assert result.returncode == 1
    (argv,) = world.curl_calls()
    assert _TOPIC not in argv
    assert "Spawner stalled" in world.curl_stdin.read_text()


# ─────────────────────────────────────────────
# wd_check_worker
# ─────────────────────────────────────────────


def _check(world: World, name: str, now: int) -> subprocess.CompletedProcess[str]:
    wt = world.wt_root / name
    return world.lib(f'wd_check_worker "{name}" "{wt}" "{world.main}" {now}')


def test_check_worker_alerts_and_nudges_a_worker_stuck_at_a_prompt(
    world: World,
) -> None:
    wt = world.worker("w1")
    world.stuck_pane("w1")

    result = _check(world, "w1", _now())

    assert result.returncode == 1, result.stderr
    assert "worker w1 stuck task=t1" in result.stdout
    (alert,) = world.alert_files("w1-")
    lines = alert.read_text().splitlines()
    assert "out 11" in lines and _PROMPT in lines, "the last 30 pane lines are missing"
    assert "out 10" not in lines, "more than the last 30 pane lines were written"
    nudge = wt / _INBOX / "t1-nudge.md"
    assert nudge.is_file() and "t1" in nudge.read_text()
    assert (world.alerts / ".state" / "w1.t1").is_file()


def test_check_worker_does_nothing_on_a_second_call_within_the_gap(
    world: World,
) -> None:
    wt = world.worker("w1")
    world.stuck_pane("w1")
    now = _now()
    assert _check(world, "w1", now).returncode == 1
    world.clear_alerts()
    (wt / _INBOX / "t1-nudge.md").unlink()

    second = _check(world, "w1", now + 60)

    assert second.returncode == 0 and second.stdout == ""
    assert world.alert_files() == []
    assert not (wt / _INBOX / "t1-nudge.md").exists()


def test_check_worker_nudges_again_after_the_gap(world: World) -> None:
    wt = world.worker("w1")
    world.stuck_pane("w1")
    now = _now()
    assert _check(world, "w1", now).returncode == 1
    world.clear_alerts()
    (wt / _INBOX / "t1-nudge.md").unlink()

    third = _check(world, "w1", now + 31 * 60 + 5)

    assert third.returncode == 1
    assert (wt / _INBOX / "t1-nudge.md").is_file()
    assert len(world.alert_files("w1-")) == 1


def test_check_worker_targets_the_newest_open_task(world: World) -> None:
    wt = world.worker("w1", open_ids=("t1", "t2"))
    world.stuck_pane("w1")

    assert _check(world, "w1", _now()).returncode == 1

    assert (wt / _INBOX / "t2-nudge.md").is_file()
    assert not (wt / _INBOX / "t1-nudge.md").exists()


def test_check_worker_pushes_without_leaking_the_topic_in_argv(world: World) -> None:
    world.worker("w1")
    world.stuck_pane("w1")
    now = _now()

    result = world.lib(
        f'wd_check_worker w1 "{world.wt_root / "w1"}" "{world.main}" {now}',
        {"NTFY": "1", "NTFY_TOPIC": _TOPIC},
    )

    assert result.returncode == 1
    (argv,) = world.curl_calls()
    assert _TOPIC not in argv
    assert "Worker stuck" in world.curl_stdin.read_text()


def _quiet_recent_change(world: World) -> None:
    (world.wt_root / "w1" / "edit.py").write_text("just edited\n")


def _quiet_reply(world: World) -> None:
    (world.wt_root / "w1" / _OUTBOX / "t1.md").write_text("reply\n")


def _quiet_idle_pane(world: World) -> None:
    world.pane("w1", "● Done.\n\n❯ \n  ? for shortcuts\n")


def _quiet_no_session(world: World) -> None:
    (world.panes / "w1").unlink()


@pytest.mark.parametrize(
    "quiet",
    [_quiet_recent_change, _quiet_reply, _quiet_idle_pane, _quiet_no_session],
    ids=lambda f: f.__name__.removeprefix("_quiet_"),
)
def test_check_worker_stays_quiet_when_the_worker_is_not_stuck(
    quiet, world: World
) -> None:
    wt = world.worker("w1")
    world.stuck_pane("w1")
    quiet(world)

    result = _check(world, "w1", _now())

    assert result.returncode == 0 and result.stdout == "", result.stderr
    assert world.alert_files() == []
    assert not (wt / _INBOX / "t1-nudge.md").exists()
    assert not (world.alerts / ".state").exists()


# ─────────────────────────────────────────────
# wd_check_all_workers
# ─────────────────────────────────────────────


def test_check_all_workers_checks_each_worker_and_returns_zero_when_checks_fail(
    world: World,
) -> None:
    for name in ("w1", "w2"):
        world.worker(name)
        world.stuck_pane(name)

    result = world.lib(
        f'set -e; wd_check_all_workers "{world.main}" "{world.wt_root}" {_now()}; echo after'
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "after"
    assert len(world.alert_files("w1-")) == 1 and len(world.alert_files("w2-")) == 1


def test_check_all_workers_skips_symlinks_and_invalid_names(world: World) -> None:
    real = world.worker("w1")
    world.stuck_pane("w1")
    (world.wt_root / "lnk").symlink_to(real, target_is_directory=True)
    world.pane("lnk", (world.panes / "w1").read_text())
    for bad in ("bad name", "_under"):
        world.worker(bad)
        world.pane(bad, (world.panes / "w1").read_text())

    result = world.lib(
        f'wd_check_all_workers "{world.main}" "{world.wt_root}" {_now()}'
    )

    assert result.returncode == 0, result.stderr
    assert [p.name.split("-")[0] for p in world.alert_files()] == ["w1"]
    assert (real / _INBOX / "t1-nudge.md").is_file()
    assert not (world.wt_root / "bad name" / _INBOX / "t1-nudge.md").exists()
    assert not (world.wt_root / "_under" / _INBOX / "t1-nudge.md").exists()


def test_check_all_workers_succeeds_without_a_worktree_root(world: World) -> None:
    result = world.lib(f'wd_check_all_workers "{world.main}" "{world.root / "nope"}"')

    assert result.returncode == 0 and result.stdout == ""


# ─────────────────────────────────────────────
# worker-watchdog.sh
# ─────────────────────────────────────────────


def _install_watchdog(world: World) -> Path:
    """The script + lib copied into a scratch git checkout at <root>/main (it derives its paths from there)."""
    subprocess.run(
        ["git", "init", "-q", str(world.main)],
        check=True,
        capture_output=True,
        env=world.env,
        timeout=_TIMEOUT_S,
    )
    (world.main / "scripts" / "lib").mkdir(parents=True)
    shutil.copy2(_WATCHDOG, world.main / "scripts" / _WATCHDOG.name)
    shutil.copy2(_LIB, world.main / "scripts" / "lib" / _LIB.name)
    return world.main / "scripts" / _WATCHDOG.name


def _run_watchdog(
    world: World, *args: str, script: Path | None = None
) -> subprocess.CompletedProcess[str]:
    script = script or _install_watchdog(world)
    return subprocess.run(
        ["bash", str(script), *args],
        capture_output=True,
        text=True,
        cwd=world.root,
        env=world.env,
        timeout=_TIMEOUT_S,
    )


def test_watchdog_script_exits_zero_when_everything_is_fine(world: World) -> None:
    world.heartbeat(5)
    world.worker("w1", open_ids=())

    result = _run_watchdog(world)

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == ""


@pytest.mark.parametrize("age_s", [None, 900], ids=["missing", "stale"])
def test_watchdog_script_exits_one_on_a_dead_spawner(
    age_s: float | None, world: World
) -> None:
    world.heartbeat(age_s)

    result = _run_watchdog(world, "heartbeat")

    assert result.returncode == 1, result.stdout + result.stderr
    assert "spawner stale" in result.stdout
    assert len(world.alert_files("spawner-")) == 1


def test_watchdog_script_exits_one_and_reports_a_stuck_worker(world: World) -> None:
    world.heartbeat(5)
    wt = world.worker("w1")
    world.stuck_pane("w1")

    result = _run_watchdog(world, "workers")

    assert result.returncode == 1, result.stdout + result.stderr
    assert "worker w1 stuck task=t1" in result.stdout
    assert (wt / _INBOX / "t1-nudge.md").is_file()


def test_watchdog_script_heartbeat_mode_ignores_stuck_workers(world: World) -> None:
    world.heartbeat(5)
    wt = world.worker("w1")
    world.stuck_pane("w1")

    result = _run_watchdog(world, "heartbeat")

    assert result.returncode == 0, result.stdout + result.stderr
    assert not (wt / _INBOX / "t1-nudge.md").exists()


def test_watchdog_script_all_mode_reports_both_findings(world: World) -> None:
    world.heartbeat(900)
    world.worker("w1")
    world.stuck_pane("w1")

    result = _run_watchdog(world, "all")

    assert result.returncode == 1
    assert "spawner stale" in result.stdout and "worker w1 stuck" in result.stdout


def test_watchdog_script_exits_two_on_bad_usage(world: World) -> None:
    world.heartbeat(5)

    result = _run_watchdog(world, "bogus")

    assert result.returncode == 2
    assert "usage:" in result.stderr


def test_watchdog_script_exits_two_outside_a_checkout(world: World) -> None:
    loose = world.root / "loose" / "scripts"
    (loose / "lib").mkdir(parents=True)
    shutil.copy2(_WATCHDOG, loose / _WATCHDOG.name)
    shutil.copy2(_LIB, loose / "lib" / _LIB.name)

    result = _run_watchdog(world, script=loose / _WATCHDOG.name)

    assert result.returncode == 2
    assert "cannot resolve the repository root" in result.stderr


# ─────────────────────────────────────────────
# worker-spawner.sh: heartbeat + watchdog tick
# ─────────────────────────────────────────────

# Same API as the real lib, but the all-workers check logs its call and fails.
_FAILING_CHECK = (
    '\nwd_check_all_workers() { echo "$1" >> "$STUB_CHECK_LOG"; return 1; }\n'
)


@dataclass
class SpawnerRun:
    returncode: int
    output: str
    ticks: int


def _run_spawner(
    world: World,
    *,
    ticks: int,
    env_extra: dict[str, str] | None = None,
    failing_check: bool = False,
    stubs_extra: dict[str, str] | None = None,
    scripts: dict[str, str] | None = None,
    requests: dict[str, str] | None = None,
) -> SpawnerRun:
    """Run a scratch copy of the spawner until `ticks` loop iterations ended, then SIGTERM it."""
    subprocess.run(
        ["git", "init", "-q", str(world.main)],
        check=True,
        capture_output=True,
        env=world.env,
        timeout=_TIMEOUT_S,
    )
    lib_dir = world.main / "scripts" / "lib"
    lib_dir.mkdir(parents=True)
    shutil.copy2(_SPAWNER, world.main / "scripts" / _SPAWNER.name)
    shutil.copy2(_TRUST_LIB, lib_dir / _TRUST_LIB.name)
    shutil.copy2(_LIB, lib_dir / _LIB.name)
    if failing_check:
        with (lib_dir / _LIB.name).open("a") as fh:
            fh.write(_FAILING_CHECK)
    stubs = world.root / "spawner-bin"
    stubs.mkdir()
    _install_stub(stubs, "sleep", _STUB_SLEEP)
    for stub_name, body in (stubs_extra or {}).items():
        _install_stub(stubs, stub_name, body)
    for script_name, body in (scripts or {}).items():
        (world.main / "scripts" / script_name).write_text(body)
    for rel, body in (requests or {}).items():
        req = world.main / _BRIDGE / rel
        req.parent.mkdir(parents=True, exist_ok=True)
        req.write_text(body)
    tick_file = world.root / "ticks"
    env = {
        **world.env,
        "PATH": f"{stubs}{os.pathsep}{world.env['PATH']}",
        "STUB_TICKS": str(tick_file),
        "STUB_CHECK_LOG": str(world.root / "check.log"),
        "RETIRE_AFTER_H": "0",
        **(env_extra or {}),
    }
    proc = subprocess.Popen(
        ["bash", str(world.main / "scripts" / _SPAWNER.name)],
        cwd=world.root,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=env,
        start_new_session=True,
    )
    deadline = time.monotonic() + _SPAWNER_DEADLINE_S
    try:
        while True:
            seen = len(tick_file.read_text().splitlines()) if tick_file.exists() else 0
            if seen >= ticks:
                break
            assert time.monotonic() < deadline, f"spawner stopped after {seen} ticks"
            time.sleep(0.02)
        proc.send_signal(signal.SIGTERM)
        output, _ = proc.communicate(timeout=_SPAWNER_DEADLINE_S)
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate(timeout=_TIMEOUT_S)
    return SpawnerRun(returncode=proc.returncode, output=output, ticks=seen)


def test_spawner_touches_the_heartbeat_on_its_first_tick(world: World) -> None:
    beat = world.main / _SPAWN_LOG / ".heartbeat"

    run = _run_spawner(world, ticks=1, env_extra={"WATCHDOG_EVERY_S": "0"})

    assert run.returncode == _SIGTERM_EXIT, run.output
    assert beat.is_file()
    assert time.time() - beat.stat().st_mtime < _SPAWNER_DEADLINE_S


def test_spawner_tick_alerts_and_nudges_a_stuck_worker(world: World) -> None:
    wt = world.worker("w1")
    world.stuck_pane("w1")

    run = _run_spawner(world, ticks=2)

    assert run.returncode == _SIGTERM_EXIT, run.output
    assert (wt / _INBOX / "t1-nudge.md").is_file()
    assert len(world.alert_files("w1-")) == 1


def test_spawner_runs_the_watchdog_once_per_interval(world: World) -> None:
    run = _run_spawner(world, ticks=3, failing_check=True)

    assert run.returncode == _SIGTERM_EXIT, run.output
    calls = (world.root / "check.log").read_text().splitlines()
    assert len(calls) == 1, "the 300 s interval ran the check on every tick"


def test_spawner_keeps_looping_when_the_watchdog_check_fails(world: World) -> None:
    run = _run_spawner(world, ticks=3, failing_check=True)

    assert run.returncode == _SIGTERM_EXIT, run.output
    assert run.ticks >= 3
    assert (world.root / "check.log").exists(), "setup: the failing check never ran"
    assert (world.main / _SPAWN_LOG / ".heartbeat").is_file()


def test_spawner_skips_the_watchdog_when_every_s_is_zero(world: World) -> None:
    world.worker("w1")
    world.stuck_pane("w1")

    run = _run_spawner(
        world, ticks=2, env_extra={"WATCHDOG_EVERY_S": "0"}, failing_check=True
    )

    assert run.returncode == _SIGTERM_EXIT, run.output
    assert not (world.root / "check.log").exists()
    assert world.alert_files() == []
    assert not (world.wt_root / "w1" / _INBOX / "t1-nudge.md").exists()


# Between the loop-top touch and the long call, any command the loop runs may stand for "time passed":
# these stubs age the heartbeat to 1000 s, then run the real tool, so only a touch placed right before the
# call keeps it fresh for worker-up / retire.
_STUB_AGE_THEN = '#!/bin/sh\ntouch -t 200001010000 "$STUB_BEAT"\nexec {real} "$@"\n'
_STUB_RECORD_BEAT = (
    "#!/bin/sh\n"
    'if [ -n "$(find "$STUB_BEAT" -mmin -1)" ]; then echo fresh; else echo stale; fi'
    ' > "$STUB_BEAT_SEEN"\n'
)


def _beat_at_call(world: World, *, stub: str, real: str, script: str, request: str) -> str:
    beat = world.main / _SPAWN_LOG / ".heartbeat"
    seen = world.root / "beat_seen"
    _run_spawner(
        world,
        ticks=2,
        env_extra={
            "WATCHDOG_EVERY_S": "0",
            "STUB_BEAT": str(beat),
            "STUB_BEAT_SEEN": str(seen),
        },
        stubs_extra={stub: _STUB_AGE_THEN.format(real=real)},
        scripts={script: _STUB_RECORD_BEAT},
        requests={request: "\n" if request.startswith("spawn/") else ""},
    )
    return seen.read_text().strip()


def test_spawner_refreshes_the_heartbeat_right_before_worker_up(world: World) -> None:
    seen = _beat_at_call(
        world, stub="head", real="/usr/bin/head", script="worker-up.sh", request="spawn/w1"
    )

    assert seen == "fresh"


def test_spawner_refreshes_the_heartbeat_right_before_a_retire(world: World) -> None:
    seen = _beat_at_call(
        world, stub="rm", real="/bin/rm", script="worker-retire.sh", request="retire/w1"
    )

    assert seen == "fresh"
