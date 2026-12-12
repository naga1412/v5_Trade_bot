"""scripts/dump_container_log.sh, run for real against a stand-in `docker`.

STANDING RULE (operator, 2026-12-11): dump the container log before any
recreation that holds baseline evidence. Recreating a container deletes its
log, and prod ships container logs nowhere else.
"""
from __future__ import annotations

import gzip
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[3]
SCRIPT = REPO / "scripts" / "dump_container_log.sh"
BASH = shutil.which("bash")

pytestmark = pytest.mark.skipif(BASH is None, reason="needs bash")

CREATED = "2026-12-11T06:57:21.123456789Z"


def _run(tmp_path: Path, *, docker: str, **env: str) -> subprocess.CompletedProcess[str]:
    """Run the script with a shell function standing in for `docker`."""
    out = tmp_path / "dumps"
    exports = "".join(f"export {k}={v!r}; " for k, v in env.items())
    return subprocess.run(
        [str(BASH), "-c",
         f"docker() {{ {docker}; }}; export -f docker; {exports}"
         f"export LOG_DUMP_DIR={out.as_posix()!r}; "
         f"bash {SCRIPT.as_posix()!r}"],
        capture_output=True, text=True, timeout=60,
    )


def _docker(logs: str) -> str:
    return (f'case "$1" in inspect) echo {CREATED};; '
            f'logs) echo "$@" > /dev/null; {logs};; esac')


def _dumps(tmp_path: Path) -> list[Path]:
    d = tmp_path / "dumps"
    return sorted(d.iterdir()) if d.exists() else []


THREE = ("echo '2026-12-11T06:57:22Z first'; echo '2026-12-11T07:00:00Z err' >&2; "
         "echo '2026-12-11T08:00:14Z last'")


def test_it_saves_every_line_both_streams_and_says_where(tmp_path: Path) -> None:
    r = _run(tmp_path, docker=_docker(THREE))
    assert r.returncode == 0, r.stdout + r.stderr
    [f] = _dumps(tmp_path)
    assert f.name.startswith("tr-backend_20261211T065721Z_to_")
    assert gzip.decompress(f.read_bytes()).decode().splitlines() == [
        "2026-12-11T06:57:22Z first", "2026-12-11T07:00:00Z err",
        "2026-12-11T08:00:14Z last",
    ]
    assert "3 lines" in r.stdout and f.name in r.stdout
    assert "2026-12-11T06:57:22Z" in r.stdout and "2026-12-11T08:00:14Z" in r.stdout


def test_no_container_is_not_a_failure(tmp_path: Path) -> None:
    """A first deploy has nothing to lose."""
    r = _run(tmp_path, docker="return 1")
    assert r.returncode == 0 and "nothing to save" in r.stdout
    assert _dumps(tmp_path) == []


@pytest.mark.parametrize("logs", [
    pytest.param("echo one; return 1", id="docker-dies-part-way"),
    pytest.param(":", id="no-lines-at-all"),
])
def test_a_dump_that_is_not_the_whole_log_fails_and_leaves_no_file(
    tmp_path: Path, logs: str,
) -> None:
    """A half file would be taken for the evidence."""
    r = _run(tmp_path, docker=_docker(logs))
    assert r.returncode == 1
    assert "LOG DUMP FAILED" in r.stderr
    assert _dumps(tmp_path) == []


def test_an_enormous_log_keeps_its_newest_lines_and_admits_it(tmp_path: Path) -> None:
    """One log on this host reached 114 GB. The dump must not fill the disk."""
    logs = ('n=0; while [ "${1:-}" != "" ]; do [ "$1" = --tail ] && n=$2; shift; done; '
            'for i in 1 2 3 4 5; do echo "2026-12-11T0$i:00:00Z l$i"; done | tail -n "$n"')
    r = _run(tmp_path, docker=_docker(logs), LOG_DUMP_MAX_LINES="2")
    assert r.returncode == 0, r.stderr
    [f] = _dumps(tmp_path)
    assert gzip.decompress(f.read_bytes()).decode().split() == [
        "2026-12-11T04:00:00Z", "l4", "2026-12-11T05:00:00Z", "l5"]
    assert "TRUNCATED" in r.stdout


def test_only_the_owner_can_read_it() -> None:
    """Log lines carry request URLs. Checked in the source: Windows has no
    modes to check."""
    src = SCRIPT.read_text(encoding="utf-8")
    assert src.index("umask 077") < src.index("mkdir")


def test_production_deploys_dump_after_the_build_and_before_the_recreate() -> None:
    """Before the build would lose the minutes the build takes."""
    wf = yaml.safe_load((REPO / ".github/workflows/deploy.yml").read_text("utf-8"))
    [run] = [s["run"] for s in wf["jobs"]["deploy"]["steps"]
             if s.get("name", "").startswith("Deploy production")]
    order = [run.index(x) for x in (
        "git reset --hard origin/main", "docker compose build",
        "scripts/dump_container_log.sh", "docker compose up -d",
        "alembic upgrade head",
    )]
    assert order == sorted(order)
    assert len(re.findall(r"docker compose up\b", run)) == 1


def test_a_failed_dump_is_loud_but_does_not_stop_an_urgent_deploy() -> None:
    wf = (REPO / ".github/workflows/deploy.yml").read_text("utf-8")
    line = next(x for x in wf.splitlines() if "dump_container_log.sh" in x)
    assert "||" in line and "::warning::" in line
