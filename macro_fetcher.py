"""
Macro Data Fetcher: Downloads and caches FRED macroeconomic series.
Used by supplementary_data.py when archetype='macro'.

Required env var: FRED_API_KEY (free key at fred.stlouisfed.org/docs/api/api_key.html)

Supported columns per instrument:
  Rates    : fed_rate, ecb_rate, boe_rate, boj_rate, rba_rate
  Yields   : us1mo, us2y, us10y, us10y2y, us30y, eu10y, uk10y, jp10y, au10y
  Real     : us_real_yield, us_real_yield_20y
  Inflation: us_cpi, eu_cpi, uk_cpi, jp_cpi, au_cpi, ch_cpi
  FX index : dxy

Monthly series (CPI, some yields, CB rates) are forward-filled to daily.
"""

import contextlib
import os
import sqlite3
import time
import numpy as np
import pandas as pd
import requests
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional, Dict

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

FRED_API_KEY = os.getenv('FRED_API_KEY', '')
FRED_BASE    = 'https://api.stlouisfed.org/fred/series/observations'
MACRO_DB     = Path(__file__).parent / 'macro_data.db'

CACHE_MAX_AGE_DAYS = 7   # re-fetch if cached data is older than this

# ---------------------------------------------------------------------------
# Instrument → { column_name: FRED_series_id }
# ---------------------------------------------------------------------------

_INSTRUMENT_COLS: Dict[str, Dict[str, str]] = {
    'EUR_USD': {
        'fed_rate':      'DFF',
        'ecb_rate':      'ECBDFR',
        'us10y':         'DGS10',
        'eu10y':         'IRLTLT01DEM156N',
        'us_real_yield': 'DFII10',
        'us_cpi':        'CPIAUCSL',
        'eu_cpi':        'CP0000EZ19M086NEST',
    },
    'GBP_USD': {
        'fed_rate':      'DFF',
        'boe_rate':      'BOERUKM',
        'us10y':         'DGS10',
        'uk10y':         'IRLTLT01GBM156N',
        'us_real_yield': 'DFII10',
        'us_cpi':        'CPIAUCSL',
        'uk_cpi':        'GBRCPIALLMINMEI',
    },
    # NOTE: boj_rate (IRSTJPNM193N), rba_rate (IRSTCB01AUM156N) and au_cpi
    # (AUSCPIALLMINMEI) were removed 2026-07-02: FRED discontinued the OECD-MEI
    # dataset, the IDs 400 on every fetch, and the cache holds ZERO rows — the
    # columns were always-NaN (zero-signal traps for JPY/AUD macro theses) and
    # the uncacheable failures re-fetched in every validation window.
    'USD_JPY': {
        'fed_rate':      'DFF',
        'us10y':         'DGS10',
        'jp10y':         'IRLTLT01JPM156N',
        'us_real_yield': 'DFII10',
        'us_cpi':        'CPIAUCSL',
        'jp_cpi':        'JPNCPIALLMINMEI',
    },
    'USD_CHF': {
        'fed_rate':      'DFF',
        'us10y':         'DGS10',
        'us_real_yield': 'DFII10',
        'us_cpi':        'CPIAUCSL',
        'ch_cpi':        'CHECPIALLMINMEI',
    },
    'AUD_USD': {
        'fed_rate':      'DFF',
        'us10y':         'DGS10',
        'au10y':         'IRLTLT01AUM156N',
        'us_real_yield': 'DFII10',
        'us_cpi':        'CPIAUCSL',
    },
    'NZD_USD': {
        'fed_rate':      'DFF',
        'us10y':         'DGS10',
        'us_real_yield': 'DFII10',
        'us_cpi':        'CPIAUCSL',
    },
    'EUR_GBP': {
        'ecb_rate':      'ECBDFR',
        'boe_rate':      'BOERUKM',
        'eu10y':         'IRLTLT01DEM156N',
        'uk10y':         'IRLTLT01GBM156N',
        'eu_cpi':        'CP0000EZ19M086NEST',
        'uk_cpi':        'GBRCPIALLMINMEI',
    },
    'EUR_JPY': {
        'ecb_rate':      'ECBDFR',
        'eu10y':         'IRLTLT01DEM156N',
        'jp10y':         'IRLTLT01JPM156N',
        'eu_cpi':        'CP0000EZ19M086NEST',
        'jp_cpi':        'JPNCPIALLMINMEI',
    },
    'GBP_JPY': {
        'boe_rate':      'BOERUKM',
        'uk10y':         'IRLTLT01GBM156N',
        'jp10y':         'IRLTLT01JPM156N',
        'uk_cpi':        'GBRCPIALLMINMEI',
        'jp_cpi':        'JPNCPIALLMINMEI',
    },
    'XAU_USD': {
        'fed_rate':      'DFF',
        'us10y':         'DGS10',
        'us_real_yield': 'DFII10',
        'us_cpi':        'CPIAUCSL',
        'dxy':           'DTWEXBGS',
    },
    'XAG_USD': {
        'fed_rate':      'DFF',
        'us10y':         'DGS10',
        'us_real_yield': 'DFII10',
        'us_cpi':        'CPIAUCSL',
    },
    'WTICO_USD': {
        'fed_rate':      'DFF',
        'us10y':         'DGS10',
        'us_cpi':        'CPIAUCSL',
    },
    'BCO_USD': {
        'fed_rate':      'DFF',
        'us10y':         'DGS10',
        'us_cpi':        'CPIAUCSL',
    },
    'BTC_USD': {
        'fed_rate':      'DFF',
        'us10y':         'DGS10',
        'us_real_yield': 'DFII10',
        'us_cpi':        'CPIAUCSL',
    },
    'ETH_USD': {
        'fed_rate':      'DFF',
        'us10y':         'DGS10',
        'us_real_yield': 'DFII10',
        'us_cpi':        'CPIAUCSL',
    },
}

# Columns injected for EVERY instrument (merged under instrument-specific cols).
# dxy is the trade-weighted USD index — relevant to every USD pair, not just gold,
# so it lives here rather than per-instrument to avoid KeyError on macro strategies.
#
# The US yield-CURVE columns (us1mo/us2y/us10y/us30y/us10y2y/us_real_yield_20y)
# were added 2026-09-12 to break the macro category's real-yield/DXY monoculture:
# over 1,821 macro slots, half were "US real yield -> risk asset" and ~1/3 "DXY
# vs its 60-day mean". Giving the model a TERM-STRUCTURE lever (curve slope,
# long-end, front-end) lets the driver rotation in auto_research._MACRO_DRIVERS
# assign genuinely distinct mechanisms instead of the same two levels. All are
# daily FRED series, so they share the 1-day publication lag of DGS10/DFII10.
_UNIVERSAL_COLS: Dict[str, str] = {
    'fed_rate':      'DFF',
    'us1mo':         'DGS1MO',    # 1-month T-bill — front end / cash rate
    'us2y':          'DGS2',      # 2-year Treasury — curve slope (10y-2y)
    'us10y':         'DGS10',
    'us10y2y':       'T10Y2Y',    # 10y-2y term spread, pre-computed by FRED
    'us30y':         'DGS30',     # 30-year Treasury — long end / term premium
    'us_real_yield': 'DFII10',
    'us_real_yield_20y': 'DFII20',  # 20y real yield — long real rate
    'us_cpi':        'CPIAUCSL',
    'dxy':           'DTWEXBGS',
}

# All column names exposed by this module (used for validation whitelist)
ALL_MACRO_COLS = frozenset(
    col
    for cols in _INSTRUMENT_COLS.values()
    for col in cols
) | frozenset(_UNIVERSAL_COLS)


# Calendar days from a FRED observation's DATE to its real-world PUBLICATION.
# A value observed at date X is not tradeable knowledge at X: H.15 daily rates
# publish the next business day, the H.10 dollar index publishes weekly, and
# OECD/MEI monthly series (FRED dates them at month START) publish ~4-6 weeks
# after the reference month ends. enrich_with_macro shifts every observation
# to its publication date before joining onto bars, so a bar only ever sees
# values that were actually public at bar time. Joining same-day leaked the
# future into every backtest (intraday bars even saw end-of-day values) —
# the 2026-06-09 look-ahead audit found the entire measured edge of every
# H4/H1 macro strategy was this leak.
_PUBLICATION_LAG_DAYS = {
    # Daily series, available the following (business) day:
    'DFF': 1, 'DGS10': 1, 'DFII10': 1, 'ECBDFR': 1,
    # US yield-curve series added 2026-09-12 — all daily, ~1-day publication like
    # DGS10; T10Y2Y is derived from daily DGS10/DGS2 so it shares their lag:
    'DGS1MO': 1, 'DGS2': 1, 'DGS30': 1, 'T10Y2Y': 1, 'DFII20': 1,
    # Daily data published WEEKLY (Fed H.10 release, Mondays for prior week):
    'DTWEXBGS': 7,
    # Monthly series — reference-month value publishes ~4-6 weeks later:
    'CPIAUCSL': 45, 'CP0000EZ19M086NEST': 45, 'GBRCPIALLMINMEI': 45,
    'JPNCPIALLMINMEI': 45, 'CHECPIALLMINMEI': 45,
    'IRLTLT01EZM156N': 45, 'IRLTLT01DEM156N': 45, 'IRLTLT01GBM156N': 45, 'IRLTLT01JPM156N': 45,
    'IRLTLT01AUM156N': 45,
    'BOERUKM': 45,
}
_DEFAULT_PUBLICATION_LAG = 7   # conservative fallback for unmapped series


# A feed that stops updating degrades SILENTLY: FRED serves the last observation
# forever, forward-fill turns the column into a constant, and a sleeve gating on
# it trades a dead input while still firing on its other columns. That happened
# twice in production — the FRED release calendar (news sleeves flat for months)
# and `eu10y`, whose euro-area aggregate IRLTLT01EZM156N stopped at 2026-01-01
# while the German member series stayed live. `eu10y` now maps to the German
# series; this registry is how a future stall becomes visible instead of quiet.
STALE_FEED: list = []


def _staleness_tolerance_days(series_id: str) -> int:
    """Publication lag plus a month of slack — beyond that a feed is a constant.

    Monthly series publish 4-6 weeks after the reference month, so a 45d lag
    alone would flag every healthy CPI; +30d makes it a real outage check.
    """
    return publication_lag_days(series_id) + 30


def _record_stale(col_name: str, series_id: str, last_obs, age: int) -> None:
    STALE_FEED.append(
        f"{col_name} ({series_id}) last observation {last_obs} — {age}d old, "
        f"tolerance {_staleness_tolerance_days(series_id)}d: column is a constant")
    print(f"  [FRESHNESS] STALE {STALE_FEED[-1]}", flush=True)


_SEEN_STALE: set = set()
_STALE_CACHE: Dict[str, tuple] = {}


def stale_series_ids(db_path: Optional[Path] = None) -> frozenset:
    """Return FRED series_ids whose latest cached observation exceeds tolerance.

    Used by prompt builders (`list_fresh_columns`) so MACRO / ACADEMIC slots do
    not assign dead constant columns. Cached by (path, mtime_ns) and fail-soft
    to empty when the cache DB is absent or unreadable.
    """
    path = Path(db_path) if db_path is not None else MACRO_DB
    if not path.exists():
        return frozenset()
    try:
        mtime_ns = path.stat().st_mtime_ns
    except OSError:
        return frozenset()
    key = str(path.resolve())
    cached = _STALE_CACHE.get(key)
    if cached is not None and cached[0] == mtime_ns:
        return cached[1]
    stale = set()
    try:
        uri = f"{path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        with contextlib.closing(conn):
            rows = conn.execute(
                'SELECT series_id, MAX(date) FROM fred_series GROUP BY series_id'
            ).fetchall()
    except Exception:
        return frozenset()
    today = pd.Timestamp.now().normalize()
    for sid, max_dt in rows:
        if not sid or not max_dt:
            continue
        try:
            age = int((today - pd.Timestamp(max_dt).normalize()).days)
        except Exception:
            continue
        if age > _staleness_tolerance_days(sid):
            stale.add(sid)
    result = frozenset(stale)
    _STALE_CACHE[key] = (mtime_ns, result)
    return result


def _check_freshness(col_name: str, series_id: str) -> None:
    """Flag a series whose CACHED history has stopped growing, once per process.

    Deliberately reads the cache's max date rather than the fetched window's: a
    reconstruction asks for a historical window (2015-2019 for the dev split), and
    judging freshness against that window's end would call every healthy series
    dead. The question is "does this feed still update", which only the cache's
    latest observation answers. A series missing from the cache is skipped — the
    fetch that just ran will have written it, and a genuinely absent series shows
    up as an all-NaN column in the reconstruction instead.
    """
    if series_id in _SEEN_STALE or not MACRO_DB.exists():
        return
    try:
        if os.getenv('RESEARCH_WORKER_READONLY', '0') == '1':
            uri = f"{MACRO_DB.resolve().as_uri()}?mode=ro"
            conn = sqlite3.connect(uri, uri=True)
        else:
            conn = sqlite3.connect(str(MACRO_DB))
        with contextlib.closing(conn):
            row = conn.execute('SELECT MAX(date) FROM fred_series WHERE series_id=?',
                               (series_id,)).fetchone()
    except Exception:
        return
    if not row or not row[0]:
        return
    last = pd.Timestamp(row[0])
    age = int((pd.Timestamp.now().normalize() - last.normalize()).days)
    if age > _staleness_tolerance_days(series_id):
        _SEEN_STALE.add(series_id)
        _record_stale(col_name, series_id, last.date(), age)


def publication_lag_days(series_id: str) -> int:
    """Calendar days from a FRED observation date to public availability."""
    return _PUBLICATION_LAG_DAYS.get(series_id, _DEFAULT_PUBLICATION_LAG)


# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------

def _init_macro_db():
    conn = sqlite3.connect(str(MACRO_DB))
    conn.execute('''
        CREATE TABLE IF NOT EXISTS fred_series (
            series_id  TEXT NOT NULL,
            date       TEXT NOT NULL,
            value      REAL,
            fetched_at TEXT NOT NULL,
            PRIMARY KEY (series_id, date)
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS fred_meta (
            series_id    TEXT PRIMARY KEY,
            last_fetched TEXT NOT NULL,
            start_date   TEXT,
            end_date     TEXT
        )
    ''')
    conn.commit()
    conn.close()


def _needs_fetch(series_id: str, start_date: str, end_date: str) -> bool:
    conn = sqlite3.connect(str(MACRO_DB))
    row = conn.execute(
        'SELECT last_fetched, start_date, end_date FROM fred_meta WHERE series_id=?',
        (series_id,)
    ).fetchone()
    conn.close()

    if not row:
        return True
    last_fetched  = datetime.fromisoformat(row[0])
    cached_start  = row[1] or ''
    cached_end    = row[2] or ''
    if (datetime.utcnow() - last_fetched).days > CACHE_MAX_AGE_DAYS:
        return True
    if start_date < cached_start or end_date > cached_end:
        return True
    return False


def _fetch_fred_api(series_id: str, start_date: str, end_date: str) -> pd.Series:
    """Call FRED REST API. Returns a Series indexed by Timestamp, values float/NaN."""
    params = {
        'series_id':         series_id,
        'observation_start': start_date,
        'observation_end':   end_date,
        'api_key':           FRED_API_KEY,
        'file_type':         'json',
    }
    resp = requests.get(FRED_BASE, params=params, timeout=30)
    resp.raise_for_status()
    observations = resp.json().get('observations', [])

    dates  = []
    values = []
    for obs in observations:
        dates.append(pd.to_datetime(obs['date']))
        v = obs['value']
        values.append(float(v) if v != '.' else np.nan)

    if not dates:
        return pd.Series(dtype=float, name=series_id)
    return pd.Series(values, index=pd.DatetimeIndex(dates), name=series_id)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def get_fred_series(
    series_id:     str,
    start_date:    str,
    end_date:      str,
    force_refresh: bool = False,
) -> pd.Series:
    """
    Fetch a FRED series, using the local SQLite cache when fresh.

    Returns a pd.Series with DatetimeIndex (native FRED frequency).
    Caller is responsible for resampling/forward-filling to target frequency.
    """
    # Fetch 60 extra days so forward-fill has context before start_date
    expanded_start = (
        datetime.strptime(start_date, '%Y-%m-%d') - timedelta(days=60)
    ).strftime('%Y-%m-%d')

    # Stateless remote worker mode: never execute DDL or write FRED updates to
    # macro_data.db (Mac owns all DB writes and syncs snapshots to ds81).
    if os.getenv('RESEARCH_WORKER_READONLY', '0') == '1':
        if not MACRO_DB.exists():
            return pd.Series(dtype=float, name=series_id)
        uri = f"{MACRO_DB.resolve().as_uri()}?mode=ro"
        try:
            with contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
                rows = conn.execute(
                    'SELECT date, value FROM fred_series '
                    'WHERE series_id=? AND date >= ? AND date <= ? ORDER BY date',
                    (series_id, expanded_start, end_date)
                ).fetchall()
        except sqlite3.OperationalError:
            return pd.Series(dtype=float, name=series_id)
        if not rows:
            return pd.Series(dtype=float, name=series_id)
        dates = pd.to_datetime([r[0] for r in rows])
        values = [r[1] for r in rows]
        return pd.Series(values, index=pd.DatetimeIndex(dates), name=series_id)

    _init_macro_db()

    # Fetch fresh only when a key is present AND the cache is stale/incomplete.
    # Without a key we still serve whatever is already cached — macro_data.db
    # is a cache, and a missing key must not block reads of data already in it.
    if FRED_API_KEY and (force_refresh or _needs_fetch(series_id, expanded_start, end_date)):
        print(f'  [FRED] Fetching {series_id} ({expanded_start}→{end_date})...', flush=True)
        # Record the attempt in fred_meta for PERMANENT outcomes (4xx = dead ID,
        # or 200-with-no-observations = discontinued/no data in range) so a dead
        # series is retried once per CACHE_MAX_AGE_DAYS instead of on EVERY
        # validation window (JPNCPIALLMINMEI died 2022-04 and was re-fetched in
        # every macro validation forever). Transient failures (network, 5xx)
        # skip the meta write so the next call retries immediately.
        permanent_outcome = True
        try:
            series = _fetch_fred_api(series_id, expanded_start, end_date)
        except requests.HTTPError as e:
            status = getattr(e.response, 'status_code', 0) or 0
            permanent_outcome = 400 <= status < 500
            print(f'  [FRED] Warning: {series_id} fetch failed: {e}', flush=True)
            series = pd.Series(dtype=float, name=series_id)
        except Exception as e:
            permanent_outcome = False
            print(f'  [FRED] Warning: {series_id} fetch failed: {e}', flush=True)
            series = pd.Series(dtype=float, name=series_id)

        if not series.empty or permanent_outcome:
            conn  = sqlite3.connect(str(MACRO_DB))
            now   = datetime.utcnow().isoformat()
            for dt, val in series.items():
                conn.execute(
                    'INSERT OR REPLACE INTO fred_series '
                    '(series_id, date, value, fetched_at) VALUES (?,?,?,?)',
                    (series_id, dt.strftime('%Y-%m-%d'),
                     None if (val is None or np.isnan(val)) else val, now)
                )
            # Merge the covered range with any existing meta row — replacing it
            # outright would let a narrow (or empty) fetch SHRINK the recorded
            # coverage and force refetches of ranges already in the cache.
            prev = conn.execute(
                'SELECT start_date, end_date FROM fred_meta WHERE series_id=?',
                (series_id,)
            ).fetchone()
            meta_start = min(expanded_start, prev[0]) if prev and prev[0] else expanded_start
            meta_end   = max(end_date, prev[1]) if prev and prev[1] else end_date
            conn.execute(
                'INSERT OR REPLACE INTO fred_meta '
                '(series_id, last_fetched, start_date, end_date) VALUES (?,?,?,?)',
                (series_id, now, meta_start, meta_end)
            )
            conn.commit()
            conn.close()

        time.sleep(0.25)   # FRED rate-limit courtesy pause

    # Load from cache
    conn = sqlite3.connect(str(MACRO_DB))
    rows = conn.execute(
        'SELECT date, value FROM fred_series '
        'WHERE series_id=? AND date >= ? AND date <= ? ORDER BY date',
        (series_id, expanded_start, end_date)
    ).fetchall()
    conn.close()

    if not rows:
        return pd.Series(dtype=float, name=series_id)

    dates  = pd.to_datetime([r[0] for r in rows])
    values = [r[1] for r in rows]
    return pd.Series(values, index=pd.DatetimeIndex(dates), name=series_id)


def enrich_with_macro(
    df:         pd.DataFrame,
    instrument: str,
    start_date: Optional[str] = None,
    end_date:   Optional[str] = None,
) -> pd.DataFrame:
    """
    Inject macro columns into an OHLC DataFrame for the given instrument.

    Monthly series (CPI, some CB rates, non-US yields) are forward-filled to
    match the bar frequency. Columns with no FRED data are left as NaN.

    Returns a copy of df with macro columns appended. Macro values are served
    from the macro_data.db cache; a missing FRED_API_KEY only prevents fetching
    series the cache doesn't already cover (those columns come back NaN).
    """
    if not FRED_API_KEY:
        print(
            '  [Macro] FRED_API_KEY not set — serving cached macro data only '
            '(uncached series will be NaN).',
            flush=True
        )

    df = df.copy()

    # Resolve date range from df if not supplied. FRED expects YYYY-MM-DD, so
    # trim ISO timestamps passed by live intraday callers (H4/H1).
    if 'date' in df.columns:
        df['date'] = pd.to_datetime(df['date'])
        start_date = start_date or df['date'].min().strftime('%Y-%m-%d')
        end_date   = end_date   or df['date'].max().strftime('%Y-%m-%d')
    if start_date:
        start_date = str(start_date).strip()[:10]
    if end_date:
        end_date = str(end_date).strip()[:10]

    # Merge instrument-specific cols with universal fallback
    col_map = {**_UNIVERSAL_COLS, **_INSTRUMENT_COLS.get(instrument, {})}

    # FRED series are daily. Normalise OHLC timestamps to calendar days: intraday
    # timeframes (H4/H1) repeat the same day across bars, so the forward-fill
    # SOURCE index must be unique days — only the target (ohlc_days) may repeat.
    # Reindexing a duplicate-labelled source raises "cannot reindex on an axis
    # with duplicate labels", which previously broke every intraday macro strategy.
    ohlc_days   = pd.DatetimeIndex(df['date'].values).normalize()
    unique_days = pd.DatetimeIndex(ohlc_days.unique()).sort_values()
    added = []

    for col_name, series_id in col_map.items():
        try:
            raw = get_fred_series(series_id, start_date, end_date)
            if raw.empty:
                df[col_name] = np.nan
                continue
            _check_freshness(col_name, series_id)
            # Shift each observation from its FRED date to its PUBLICATION
            # date (see _PUBLICATION_LAG_DAYS), then forward-fill across the
            # OHLC day range and map onto the per-bar day index. A bar must
            # only see values already published at bar time — the previous
            # same-day join leaked end-of-day / unpublished values into every
            # backtest bar (catastrophically so for intraday timeframes).
            daily = raw.copy()
            daily.index = (
                pd.DatetimeIndex(daily.index).normalize()
                + pd.Timedelta(days=publication_lag_days(series_id))
            )
            daily = daily[~daily.index.duplicated(keep='last')]
            daily = daily.reindex(daily.index.union(unique_days)).ffill()
            df[col_name] = daily.reindex(ohlc_days).values
            added.append(col_name)
        except Exception as e:
            print(f'  [Macro] {col_name} ({series_id}) failed: {e}', flush=True)
            df[col_name] = np.nan

    if added:
        print(f'  [Macro] Injected {len(added)} columns: {added}', flush=True)

    return df


def list_available_columns(instrument: str) -> Dict[str, str]:
    """Return the {col_name: fred_series_id} map for an instrument."""
    return {**_UNIVERSAL_COLS, **_INSTRUMENT_COLS.get(instrument, {})}


def list_fresh_columns(instrument: str,
                       db_path: Optional[Path] = None) -> Dict[str, str]:
    """Like list_available_columns, excluding series stale in macro_data.db.

    Falls back to all available columns when macro_data.db is absent or every
    column would be filtered out, so tests and cold checkouts behave identically.
    """
    cols = list_available_columns(instrument)
    stale = stale_series_ids(db_path)
    if not stale:
        return cols
    fresh = {c: sid for c, sid in cols.items() if sid not in stale}
    return fresh or cols
