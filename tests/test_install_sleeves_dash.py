"""The daily sleeve-dashboard job: a plist launchd will actually accept.

Cheap to get wrong silently — a bad schedule or a stale repo path still loads,
and the first symptom is a page that never refreshes. Run the installer against a
throwaway HOME with a stubbed launchctl, then read the plist back.
"""
import os
import plistlib
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "install_sleeves_dash_daily.sh"


def test_installs_a_daily_0600_agent(tmp_path):
    home, bindir = tmp_path / "home", tmp_path / "bin"
    home.mkdir()
    bindir.mkdir()
    calls = tmp_path / "calls"
    stub = bindir / "launchctl"
    stub.write_text(f'#!/bin/sh\necho "$@" >> {calls}\n')
    stub.chmod(0o755)

    env = dict(os.environ, HOME=str(home),
               PATH=f'{bindir}:{os.environ.get("PATH", "/usr/bin:/bin")}')
    subprocess.run(["bash", str(SCRIPT)], check=True, env=env, capture_output=True)

    plist = plistlib.loads(
        (home / "Library/LaunchAgents/com.lich.sleevesdash.plist").read_bytes())
    assert plist["Label"] == "com.lich.sleevesdash"
    assert plist["StartCalendarInterval"] == {"Hour": 6, "Minute": 0}
    assert plist["ProgramArguments"][1] == str(REPO / "scripts/sync_passed_dashboard.sh")
    assert plist["WorkingDirectory"] == str(REPO)

    invoked = calls.read_text()
    assert "bootstrap" in invoked and "kickstart" in invoked
