"""Data Fetcher with retry logic and local caching."""
import hashlib
import json
import threading
import time
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
import pandas as pd
import requests


OANDA_RETRIES = 3
OANDA_RETRY_DELAY = 1.0  # seconds
OANDA_MAX_CANDLES = 5000  # API limit

# Cache configuration
OANDA_CACHE_DIR = Path(__file__).parent / '.cache' / 'oanda'
OANDA_CACHE_TTL_HOURS = int(os.getenv('OANDA_CACHE_TTL_HOURS', '24'))  # default 24h

# Intraday chunk size (in days)
INTRADAY_CHUNK_DAYS = {  # granularity -> max days per request
    'H4': 180,   # ~720 candles (6 months)
    'H1': 90,    # ~540 candles (3 months)
    'M30': 60,    # ~960 candles (2 months)
    'M15': 30,    # ~960 candles (1 month)
    'M5': 14,     # ~1344 candles (2 weeks)
}


# Oanda API configuration
OANDA_ACCOUNT_ID = os.getenv('OANDA_ACCOUNT_ID', '')
OANDA_API_TOKEN = os.getenv('OANDA_API_TOKEN', '')
OANDA_BASE_URL = 'https://api-fxpractice.oanda.com'  # Practice environment


def _cache_key(*parts: str) -> str:
    digest = hashlib.sha256('::'.join(parts).encode()).hexdigest()
    return digest


def _parse_naive_datetime(series) -> 'pd.Series':
    """Parse a date column to TZ-naive datetime64.

    OANDA returns ISO-8601 timestamps with a 'Z' suffix, which pd.to_datetime
    turns into datetime64[ns, UTC]. TZ-aware values cannot be used as a numpy
    dtype, so any strategy code doing `df['date'].values` or arithmetic on the
    column crashes with `Cannot interpret 'datetime64[ns, UTC]' as a data type`.
    Stripping the tz here keeps every consumer (validator, walk-forward,
    torture tests, live trader) on consistent naive timestamps.
    """
    out = pd.to_datetime(series)
    if getattr(out.dtype, 'tz', None) is not None:
        out = out.dt.tz_localize(None)
    return out


def _cache_path(*parts: str) -> Path:
    OANDA_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    # Parquet, not JSON: OHLC is columnar+typed, so intraday (H1/H4, thousands of
    # bars) caches ~5-10x smaller and loads far faster. Old .json caches are just
    # ignored (different extension) and re-fetched once as parquet.
    return OANDA_CACHE_DIR / f'{_cache_key(*parts)}.parquet'


def _load_cached_dataframe(*parts: str, immutable: bool = False) -> Optional[pd.DataFrame]:
    path = _cache_path(*parts)
    if not path.exists():
        return None
    # TTL exists so a range that ends "near now" picks up newly closed bars.
    # A range that ended days ago is IMMUTABLE history — expiring it just
    # re-fetches identical candles from OANDA every 24h (each batch re-pulled
    # every validation window: dev/holdout/torture × instruments × timeframes).
    if not immutable:
        age_seconds = time.time() - path.stat().st_mtime
        if age_seconds > OANDA_CACHE_TTL_HOURS * 3600:
            return None
    try:
        df = pd.read_parquet(path)
        if 'date' in df.columns:
            df['date'] = _parse_naive_datetime(df['date'])
        return df
    except Exception:
        return None


def _store_cached_dataframe(df: pd.DataFrame, *parts: str) -> None:
    path = _cache_path(*parts)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        df.to_parquet(tmp, index=False)
        os.replace(tmp, path)
    except Exception as e:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        # a cache-write failure must never break the fetch
        print(f"  [cache] parquet write skipped: {str(e)[:80]}")


def get_candles(
    instrument: str,
    granularity: str = 'D',
    start: str = None,
    end: str = None,
    count: Optional[int] = None,
    with_spread: bool = False,
) -> pd.DataFrame:
    """
    Fetch historical candles from Oanda v20 API.
    
    Args:
        instrument: e.g., 'EUR_USD', 'SPX500', 'XAU_USD'
        granularity: 'D' (daily), 'H1', 'M15', etc.
        start: ISO datetime string (e.g., '2015-01-01T00:00:00Z')
        end: ISO datetime string
        count: Optional max candles per request (default 5000)
    
    Returns:
        pd.DataFrame with columns: [date, open, high, low, close]
    
    Raises:
        Exception if API credentials missing or request fails
    """
    if not OANDA_ACCOUNT_ID or not OANDA_API_TOKEN:
        raise ValueError('OANDA_ACCOUNT_ID and OANDA_API_TOKEN env vars required')
    
    headers = {
        'Authorization': f'Bearer {OANDA_API_TOKEN}',
        'Content-Type': 'application/json',
    }
    
    if count is None:
        count = 5000

    all_candles = []
    current_from = start
    is_first = True
    
    while True:
        params = {
            'granularity': granularity,
            # 'BA' returns bid + ask candles (same API cost as 'M'); we can
            # then compute mid locally AND expose spread = ask.c - bid.c.
            # 'M' is kept as the default to leave the existing cache and the
            # ~1800 strategies that never needed spread untouched.
            'price': 'BA' if with_spread else 'M',
        }

        if current_from:
            params['from'] = current_from

        if end and is_first:
            params['to'] = end

        if not is_first or not end:
            params['count'] = count

        url = f'{OANDA_BASE_URL}/v3/instruments/{instrument}/candles'
        
        last_err = None
        for attempt in range(OANDA_RETRIES):
            try:
                response = requests.get(url, headers=headers, params=params, timeout=10)
                response.raise_for_status()
                break
            except Exception as e:
                last_err = e
                if attempt < OANDA_RETRIES - 1:
                    time.sleep(OANDA_RETRY_DELAY * (attempt + 1))
        else:
            raise Exception(f'Oanda API error: {last_err}')
        
        is_first = False
        
        data = response.json()
        candles = data.get('candles', [])
        
        if not candles:
            break
        
        # Extract OHLC. With_spread mode synthesises mid from (bid+ask)/2 and
        # exposes the close-time spread as an extra column.
        for candle in candles:
            if not candle.get('complete', True):  # Only complete candles
                continue
            if with_spread:
                b = candle.get('bid', {})
                a = candle.get('ask', {})
                if not b or not a:
                    continue  # malformed BA candle — skip
                bo, bh, bl, bc = float(b['o']), float(b['h']), float(b['l']), float(b['c'])
                ao, ah, al, ac = float(a['o']), float(a['h']), float(a['l']), float(a['c'])
                all_candles.append({
                    'date':   candle['time'],
                    'open':   (bo + ao) / 2,
                    'high':   (bh + ah) / 2,
                    'low':    (bl + al) / 2,
                    'close':  (bc + ac) / 2,
                    'spread': ac - bc,        # close-time spread
                })
            else:
                all_candles.append({
                    'date':  candle['time'],
                    'open':  float(candle['mid']['o']),
                    'high':  float(candle['mid']['h']),
                    'low':   float(candle['mid']['l']),
                    'close': float(candle['mid']['c']),
                })
        
        # Check if we got a full page
        if len(candles) < count:
            break
        
        # Set next batch start to last candle's time
        last_time = candles[-1]['time']
        current_from = last_time
        
        # Safeguard: stop if we exceed end date
        if end and last_time >= end:
            break
    
    if not all_candles:
        # Return empty dataframe with correct columns
        return pd.DataFrame(columns=['date', 'open', 'high', 'low', 'close'])
    
    df = pd.DataFrame(all_candles)
    
    # Parse date to datetime
    df['date'] = _parse_naive_datetime(df['date'])
    
    # Sort by date ascending
    df = df.sort_values('date').reset_index(drop=True)
    
    return df


def _parse_date_bound(value: str) -> datetime:
    """Parse a 'YYYY-MM-DD' date or ISO-8601 UTC timestamp to naive UTC datetime."""
    s = str(value).strip()
    if 'T' in s or ' ' in s:
        if s.endswith('Z') or s.endswith('z'):
            s = s[:-1] + '+00:00'
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        return dt
    return datetime.strptime(s, '%Y-%m-%d')


def get_candles_date_range(
    instrument: str,
    start_date: str,
    end_date: str,
    granularity: str = 'D',
    with_spread: bool = False,
) -> pd.DataFrame:
    """
    Convenience wrapper to fetch candles by date strings (YYYY-MM-DD) or
    ISO-8601 UTC timestamps (e.g. 'YYYY-MM-DDTHH:MM:SSZ' for live intraday).

    with_spread=True returns mid OHLC plus a `spread` column = close-time
    ask - bid. Uses a separate cache tag ('ba') so the existing mid-only
    cache (~5 yr × 20 instruments × multiple timeframes) is not invalidated
    and no avoidable OANDA refetches happen.
    """
    cache_tag = 'ba' if with_spread else 'mid'
    start_dt = _parse_date_bound(start_date)
    end_dt = _parse_date_bound(end_date)
    # Ranges that ended >3 days ago can't gain new bars — serve them from cache
    # regardless of TTL. 3-day margin covers weekend/holiday bar-close edges.
    _immutable = end_dt < datetime.utcnow() - timedelta(days=3)
    cached = _load_cached_dataframe(cache_tag, instrument, granularity, start_date, end_date,
                                    immutable=_immutable)
    if cached is not None:
        return cached

    if granularity in INTRADAY_CHUNK_DAYS:
        max_days = INTRADAY_CHUNK_DAYS.get(granularity, 60)
        all_chunks = []
        current_start = start_dt
        while current_start < end_dt:
            chunk_end = current_start + timedelta(days=max_days)
            if chunk_end > end_dt:
                chunk_end = end_dt
            chunk_df = get_candles(
                instrument=instrument,
                granularity=granularity,
                start=current_start.isoformat() + 'Z',
                end=chunk_end.isoformat() + 'Z',
                with_spread=with_spread,
            )
            all_chunks.append(chunk_df)
            current_start = chunk_end
        if all_chunks:
            # Chunk N+1 starts on chunk N's end timestamp, so a candle that
            # STRADDLES the boundary is returned by both requests. H4 hits this
            # every time (bars sit at the 21:00/22:00 NY close, boundaries at
            # midnight); H1/M30/M5 bars align to midnight so nothing straddles.
            df = (pd.concat(all_chunks, ignore_index=True)
                    .drop_duplicates('date', keep='first')
                    .reset_index(drop=True))
        else:
            cols = ['date', 'open', 'high', 'low', 'close']
            if with_spread:
                cols.append('spread')
            df = pd.DataFrame(columns=cols)
    else:
        start_iso = start_dt.isoformat() + 'Z'
        end_iso = (end_dt + timedelta(days=1)).isoformat() + 'Z'
        df = get_candles(
            instrument=instrument,
            granularity=granularity,
            start=start_iso,
            end=end_iso,
            with_spread=with_spread,
        )

    _store_cached_dataframe(df, cache_tag, instrument, granularity, start_date, end_date)
    return df


def get_live_spreads(instruments: list) -> dict:
    """
    Fetch real-time spreads from OANDA pricing API.
    
    Args:
        instruments: List of instrument names, e.g., ['EUR_USD', 'XAU_USD']
        
    Returns:
        dict: Mapping of instrument to spread in pips.
    """
    if not OANDA_ACCOUNT_ID or not OANDA_API_TOKEN:
        print("Warning: OANDA credentials not set, cannot fetch live spreads")
        return {}

    url = f"{OANDA_BASE_URL}/v3/accounts/{OANDA_ACCOUNT_ID}/pricing"
    params = {'instruments': ','.join(instruments)}
    headers = {'Authorization': f'Bearer {OANDA_API_TOKEN}'}
    
    try:
        resp = requests.get(url, headers=headers, params=params, timeout=10)
        resp.raise_for_status()
        data = resp.json()
        
        spreads = {}
        for p in data.get('prices', []):
            instrument = p.get('instrument')
            bids = p.get('bids', [{}])
            asks = p.get('asks', [{}])
            bid = bids[0].get('price') if bids else None
            ask = asks[0].get('price') if asks else None
            
            if bid and ask:
                # OANDA prices are strings
                # 1 pip = 0.0001 for most, but 0.01 for JPY pairs
                # The pipeline_utils.get_pip_value(instrument) could be used,
                # but to avoid circular imports, we'll calculate it based on the price format
                
                bid_f = float(bid)
                ask_f = float(ask)
                raw_spread = ask_f - bid_f
                
                # Determine pip multiplier based on instrument
                if 'JPY' in instrument or instrument in ['XAU_USD', 'SPX500', 'US30']:
                    # For JPY pairs and indices/gold, pip is usually 2nd decimal place
                    # Except XAU_USD where $0.01 price move = 1 pip? Actually our pipeline says 1 pip = 0.01 for JPY.
                    if 'JPY' in instrument:
                        pip_val = 0.01
                    else:
                        pip_val = 0.01 # simplified
                else:
                    pip_val = 0.0001
                    
                # To be precise, we should just let pipeline_utils handle the multiplier.
                # Let's return raw spread, and let pipeline_utils convert to pips using its get_pip_value() logic
                spreads[instrument] = raw_spread
                
        return spreads
    except Exception as e:
        print(f"Warning: Failed to fetch live spreads: {e}")
        return {}
