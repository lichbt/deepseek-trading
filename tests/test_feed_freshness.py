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

def test_release_calendar_tops_up_past_a_dry_fred(tmp_path, monkeypatch):
    """FRED going empty at the year boundary must not blind the news family.

    2026-12-13: FRED's five curated releases all stopped 2026-12-23 while BLS
    and BEA already carried the whole 2027 schedule. A FRED-only refresh left the
    calendar 10 days deep, so days_to_event saturated and six sleeves went flat.
    """
    db = tmp_path / "macro_data.db"
    monkeypatch.setattr(fred_events, "_DB", db)
    monkeypatch.setattr(fred_events, "FRED_API_KEY", "test")
    monkeypatch.setattr(fred_events, "_resolve_release_ids", lambda: {})

    class _Resp:
        def __init__(self, text="", payload=None):
            self.text = text
            self._payload = payload or {}
        def json(self):
            return self._payload

    table = "| November 2026 | Dec. 10, 2026 | 08:30 AM |\n" \
            "| December 2026 | Jan. 13, 2027 | 08:30 AM |\n"
    bea = {"Gross Domestic Product": {"release_dates": ["2027-01-28T13:30:00+00:00"]},
           "Personal Income and Outlays": {"release_dates": ["2027-01-28T13:30:00+00:00"]}}

    def fake_get(url, **kw):
        return _Resp(payload=bea) if "bea.gov" in url else _Resp(text=table)

    monkeypatch.setattr(fred_events.requests, "get", fake_get)
    fred_events.refresh_release_dates()

    con = sqlite3.connect(str(db))
    try:
        got = dict(con.execute("SELECT release, MAX(date) FROM fred_release_dates GROUP BY release"))
    finally:
        con.close()
    assert got["Consumer Price Index"] == "2027-01-13"
    assert got["Gross Domestic Product"] == "2027-01-28"

def test_calendar_fresh_skips_boot_refresh(tmp_path, monkeypatch):
    db = tmp_path / "macro_data.db"
    monkeypatch.setattr(fred_events, "_DB", db)
    assert not fred_events.calendar_fresh()
    con = sqlite3.connect(str(db))
    con.execute("CREATE TABLE fred_release_dates(release TEXT, date TEXT, PRIMARY KEY(release, date))")
    con.executemany("INSERT INTO fred_release_dates VALUES (?, '2099-01-01')",
                    [(name,) for name in fred_events.HIGH_IMPACT])
    con.commit()
    con.close()
    assert fred_events.calendar_fresh()
