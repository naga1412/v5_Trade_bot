"""The nightly brain cron restarts production ONLY when a brain was activated.

From 2026-10-21 (#571) to 2026-12-11 it restarted the production backend on
every night training succeeded: register_brain.py gained an outcome the
script did not know (`bootstrap_blocked`), and the script's `else` was the
restart. It also told the operator "Brain is live" when nothing had loaded.

These run the script's own Phase E under bash with its side effects stubbed,
against the lines register_brain.py really logs.
"""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
_CRON = _ROOT / "backend" / "scripts" / "hetzner_brain_cron.sh"
_REGISTER = _ROOT / "tools" / "ml" / "register_brain.py"

ACTIVATED = "[direct] registered+activated RL id=9 version=v1 is_active=True"
BLOCKED = "[direct] registered RL id=9 version=v1 is_active=False"
HELD = BLOCKED + " gate_held: champion retained champion_sharpe=1.0 challenger_sharpe=0.5"
UNDECIDABLE = BLOCKED + " gate_undecidable: champion has no sharpe; manual review required"

_STUBS = """
log() { :; }
notify() { echo "NOTIFY $2"; }
docker() { echo "DOCKER $*" >&3; }
exec 3>&1
INSTALL_DIR=.; LOG_FILE=/dev/null; VERSION=v1; CKPT_ID=9
"""


def _phase_e(register_out: str) -> list[str]:
    """Run Phase E; return each restart and each notification it made."""
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash not available")
    text = "\n".join(_CRON.read_text(encoding="utf-8").splitlines())
    m = re.search(r'^if echo "\$REGISTER_OUT".*?^fi$', text, re.DOTALL | re.MULTILINE)
    assert m, "Phase E decision block not found"
    script = f"{_STUBS}REGISTER_OUT='{register_out}'\n{m.group(0)}\n"
    r = subprocess.run([bash, "-c", script], capture_output=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return r.stdout.decode("utf-8").splitlines()


def test_an_activated_brain_restarts_the_backend() -> None:
    out = _phase_e(ACTIVATED)
    assert "DOCKER compose restart backend" in out
    assert any("Brain is live" in line for line in out)


@pytest.mark.parametrize("register_out", [BLOCKED, HELD, UNDECIDABLE, "something new"])
def test_nothing_else_restarts_it_or_says_it_is_live(register_out: str) -> None:
    out = _phase_e(register_out)
    assert not any(line.startswith("DOCKER") for line in out)
    assert not any("Brain is live" in line for line in out)
    assert sum(line.startswith("NOTIFY") for line in out) == 1


def test_the_marker_is_the_one_register_brain_logs() -> None:
    """If that wording changes the cron would silently never restart."""
    assert "registered+activated" in _REGISTER.read_text(encoding="utf-8")
