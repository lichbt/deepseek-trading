"""SIGHUP live reload: swap the book without dropping the runner or touching state."""
import fix_runner


def test_apply_reload_swaps_sleeves(monkeypatch):
    old = [{"sid": "old", "inst": "EUR_USD"}]
    new = [{"sid": "new", "inst": "EUR_USD"}]
    monkeypatch.setattr(fix_runner, "load_sleeves", lambda: (new, []))
    monkeypatch.setattr(fix_runner, "_RELOAD", True)
    assert fix_runner._apply_reload(old, None) is new
    assert fix_runner._RELOAD is False


def test_apply_reload_keeps_old_book_on_error(monkeypatch):
    old = [{"sid": "old", "inst": "EUR_USD"}]

    def boom():
        raise OSError("db mid-copy")

    monkeypatch.setattr(fix_runner, "load_sleeves", boom)
    monkeypatch.setattr(fix_runner, "_RELOAD", True)
    assert fix_runner._apply_reload(old, None) is old
    assert fix_runner._RELOAD is False


def test_apply_reload_refuses_empty_book(monkeypatch):
    old = [{"sid": "old", "inst": "EUR_USD"}]
    monkeypatch.setattr(fix_runner, "load_sleeves", lambda: ([], []))
    monkeypatch.setattr(fix_runner, "_RELOAD", True)
    assert fix_runner._apply_reload(old, None) is old


def test_sleep_interruptible_zero_still_yields(monkeypatch):
    """TRIGGER_POLL=0 must still invoke time.sleep(0) once rather than spin."""
    slept = []
    monkeypatch.setattr(fix_runner, "_RELOAD", False)
    monkeypatch.setattr(fix_runner.time, "sleep", slept.append)
    fix_runner._sleep_interruptible(0)
    assert slept == [0]


def test_sleep_interruptible_wakes_immediately_on_reload(monkeypatch):
    slept = []
    monkeypatch.setattr(fix_runner, "_RELOAD", True)
    monkeypatch.setattr(fix_runner.time, "sleep", slept.append)
    fix_runner._sleep_interruptible(60)
    assert slept == []


def test_sleep_interruptible_stops_mid_sleep_when_reload_arrives(monkeypatch):
    slept = []
    monkeypatch.setattr(fix_runner, "_RELOAD", False)

    def _wake(dt):
        slept.append(dt)
        fix_runner._RELOAD = True

    monkeypatch.setattr(fix_runner.time, "sleep", _wake)
    fix_runner._sleep_interruptible(60)
    assert len(slept) == 1 and slept[0] <= 0.25
