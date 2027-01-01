"""Tests for cross-platform sleep/suspend inhibition (sleep_inhibit.py & run_forever.sh)."""

from __future__ import annotations

import os
import shutil
import signal
import stat
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

import sleep_inhibit as si

REPO = Path(__file__).resolve().parents[1]


def _wait_until(predicate, timeout: float = 5.0, interval: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def test_is_enabled_env_parsing():
    assert si.is_enabled({}) is True
    assert si.is_enabled({'AUTO_RESEARCH_PREVENT_SUSPEND': '1'}) is True
    assert si.is_enabled({'AUTO_RESEARCH_PREVENT_SUSPEND': 'true'}) is True
    for off in ('0', 'false', 'FALSE', 'no', 'off', '  0  '):
        assert si.is_enabled({'AUTO_RESEARCH_PREVENT_SUSPEND': off}) is False


def test_is_already_inhibited_env_parsing():
    assert si.is_already_inhibited({}) is False
    assert si.is_already_inhibited({'AUTO_RESEARCH_SLEEP_INHIBITED': '0'}) is False
    for on in ('1', 'true', 'YES', 'on'):
        assert si.is_already_inhibited({'AUTO_RESEARCH_SLEEP_INHIBITED': on}) is True


def test_build_command_darwin():
    cmd = si._build_inhibit_command(
        watch_pid=4242,
        platform='darwin',
        which=lambda name: '/usr/bin/caffeinate' if name == 'caffeinate' else None,
    )
    assert cmd == ['/usr/bin/caffeinate', '-i', '-w', '4242']


def test_build_command_linux_systemd_inhibit():
    cmd = si._build_inhibit_command(
        watch_pid=1234,
        who='auto-research',
        reason='Batch running',
        platform='linux',
        which=lambda name: '/usr/bin/systemd-inhibit' if name == 'systemd-inhibit' else None,
        hold_python='/usr/bin/python3',
    )
    assert cmd is not None
    assert cmd[:5] == [
        '/usr/bin/systemd-inhibit',
        '--what=idle:sleep',
        '--who=auto-research',
        '--why=Batch running',
        '--mode=block',
    ]
    assert cmd[5] == '/usr/bin/python3'
    assert cmd[6].endswith('sleep_inhibit.py')
    assert '--hold' in cmd and '--watch-pid' in cmd and '1234' in cmd


def test_build_command_linux_dbus_fallback_without_systemd():
    cmd = si._build_inhibit_command(
        watch_pid=1234,
        platform='linux',
        which=lambda _name: None,
        env={'DBUS_SESSION_BUS_ADDRESS': 'unix:path=/run/user/1000/bus'},
        hold_python='/usr/bin/python3',
    )
    assert cmd is not None
    assert cmd[0] == '/usr/bin/python3'
    assert '--hold' in cmd


def test_build_command_unavailable_returns_none():
    assert si._build_inhibit_command(
        watch_pid=1234,
        platform='linux',
        which=lambda _name: None,
        env={},
    ) is None


def test_prevent_suspend_noop_when_disabled_or_inherited(monkeypatch):
    monkeypatch.setenv('AUTO_RESEARCH_PREVENT_SUSPEND', '0')
    with si.prevent_suspend() as proc:
        assert proc is None

    monkeypatch.setenv('AUTO_RESEARCH_PREVENT_SUSPEND', '1')
    monkeypatch.setenv('AUTO_RESEARCH_SLEEP_INHIBITED', '1')
    with si.prevent_suspend() as proc:
        assert proc is None


def test_hold_exits_promptly_on_sigterm():
    proc = subprocess.Popen(
        [sys.executable, str(REPO / 'sleep_inhibit.py'), '--hold', '--watch-pid', str(os.getpid())],
        env={k: v for k, v in os.environ.items() if k != 'DBUS_SESSION_BUS_ADDRESS'},
    )
    try:
        time.sleep(0.2)
        assert proc.poll() is None
        proc.terminate()
        assert proc.wait(timeout=3.0) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=3.0)


def test_hold_exits_automatically_when_watched_pid_dies_from_sigkill():
    watcher_target = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
    holder = subprocess.Popen(
        [sys.executable, str(REPO / 'sleep_inhibit.py'), '--hold', '--watch-pid', str(watcher_target.pid)],
        env={k: v for k, v in os.environ.items() if k != 'DBUS_SESSION_BUS_ADDRESS'},
    )
    try:
        time.sleep(0.2)
        assert holder.poll() is None
        watcher_target.kill()
        watcher_target.wait(timeout=3.0)
        assert holder.wait(timeout=3.0) == 0
    finally:
        for p in (holder, watcher_target):
            if p.poll() is None:
                p.kill()
                p.wait(timeout=3.0)


@pytest.mark.skipif(
    not (sys.platform.startswith('linux') and shutil.which('systemd-inhibit')),
    reason='Requires Linux with systemd-inhibit',
)
def test_live_systemd_inhibit_acquired_and_released(monkeypatch):
    # Ensure systemd-inhibit actually works in this environment (skip in unprivileged containers).
    probe = subprocess.run(
        ['systemd-inhibit', '--what=idle:sleep', '--who=pytest-probe', '--mode=block', 'true'],
        capture_output=True,
    )
    if probe.returncode != 0:
        pytest.skip(f'systemd-inhibit unusable in this environment: {probe.stderr.decode(errors="ignore")}')

    monkeypatch.delenv('AUTO_RESEARCH_SLEEP_INHIBITED', raising=False)
    monkeypatch.setenv('AUTO_RESEARCH_PREVENT_SUSPEND', '1')
    who = f'auto-research-pytest-{os.getpid()}'

    def _listed() -> bool:
        out = subprocess.check_output(['systemd-inhibit', '--list', '--no-pager'], text=True)
        return who in out

    assert not _listed()
    with si.prevent_suspend(who=who, reason='pytest verification') as proc:
        assert proc is not None
        assert _wait_until(_listed, timeout=4.0), 'Inhibitor did not appear in systemd-inhibit --list'
    assert _wait_until(lambda: not _listed(), timeout=4.0), 'Inhibitor leaked after context exit'


def test_run_forever_syntax_valid():
    r = subprocess.run(['bash', '-n', str(REPO / 'run_forever.sh')], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_run_forever_holds_inhibit_across_sleep_between_and_releases_on_gate_hold(tmp_path):
    """Regression test for the 2026-12-31 23:17 suspend bug:

    run_forever.sh previously dropped its sleep inhibitor after each batch and
    slept SLEEP_BETWEEN (30s) uninhibited, letting the system suspend between
    consecutive batches. Verify:
      1. One inhibitor is acquired when the gate opens and stays alive across
         the SLEEP_BETWEEN gap between batch 1 and batch 2.
      2. auto_research.py receives AUTO_RESEARCH_SLEEP_INHIBITED=1.
      3. When token_budget.py later exits 1 (window closed), the inhibitor is
         released before GATE_SLEEP.
    """
    proj = tmp_path / 'proj'
    (proj / 'scripts').mkdir(parents=True)
    (proj / 'venv' / 'bin').mkdir(parents=True)
    fake_bin = tmp_path / 'fake_bin'
    fake_bin.mkdir()

    # Copy real run_forever.sh and sleep_inhibit.py into temp project dir.
    shutil.copy2(REPO / 'run_forever.sh', proj / 'run_forever.sh')
    shutil.copy2(REPO / 'sleep_inhibit.py', proj / 'sleep_inhibit.py')

    # Symlink venv python to current interpreter.
    (proj / 'venv' / 'bin' / 'python').symlink_to(sys.executable)

    # Fake systemd-inhibit that records start/stop events and execs its child.
    events_log = tmp_path / 'events.log'
    fake_inhibit = fake_bin / 'systemd-inhibit'
    fake_inhibit.write_text(textwrap.dedent(f"""\
        #!/bin/bash
        echo "INHIBIT_START pid=$$ args=$*" >> "{events_log}"
        trap 'echo "INHIBIT_TERM pid=$$" >> "{events_log}"; exit 0' TERM INT
        # Skip options up to the command (everything starting with --)
        while [ $# -gt 0 ]; do
            case "$1" in
                --*) shift ;;
                *) break ;;
            esac
        done
        "$@" &
        child=$!
        wait "$child"
        rc=$?
        echo "INHIBIT_EXIT pid=$$ rc=$rc" >> "{events_log}"
        exit $rc
    """))
    fake_inhibit.chmod(fake_inhibit.stat().st_mode | stat.S_IXUSR)

    # Fake token_budget.py: open for calls 1 & 2, then hold (exit 1) on call 3+.
    gate_counter = tmp_path / 'gate_calls'
    (proj / 'scripts' / 'token_budget.py').write_text(textwrap.dedent(f"""\
        import sys
        from pathlib import Path
        p = Path({str(gate_counter)!r})
        n = int(p.read_text()) + 1 if p.exists() else 1
        p.write_text(str(n))
        if n <= 2:
            print(f"OK call={{n}}")
            sys.exit(0)
        print(f"HOLD outside window call={{n}}")
        sys.exit(1)
    """))

    # Fake auto_research.py: record batch runs and inherited env var.
    (proj / 'auto_research.py').write_text(textwrap.dedent(f"""\
        import os, time
        with open({str(events_log)!r}, 'a') as fh:
            fh.write(f"BATCH_START inhibited={{os.environ.get('AUTO_RESEARCH_SLEEP_INHIBITED', '')}}\\n")
        time.sleep(0.2)
        with open({str(events_log)!r}, 'a') as fh:
            fh.write("BATCH_END\\n")
    """))

    # Build a PATH where fake_bin comes BEFORE /usr/bin (and no caffeinate).
    env = os.environ.copy()
    env['PATH'] = f"{fake_bin}:/usr/bin:/bin"
    env['SLEEP_BETWEEN'] = '1'
    env['GATE_SLEEP'] = '30'
    env['AUTO_RESEARCH_PREVENT_SUSPEND'] = '1'
    env.pop('DBUS_SESSION_BUS_ADDRESS', None)

    proc = subprocess.Popen(
        ['bash', str(proj / 'run_forever.sh')],
        cwd=str(proj),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )
    try:
        # Wait until gate call 3 triggers HOLD and releases the inhibitor.
        def _released() -> bool:
            if not events_log.exists():
                return False
            txt = events_log.read_text()
            return txt.count('BATCH_END') >= 2 and ('INHIBIT_EXIT' in txt or 'INHIBIT_TERM' in txt)

        ok = _wait_until(_released, timeout=10.0)
        assert ok, (
            f"Timed out waiting for 2 batches + inhibit release.\n"
            f"events:\n{events_log.read_text() if events_log.exists() else '<empty>'}"
        )
    finally:
        proc.terminate()
        try:
            out, _ = proc.communicate(timeout=5.0)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
            out, _ = proc.communicate(timeout=5.0)

    lines = events_log.read_text().strip().splitlines()
    starts = [ln for ln in lines if ln.startswith('INHIBIT_START')]
    batches = [ln for ln in lines if ln.startswith('BATCH_START')]
    exits = [ln for ln in lines if ln.startswith(('INHIBIT_EXIT', 'INHIBIT_TERM'))]

    # Exactly ONE inhibitor was started for BOTH batches (held across SLEEP_BETWEEN).
    assert len(starts) == 1, f'Expected 1 continuous inhibitor across 2 batches, got:\n{lines}\nstdout:\n{out}'
    assert len(batches) == 2, f'Expected 2 batches, got:\n{lines}'
    assert all('inhibited=1' in b for b in batches), f'Expected AUTO_RESEARCH_SLEEP_INHIBITED=1:\n{batches}'
    assert len(exits) >= 1, f'Expected inhibitor to be released on gate hold:\n{lines}'
    # Inhibitor must not exit before BATCH 2 completes.
    last_batch_end = max(i for i, ln in enumerate(lines) if ln == 'BATCH_END')
    first_inhibit_end = min(i for i, ln in enumerate(lines) if ln.startswith(('INHIBIT_EXIT', 'INHIBIT_TERM')))
    assert first_inhibit_end > last_batch_end, f'Inhibitor dropped before batch 2 ended:\n{lines}'


def test_auto_research_main_wires_prevent_suspend():
    src = (REPO / 'auto_research.py').read_text()
    main_src = src.split('def main():', 1)[1]
    assert 'from sleep_inhibit import prevent_suspend' in main_src
    assert 'with prevent_suspend(' in main_src
