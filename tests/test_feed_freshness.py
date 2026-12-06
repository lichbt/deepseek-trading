"""A dead supplementary feed must be LOUD.

Both feeds degrade silently by construction — `inject_event_columns` fills neutral
timing columns, `enrich_with_macro` forward-fills the last observation — so a sleeve
gating on a stalled series keeps firing on its other inputs and looks healthy. That
is how six `news` sleeves traded flat for months (no release calendar in the image)
and how `eu10y` fed a constant into eurusd_auto_20260911_173623_i9 for 11 months
(the euro-area aggregate IRLTLT01EZM156N stopped 2026-01-01).

These tests pin the detector, not the feeds: one empty calendar, one frozen series.
"""
import sqlite3
import sys
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import fred_events
import macro_fetcher


def _bars():
    idx = pd.date_range("2026-01-01", periods=10, freq="D")
    return pd.DataFrame({"date": idx, "open": 1.0, "high": 1.1, "low": 0.9,
                         "close": 1.0, "volume": 100.0})


def test_empty_calendar_is_recorded(tmp_path, monkeypatch):
    empty = tmp_path / "macro_data.db"
    sqlite3.connect(str(empty)).close()
    monkeypatch.setattr(fred_events, "_DB", empty)
    monkeypatch.setattr(fred_events, "STALE_FEED", [])

    df = fred_events.inject_event_columns(_bars())

    assert fred_events.STALE_FEED, "an empty release calendar must be recorded"
    assert "release calendar empty" in fred_events.STALE_FEED[0]
    # ...and it must still leave neutral columns so the code runs
    assert set(df["days_to_event"]) == {60}


def test_stale_macro_series_is_recorded(tmp_path, monkeypatch):
    db = tmp_path / "macro_data.db"
    con = sqlite3.connect(str(db))
    con.execute("CREATE TABLE fred_series(series_id TEXT, date TEXT, value REAL, fetched_at TEXT)")
    con.execute("INSERT INTO fred_series VALUES ('OLD10Y', '2019-12-31', 1.0, '2020-01-01')")
    con.commit()
    con.close()
    monkeypatch.setattr(macro_fetcher, "MACRO_DB", db)
    monkeypatch.setattr(macro_fetcher, "STALE_FEED", [])
    monkeypatch.setattr(macro_fetcher, "_SEEN_STALE", set())

    macro_fetcher._check_freshness("eu10y", "OLD10Y")

    assert macro_fetcher.STALE_FEED, "a frozen series must be recorded"
    assert "OLD10Y" in macro_fetcher.STALE_FEED[0]
    assert "constant" in macro_fetcher.STALE_FEED[0]


def test_fresh_series_is_silent(tmp_path, monkeypatch):
    today = pd.Timestamp.now().normalize().date().isoformat()
    db = tmp_path / "macro_data.db"
    con = sqlite3.connect(str(db))
    con.execute("CREATE TABLE fred_series(series_id TEXT, date TEXT, value REAL, fetched_at TEXT)")
    con.execute("INSERT INTO fred_series VALUES ('DGS10', ?, 1.0, ?)", (today, today))
    con.commit()
    con.close()
    monkeypatch.setattr(macro_fetcher, "MACRO_DB", db)
    monkeypatch.setattr(macro_fetcher, "STALE_FEED", [])
    monkeypatch.setattr(macro_fetcher, "_SEEN_STALE", set())

    macro_fetcher._check_freshness("us10y", "DGS10")

    assert macro_fetcher.STALE_FEED == []
