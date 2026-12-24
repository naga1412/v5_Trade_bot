"""The host watchdog pages the first time docker restarts the backend.

Runs the real script with docker, curl and journalctl replaced on PATH.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "watchdog.sh"
BASH = shutil.which("bash")
pytestmark = pytest.mark.skipif(
    os.name == "nt" or BASH is None or not SCRIPT.exists(), reason="needs Linux bash")

A, B = "a" * 64, "b" * 64
KILL = (
    "2026-12-24T03:08:40+00:00 h kernel: oom-kill:constraint=CONSTRAINT_NONE,global_oom,"
    "task_memcg=/system.slice/docker-{id}.scope,task=pt_main_thread,pid=9,uid=0\n"
    "2026-12-24T03:08:40+00:00 h kernel: Out of memory: Killed process 9 "
    "(pt_main_thread) total-vm:5184656kB, anon-rss:2678764kB, file-rss:256kB\n"
)
FAKES = {
    "docker": '''case "$*" in
  *StartedAt*) cat "$FAKE/restarts" ;;
  *State.Status*) cat "$FAKE/status" ;;
  *RestartCount*) cut -d" " -f2 "$FAKE/restarts" ;;
  *worker_heartbeats*) echo 10 ;;
  *psql*) echo 5 ;;
esac''',
    "curl": '''case "$*" in
  *sendMessage*)
    for a in "$@"; do case "$a" in text=*) printf '%s\\n' "$a" >> "$FAKE/sent" ;; esac; done
    [ -f "$FAKE/telegram_down" ] || echo '{"ok":true,"result":{"message_id":77}}' ;;
esac''',
    "journalctl": 'cat "$FAKE/kernel"',
    "free": 'echo "Mem: 100 50 50"',
    "df": 'printf "h\\nd 1 1 1 50%% /\\n"',
}


class Host:
    def __init__(self, tmp: Path) -> None:
        self.dir = tmp
        (tmp / "bin").mkdir()
        (tmp / "backups").mkdir()
        (tmp / "backups" / "backup_1.sql.gz.enc").touch()
        for name, body in FAKES.items():
            f = tmp / "bin" / name
            f.write_text(f"#!/bin/bash\n{body}\n")
            f.chmod(0o755)
        self.kernel("")
        (tmp / "status").write_text("running")

    def kernel(self, text: str) -> None:
        (self.dir / "kernel").write_text(text)

    def tick(self, count: int, start: int, *, cid: str = A) -> list[str]:
        """One run of the watchdog; returns what it sent, daily all-clear aside."""
        (self.dir / "restarts").write_text(f"{cid} {count} 2026-12-24T03:{start:02d}:41.5Z")
        sent = self.dir / "sent"
        sent.unlink(missing_ok=True)
        assert BASH is not None
        subprocess.run(
            [BASH, str(SCRIPT)], check=True, capture_output=True, timeout=30,
            env={
                "PATH": f"{self.dir / 'bin'}:{os.environ['PATH']}", "FAKE": str(self.dir),
                "INSTALL_DIR": str(self.dir), "STATE_DIR": str(self.dir / "state"),
                "BACKUP_DIR": str(self.dir / "backups"), "LOG_FILE": str(self.dir / "log"),
                "TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "1",
            },
        )
        text = sent.read_text(encoding="utf-8") if sent.exists() else ""
        return [m for m in text.split("text=") if m.strip() and "all systems clean" not in m]


@pytest.fixture
def host(tmp_path: Path) -> Host:
    return Host(tmp_path)


def test_the_first_restart_pages_with_the_kernels_reason(host: Host) -> None:
    assert host.tick(0, 0) == []
    host.kernel(KILL.format(id=A))
    (msg,) = host.tick(1, 8)
    assert "watchdog: backend-restarted" in msg
    assert "killed it at 03:08:40 UTC, holding 2.6 GB" in msg


def test_every_rise_pages_and_a_quiet_tick_does_not(host: Host) -> None:
    host.tick(0, 0)
    assert len(host.tick(1, 1)) == 1
    assert len(host.tick(2, 2)) == 1
    assert host.tick(2, 2) == []
    assert "2 time(s)" in host.tick(4, 3)[0]


def test_a_deploy_is_not_a_restart(host: Host) -> None:
    host.tick(3, 1)
    assert host.tick(0, 2, cid=B) == []
    assert len(host.tick(1, 3, cid=B)) == 1


def test_a_manual_restart_is_not_one_but_a_kill_after_it_is(host: Host) -> None:
    host.tick(1, 1)
    assert host.tick(0, 2) == []
    host.tick(1, 3)
    # Reset and killed again between two ticks: the count is 1 both times.
    assert len(host.tick(1, 4)) == 1


def test_another_containers_kill_is_not_the_reason(host: Host) -> None:
    host.tick(0, 0)
    host.kernel(KILL.format(id=B))
    assert "no out-of-memory kill" in host.tick(1, 1)[0]


def test_a_failed_send_is_tried_again(host: Host) -> None:
    host.tick(0, 0)
    (host.dir / "telegram_down").touch()
    host.tick(1, 1)
    (host.dir / "telegram_down").unlink()
    assert len(host.tick(1, 1)) == 1
    assert host.tick(1, 1) == []
    log = (host.dir / "log").read_text(encoding="utf-8")
    assert "telegram send FAILED" in log and "message_id=77" in log


def test_it_does_not_mute_a_missing_backend(host: Host) -> None:
    host.tick(0, 0)
    assert len(host.tick(6, 1)) == 1
    (host.dir / "status").write_text("missing")
    assert any("backend container missing" in m for m in host.tick(6, 1))
