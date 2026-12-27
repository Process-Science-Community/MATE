"""scripts/monitor.sh: who is told what, and how often. Its commands are pretended; the state
directory, the alerts and the backup age are real."""

from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

# Each answers from a file of the same name, so a test changes the world by writing one.
DOCKER = """#!/bin/sh
case "$*" in
  *" unpause "*) echo "$*" >> "$WORLD/unpaused" ;;
  *" ps "*) cat "$WORLD/containers" ;;
  *psql*) [ -f "$WORLD/no-database" ] && exit 1; cat "$WORLD/failed-jobs" ;;
esac
"""
CURL = """#!/bin/sh
for last; do :; done
case "$last" in
  */ready) [ ! -f "$WORLD/not-ready" ] ;;
  */hook) [ ! -f "$WORLD/no-webhook" ] && echo "$*" >> "$WORLD/sent" ;;
  *) echo "$last" >> "$WORLD/pings" ;;
esac
"""
DF = """#!/bin/sh
printf 'Filesystem blocks used free capacity mount\\n/dev/x 1 1 1 %s%% /\\n' "$(cat "$WORLD/disk")"
"""
OPENSSL = """#!/bin/sh
case "$*" in
  *-enddate*) echo "notAfter=Jan  1 00:00:00 2030 GMT" ;;
  *-checkend*) [ ! -f "$WORLD/certificate-ends" ] ;;
esac
"""

Monitor = Callable[..., list[str]]


@pytest.fixture
def world(tmp_path: Path) -> Path:
    for name, text in {"docker": DOCKER, "curl": CURL, "df": DF, "openssl": OPENSSL}.items():
        path = tmp_path / "bin" / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(text)
        path.chmod(0o755)
    (tmp_path / "containers").write_text("api running healthy\npreflight exited \n")
    (tmp_path / "failed-jobs").touch()
    (tmp_path / "disk").write_text("50")
    (tmp_path / "state").mkdir()
    (tmp_path / "state/last-backup").write_text(str(int(time.time())))
    return tmp_path


@pytest.fixture
def monitor(world: Path) -> Monitor:
    def run(**env: str) -> list[str]:
        """One run; returns the alerts it delivered."""
        sent = world / "sent"
        sent.unlink(missing_ok=True)
        out = subprocess.run(
            ["bash", str(ROOT / "scripts/monitor.sh")],
            env={
                "PATH": f"{world / 'bin'}:{os.environ['PATH']}",
                "WORLD": str(world),
                "OPS_ENV_FILE": "/dev/null",
                "BACKUP_STATE_DIR": str(world / "state"),
                "MONITOR_URL": "http://x/ready",
                "MONITOR_PING_URL": "http://x/ping",
                "ALERT_WEBHOOK_URL": "http://x/hook",
                **env,
            },
            capture_output=True,
            text=True,
        )
        assert out.returncode == 0, out.stderr
        return sent.read_text().splitlines() if sent.exists() else []

    return run


def test_a_healthy_instance_is_silent_but_pings(world: Path, monitor: Monitor) -> None:
    assert monitor() == []
    assert (world / "pings").read_text() == "http://x/ping\n"


@pytest.mark.parametrize(
    ("file", "content", "text"),
    [
        ("disk", "80", "80% full"),
        ("failed-jobs", "4 event_log.import\n2 module.x\n", "6 jobs failed"),
        ("certificate-ends", "", "certificate"),
        ("no-database", "", "database does not answer"),
        ("containers", "web running unhealthy\n", "web (running, unhealthy)"),
        # A fixed id: the time in it would differ between the xdist workers.
        pytest.param(
            "state/last-backup",
            str(int(time.time()) - 27 * 3600),
            "last good backup: 27 h ago",
            id="last-backup",
        ),
    ],
)
def test_a_problem_is_told_once_and_so_is_its_end(
    world: Path, monitor: Monitor, file: str, content: str, text: str
) -> None:
    path = world / file
    before = path.read_text() if path.exists() else None
    path.write_text(content)
    (alert,) = monitor()
    assert text in alert
    assert monitor() == []
    assert len(monitor(ALERT_REPEAT_HOURS="0")) == 1
    if before is None:
        path.unlink()
    else:
        path.write_text(before)
    (alert,) = monitor()
    assert "resolved" in alert
    assert monitor() == []


def test_the_api_has_to_fail_twice(world: Path, monitor: Monitor) -> None:
    (world / "not-ready").touch()
    assert monitor() == []
    (alert,) = monitor()
    assert "not ready" in alert


def test_a_killed_backup_is_cleaned_up_and_told(world: Path, monitor: Monitor) -> None:
    """Its lock keeps the monitoring quiet, and the api may still be paused."""
    root = world / "mate"
    (root / "scripts/lib").mkdir(parents=True)
    for name in ("backup.sh", "lib/ops.sh"):
        (root / "scripts" / name).write_text((ROOT / "scripts" / name).read_text())
        (root / "scripts" / name).chmod(0o755)
    lock, pid = root / ".backup/lock", world / "state/backup-pid"
    lock.mkdir(parents=True)

    running = subprocess.Popen(["bash", "-c", "read -r _ # backup.sh run"], stdin=subprocess.PIPE)
    pid.write_text(str(running.pid))
    assert monitor(MATE_DIR=str(root)) == []
    assert lock.exists() and not (world / "unpaused").exists(), "a running backup is left alone"

    running.kill()
    running.wait()
    (alert,) = monitor(MATE_DIR=str(root))
    assert "a backup was killed" in alert and "Last good backup: 0 h ago" in alert
    assert not lock.exists() and (world / "unpaused").exists()
    assert monitor(MATE_DIR=str(root)) == []


def test_an_alert_that_was_not_delivered_is_sent_again(world: Path, monitor: Monitor) -> None:
    (world / "disk").write_text("95")
    (world / "no-webhook").touch()
    assert monitor() == []
    (world / "no-webhook").unlink()
    assert len(monitor()) == 1
