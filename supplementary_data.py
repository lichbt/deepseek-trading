"""
Supplementary Data Module: Economic calendar, session labels, and pair trading data.
Used by validator.py when archetype is set to 'news', 'session', or 'pair'.

No new API keys needed — uses existing OANDA credentials.
"""

import os
import time
from datetime import datetime, timedelta, timezone
from typing import Optional, List, Dict, Any
from pathlib import Path

import numpy as np
import pandas as pd
import requests


# ============================================================================
# CONFIGURATION
# ============================================================================

OANDA_ACCOUNT_ID = os.getenv('OANDA_ACCOUNT_ID', '')
OANDA_API_TOKEN = os.getenv('OANDA_API_TOKEN', '')
OANDA_BASE_URL = 'https://api-fxpractice.oanda.com'

# Session definitions (UTC hours)
SESSION_HOURS = {
    'Asian': (0, 9),      # 00:00 - 09:00 UTC
    'London': (8, 17),    # 08:00 - 17:00 UTC (overlaps with Asian)
    'New_York': (13, 22), # 13:00 - 22:00 UTC (overlaps with London)
    # After New York close but before Asian open = closed
    # Full overlap: London + New York = 13:00-17:00 UTC
}


# ============================================================================
# ECONOMIC CALENDAR (OANDA ForexLabs)
# ============================================================================

def get_economic_calendar(
    instrument: str,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    period_seconds: int = 2592000  # 30 days default
) -> pd.DataFrame:
    """
    Fetch economic calendar from OANDA ForexLabs.

    Args:
        instrument: e.g., 'EUR_USD' - filters events to those affecting this pair
        start_date: ISO datetime string (optional)
        end_date: ISO datetime string (optional)
        period_seconds: seconds of history to fetch (default 30 days)

    Returns:
        DataFrame with columns:
        - timestamp: Unix epoch (datetime)
        - currency: EUR, USD, etc.
        - impact: 'low', 'medium', 'high'
        - actual: float or None
        - forecast: float or None
        - previous: float or None
    """
    if not OANDA_ACCOUNT_ID or not OANDA_API_TOKEN:
        print("  Warning: OANDA credentials not set, skipping calendar")
        return pd.DataFrame()

    # Map instrument to currencies
    currency_map = {
        'EUR_USD': ['EUR', 'USD'],
        'GBP_USD': ['GBP', 'USD'],
        'USD_JPY': ['USD', 'JPY'],
        'USD_CHF': ['USD', 'CHF'],
        'AUD_USD': ['AUD', 'USD'],
        'USD_CAD': ['USD', 'CAD'],
        'NZD_USD': ['NZD', 'USD'],
        'XAU_USD': ['USD', 'XAU'],  # Gold driven by USD
        'BCO_USD': ['USD', 'GBP'],  # Brent crude
        'WTICO_USD': ['USD'],
        'CORN_USD': ['USD'],
        'NATGAS_USD': ['USD'],
    }
    currencies = currency_map.get(instrument, ['USD'])

    # Build request params
    params = {
        'instrument': instrument,
        'period': period_seconds,
    }
    if start_date:
        params['from'] = start_date
    if end_date:
        params['to'] = end_date

    headers = {
        'Authorization': f'Bearer {OANDA_API_TOKEN}',
        'Content-Type': 'application/json',
    }

    url = f'{OANDA_BASE_URL}/labs/v1/calendar'

    try:
        response = requests.get(url, headers=headers, params=params, timeout=15)
        response.raise_for_status()
        data = response.json()

        events = data.get('calendar', [])
        if not events:
            return pd.DataFrame()

        # Parse and filter events
        parsed = []
        for event in events:
            currency = event.get('currency', '')
            # Filter to relevant currencies
            if currency not in currencies:
                continue

            # Parse timestamp
            timestamp = event.get('timestamp') or event.get('date')
            if timestamp:
                try:
                    # Handle both Unix timestamp and ISO string
                    if isinstance(timestamp, (int, float)):
                        dt = datetime.fromtimestamp(timestamp, tz=timezone.utc)
                    else:
                        dt = pd.to_datetime(timestamp)
                except Exception:
                    dt = None
            else:
                dt = None

            # Parse impact
            impact = event.get('impact', 'low').lower()
            if impact not in ['low', 'medium', 'high']:
                impact = 'low'

            parsed.append({
                'timestamp': dt,
                'currency': currency,
                'event_title': event.get('title', ''),
                'impact': impact,
                'actual': event.get('actual'),
                'forecast': event.get('forecast'),
                'previous': event.get('previous'),
            })

        if not parsed:
            return pd.DataFrame()

        df = pd.DataFrame(parsed)
        df = df.sort_values('timestamp').reset_index(drop=True)
        return df

    except Exception as e:
        print(f"  Warning: Calendar fetch failed: {e}")
        return pd.DataFrame()


def merge_calendar_into_data(df: pd.DataFrame, calendar_df: pd.DataFrame) -> pd.DataFrame:
    """
    Merge economic calendar events into OHLC dataframe as extra columns.

    For each bar, we add columns:
    - event_near: 1 if a high-impact event is within N bars ahead/behind
    - event_impact: 'high'/'medium'/'low'/'none' based on next major event

    Also adds cumulative surprise columns (actual - forecast) for recent events.
    """
    if calendar_df.empty:
        # Both columns must be set on every code path, otherwise downstream
        # strategies that read df['event_surprise'] KeyError. The non-empty
        # branch below initialises both — the empty path used to skip
        # event_surprise. See audit on 2026-05-25 (news-feed dead).
        df['event_impact'] = 'none'
        df['event_surprise'] = 0.0
        return df

    # Ensure date column is datetime
    if 'date' in df.columns:
        df_dates = df['date']
    else:
        return df

    # Initialize columns
    df = df.copy()
    df['event_impact'] = 'none'
    df['event_surprise'] = 0.0

    # Find high-impact events
    high_impact = calendar_df[calendar_df['impact'] == 'high'].copy()
    if high_impact.empty:
        return df

    # Build a lookup: for each bar, find the latest high-impact event within past 2 bars.
    # Use vectorized merge instead of row-by-row Python loop.
    df_idx = df.copy().reset_index(drop=True)
    df_idx['_bar_time'] = df_dates.reset_index(drop=True)

    # Explode each bar to the last 2 indices for a windowed lookup
    df_idx['_window'] = df_idx.index.map(lambda i: list(range(max(0, i - 2), i + 1)))
    event_times = high_impact.set_index('timestamp')['impact']
    event_surprises = high_impact.set_index('timestamp')['actual']

    # Vectorized: for each bar, find latest event in window
    impact_vals = []
    surprise_vals = []
    bar_times_arr = df_idx['_bar_time'].values
    for i, bar_time in enumerate(bar_times_arr):
        if pd.isna(bar_time):
            impact_vals.append('none')
            surprise_vals.append(0.0)
            continue
        window_mask = high_impact['timestamp'].between(
            bar_times_arr[max(0, i - 2)], bar_time, inclusive='right'
        )
        window_events = high_impact[window_mask]
        if window_events.empty:
            impact_vals.append('none')
            surprise_vals.append(0.0)
        else:
            ev = window_events.iloc[-1]
            impact_vals.append(ev['impact'])
            if ev['actual'] is not None and ev['forecast'] is not None:
                try:
                    surprise_vals.append(float(ev['actual']) - float(ev['forecast']))
                except (ValueError, TypeError):
                    surprise_vals.append(0.0)
            else:
                surprise_vals.append(0.0)

    df['event_impact'] = impact_vals
    df['event_surprise'] = surprise_vals
    return df

    return df


# ============================================================================
# SESSION LABELS
# ============================================================================

def get_session_label(timestamp: datetime) -> str:
    """
    Return session name for a given UTC timestamp.

    Returns: 'Asian', 'London', 'New_York', 'Overlap', or 'Closed'
    """
    hour = timestamp.hour

    # Check overlap first (13:00-17:00 UTC)
    if 13 <= hour < 17:
        return 'Overlap'

    # London-only session: 08:00-13:00 UTC
    if 8 <= hour < 13:
        return 'London'

    # New York-only session: 17:00-22:00 UTC
    if 17 <= hour < 22:
        return 'New_York'

    # Asian session: 00:00-09:00 UTC
    if 0 <= hour < 9:
        return 'Asian'

    # Everything else: closed (22:00-00:00 UTC)
    return 'Closed'


def label_dataframe_sessions(df: pd.DataFrame) -> pd.DataFrame:
    """
    Add 'session' column to OHLC dataframe based on timestamp.

    Args:
        df: DataFrame with 'date' column (datetime)

    Returns:
        DataFrame with added 'session' column
    """
    df = df.copy()

    if 'date' not in df.columns:
        raise ValueError("DataFrame must have 'date' column")

    # Ensure date column is datetime
    df['date'] = pd.to_datetime(df['date'])

    # Apply session labeling
    df['session'] = df['date'].apply(get_session_label)

    return df


# ============================================================================
# PAIR TRADING DATA
# ============================================================================

def get_pair_spread(
    instrument1: str,
    instrument2: str,
    start_date: str,
    end_date: str,
    granularity: str = 'D',
    method: str = 'ratio'  # 'ratio', 'spread', 'log_ratio'
) -> pd.DataFrame:
    """
    Fetch two instruments and compute a spread/relation.

    Args:
        instrument1: Primary instrument (e.g., 'EUR_USD')
        instrument2: Second instrument (e.g., 'GBP_USD')
        start_date: 'YYYY-MM-DD'
        end_date: 'YYYY-MM-DD'
        granularity: 'D', 'H4', 'H1', etc.
        method: 'ratio' (leg1/leg2), 'spread' (leg1 - leg2 normalized), 'log_ratio'

    Returns:
        DataFrame with columns: date, open, high, low, close,
        and also close_leg2, spread, ratio
    """
    # Import here to avoid circular dependency
    from data_fetcher import get_candles_date_range

    # Fetch both legs
    df1 = get_candles_date_range(instrument1, start_date, end_date, granularity)
    df2 = get_candles_date_range(instrument2, start_date, end_date, granularity)

    if df1.empty or df2.empty:
        raise ValueError(f"Missing data for pair: {instrument1} or {instrument2}")

    # Merge on date
    df1 = df1.rename(columns={
        'open': 'open_leg1',
        'high': 'high_leg1',
        'low': 'low_leg1',
        'close': 'close_leg1',
    })
    df2 = df2.rename(columns={
        'open': 'open_leg2',
        'high': 'high_leg2',
        'low': 'low_leg2',
        'close': 'close_leg2',
    })

    # Merge
    df = pd.merge(df1, df2[['date', 'open_leg2', 'high_leg2', 'low_leg2', 'close_leg2']],
                  on='date', how='inner')

    if df.empty:
        raise ValueError(f"No overlapping data for {instrument1} and {instrument2}")

    # Compute spread based on method
    if method == 'ratio':
        df['spread'] = df['close_leg1'] / df['close_leg2']
    elif method == 'log_ratio':
        import numpy as np
        df['spread'] = np.log(df['close_leg1'] / df['close_leg2'])
    else:  # spread (normalized)
        # Normalize by leg2 to make comparable
        df['spread'] = (df['close_leg1'] - df['close_leg2']) / df['close_leg2']

    # Rename primary close to 'close' for consistent strategy interface
    df['close'] = df['close_leg1']
    df['open'] = df['open_leg1']
    df['high'] = df['high_leg1']
    df['low'] = df['low_leg1']

    # Reorder columns
    df = df[['date', 'open', 'high', 'low', 'close', 'close_leg2', 'spread']]

    return df.reset_index(drop=True)


# ============================================================================
# MAIN INJECTION FUNCTION
# ============================================================================

# Calendar / seasonal features. The signal df carries a RangeIndex at validation
# time, so df.index.dayofweek crashes — seasonal strategies must read these explicit
# columns instead. Deliberately a FOCUSED, economically-grounded set (day-of-week,
# turn-of-month, monthly seasonality), not every possible bucket, to limit the
# overfitting surface (calendar effects are trivially data-mined; the DSR stamp guards).
CALENDAR_COLS = frozenset({'dow', 'cal_month', 'tdom', 'tdom_left', 'turn_of_month'})

# Fallback bar-weekday set for a frame too degenerate to learn one from: OANDA
# daily stamps land on Mon-Thu plus Sun (Sunday 21:00 UTC opens Monday's
# session), never Fri/Sat — verified 2024-01-01..2026-09-01 on GBP_JPY,
# SPX500_USD and BTC_USD: {0,1,2,3,6} only. inject_calendar_columns learns the
# real set from the data and only falls back to this when the frame is empty.
_STAMP_DOW = (0, 1, 2, 3, 6)


def inject_calendar_columns(df: pd.DataFrame) -> pd.DataFrame:
    """Add explicit calendar columns derived from df['date'] (datetime).
      dow            0=Mon .. 4=Fri (day-of-week effect)
      cal_month      1..12 (monthly seasonality)
      tdom           trading day-of-month, 1-indexed
      tdom_left      trading days until month end (1 = last trading day)
      turn_of_month  1 in the documented flow window (first 3 + last trading day)
    """
    if 'date' not in df.columns:
        return df
    out = df.copy()
    d = pd.to_datetime(out['date'])
    out['dow'] = d.dt.dayofweek.astype('int64')
    out['cal_month'] = d.dt.month.astype('int64')

    # tdom / tdom_left are derived from the CALENDAR, never from the bars present
    # in `df`. They used to be `cumcount()` and `size - cumcount` within the
    # frame, which made both frame-relative — and that silently broke every LIVE
    # decision. A live frame ends at the newest bar, so its current month is
    # always partial: `size` counted only the bars so far, the last row always
    # came out tdom_left == 1, and `turn_of_month` was therefore 1 on EVERY live
    # pass. Both runners read only that last row (live_test `signals.iloc[-1]`,
    # fix_runner `sig[-1]`), so a turn-of-month strategy fired every single day
    # live while its backtest — where months are complete — fired a few times a
    # month. Measured 2026-09-03 on gbpjpy_auto_20260705_161108_i13: a 500-bar
    # rolling frame diverged from full history on 8 of 11 decision days, sitting
    # short where the backtest was flat, and incubation caught it as corr -0.21.
    #
    # The month's expected bar-days are generated from the CALENDAR, using the
    # set of weekdays this series actually trades on — learned from the frame as
    # a whole, not assumed. For OANDA daily bars that set is {Mon,Tue,Wed,Thu,Sun}
    # (a bar is stamped at its OPEN, 21:00/22:00 UTC the evening before, so Friday
    # and Saturday stamps never occur — the 2026-08-27 "dow is one session early"
    # note); for a Mon-Fri series it is {0..4}, and for a 7-day crypto series all
    # seven. Learning it keeps this correct for every series without a hardcoded
    # calendar, while the COUNT stays a property of the month rather than of the
    # rows present. Holidays are not modelled, so a month containing one is off
    # by a day — identically in backtest and live, which is the property that was
    # missing before.
    day = d.dt.normalize()
    period = day.dt.to_period('M')
    bar_dow = sorted(set(day.dt.dayofweek.unique().tolist())) or list(_STAMP_DOW)
    tdom = pd.Series(0, index=out.index, dtype='int64')
    tdom_left = pd.Series(0, index=out.index, dtype='int64')
    for p in period.unique():
        rng = pd.date_range(p.start_time, p.end_time, freq='D')
        stamps = rng[rng.dayofweek.isin(bar_dow)]
        mask = (period == p).values
        vals = day[mask].values
        tdom.loc[mask] = np.searchsorted(stamps.values, vals, side='right')
        tdom_left.loc[mask] = len(stamps) - np.searchsorted(stamps.values, vals, side='left')
    out['tdom'] = tdom
    out['tdom_left'] = tdom_left
    out['turn_of_month'] = ((out['tdom'] <= 3) | (out['tdom_left'] <= 1)).astype('int64')
    return out


def stale_feed() -> list:
    """Freshness failures recorded so far in this process by the supplementary feeds.

    Both feeds degrade silently by design (neutral columns beat a KeyError), so the
    only way a stale input surfaces is if someone asks. Callers that make a decision
    on a reconstruction — evaluate_strategy, in particular — must ask.
    """
    import fred_events
    import macro_fetcher
    return list(fred_events.STALE_FEED) + list(macro_fetcher.STALE_FEED)


def inject_supplementary_data(
    df: pd.DataFrame,
    archetype: str,
    instrument: str,
    instrument2: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    granularity: str = 'D',
) -> pd.DataFrame:
    """
    Main entry point: inject supplementary data based on archetype.

    Args:
        df: OHLC DataFrame
        archetype: 'news', 'session', 'pair', 'standard'
        instrument: primary instrument
        instrument2: second instrument for pair trading
        start_date: date range start
        end_date: date range end
        granularity: candle granularity

    Returns:
        DataFrame with supplementary columns added
    """
    if archetype == 'standard' or archetype is None:
        return df

    if archetype == 'news':
        # OANDA ForexLabs calendar died (Cloudflare-blocked 2026-05-25); event
        # timing now comes from the FRED release calendar (look-ahead-safe — the
        # release schedule is public in advance). Timing columns only, no surprise.
        import fred_events
        return fred_events.inject_event_columns(df)

    if archetype == 'session':
        return label_dataframe_sessions(df)

    if archetype == 'calendar':
        return inject_calendar_columns(df)

    if archetype == 'pair':
        if not instrument2:
            raise ValueError("Pair archetype requires instrument2 in candidate")
        if start_date is None or end_date is None:
            if 'date' in df.columns and not df.empty:
                start_date = start_date or pd.to_datetime(df['date']).min().strftime('%Y-%m-%d')
                end_date = end_date or pd.to_datetime(df['date']).max().strftime('%Y-%m-%d')
            else:
                raise ValueError("Pair archetype requires dates or df['date']")
        return get_pair_spread(instrument, instrument2, start_date, end_date, granularity)

    if archetype == 'macro':
        from macro_fetcher import enrich_with_macro
        return enrich_with_macro(df, instrument, start_date, end_date)

    if archetype == 'spread':
        # Microstructure: add the close-time bid-ask spread per bar.
        # Re-fetch the same date range with with_spread=True (separate cache
        # tag so existing mid cache is untouched), then merge the spread
        # column by date — preserves whatever the caller already had in df.
        from data_fetcher import get_candles_date_range
        if start_date is None or end_date is None:
            if 'date' in df.columns and not df.empty:
                start_date = start_date or pd.to_datetime(df['date']).min().strftime('%Y-%m-%d')
                end_date   = end_date   or pd.to_datetime(df['date']).max().strftime('%Y-%m-%d')
            else:
                print("  Warning: spread archetype with no dates and no df['date'] — returning df")
                return df
        ba = get_candles_date_range(instrument, start_date, end_date,
                                    granularity=granularity, with_spread=True)
        if ba.empty or 'spread' not in ba.columns:
            print("  Warning: spread fetch returned no data")
            df = df.copy()
            df['spread'] = float('nan')
            return df
        # Merge spread by date — left join keeps df's row count and order.
        df = df.copy()
        df['date'] = pd.to_datetime(df['date'])
        ba_subset = ba[['date', 'spread']].copy()
        ba_subset['date'] = pd.to_datetime(ba_subset['date'])
        df = df.merge(ba_subset, on='date', how='left')
        # Forward-fill in case of any timestamp misalignment, then zero-fill leading NaNs
        df['spread'] = df['spread'].ffill().fillna(0.0)
        return df

    # Unknown archetype — return unchanged
    print(f"  Warning: Unknown archetype '{archetype}', skipping")
    return df
