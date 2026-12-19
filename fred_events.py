"""FRED economic-event calendar → event-timing columns for the event-driven family.

Replaces the dead OANDA ForexLabs calendar (Cloudflare-blocked since 2026-05-25).
Uses the FRED releases API (FRED_API_KEY, already set for macro) to fetch the
RELEASE DATES of a curated set of high-impact US releases, caches them in
macro_data.db, and injects per-bar timing columns.

NO LOOK-AHEAD: an economic release schedule is published in ADVANCE, so "days to
the next CPI" is legitimately known at bar time. Only a release's *value/surprise*
is unknown until it prints (surprise columns are a deliberate v2 — timing only here).
"""
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List

import numpy as np
import pandas as pd
import requests

import env_loader  # noqa: F401 — loads .env (FRED_API_KEY etc.)

FRED_API_KEY = os.getenv('FRED_API_KEY', '')
_DB = Path(__file__).parent / 'macro_data.db'
_RELEASES_URL = 'https://api.stlouisfed.org/fred/release/dates'
_RELEASES_LIST_URL = 'https://api.stlouisfed.org/fred/releases'

# A calendar that has run out is indistinguishable from a calendar that says "no
# event for 60 days": every news sleeve goes flat and looks disciplined. FRED
# projects only 78-97 days of future releases, so anything under a month of
# forward coverage means the refresh job has stopped keeping up.
CALENDAR_MIN_HORIZON_DAYS = 30

# FRED also goes empty at the year boundary (2026-12-13: nothing after
# 2026-12-23 for any of the five, while BLS and BEA had already published the
# whole 2027 schedule), so a FRED-only calendar blinds the family every
# December. Top up the lagging releases from the agencies' own schedules.
BLS_SCHEDULE_PAGES = {           # release name -> bls.gov schedule page slug
    'Consumer Price Index': 'cpi',
    'Employment Situation': 'empsit',
    'Producer Price Index': 'ppi',
}
BEA_RELEASES = ('Gross Domestic Product', 'Personal Income and Outlays')
BEA_SCHEDULE_URL = 'https://apps.bea.gov/API/signup/release_dates.json'
# bls.gov 403s anything that is not a residential browser; jina.ai reads the
# public page for us. Free, no key, and only touched when FRED has run dry.
BLS_SCHEDULE_URL = 'https://r.jina.ai/https://www.bls.gov/schedule/news_release/%s.htm'
STALE_FEED: list = []


def _record_stale(msg: str) -> None:
    STALE_FEED.append(msg)
    print(f"  [FRESHNESS] STALE {msg}", flush=True)

# Curated high-impact US releases (name substrings matched against FRED release
# names). Kept small + big-mover on daily FX/commodities/indices.
HIGH_IMPACT = [
    'Consumer Price Index',        # CPI
    'Employment Situation',        # NFP + unemployment
    'Gross Domestic Product',      # GDP
    'Producer Price Index',        # PPI
    'Personal Income and Outlays', # PCE (Fed's preferred inflation gauge)
    # NOTE: 'FOMC Press Release' deliberately excluded — that FRED release bundles
    # statements + minutes + speeches (~3.5k dates), so it fires ~daily and would
    # swamp event_window. FOMC rate-decision dates are a fixed ~8/yr calendar; add
    # them from a curated list later if wanted, not from this noisy release.
]
_CAL_START = '2014-11-01'


def _resolve_release_ids() -> Dict[str, int]:
    """Map each curated release name to its FRED release_id (exact-name preferred)."""
    r = requests.get(_RELEASES_LIST_URL,
                     params={'api_key': FRED_API_KEY, 'file_type': 'json', 'limit': 1000},
                     timeout=30)
    r.raise_for_status()
    all_rel = r.json().get('releases', [])
    out = {}
    for want in HIGH_IMPACT:
        exact = [x for x in all_rel if x['name'] == want]
        cand = exact or [x for x in all_rel if want.lower() in x['name'].lower()]
        if cand:
            out[want] = cand[0]['id']
    return out


def _max_date(con, name: str):
    row = con.execute('SELECT MAX(date) FROM fred_release_dates WHERE release=?',
                      (name,)).fetchone()
    return row[0] if row and row[0] else None

def _insert_dates(con, name: str, dates) -> int:
    for d in dates:
        con.execute('INSERT OR IGNORE INTO fred_release_dates VALUES (?,?)', (name, d))
    return len(dates)

def _top_up_release_dates(con, min_horizon_days=CALENDAR_MIN_HORIZON_DAYS) -> int:
    """Fill releases whose FRED dates stop short from the agencies' own schedules.

    FRED is the primary: it is one API, already keyed, and carries the whole
    history. Only a release with less than `min_horizon_days` of future coverage
    costs an extra fetch, so a healthy calendar makes no secondary call at all.
    Best effort per source: a dead proxy degrades to the old FRED-only horizon.
    """
    cutoff = (datetime.utcnow() + timedelta(days=min_horizon_days)).strftime('%Y-%m-%d')
    n = 0
    for name, slug in BLS_SCHEDULE_PAGES.items():
        have = _max_date(con, name)
        if have and have >= cutoff:
            continue
        try:
            text = requests.get(BLS_SCHEDULE_URL % slug, timeout=30).text
            # schedule table rows: "| December 2026 | Jan. 13, 2027 | 08:30 AM |"
            rows = re.findall(
                r'\|\s*[^|]+?\|\s*([A-Z][a-z]{2})\.?\s+(\d{1,2}),\s*(20\d\d)\s*\|',
                text)
            dates = sorted({f'{y}-{datetime.strptime(m, "%b").month:02d}-{int(d):02d}'
                            for m, d, y in rows})
            n += _insert_dates(con, name, dates)
        except Exception as e:
            print(f'  [events] {name}: BLS schedule failed — {str(e)[:80]}')
    stale = [x for x in BEA_RELEASES if not (_max_date(con, x) or '') >= cutoff]
    if stale:
        try:
            feed = requests.get(BEA_SCHEDULE_URL, timeout=30).json()
            for name in stale:
                dates = sorted({d[:10] for d in feed.get(name, {}).get('release_dates', [])})
                n += _insert_dates(con, name, dates)
        except Exception as e:
            print(f'  [events] BEA schedule failed — {str(e)[:80]}')
    return n

def calendar_fresh(min_horizon_days=CALENDAR_MIN_HORIZON_DAYS) -> bool:
    """True when every curated release is cached through the horizon."""
    if not _DB.exists():
        return False
    cutoff = (datetime.utcnow() + timedelta(days=min_horizon_days)).strftime('%Y-%m-%d')
    con = sqlite3.connect(str(_DB))
    try:
        return all((_max_date(con, name) or '') >= cutoff for name in HIGH_IMPACT)
    except sqlite3.OperationalError:
        return False
    finally:
        con.close()


def refresh_release_dates(end_date: str = None) -> int:
    """Fetch + cache release dates for the curated releases. Returns rows stored.

    include_release_dates_with_no_data MUST be 'true' (2026-09-17): 'false'
    returns only ALREADY-PUBLISHED dates, so the cache ends at the last print
    and inject_event_columns sees no FUTURE event -> days_to_event saturates at
    the cap (60) on every live bar -> pre-release gates never fire and the
    event sleeves trade flat forever. Silent by construction: a flat sleeve
    looks like discipline, not a dead feed. 'true' adds FRED's projected
    release dates. Measured horizon 2026-09-17: FRED projects only ~78-97 days
    ahead (CPI 84d, NFP 78d, GDP/PCE 97d), NOT a year — so any refresh cadence
    must be well under 90 days, and a failed refresh blinds the family within
    one quarter. Still no look-ahead: a published schedule is known in advance.
    """
    if not FRED_API_KEY:
        print('  [events] FRED_API_KEY not set — cannot refresh release dates')
        return 0
    end_date = end_date or time.strftime('%Y-%m-%d')
    # realtime_end must reach PAST today: FRED only exposes projected release
    # dates for vintages that are still in the future. Clamped to today it
    # returns published-only history and the forward calendar is empty again.
    horizon = (datetime.strptime(end_date, '%Y-%m-%d')
               + timedelta(days=400)).strftime('%Y-%m-%d')
    con = sqlite3.connect(str(_DB))
    con.execute('CREATE TABLE IF NOT EXISTS fred_release_dates('
                'release TEXT, date TEXT, PRIMARY KEY(release, date))')
    ids = _resolve_release_ids()
    n = 0
    for name, rid in ids.items():
        try:
            r = requests.get(_RELEASES_URL, params={
                'api_key': FRED_API_KEY, 'file_type': 'json', 'release_id': rid,
                'realtime_start': _CAL_START, 'realtime_end': horizon,
                'include_release_dates_with_no_data': 'true', 'limit': 10000,
                'sort_order': 'asc'}, timeout=30)
            r.raise_for_status()
            for d in r.json().get('release_dates', []):
                con.execute('INSERT OR IGNORE INTO fred_release_dates VALUES (?,?)',
                            (name, d['date']))
                n += 1
        except Exception as e:
            print(f'  [events] {name}: fetch failed — {str(e)[:80]}')
    n += _top_up_release_dates(con)
    con.commit()
    con.close()
    return n


def get_release_dates() -> pd.DataFrame:
    """Cached release dates as a DataFrame(release, date[datetime]). Empty if none."""
    if not _DB.exists():
        return pd.DataFrame(columns=['release', 'date'])
    con = sqlite3.connect(str(_DB))
    try:
        df = pd.read_sql_query('SELECT release, date FROM fred_release_dates', con)
    except Exception:
        return pd.DataFrame(columns=['release', 'date'])
    finally:
        con.close()
    if len(df):
        df['date'] = pd.to_datetime(df['date'])
    return df


def inject_event_columns(df: pd.DataFrame, cap: int = 60) -> pd.DataFrame:
    """Add event-TIMING columns to an OHLC df (must have a 'date' column).

    Columns (all look-ahead-safe — the release schedule is public in advance):
      - days_to_event   : calendar days to the NEXT high-impact release (capped)
      - days_since_event: calendar days since the LAST one (capped)
      - event_window    : 1 on the release day and the bar after (the reaction window)

    A missing/empty calendar leaves the columns present but neutral (cap / 0) so
    downstream `df['days_to_event']` never KeyErrors (the dead-feed lesson).
    """
    df = df.copy()
    df['days_to_event'] = cap
    df['days_since_event'] = cap
    df['event_window'] = 0
    cal = get_release_dates()
    if not len(cal) or 'date' not in df.columns:
        _record_stale('release calendar empty — every news sleeve is flat')
        return df
    ev = np.sort(cal['date'].values.astype('datetime64[ns]'))
    _horizon_days = (cal['date'].max().date() - datetime.utcnow().date()).days
    if _horizon_days < CALENDAR_MIN_HORIZON_DAYS:
        _record_stale(
            f"release calendar ends {cal['date'].max().date()} "
            f"(+{_horizon_days}d ahead, want +{CALENDAR_MIN_HORIZON_DAYS}d)")
    bars = pd.to_datetime(df['date']).values.astype('datetime64[ns]')
    # next release >= bar, and last release <= bar (searchsorted on sorted events)
    nxt = np.searchsorted(ev, bars, side='left')
    prv = np.searchsorted(ev, bars, side='right') - 1
    dte = np.full(len(bars), cap, dtype=float)
    dse = np.full(len(bars), cap, dtype=float)
    has_next = nxt < len(ev)
    has_prev = prv >= 0
    dte[has_next] = (ev[nxt[has_next]] - bars[has_next]) / np.timedelta64(1, 'D')
    dse[has_prev] = (bars[has_prev] - ev[prv[has_prev]]) / np.timedelta64(1, 'D')
    df['days_to_event'] = np.clip(dte, 0, cap)
    df['days_since_event'] = np.clip(dse, 0, cap)
    df['event_window'] = ((df['days_since_event'] <= 1) | (df['days_to_event'] <= 0)).astype(int)
    return df


if __name__ == '__main__':
    # self-check: timing columns are causal (days_to_event decreases toward an
    # event, days_since_event increases after it), and never KeyError on empty.
    ev = pd.to_datetime(['2020-01-15', '2020-02-15'])
    import sqlite3 as s
    # inject on a synthetic daily frame using a monkeypatched calendar
    days = pd.date_range('2020-01-01', '2020-02-28', freq='D')
    frame = pd.DataFrame({'date': days, 'close': 1.0})
    globals()['get_release_dates'] = lambda: pd.DataFrame({'release': ['CPI', 'CPI'], 'date': ev})
    out = inject_event_columns(frame)
    r = out.set_index('date')
    assert r.loc['2020-01-14', 'days_to_event'] == 1, 'day before event -> 1'
    assert r.loc['2020-01-15', 'event_window'] == 1, 'event day in window'
    assert r.loc['2020-01-16', 'days_since_event'] == 1, 'day after -> since=1'
    assert (out[['days_to_event', 'days_since_event', 'event_window']].notna().all().all())
    print('ok')
