#!/usr/bin/env python3
"""Cross-platform sleep/suspend inhibition while auto-research is active.

Supports two ways of running:
1. Context manager in Python (used by standalone ``auto_research.py``):
       from sleep_inhibit import prevent_suspend
       with prevent_suspend(reason="Auto-research batch"):
           ...
2. Hold-mode helper process (used by both ``run_forever.sh`` and
   ``prevent_suspend`` on Linux, typically wrapped inside ``systemd-inhibit``):
       systemd-inhibit --what=idle:sleep --who=auto-research --mode=block \\
           python3 sleep_inhibit.py --hold --watch-pid <PID>

Why both ``systemd-inhibit`` and ``org.gnome.SessionManager.Inhibit`` on Linux:
- ``systemd-inhibit --what=idle:sleep --mode=block`` blocks suspend at the
  ``systemd-logind`` layer (works headless, over SSH, and from user services).
- ``org.gnome.SessionManager.Inhibit(..., flags=4)`` (``GSM_INHIBITOR_FLAG_SUSPEND``)
  additionally notifies desktop power managers (Cinnamon ``csd-power``, GNOME,
  MATE) that suspend is inhibited while still allowing display blanking/power-off.

Environment knobs:
- ``AUTO_RESEARCH_PREVENT_SUSPEND=0`` disables inhibition (default: ``1``).
- ``AUTO_RESEARCH_SLEEP_INHIBITED=1`` signals that an outer supervisor
  (``run_forever.sh``) already holds the lock, so child ``auto_research.py``
  processes do not spawn duplicate inhibitors.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import os
import select
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Iterator, List, Optional, Tuple

_FALSY = {'0', 'false', 'no', 'off'}
_TRUTHY = {'1', 'true', 'yes', 'on'}

# org.gnome.SessionManager.Inhibit flag: inhibit suspending the session/computer
# without blocking monitor blanking or screensaver activation (flag 8 = idle).
_GSM_INHIBIT_SUSPEND = 4


def is_enabled(env: Optional[dict] = None) -> bool:
    """Return True unless AUTO_RESEARCH_PREVENT_SUSPEND is explicitly disabled."""
    src = os.environ if env is None else env
    raw = str(src.get('AUTO_RESEARCH_PREVENT_SUSPEND', '1')).strip().lower()
    return raw not in _FALSY


def is_already_inhibited(env: Optional[dict] = None) -> bool:
    """Return True when an outer supervisor already holds a sleep inhibitor."""
    src = os.environ if env is None else env
    raw = str(src.get('AUTO_RESEARCH_SLEEP_INHIBITED', '')).strip().lower()
    return raw in _TRUTHY


def _pick_hold_python() -> str:
    """Prefer system /usr/bin/python3 on Linux so gi.repository.Gio is available
    for desktop session inhibition even when auto_research runs inside a venv."""
    if sys.platform.startswith('linux'):
        if os.path.isfile('/usr/bin/python3') and os.access('/usr/bin/python3', os.X_OK):
            return '/usr/bin/python3'
        py3 = shutil.which('python3')
        if py3:
            return py3
    return sys.executable


def _build_inhibit_command(
    watch_pid: int,
    who: str = 'auto-research',
    reason: str = 'Auto-research running',
    platform: Optional[str] = None,
    which=shutil.which,
    env: Optional[dict] = None,
    hold_python: Optional[str] = None,
) -> Optional[List[str]]:
    """Build the OS-appropriate sleep-inhibit command watching ``watch_pid``."""
    plat = sys.platform if platform is None else platform
    src_env = os.environ if env is None else env

    if plat == 'darwin':
        caffeinate = which('caffeinate')
        if caffeinate:
            return [caffeinate, '-i', '-w', str(watch_pid)]
        return None

    if plat.startswith('linux'):
        py = hold_python or _pick_hold_python()
        hold_cmd = [
            py,
            str(Path(__file__).resolve()),
            '--hold',
            '--watch-pid',
            str(watch_pid),
            '--who',
            who,
            '--why',
            reason,
        ]
        systemd_inhibit = which('systemd-inhibit')
        if systemd_inhibit:
            return [
                systemd_inhibit,
                '--what=idle:sleep',
                f'--who={who}',
                f'--why={reason}',
                '--mode=block',
                *hold_cmd,
            ]
        # Fallback for non-systemd Linux desktops with a session bus.
        if src_env.get('DBUS_SESSION_BUS_ADDRESS'):
            return hold_cmd

    return None


def _acquire_gnome_session_inhibit(who: str, reason: str) -> Tuple[Optional[object], Optional[int]]:
    """Best-effort org.gnome.SessionManager suspend inhibitor (Cinnamon/GNOME).

    Returns ``(bus, cookie)``; callers must keep ``bus`` alive until release
    because SessionManager drops the inhibitor if the D-Bus connection closes.
    """
    if not os.environ.get('DBUS_SESSION_BUS_ADDRESS'):
        return None, None
    try:
        from gi.repository import Gio, GLib  # type: ignore

        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        res = bus.call_sync(
            'org.gnome.SessionManager',
            '/org/gnome/SessionManager',
            'org.gnome.SessionManager',
            'Inhibit',
            GLib.Variant('(susu)', (who, 0, reason, _GSM_INHIBIT_SUSPEND)),
            GLib.VariantType('(u)'),
            Gio.DBusCallFlags.NONE,
            2000,
            None,
        )
        cookie = int(res.unpack()[0])
        return bus, cookie
    except Exception:
        return None, None


def _release_gnome_session_inhibit(bus: Optional[object], cookie: Optional[int]) -> None:
    if bus is None or cookie is None:
        return
    try:
        from gi.repository import Gio, GLib  # type: ignore

        bus.call_sync(
            'org.gnome.SessionManager',
            '/org/gnome/SessionManager',
            'org.gnome.SessionManager',
            'Uninhibit',
            GLib.Variant('(u)', (cookie,)),
            None,
            Gio.DBusCallFlags.NONE,
            2000,
            None,
        )
    except Exception:
        pass


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # Treat zombie processes on Linux as dead so a waiting child does not linger.
    proc_stat = f'/proc/{pid}/stat'
    try:
        with open(proc_stat, 'r', encoding='utf-8', errors='ignore') as fh:
            data = fh.read()
        rparen = data.rfind(')')
        if rparen != -1:
            fields = data[rparen + 2:].split()
            if fields and fields[0] == 'Z':
                return False
    except OSError:
        pass
    return True


def _wait_for_exit(watch_pid: Optional[int], wakeup_r: int) -> None:
    """Block until wakeup_r becomes readable (signal) or watch_pid exits."""
    pidfd: Optional[int] = None
    if watch_pid is not None and watch_pid > 0 and hasattr(os, 'pidfd_open'):
        try:
            pidfd = os.pidfd_open(watch_pid, 0)
        except ProcessLookupError:
            return
        except OSError:
            pidfd = None

    try:
        if pidfd is not None:
            while True:
                try:
                    ready, _, _ = select.select([pidfd, wakeup_r], [], [])
                    if ready:
                        return
                except InterruptedError:
                    continue
        else:
            while True:
                if watch_pid is not None and not _pid_is_alive(watch_pid):
                    return
                timeout = 1.0 if watch_pid is not None else None
                try:
                    ready, _, _ = select.select([wakeup_r], [], [], timeout)
                    if ready:
                        return
                except InterruptedError:
                    continue
    finally:
        if pidfd is not None:
            try:
                os.close(pidfd)
            except OSError:
                pass


def run_hold(
    watch_pid: Optional[int] = None,
    who: str = 'auto-research',
    reason: str = 'Auto-research running',
) -> int:
    """Hold desktop session suspend inhibition until SIGTERM/SIGINT or watch_pid exits."""
    if watch_pid is not None and not _pid_is_alive(watch_pid):
        return 0

    r_fd, w_fd = os.pipe()
    os.set_blocking(r_fd, False)
    os.set_blocking(w_fd, False)
    prev_wakeup = signal.set_wakeup_fd(w_fd, warn_on_full_buffer=False)

    def _on_signal(_signum, _frame):
        pass

    prev_term = signal.signal(signal.SIGTERM, _on_signal)
    prev_int = signal.signal(signal.SIGINT, _on_signal)

    bus, cookie = _acquire_gnome_session_inhibit(who, reason)
    try:
        _wait_for_exit(watch_pid, r_fd)
    finally:
        _release_gnome_session_inhibit(bus, cookie)
        signal.signal(signal.SIGTERM, prev_term)
        signal.signal(signal.SIGINT, prev_int)
        signal.set_wakeup_fd(prev_wakeup)
        for fd in (r_fd, w_fd):
            try:
                os.close(fd)
            except OSError:
                pass
    return 0


def _stop_process(proc: subprocess.Popen, timeout: float = 2.0) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError as exc:
        if exc.errno != errno.ESRCH:
            try:
                proc.terminate()
            except OSError:
                pass
    deadline = time.monotonic() + timeout
    while proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.05)
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass


@contextlib.contextmanager
def prevent_suspend(
    who: str = 'auto-research',
    reason: str = 'Auto-research running',
) -> Iterator[Optional[subprocess.Popen]]:
    """Prevent system suspend for the duration of the ``with`` block.

    Fails open: if inhibition tools are unavailable or fail to launch, the
    wrapped block still runs without raising.
    """
    if not is_enabled() or is_already_inhibited():
        yield None
        return

    cmd = _build_inhibit_command(watch_pid=os.getpid(), who=who, reason=reason)
    if not cmd:
        yield None
        return

    proc: Optional[subprocess.Popen] = None
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        proc = None

    try:
        yield proc
    finally:
        if proc is not None:
            _stop_process(proc)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description='Hold system/session suspend inhibitor.')
    parser.add_argument('--hold', action='store_true', help='Hold inhibitor until signal or watched PID exits')
    parser.add_argument('--watch-pid', type=int, default=None, help='Exit automatically when this PID exits')
    parser.add_argument('--who', type=str, default='auto-research', help='Inhibitor app name')
    parser.add_argument('--why', type=str, default='Auto-research running', help='Inhibitor reason')
    args = parser.parse_args(argv)

    if args.hold:
        return run_hold(watch_pid=args.watch_pid, who=args.who, reason=args.why)

    parser.print_help()
    return 2


if __name__ == '__main__':
    sys.exit(main())
