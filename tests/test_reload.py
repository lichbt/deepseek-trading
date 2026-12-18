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
