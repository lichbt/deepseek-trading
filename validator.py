"""
Validator Script: Backtest and validate trading strategy candidates.
Entry point: python validator.py <json_file>

Input JSON format:
{
    "strategy_id": "mean_rev_eur_v1",
    "code": "def generate_signals(df, params):\n    ...",
    "param_grid": {"lookback": [10, 20, 30]},
    "rationale": "Mean reversion in EUR_USD based on RSI extremes"
}

Output:
- Updates database with validation results
- Prints "PASS" or "FAIL: <reason>"
"""

import os
import sys
import json
import re
import hashlib
import argparse
import contextlib
import inspect
import threading
from datetime import datetime, timedelta
from pathlib import Path
import pandas as pd
import numpy as np
import traceback

from pipeline_utils import (
    compute_gt_score,
    grid_search,
    walk_forward,
    evaluate_on_data,
    compute_strategy_fingerprint,
    check_idea_is_new,
    check_signal_is_new,
    insert_strategy,
    record_validation as _db_record_validation,
    init_db,
    compute_net_strategy_returns,
    gt_score_zero_reason,
    _effective_bars_per_year,
    STOP_MULT_SWEEP,
    validator_hash,
)
from data_fetcher import get_candles_date_range
from supplementary_data import inject_supplementary_data
from risk import compute_max_drawdown, compute_calmar_ratio, compute_ulcer_index

# Remote-validation capture: thread-local event buffer so concurrent requests in
# research_worker.py's ThreadingHTTPServer never cross-contaminate or reset each
# other's capture state. The Mac process replays captured events as sole writer.
_CAPTURE_LOCAL = threading.local()

# Snapshot the loaded validator code hash & DB-record signature at import time.
# A long-lived worker whose on-disk files are overwritten by rsync BEFORE restart
# must keep reporting the hash of the in-memory code it actually executed.
_BOOT_VALIDATOR_HASH = validator_hash()
_RECORD_VALIDATION_SIG = inspect.signature(_db_record_validation)


def _get_capture():
    return getattr(_CAPTURE_LOCAL, 'events', None)


def _set_capture(events):
    _CAPTURE_LOCAL.events = events


class RemotePayloadError(ValueError):
    """Raised when a remote validation payload fails pre-insert integrity checks."""


def record_validation(*args, **kwargs):
    cap = _get_capture()
    if cap is not None:
        cap['validation'].append({'args': list(args), 'kwargs': kwargs})
        return
    return _db_record_validation(*args, **kwargs)


# ---------------------------------------------------------------------------
# Honesty layer: locked holdout + trials accounting + deflated-Sharpe gate.
# Math lives in strategy_honesty.py. Everything here FAILS OPEN — a bug in the
# honesty layer must never block or crash validation.
# ---------------------------------------------------------------------------
LOCKED_HOLDOUT_START = '2025-12-20'   # recent window the validation loop NEVER
                                      # scores; only final_holdout.py reads it,
                                      # once, for the single final winner.
TRIALS_DB = os.path.join(os.path.dirname(__file__), 'trials.db')
DSR_MIN = 0.95
# DSR here is DESCRIPTIVE, not a multiple-testing verdict. It deflates the
# candidate's full-sample SHARPE against the search's expected-max Sharpe — but
# this pipeline SELECTS on GT-score (WF/HO), NOT Sharpe, so the deflation axis is
# mismatched: a GT-score-selected winner is usually NOT the Sharpe-argmax, so its
# DSR runs systematically LOW and a low value does NOT mean "overfit/lucky". Read
# it only as "where this strategy's full-sample Sharpe sits vs the search's best"
# (descriptive). Overfit is already controlled by the LOCKED HOLDOUT.
# Observe-only by DEFAULT. DO NOT set DSR_GATE=1 as-is — it would hard-reject valid
# GT-selected strategies on a mismatched axis; re-aim it at the selection metric
# (deflate GT-score, not Sharpe) before ever gating on it.
DSR_GATE_ENABLED = os.environ.get('DSR_GATE', '0') != '0'


def _failure_tag(final_status):
    """Map a validator final_status string to a strategy_honesty FAILURE_TAGS key
    (fixed vocabulary -> aggregatable). Order = priority; 'too few ... trades'
    must be caught before 'holdout' so it isn't mislabelled ho_decay."""
    s = (final_status or '').lower()
    if 'pass' in s:                                            return None
    if 'drawdown' in s:                                        return 'dd_breach'
    if 'too few' in s or 'sparse' in s or 'unverified' in s or 'entries' in s:
        return 'low_sample'
    if 'decay' in s or 'deflated' in s:                        return 'ho_decay'
    if 'directional' in s or 'shuffle' in s or 'torture' in s: return 'regime_fragile'
    return 'insufficient_folds'


def _honesty_record(strategy_id, strategy_func, best_params, data,
                    instrument, granularity, passed_wf, passed_ho, final_status):
    """Log this trial's per-period (daily) Sharpe to TRIALS_DB so the search's
    variance is known. Returns the candidate's daily return array (for the DSR
    gate) or None. Fail-open."""
    try:
        import strategy_honesty as H
        sig = strategy_func(data, best_params)
        ret = compute_net_strategy_returns(data, sig, instrument, granularity, params=best_params)
        if ret is None or len(ret) < 20:
            return None
        ret = np.asarray(ret, dtype=float)
        sd = ret.std()
        sharpe = float(ret.mean() / sd) if sd > 0 else 0.0
        cap = _get_capture()
        if cap is not None:
            cap['trials'].append({
                'strategy_id': strategy_id, 'sharpe': sharpe,
                'passed_wf': bool(passed_wf), 'passed_ho': bool(passed_ho),
                'failure': _failure_tag(final_status),
                'meta': {'tf': granularity},
            })
        else:
            H.record_trial(TRIALS_DB, strategy_id, sharpe,
                           bool(passed_wf), bool(passed_ho), _failure_tag(final_status),
                           meta={'tf': granularity})
        return ret
    except Exception as e:
        print(f"  [honesty] trial log skipped: {e}", flush=True)
        return None


_RE_REFINE_SUFFIX = re.compile(r'_r\d+$')


def _search_space_prefix(strategy_id: str) -> str:
    """Search space a strategy belongs to, for trial pooling.

    A REFINED CHILD BELONGS TO ITS PARENT'S POOL. Children are named
    "<parent_id>_r1", and stripping that suffix before taking the prefix is what
    makes the deflation see them. Without it a child of a legacy id (no '_auto_'
    segment, so the prefix is the whole id) forms a pool of one, finds no prior
    trials, and the DSR gate silently stops deflating for exactly the population
    that ADDS the multiplicity it is meant to correct for.
    """
    return _RE_REFINE_SUFFIX.sub('', strategy_id).split('_auto_')[0]


def _matching_trial_sharpes(strategy_id, granularity):
    """Trial Sharpes for the SAME instrument AND timeframe. Same instrument = same
    search space (matched on the id prefix, e.g. 'eurusd' in 'eurusd_auto_...');
    same timeframe = same per-period units — a daily Sharpe and an hourly Sharpe
    are not comparable, so pooling them makes the variance (and the luck bar)
    meaningless. Both are required for the deflation to be valid."""
    import sqlite3, json as _json, strategy_honesty as H
    prefix = _search_space_prefix(strategy_id)
    cap = _get_capture()
    readonly = (cap is not None
                or os.getenv('RESEARCH_WORKER_READONLY', '0') == '1')
    rows = []
    if readonly:
        if os.path.exists(TRIALS_DB):
            uri = f"{Path(TRIALS_DB).resolve().as_uri()}?mode=ro"
            try:
                with contextlib.closing(sqlite3.connect(uri, uri=True)) as con:
                    rows = con.execute("SELECT hash, sharpe, meta FROM trials").fetchall()
            except sqlite3.OperationalError:
                rows = []
    else:
        with contextlib.closing(sqlite3.connect(TRIALS_DB)) as con:
            con.execute(H._SCHEMA)
            rows = con.execute("SELECT hash, sharpe, meta FROM trials").fetchall()
    out = []
    for h, s, m in rows:
        if _search_space_prefix(h) != prefix:
            continue
        try:
            tf = (_json.loads(m or '{}') or {}).get('tf')
        except Exception:
            tf = None
        if tf == granularity:
            out.append(s)
    if cap is not None:
        for tr in cap.get('trials') or []:
            if (_search_space_prefix(tr.get('strategy_id') or '') == prefix
                    and (tr.get('meta') or {}).get('tf') == granularity):
                out.append(tr['sharpe'])
    return out


def _dsr_gate(cand_returns, strategy_id, granularity):
    """(promote_ok, dsr): ALWAYS computes the deflated Sharpe vs the same
    (instrument, timeframe) trial pool, so it can be stamped on the result and
    shown in the deploy-review. Only REJECTS (promote_ok=False) when
    DSR_GATE_ENABLED — default is observe-only. Fail-open -> (True, None)."""
    if cand_returns is None:
        return True, None
    try:
        import strategy_honesty as H
        dsr = float(H.deflated_sharpe_ratio(cand_returns, _matching_trial_sharpes(strategy_id, granularity)))
    except Exception as e:
        print(f"  [honesty] DSR skipped: {e}", flush=True)
        return True, None
    promote_ok = (not DSR_GATE_ENABLED) or (dsr >= DSR_MIN)
    return promote_ok, dsr


def _concentration(cand_returns, bars_per_year=252):
    """Observe-only: share of total POSITIVE yearly return from the best ~2 years
    (returns chunked by bars_per_year — the book is all-daily, so a chunk ~= a
    calendar year). High (>~0.6) = the edge is a few good years, i.e. regime/rally
    beta rather than a persistent edge — the blind spot WF/HO/DD all miss. Stamped
    observe-only so the meta-review loop can see it; never gates. Date-free (the
    return array carries no index here). Fail-open -> None."""
    if cand_returns is None:
        return None
    try:
        r = np.asarray(cand_returns, dtype=float)
        if len(r) < 2 * bars_per_year:
            return None
        yr = np.array([np.prod(1.0 + r[i:i + bars_per_year]) - 1.0
                       for i in range(0, len(r), bars_per_year)])
        pos = yr[yr > 0]
        if pos.size == 0 or pos.sum() <= 0:
            return None
        top2 = float(np.sort(pos)[::-1][:2].sum())
        return top2 / float(pos.sum())
    except Exception:
        return None


# Configuration
DEV_START = '2015-01-01'
DEV_END = '2019-12-31'
HOLDOUT_START = '2024-01-01'

# Per-instrument DEV window overrides for instruments whose OANDA history
# doesn't go back to 2015. Crypto launched on OANDA in 2019-2020.
#
# The earlier (2026-05-25) attempt only overrode DEV_START and left DEV_END at
# 2019-12-31, which produced dev_start > DEV_END for ETH/LTC → empty range →
# all 40 ETH/LTC iterations the next day still failed "No valid data". Override
# BOTH dates as a tuple so the window is always sane. Each override gives the
# instrument at least 2 years of dev data (the WF needs ~5 windows × ~10 bars
# minimum). HOLDOUT_START stays 2024-01-01.
#
# Verified empirically: BTC has D candles from 2019-01-01; ETH/LTC from
# 2020-01-02 (so we start at 02 to skip the first incomplete candle).
DEV_OVERRIDES = {
    'BTC_USD': ('2019-01-01', '2020-12-31'),   # 2y dev
    'ETH_USD': ('2020-01-02', '2021-12-31'),   # 2y dev
    'LTC_USD': ('2020-01-02', '2021-12-31'),   # 2y dev
}


def get_dev_window(instrument: str) -> tuple:
    """(dev_start, dev_end) for the instrument. Pushed forward for new
    instruments (crypto) without OANDA history back to 2015. Falls back to the
    global DEV_START / DEV_END for everything else."""
    return DEV_OVERRIDES.get(instrument, (DEV_START, DEV_END))


# Back-compat alias for any external caller still using the older function name.
def get_dev_start(instrument: str) -> str:
    return get_dev_window(instrument)[0]

# Default instrument (can be overridden in strategy JSON)
DEFAULT_INSTRUMENT = 'EUR_USD'

# Allowed timeframes
VALID_TIMEFRAMES = ['M30', 'H1', 'H4', 'D', 'W']
DEFAULT_TIMEFRAME = 'D'

# GT-Score thresholds
MIN_IS_SCORE = 0.3
MIN_WF_SCORE = 0.5            # Raised 0.3->0.5 (2026-06-08): walk-forward is the
                             # out-of-sample quality gate; 0.3-0.5 passes were
                             # consistently marginal/rejected on manual review, so
                             # require clearer OOS edge. IS stays 0.3.
MIN_WINDOW_SCORE = 0.0        # Require no losing windows (breakeven allowed)
MIN_HO_SCORE = 0.10           # Absolute HO floor — prevents near-zero HO on weak WF strategies
HOLDOUT_DECLINE_THRESHOLD = 0.6  # Raised from 0.5 — max 40% relative decay WF→HO
MIN_HO_ENTRIES = 10           # Min DISTINCT holdout trades (entries/flips, not bars in
                              # position). A high HO score from a handful of trades is
                              # noise, not edge — daily breakout/skew strategies kept
                              # passing on 5-7 holdout trades with an inflated HO.

# --- Stress-test thresholds (offline OOS validation) ---
MAX_OOS_DRAWDOWN = 0.30       # Flag strategy if max drawdown exceeds 30%
MIN_CALMAR_RATIO = 0.3         # Flag strategy if Calmar ratio below 0.3 (soft gate)

# --- Hard drawdown gate (2026-06-14) ---
# Reconstruct the strategy's CONTINUOUS full-history equity (dev + WF + holdout,
# fixed dev/IS-chosen params) and HARD-REJECT if peak-to-trough exceeds this. The
# GT-score is risk-adjusted but a strategy can still post a strong WF while
# carrying a crater-deep drawdown that would blow a prop account's static limit
# — exactly the class that kept reaching manual review (BTC 51%, Brent 36.5%,
# palladium 38%). Measured on ONE continuous series so a drawdown straddling the
# WF/holdout boundary is caught (a holdout-only window resets the peak and hides
# it). Calibrated against the live book: 0.30 clears every kept sleeve (worst
# now silver ~21%) while rejecting the 36%+ beta candidates.
MAX_DRAWDOWN_HARD = 0.30

# DD-aware grid search (2026-10-09). The search used to pick the combo with the
# best in-sample score and then hand it to a drawdown gate it had never been
# asked to satisfy — 445 of the 1,050 honest-era candidates that cleared the
# walk-forward gate died exactly there (42% of every survivor). This passes the
# gate's own 0.30 into grid_search, which then prefers the best-scoring combo
# that is compliant ON THE DEV WINDOW and falls back to the plain argmax when
# none is. No margin is invented: 0.30 is the gate's number, and a combo whose
# dev drawdown already breaks it cannot satisfy a longer spliced series.
# DD_AWARE_SELECT=0 reverts to the old argmax without a code change; the dev
# window is a PROXY for the gate's dev+WF+holdout series, so the replay script
# (<repo>/.scratch/dd_replay.py) must confirm the proxy before this is trusted.
_DD_SELECT_CAP = None if os.getenv('DD_AWARE_SELECT', '1') == '0' else MAX_DRAWDOWN_HARD

# --- Option B trade-aware WF gate ---
MIN_WINDOWS_WITH_EDGE = 3  # at least 3 windows must have GT > 0 to allow breakeven

# Timeframes to try for multi-timeframe validation
TIMEFRAMES = ['D', 'W', 'H4']


def load_strategy_candidate(json_path: str) -> dict:
    """Load and validate strategy JSON file."""
    with open(json_path, 'r') as f:
        candidate = json.load(f)

    required_keys = ['strategy_id', 'code', 'param_grid', 'rationale']
    for key in required_keys:
        if key not in candidate:
            raise ValueError(f'Missing required key: {key}')

    candidate['instrument'] = candidate.get('instrument', DEFAULT_INSTRUMENT)
    candidate['archetype'] = candidate.get('archetype', 'standard')  # default to standard

    # Validate and set timeframe
    tf = candidate.get('timeframe', DEFAULT_TIMEFRAME)
    if tf is None:
        tf = DEFAULT_TIMEFRAME
    if isinstance(tf, list):
        raise ValueError('timeframe must be a single value, not a list')
    if tf not in VALID_TIMEFRAMES:
        print(f"  Warning: invalid timeframe '{tf}', defaulting to '{DEFAULT_TIMEFRAME}'")
        tf = DEFAULT_TIMEFRAME
    candidate['timeframe'] = tf

    # Validate archetype
    # Must match the archetypes supplementary_data actually injects and
    # _infer_archetype can produce (macro/calendar/session/news/pair/spread/standard).
    # Missing 'calendar'/'spread' silently rewrote the candidate to 'standard',
    # so the injected columns vanished and every grid combo KeyError'd -> IS=-inf.
    allowed_archetypes = ['standard', 'news', 'session', 'pair', 'macro',
                          'calendar', 'spread']
    if candidate['archetype'] not in allowed_archetypes:
        print(f"  Warning: invalid archetype '{candidate['archetype']}', defaulting to 'standard'")
        candidate['archetype'] = 'standard'

    return candidate


def create_strategy_function(code_str: str):
    """
    Dynamically load strategy function from code string.
    
    Expects code to define: generate_signals(df, params) -> pd.Series
    """
    namespace = {}
    exec(code_str, namespace)
    
    if 'generate_signals' not in namespace:
        raise ValueError('Code must define generate_signals(df, params) function')
    
    return namespace['generate_signals']


# ---------------------------------------------------------------------------
# Behavioural dedup: hash the SIGNAL VECTOR, not the code text.
# `compute_strategy_fingerprint` (pipeline_utils) hashes source text + params, so
# two logically identical strategies whose source differs (`tdom_left <= 1` vs
# `== 1`, a rename, a reformat, a different default) both count as new. Measured
# 2026-09-16: gbpjpy_auto_20260709_073651_i20 and gbpjpy_auto_20260719_131055_i10
# have different fingerprints, both PASSED, and emit byte-identical signals.
# ---------------------------------------------------------------------------
_PROBE_DF = None

def _probe_frame():
    """Deterministic ~400-bar frame carrying every column the archetypes may read.

    ponytail: same construction as scripts/codegen_bakeoff.real_frame, which was
    written for the same reason (a missing column made legitimate code raise a
    KeyError that read like a model failure). Cached and copied — it MUST be
    byte-identical across calls or the fingerprint is not comparable.
    """
    global _PROBE_DF
    if _PROBE_DF is None:
        n = 400
        idx = pd.date_range('2024-01-01', periods=n, freq='D')
        rng = np.random.default_rng(7)
        close = 100 + np.cumsum(rng.normal(0, 1, n))
        df = pd.DataFrame({
            'date': idx,
            'open': close + rng.normal(0, .2, n),
            'high': close + np.abs(rng.normal(0, .6, n)),
            'low': close - np.abs(rng.normal(0, .6, n)),
            'close': close,
            'volume': rng.integers(1000, 10000, n).astype(float),
        })
        # Macro/pair columns the generator may name. Values are irrelevant; only
        # that the code RUNS to a signal vector.
        for col in ('fed_rate', 'us10y', 'us_real_yield', 'us_cpi', 'dxy',
                    'close_leg2', 'spread', 'real_yield', 'policy_rate'):
            df[col] = 1 + np.cumsum(rng.normal(0, .05, n))
        # Calendar/event/session columns the pipeline injects.
        df['dow'] = idx.dayofweek
        df['cal_month'] = idx.month
        df['tdom'] = idx.day
        df['tdom_left'] = (idx + pd.offsets.MonthEnd(0)).day - idx.day + 1
        df['turn_of_month'] = ((idx.day <= 3) | (df['tdom_left'] <= 1)).astype(int)
        df['event_window'] = 0
        df['days_to_event'] = rng.integers(0, 60, n)
        df['days_since_event'] = rng.integers(0, 60, n)
        df['session'] = 'London'
        _PROBE_DF = df
    return _PROBE_DF.copy()


@contextlib.contextmanager
def _probe_deadline(seconds=2.0):
    """Bound one probe execution.

    A stored/generated strategy may contain a loop that never terminates on the
    probe frame (the real data has bounds the synthetic frame does not). Without
    this, adding a second execution per candidate turns a pathological strategy
    into a hung research loop, not a rejected candidate. Best-effort: on a
    non-main thread SIGALRM is unavailable, so the guard is skipped rather than
    raising.
    """
    import signal as _sig
    class _Timeout(Exception):
        pass

    def _boom(signum, frame):
        raise _Timeout('probe frame execution timed out')

    try:
        old = _sig.signal(_sig.SIGALRM, _boom)
        _sig.setitimer(_sig.ITIMER_REAL, seconds)
    except (ValueError, AttributeError, OSError):
        yield
        return
    try:
        yield
    finally:
        _sig.setitimer(_sig.ITIMER_REAL, 0)
        _sig.signal(_sig.SIGALRM, old)


def compute_signal_fingerprint(code, param_grid, timeframe='D', archetype='standard'):
    """sha256 of the signal vector `code` emits on the fixed probe frame, or None.

    None means "cannot prove duplicate" (missing archetype columns, runtime
    error, timeout, param_grid empty) — callers MUST fail open. timeframe is
    folded in so identical daily-period vectors at M30 and D do not collide.
    Instrument is NOT folded in: the caller scopes the lookup by instrument.
    """
    if not code:
        return None
    try:
        fn = create_strategy_function(code)
        params = {k: (v[0] if isinstance(v, (list, tuple)) and v else v)
                  for k, v in (param_grid or {}).items()}
        df = _probe_frame()
        if archetype and archetype != 'standard':
            try:
                df = inject_supplementary_data(df, archetype, 'PROBE')
            except Exception:
                pass
        with _probe_deadline():
            sig = fn(df, params)
        if isinstance(sig, tuple):
            sig = sig[0]
        arr = np.asarray(pd.Series(np.asarray(sig)).fillna(0.0), dtype=float)
        if len(arr) != len(df):
            return None
        payload = (timeframe or 'D').encode() + np.sign(arr).astype(np.int8).tobytes()
        return hashlib.sha256(payload).hexdigest()
    except Exception:
        return None


def reconstructed_max_drawdown(strategy_func, best_params, full_data, holdout_data,
                               instrument, granularity) -> float:
    """Continuous full-history peak-to-trough drawdown (fraction >= 0) of the
    strategy at its dev/IS-chosen params: dev+WF (full_data) spliced with the holdout
    into ONE equity series, so a drawdown crossing the WF/holdout boundary is
    measured rather than hidden by a peak reset. Returns 0.0 when it can't be
    computed (too little data / any error) so the DD gate FAILS OPEN — a
    reconstruction glitch must never reject a strategy."""
    try:
        if holdout_data is not None and len(holdout_data):
            oos = pd.concat([full_data, holdout_data], ignore_index=True)
            if 'date' in oos.columns:
                oos = oos.drop_duplicates(subset='date').reset_index(drop=True)
        else:
            oos = full_data
        sig = strategy_func(oos, best_params)
        ret = compute_net_strategy_returns(oos, sig, instrument, granularity, params=best_params)
        if ret is None or len(ret) < 20:
            return 0.0
        return float(compute_max_drawdown(ret))
    except Exception as e:
        print(f"  [DD gate] reconstruction failed ({e}) — failing open", flush=True)
        return 0.0


# ── Look-ahead (truncation) gate ───────────────────────────────────────────
# A causal signal at bar t depends ONLY on data <= t, so recomputing it on the
# frame truncated at t (data.iloc[:t+1]) must give the SAME value the full-series
# run gave at t. Any material flip rate means the code peeked at FUTURE bars —
# retroactive stop/exit editing (`pos[entry:exit+1]=0` from a future exit),
# scan-and-fill, or shift(-k). None of the IS/WF/HO/torture gates simulate
# bar-by-bar causality, so a leaked strategy scores absurdly high (3+) and passes.
# Empirically clean strategies flip 0%, real leaks flip 12-46% (soybnusd i31 12.5%,
# 2026-07-08 tail-sample calibration; SUPERSEDED 2026-10-06 - see the note under
LOOKAHEAD_MAX_FLIP_RATE = 0.02  # fraction sampled bars flipping look-ahead -> FAIL
# 5% was calibrated on TAIL sampling; a leak confined to one entry bar of a grid
# dilutes to ~3-8% on stride samples, so 5% let
# spx500usd_auto_20261005_185443_i30 (same-day future close) through. Sweep of
# 82 passed/paper sleeves: 78 measured exactly 0.0, 4 flagged at 2.9-7.5%.
LOOKAHEAD_SAMPLE = 240  # bars recompute, even stride across the frame
LOOKAHEAD_MIN_HISTORY = 100      # need this much prior history for a meaningful truncated run
LOOKAHEAD_MIN_CHECKED = 30       # too few successful recomputes → skip the gate (don't fail)


def truncation_lookahead_flip_rate(strategy_func, data, best_params,
                                   sample: int = LOOKAHEAD_SAMPLE):
    """Fraction of the last `sample` bars whose signal CHANGES when the strategy is
    recomputed on data truncated at that bar vs the full series. Causal code = 0.0;
    any positive rate means the signal at t used data AFTER t (look-ahead).

    Returns (flip_rate, n_checked). flip_rate is None when the test isn't
    meaningful (too little data / too few successful recomputes) — the caller then
    SKIPS the gate rather than failing (fail-soft: never reject on a harness hiccup).
    """
    try:
        full = strategy_func(data, best_params)
        if isinstance(full, tuple):
            full = full[0]
        full = pd.Series(full).reset_index(drop=True).fillna(0)
    except Exception:
        return None, 0
    n = len(data)
    if n < LOOKAHEAD_MIN_HISTORY + 20 or len(full) != n:
        return None, 0
    # EVEN STRIDE across the whole frame, not the tail. A leak can be era-local:
    # spx500usd_auto_20261005_185443_i30 read its entry day's future close at the
    # 09:00 bar and flipped 0% on the dev-window tail but 5-12% on stride samples.
    start = LOOKAHEAD_MIN_HISTORY
    stop = n - 1
    if stop <= start:
        return None, 0
    positions = np.unique(np.linspace(start, stop,
                                      min(sample, stop - start + 1)).astype(int))
    flips = checked = 0
    for t in positions:
        try:
            s = strategy_func(data.iloc[:t + 1], best_params)
            if isinstance(s, tuple):
                s = s[0]
            s = pd.Series(s).reset_index(drop=True).fillna(0)
            if len(s) != t + 1:
                continue
            checked += 1
            if float(s.iloc[-1]) != float(full.iloc[t]):
                flips += 1
        except Exception:
            continue
    if checked < LOOKAHEAD_MIN_CHECKED:
        return None, checked
    return flips / checked, checked


def validate_on_timeframe(dev_data, full_data, holdout_data, strategy_func, param_grid,
                        instrument, granularity, strategy_id) -> dict:
    """
    Run full validation pipeline on a single timeframe.
    Returns dict with scores and pass/fail status.
    """
    # Co-optimize the live ATR stop with the strategy params: auto-inject a
    # coarse stop_mult sweep into the SEARCH grid so grid_search/walk_forward
    # pick the stop alongside the entry/exit params. The fingerprint was already
    # computed from the ORIGINAL param_grid (caller), so dedup is unaffected —
    # this augmented grid is search-only.
    search_grid = dict(param_grid)
    if 'stop_mult' not in search_grid:
        search_grid['stop_mult'] = list(STOP_MULT_SWEEP)

    # Step 5: Grid search on dev data (in-sample)
    try:
        best_params, is_score = grid_search(
            dev_data,
            strategy_func,
            search_grid,
            instrument=instrument,
            granularity=granularity,
            apply_costs=True,
            dd_cap=_DD_SELECT_CAP,
        )
    except TimeoutError:
        return {
            'granularity': granularity,
            'passed': False,
            'best_params': {},
            'is_score': 0.0,
            'wf_score': None,
            'min_wf_score': None,
            'ho_score': None,
            'reason': 'Strategy timed out during grid search (infinite loop in code)'
        }

    # Check for non-finite IS score
    if not isinstance(is_score, (int, float)) or not np.isfinite(is_score):
        return {
            'granularity': granularity,
            'passed': False,
            'best_params': best_params,
            'is_score': is_score,
            'wf_score': None,
            'min_wf_score': None,
            'ho_score': None,
            'reason': f'IS score non-finite: {is_score}'
        }

    if is_score < MIN_IS_SCORE:
        # An IS of exactly 0.0000 is a SENTINEL, not a measurement (2026-08-03).
        # compute_gt_score returns a hard 0.0 on three guard paths AND clamps any
        # negative score to zero, so "never traded", "fewer than 20 active bars"
        # and "lost money over 3,000 trades" were all recorded identically. That
        # bucket is 40% of all validations and reading it as dead strategies
        # produced a wrong analysis; a sample of 40 turned out to be 93%
        # negative-clamped. Recording the cause makes the largest failure bucket
        # queryable instead of guesswork. Diagnostic only — it never changes the
        # verdict, and any failure to reconstruct is swallowed so a diagnostic
        # can never fail a validation.
        _why = ''
        if is_score == 0.0:
            try:
                _sig = strategy_func(dev_data, best_params)
                _ret = compute_net_strategy_returns(
                    dev_data, _sig, instrument, granularity, params=best_params)
                _dev_bpy = _effective_bars_per_year(granularity, dev_data)
                _r = gt_score_zero_reason(_ret, granularity=granularity, bars_per_year=_dev_bpy)
                if _r:
                    _why = f' [{_r}]'
            except Exception as _e:
                _why = f' [diagnosis failed: {type(_e).__name__}]'
        return {
            'granularity': granularity,
            'passed': False,
            'best_params': best_params,
            'is_score': is_score,
            'wf_score': None,
            'min_wf_score': None,
            'ho_score': None,
            'reason': f'IS {is_score:.4f} < {MIN_IS_SCORE}{_why}'
        }

    # Step 6: Walk-forward validation (let walk_forward auto-size windows)
    try:
        wf_result = walk_forward(
            full_data,
            strategy_func,
            search_grid,
            n_windows=5,
            instrument=instrument,
            granularity=granularity,
            apply_costs=True,
            min_windows_with_edge=MIN_WINDOWS_WITH_EDGE,
        )
    except TimeoutError:
        return {
            'granularity': granularity,
            'passed': False,
            'best_params': best_params,
            'is_score': is_score,
            'wf_score': None,
            'min_wf_score': None,
            'ho_score': None,
            'reason': 'Strategy timed out during walk-forward (infinite loop in code)'
        }

    wf_score = wf_result['combined_gt_score']
    min_wf_score = wf_result['min_window_score']
    num_valid_windows = wf_result['num_valid_windows']
    total_windows = wf_result['total_windows']

    # Zero-reason diagnostic, mirroring the IS branch above (2026-08-03). A
    # combined WF score of exactly 0.0000 is a SENTINEL, not a measurement:
    # compute_gt_score floors any negative score to zero AND returns a hard zero
    # on its too-short / fewer-than-20-active-bars guards. Without this suffix
    # the largest failure bucket in the pipeline is unclassifiable — 7,302 rows
    # sat at refine_codes.NEEDS_RERUN on 2026-10-09 because "WF 0.0000 < 0.5"
    # cannot distinguish "traded and lost" from "never traded". Diagnostic only:
    # it never changes a verdict, and every failure path is swallowed so it can
    # never fail a validation.
    _wf_why = ''
    if wf_score == 0.0:
        try:
            _wf_bpy = _effective_bars_per_year(granularity, full_data)
            _r = gt_score_zero_reason(
                wf_result.get('all_oos_returns'),
                granularity=granularity,
                bars_per_year=_wf_bpy,
            )
            if _r:
                _wf_why = f' [{_r}]'
        except Exception:
            _wf_why = ''

    if wf_score < MIN_WF_SCORE:
        return {
            'granularity': granularity,
            'passed': False,
            'best_params': best_params,
            'is_score': is_score,
            'wf_score': wf_score,
            'min_wf_score': min_wf_score,
            'ho_score': None,
            'reason': f'WF {wf_score:.4f} < {MIN_WF_SCORE}{_wf_why}',
            'wf_result': wf_result
        }

    # LOOK-AHEAD gate (placed AFTER the WF gate so the expensive truncation runs
    # only on the few WF-passers, not every IS-passer — no coverage loss since a
    # leak inflates WF too, so it still reaches here before HO/torture/deploy).
    # A causal signal recomputed on data truncated at t must equal the full-series
    # signal at t; a >LOOKAHEAD_MAX_FLIP_RATE flip rate means the code peeks at future bars (retroactive
    # exit editing, scan-and-fill, shift(-k)). 20/23 live sleeves flip 0%; real
    # leaks flip 14-91%, so the 5% line is a clean separator. Fail-soft: a None
    # flip_rate (harness couldn't test) does NOT fail the strategy.
    # full_data, not dev_data: the leak can live outside the dev window
    flip_rate, n_checked = truncation_lookahead_flip_rate(strategy_func, full_data, best_params)
    if flip_rate is not None and flip_rate > LOOKAHEAD_MAX_FLIP_RATE:
        print(f"  [Look-ahead gate] {flip_rate:.0%} of {n_checked} bars flip under "
              f"truncation (> {LOOKAHEAD_MAX_FLIP_RATE:.0%}) — signal peeks at future bars",
              flush=True)
        return {
            'granularity': granularity,
            'passed': False,
            'best_params': best_params,
            'is_score': is_score,
            'wf_score': wf_score,
            'min_wf_score': min_wf_score,
            'ho_score': None,
            'reason': (f'Look-ahead: {flip_rate:.0%} of {n_checked} bars flip signal '
                       f'under truncation (> {LOOKAHEAD_MAX_FLIP_RATE:.0%})'),
            'wf_result': wf_result
        }

    # Check if we have enough valid windows (at least 3 with trades)
    if not wf_result['has_sufficient_windows']:
        total_trades = sum(wf_result.get('per_window_trade_counts', []))
        return {
            'granularity': granularity,
            'passed': False,
            'best_params': best_params,
            'is_score': is_score,
            'wf_score': wf_score,
            'min_wf_score': min_wf_score,
            'ho_score': None,
            'reason': (
                f'Sparse trades: {num_valid_windows}/{total_windows} windows had trades '
                f'(need >= 3), total OOS trades={total_trades}'
            ),
            'wf_result': wf_result
        }

    # Multi-regime gate: the combined WF score can clear MIN_WF_SCORE on the
    # strength of a single exceptional window (e.g. one historical crash) while
    # every other window scores 0. Require the edge to show up in at least
    # MIN_WINDOWS_WITH_EDGE separate windows so we reject single-event flukes.
    windows_with_edge = wf_result.get('windows_with_edge', 0)
    if windows_with_edge < MIN_WINDOWS_WITH_EDGE:
        per_window = wf_result.get('per_window_gt_scores', [])
        return {
            'granularity': granularity,
            'passed': False,
            'best_params': best_params,
            'is_score': is_score,
            'wf_score': wf_score,
            'min_wf_score': min_wf_score,
            'ho_score': None,
            'reason': (
                f'Single-regime edge: only {windows_with_edge}/{num_valid_windows} '
                f'windows profitable (need >= {MIN_WINDOWS_WITH_EDGE}); '
                f'per-window={[round(s, 3) for s in per_window]}'
            ),
            'wf_result': wf_result
        }

    # Step 6b: Hard drawdown gate — reject crater-deep DD that a strong WF can
    # still hide (see MAX_DRAWDOWN_HARD). Measured on the continuous full-history
    # equity so boundary-crossing drawdowns are caught; fails open on any error.
    recon_dd = reconstructed_max_drawdown(
        strategy_func, best_params, full_data, holdout_data, instrument, granularity
    )
    if recon_dd > MAX_DRAWDOWN_HARD:
        return {
            'granularity': granularity,
            'passed': False,
            'best_params': best_params,
            'is_score': is_score,
            'wf_score': wf_score,
            'min_wf_score': min_wf_score,
            'ho_score': None,
            'reason': (f'Max drawdown {recon_dd:.1%} > {MAX_DRAWDOWN_HARD:.0%} '
                       f'(full reconstructed equity) — prop-disqualifying'),
            'wf_result': wf_result,
        }

    # Step 7: Hold-out validation
    stress_note = ''
    if holdout_data is not None and len(holdout_data) >= 20:
        ho_signals = strategy_func(holdout_data, best_params)
        ho_trade_count = (ho_signals != 0).sum()

        # Distinct trade entries (transitions into / flips of a position), NOT bars
        # in position. ho_trade_count above counts bars, so a strategy with a few
        # entries held over many bars looks like it has hundreds of "trades". The
        # statistical reliability of the holdout result depends on the number of
        # independent trades, so count entries explicitly.
        _ho_sig = pd.Series(np.asarray(ho_signals)).fillna(0)
        ho_entries = int(((_ho_sig != 0) & (_ho_sig != _ho_sig.shift(1).fillna(0))).sum())

        # Zero holdout trades = strategy is unverified out-of-sample. The HO
        # decay check below is `if ho_trade_count > 0 ...`, so a zero-trade
        # strategy used to skip the check entirely and auto-pass with HO=0.
        # A strategy that never fires in 2+ years of recent data must NOT pass.
        if ho_trade_count == 0:
            return {
                'granularity': granularity,
                'passed': False,
                'best_params': best_params,
                'is_score': is_score,
                'wf_score': wf_score,
                'min_wf_score': min_wf_score,
                'ho_score': 0.0,
                'ho_trade_count': 0,
                'reason': (
                    f'No holdout trades — strategy unverified out-of-sample '
                    f'({len(holdout_data)} holdout bars, 0 signals)'
                ),
                'wf_result': wf_result
            }

        # Score the holdout BEFORE the entry-count gate. This gate used to return
        # a hardcoded 'ho_score': 0.0 without ever calling evaluate_on_data, so
        # every rejected row recorded a placeholder that READS like a measurement
        # — 241 holdout_failed rows all carrying exactly 0.0, one distinct value,
        # while is_gt_score had 239. That made "decayed to nothing" and "never
        # scored" indistinguishable, and post-hoc analysis of holdout failures
        # impossible. Scoring here changes no decision: the gate below still
        # rejects on entry count. It only makes the record honest.
        ho_score = evaluate_on_data(
            holdout_data,
            strategy_func,
            best_params,
            instrument=instrument,
            granularity=granularity,
            apply_costs=True,
        )

        # Too few DISTINCT holdout trades = the holdout score is not statistically
        # reliable (a high HO from a handful of trades is noise, not edge). Reject
        # rather than let it pass on an inflated small-sample holdout.
        if ho_entries < MIN_HO_ENTRIES:
            return {
                'granularity': granularity,
                'passed': False,
                'best_params': best_params,
                'is_score': is_score,
                'wf_score': wf_score,
                'min_wf_score': min_wf_score,
                'ho_score': float(ho_score),
                'ho_trade_count': int(ho_trade_count),
                'ho_entries': ho_entries,
                'reason': (
                    f'Too few holdout trades ({ho_entries} distinct entries '
                    f'< {MIN_HO_ENTRIES}) — holdout result not statistically reliable'
                ),
                'wf_result': wf_result
            }

        ho_returns = compute_net_strategy_returns(holdout_data, ho_signals, instrument, granularity, params=best_params)
        # Raw annualised holdout return. ho_score (a GT-Score) is floored at 0,
        # so a strategy that lost 0.5% and one that lost 40% both record HO=0.
        # The raw return preserves the magnitude so HO failures are analyzable.
        _bpy = _effective_bars_per_year(granularity, holdout_data)
        ho_ann_return = float(ho_returns.mean() * _bpy) if len(ho_returns) else 0.0
        if len(ho_returns) >= 10:
            max_dd = compute_max_drawdown(ho_returns)
            calmar = compute_calmar_ratio(ho_returns, periods_per_year=_bpy)
            ulcer = compute_ulcer_index(ho_returns)
            if max_dd > MAX_OOS_DRAWDOWN or calmar < MIN_CALMAR_RATIO:
                stress_note = f' | Stress: DD={max_dd:.2%}, Calmar={calmar:.2f}, Ulcer={ulcer:.2f}'

        # Calculate acceptable HO threshold
        # HO must clear both an absolute floor and a relative decay limit
        if ho_trade_count < 10:
            min_acceptable_ho = max(MIN_HO_SCORE, wf_score * 0.5)
            ho_note = f"(low trades: {ho_trade_count})"
        else:
            min_acceptable_ho = max(MIN_HO_SCORE, wf_score * HOLDOUT_DECLINE_THRESHOLD)
            ho_note = ""

        # Zero-reason diagnostic (2026-10-09), same rationale as the IS/WF
        # branches: ho_score is floored at 0, so "the edge decayed to nothing"
        # and "the strategy never traded in the holdout" store identically.
        # Diagnostic only, swallowed on error, never changes the verdict.
        _ho_why = ''
        if ho_score == 0.0:
            try:
                _r = gt_score_zero_reason(ho_returns, granularity=granularity, bars_per_year=_bpy)
                if _r:
                    _ho_why = f' [{_r}]'
            except Exception:
                _ho_why = ''

        if ho_trade_count > 0 and ho_score < min_acceptable_ho:
            return {
                'granularity': granularity,
                'passed': False,
                'best_params': best_params,
                'is_score': is_score,
                'wf_score': wf_score,
                'min_wf_score': min_wf_score,
                'ho_score': ho_score,
                'ho_trade_count': ho_trade_count,
                'reason': (f'HO decay {ho_score:.4f} < {min_acceptable_ho:.4f} '
                           f'(raw_ann={ho_ann_return:+.1%}) {ho_note}{stress_note}{_ho_why}'),
                'wf_result': wf_result
            }
    else:
        ho_score = None

    return {
        'granularity': granularity,
        'passed': True,
        'best_params': best_params,
        'is_score': is_score,
        'wf_score': wf_score,
        'min_wf_score': min_wf_score,
        'ho_score': ho_score,
        'reason': f'PASS{stress_note}',
        'wf_result': wf_result
    }


# ---------------------------------------------------------------------------
# Torture Tests — post-PASS robustness battery
# ---------------------------------------------------------------------------


_PEER_INSTRUMENT = {
    'EUR_USD': 'GBP_USD', 'GBP_USD': 'EUR_USD',
    'USD_JPY': 'EUR_JPY', 'EUR_JPY': 'USD_JPY',
    'XAU_USD': 'XAG_USD',
    'WTICO_USD': 'BCO_USD', 'BCO_USD': 'WTICO_USD',
    'AUD_USD': 'NZD_USD', 'NZD_USD': 'AUD_USD',
}

# Same-quote siblings for PAIR transfer tests. When the peer IS leg2, the test
# must hold leg1 (the traded instrument) fixed and swap LEG2, not swap legs:
# EUR_USD/GBP_USD (legs swapped) scores 0.000, but GBP_USD/{AUD_USD,NZD_USD}
# scores 0.075/0.114 against the 0.03 bar (gbpusd_auto_20261006_105308_i6,
# 2026-10-06) — the edge is GBP-specific, not EUR-specific, and a leg swap
# would have kept the flag for the wrong reason.
_SAME_QUOTE_LEG2 = {
    'USD': ('EUR_USD', 'GBP_USD', 'AUD_USD', 'NZD_USD'),
    'JPY': ('USD_JPY', 'EUR_JPY', 'GBP_JPY'),
}


def run_torture_tests(
    strategy_func,
    best_params: dict,
    dev_data: pd.DataFrame,
    wf_result: dict,
    instrument: str,
    granularity: str,
    n_shuffle: int = 200,
    param_grid: dict = None,
    archetype: str = 'standard',
    instrument2: str = None,
    skips: list = None,
) -> list:
    """
    Run post-PASS robustness checks on a strategy that passed all validation gates.

    Returns a list of flag strings (empty = robust). Never raises — any internal
    error causes that test to be skipped (not counted as a flag).

    `skips` (optional, mutated in place) collects "<test>: <reason>" strings for
    tests that could not RUN. An empty flag list means "nothing failed", which is
    NOT the same as "everything was checked" — read the two together.

    Tests:
      1. signal_shuffle   — real GT-Score must beat 90th-pct of 200 random permutations
      2. instrument_transfer — same logic on peer instrument must score >= 0.03
      3. param_instability   — WF-window best_params must not jump wildly (CoV <= 1.0)
      4. directional_bias    — long fraction > 60%, OR structurally one-sided
                               (only longs or only shorts) — both flag beta, not edge
    """
    import signal as _signal

    flags = []

    # Adaptive shuffle count: cap at 100 for large intraday datasets to bound runtime
    n_shuf = 100 if len(dev_data) > 2000 else n_shuffle

    # ── Test 4: Directional Bias ──────────────────────────────────────────────
    # A strategy is a directional BETA bet (not an edge) when it sits in the
    # market in ONE direction MOST of the time — it's just holding the asset.
    #   (a) long >60% of bars — always-long beta.
    #   (b) one-directional AND in-market >60% of bars — catches always-SHORT
    #       beta too (which (a) misses, since it only looks at long_frac).
    # Crucially, a SELECTIVE one-sided strategy is NOT beta and is allowed: if
    # it's flat most bars and only takes (say) longs during a specific regime,
    # that's timing an edge, not riding drift. Example: a macro DXY-weakness
    # NZD/USD long that is flat ~65% of the time over hundreds of distinct
    # entries — one-directional by thesis, but clearly selective. Earlier the
    # one_sided check fired on "never shorts" regardless of selectivity and
    # hard-rejected exactly these legitimate regime-conditioned macro edges.
    try:
        bias_sigs   = strategy_func(dev_data, best_params)
        long_frac   = float((bias_sigs > 0).mean())
        active_frac = float((bias_sigs != 0).mean())
        has_long    = bool((bias_sigs > 0).any())
        has_short   = bool((bias_sigs < 0).any())
        n_trades    = int((bias_sigs != 0).sum())
        long_bars   = int((bias_sigs > 0).sum())
        short_bars  = int((bias_sigs < 0).sum())
        # Minor-side share of ACTIVE bars: 0.0 = no short branch at all, 0.5 =
        # perfectly balanced. Used by the calendar contract below.
        minor_share = (min(long_bars, short_bars) / n_trades) if n_trades else 0.0

        biased = long_frac > 0.60
        # One-sided is only a beta-bet when the strategy is ALSO in the market
        # most of the time (active_frac > 0.60). A one-directional strategy that
        # trades selectively (low active_frac) is timing a regime, not holding
        # beta, and is allowed. n_trades >= 20 ensures the one-sidedness is
        # structural, not a quiet sample.
        one_sided = (n_trades >= 20) and (has_long != has_short) and (active_frac > 0.60)

        # CALENDAR CATEGORY CONTRACT: categories/calendar.md designs a TWO-SIDED
        # edge ("Aim for balanced long/short occurrence") — the family exists to
        # diversify a book of directional beta. The general one_sided rule above
        # deliberately exempts SELECTIVE one-siders (active_frac <= 0.60), which
        # is right for price-only families but is the exact loophole calendar
        # walked through: eurjpy_auto_20260720_010555_i8 (long-only, ~8% active)
        # and cn50usd_auto_20260911_182031_i10 (short branch is DEAD — long and
        # short are both true in the overlap and np.where takes LONG) each
        # PASSED with zero short bars, and de30eur_auto_20260708_210548_i20 /
        # gbpjpy_auto_20260709_073651_i20 / _i10 took the short only 13.6% of the
        # time. For archetype='calendar' two-sidedness is a design requirement,
        # not a beta heuristic, so it binds regardless of selectivity: require a
        # MINOR-side floor, not merely "a short branch exists".
        #   ponytail: 0.20 is the ceiling — chosen against the measured population
        # (bad: 0.00-0.14; good: hk33 0.32, jp225 0.33). Re-measure when a
        # calendar sleeve is rejected near the boundary; raise if it proves to be
        # a legitimate one-sided flow, lower if drift-in sweeps creep through.
        cal_one_sided = (archetype == 'calendar') and (n_trades >= 20) \
            and (minor_share < 0.20)

        if biased:
            flags.append(f'directional_bias(long={long_frac:.0%})')
        if one_sided and not biased:
            side = 'long' if has_long else 'short'
            flags.append(f'directional_bias(one_sided_{side}={active_frac:.0%})')
        if cal_one_sided and not biased and not one_sided:
            flags.append(f'directional_bias(calendar_minor_side={minor_share:.0%} '
                         f'long={long_bars} short={short_bars})')
        verdict = 'FRAGILE' if (biased or one_sided or cal_one_sided) else 'OK'
        print(
            f"  [Torture] Directional bias: long={long_frac:.0%} "
            f"active={active_frac:.0%} one_sided={one_sided} "
            f"minor_share={minor_share:.0%} cal_one_sided={cal_one_sided} "
            f"({n_trades} trades) → {verdict}",
            flush=True,
        )
    except Exception as e:
        print(f"  [Torture] Directional bias test skipped: {e}", flush=True)

    # ── Test 1: Signal Shuffle ────────────────────────────────────────────────
    try:
        _dev_bpy = _effective_bars_per_year(granularity, dev_data)
        real_sigs = strategy_func(dev_data, best_params)
        real_returns = compute_net_strategy_returns(dev_data, real_sigs, instrument, granularity, params=best_params)
        real_score = compute_gt_score(real_returns, granularity=granularity, bars_per_year=_dev_bpy)

        shuffled_scores = []
        sig_vals = real_sigs.values.copy()
        for _ in range(n_shuf):
            shuffled = np.random.permutation(sig_vals)
            s = pd.Series(shuffled, index=real_sigs.index)
            r = compute_net_strategy_returns(dev_data, s, instrument, granularity, params=best_params)
            shuffled_scores.append(compute_gt_score(r, granularity=granularity, bars_per_year=_dev_bpy))

        pct90 = float(np.percentile(shuffled_scores, 90))
        fragile = real_score <= pct90
        if fragile:
            flags.append('signal_shuffle')
        print(
            f"  [Torture] Shuffle ({n_shuf}x): real={real_score:.4f} vs "
            f"90th-pct={pct90:.4f} → {'FRAGILE' if fragile else 'OK'}",
            flush=True,
        )
    except Exception as e:
        print(f"  [Torture] Shuffle test skipped: {e}", flush=True)

    # ── Test 2: Instrument Transfer ───────────────────────────────────────────
    # An ARCHETYPE sleeve reads columns raw candles do not carry. This test used to
    # fetch the peer WITHOUT injecting them, so the strategy died on its own column
    # (KeyError 'au10y') and the blanket `except` swallowed it and appended NO flag —
    # an UNTESTED sleeve was byte-identical to a robust one, and portfolio.py's 50%
    # fragility haircut therefore only ever landed on `standard` sleeves. Measured
    # 2026-08-26 on the live book: of 9 sleeves with a peer, 2 truly passed, 2 truly
    # failed and 5 were silently skipped. Inject first, and when the peer genuinely
    # cannot supply a column, say UNTESTED out loud instead of nothing.
    # Probes are (leg1, leg2) pairs. Normal case: transfer onto the peer
    # instrument, keeping the candidate's leg2. Pair case where the peer IS
    # leg2: get_pair_spread(peer, peer) is a constant 1.0 -> zero entries ->
    # GT 0.0 -> a spurious FRAGILE flag on a test that measured nothing
    # (gbpusd_auto_20261006_105308_i6: peer EUR_USD, leg2 EUR_USD). There, hold
    # leg1 fixed and swap leg2 for the same-quote siblings.
    peer = _PEER_INSTRUMENT.get(instrument)
    probes = [(peer, instrument2)] if peer else []
    if peer and archetype == 'pair' and instrument2 == peer:
        # AVERAGE the siblings: one arbitrary probe flips the verdict. Measured
        # on that candidate at er=0.35 — GBP_USD/AUD_USD 0.000 vs
        # GBP_USD/NZD_USD 0.093 — against the 0.03 bar.
        _quote = instrument2.rsplit('_', 1)[-1]
        _sibs = [s for s in _SAME_QUOTE_LEG2.get(_quote, ())
                 if s not in (instrument2, instrument)]
        if _sibs:
            probes = [(instrument, s) for s in _sibs]
        else:
            probes = []
            _tmsg = (f'pair leg2 ({instrument2}) IS the peer -> ratio constant 1.0, '
                     f'and no same-quote sibling of {_quote} is known')
            print(f"  [Torture] Transfer: UNTESTED - {_tmsg}", flush=True)
            if skips is not None:
                skips.append(f'instrument_transfer: {_tmsg}')
    if probes:
        def _skip(reason):
            print(f"  [Torture] Transfer: UNTESTED - {reason}", flush=True)
            if skips is not None:
                skips.append(f'instrument_transfer: {reason}')
        _start = dev_data['date'].iloc[0].strftime('%Y-%m-%d')
        _end   = dev_data['date'].iloc[-1].strftime('%Y-%m-%d')
        _scores = []
        for _leg1, _leg2 in probes:
            _label = f"{_leg1}/{_leg2}" if _leg2 else _leg1
            try:
                peer_data = get_candles_date_range(_leg1, _start, _end, granularity=granularity)
                if len(peer_data) < 100:
                    _skip(f"{_label}: only {len(peer_data)} peer bars")
                    continue
                if archetype and archetype != 'standard':
                    peer_data = inject_supplementary_data(
                        peer_data, archetype, _leg1, _leg2, _start, _end, granularity)
                try:
                    peer_sigs = strategy_func(peer_data, best_params)
                except KeyError as ke:
                    # Macro columns are instrument-keyed
                    # (macro_fetcher._INSTRUMENT_COLS), so a home-country series
                    # has no peer equivalent. Structurally inapplicable, not passed.
                    _skip(f"{_label}: peer cannot supply column {ke} required by "
                          f"this '{archetype}' strategy")
                    continue
                peer_returns = compute_net_strategy_returns(
                    peer_data, peer_sigs, _leg1, granularity, params=best_params)
                _peer_bpy = _effective_bars_per_year(granularity, peer_data)
                _sc = compute_gt_score(peer_returns, granularity=granularity, bars_per_year=_peer_bpy)
                _scores.append(_sc)
                print(f"  [Torture] Transfer ({_label}): score={_sc:.4f}", flush=True)
            except Exception as e:
                _skip(f"{_label}: {type(e).__name__}: {e}")
        if _scores:
            _avg = float(np.mean(_scores))
            if _avg < 0.03:
                flags.append('instrument_transfer')
            print(f"  [Torture] Transfer avg over {len(_scores)} probe(s)="
                  f"{_avg:.4f} vs 0.03 -> {'FRAGILE' if _avg < 0.03 else 'OK'}",
                  flush=True)

    # ── Test 3: WF Parameter Stability ───────────────────────────────────────
    try:
        per_window_params = wf_result.get('per_window_best_params', [])
        if len(per_window_params) >= 3:
            param_keys = [k for k, v in per_window_params[0].items() if isinstance(v, (int, float))]
            unstable = []
            grid = param_grid or {}
            for k in param_keys:
                vals = [w[k] for w in per_window_params if k in w and isinstance(w[k], (int, float))]
                if len(vals) >= 2:
                    mean = float(np.mean(vals))
                    if abs(mean) > 1e-9:
                        cov = float(np.std(vals)) / abs(mean)
                        if cov > 1.0:
                            # CoV degenerates when the mean sits near zero: a param that
                            # merely TOGGLES between two adjacent grid options (e.g.
                            # regime_thresh in {0.0, 0.05}) yields std > mean and trips the
                            # threshold despite being economically stable. Only flag if the
                            # WF-chosen values actually scatter across NON-adjacent grid
                            # levels (genuine non-convergence), not 1-step boundary jitter.
                            grid_vals = sorted({float(g) for g in grid.get(k, [])
                                                if isinstance(g, (int, float))})
                            if len(grid_vals) >= 2:
                                # bisect to the grid level nearest each chosen extreme,
                                # robust to float drift / values not exactly in the grid.
                                import bisect
                                lo_i = min(bisect.bisect_left(grid_vals, float(min(vals))),
                                           len(grid_vals) - 1)
                                hi_i = min(bisect.bisect_left(grid_vals, float(max(vals))),
                                           len(grid_vals) - 1)
                                levels_spanned = hi_i - lo_i
                            else:
                                # grid unavailable for this key → preserve old behaviour
                                levels_spanned = 2
                            if levels_spanned >= 2:
                                unstable.append(f"{k}(CoV={cov:.2f},span={levels_spanned})")
            fragile = bool(unstable)
            if fragile:
                flags.append('param_instability')
            print(
                f"  [Torture] Param stability: unstable={unstable} "
                f"→ {'FRAGILE' if fragile else 'OK'}",
                flush=True,
            )
        else:
            print(
                f"  [Torture] Param stability: skipped "
                f"(only {len(per_window_params)} WF windows with params)",
                flush=True,
            )
    except Exception as e:
        print(f"  [Torture] Param stability test skipped: {e}", flush=True)

    return flags


def prepare_candidate(candidate: dict) -> tuple:
    """Duplicate checks + insert-as-proposed (the persistence half of steps 1-2).

    Split out so the Mac coordinator can own all pipeline.db writes after a
    remote worker returns pure validation results.
    """
    strategy_id = candidate['strategy_id']
    code = candidate['code']
    param_grid = candidate['param_grid']
    rationale = candidate['rationale']
    instrument = candidate['instrument']
    timeframe = candidate['timeframe']
    archetype = candidate.get('archetype', 'standard')
    instrument2 = candidate.get('instrument2')

    print("[1/8] Checking for duplicate...")
    fingerprint = compute_strategy_fingerprint(code, param_grid, timeframe, instrument, archetype)
    existing = check_idea_is_new(fingerprint)
    if not existing['new']:
        status = existing['status']
        msg = f'FAIL: Duplicate fingerprint found (status: {status})'
        print(msg)
        return False, msg
    print(f"  Fingerprint: {fingerprint[:16]}... (NEW)")

    signal_fp = compute_signal_fingerprint(code, param_grid, timeframe, archetype)
    if signal_fp:
        sig_existing = check_signal_is_new(signal_fp, instrument)
        if not sig_existing['new']:
            status = sig_existing['status']
            msg = (f'FAIL: Duplicate behaviour found (status: {status}, '
                   f'signal_fp: {signal_fp[:16]})')
            print(msg)
            return False, msg
        print(f"  Signal fingerprint: {signal_fp[:16]}... (NEW)")

    print("\n[2/8] Inserting as proposed...")
    try:
        insert_strategy(
            strategy_id, fingerprint, code, param_grid, rationale, timeframe,
            instrument=instrument, archetype=archetype, instrument2=instrument2,
            academic_anomaly=candidate.get('academic_anomaly') or '',
            slot_label=candidate.get('slot_label') or '',
            signal_fp=signal_fp or '',
        )
        print("  OK")
    except Exception as e:
        msg = f'FAIL: Could not insert strategy: {e}'
        print(msg)
        return False, msg
    return True, 'OK'


def verify_remote_payload(candidate: dict, payload: dict,
                          expected_hash: str = None) -> None:
    """Validate a worker payload BEFORE touching pipeline.db.

    Raises RemotePayloadError on any schema, hash, strategy_id, or pass/status
    mismatch so the caller can fall back locally without stranding a 'proposed'
    row or cross-contaminating another strategy's validation events.
    """
    if not isinstance(payload, dict) or 'passed' not in payload:
        raise RemotePayloadError('malformed remote payload: missing passed flag')

    target_hash = expected_hash if expected_hash is not None else validator_hash()
    got_hash = payload.get('validator_hash')
    if got_hash != target_hash:
        raise RemotePayloadError(
            f'validator_hash mismatch (worker={got_hash!r} vs local={target_hash!r})'
        )

    events = payload.get('events')
    if not isinstance(events, dict):
        raise RemotePayloadError('remote payload missing events dict')
    val_events = events.get('validation')
    if not isinstance(val_events, list) or not val_events:
        raise RemotePayloadError('remote payload has no captured validation events')

    sid = candidate.get('strategy_id')
    if not sid:
        raise RemotePayloadError('candidate missing strategy_id')

    bound_last = None
    for i, ev in enumerate(val_events):
        if not isinstance(ev, dict):
            raise RemotePayloadError(f'validation event {i} is not a dict')
        args = ev.get('args')
        kwargs = ev.get('kwargs')
        if kwargs is None:
            kwargs = {}
        if not isinstance(args, list) or not isinstance(kwargs, dict):
            raise RemotePayloadError(f'validation event {i} has malformed args/kwargs')
        try:
            bound = _RECORD_VALIDATION_SIG.bind(*args, **kwargs)
        except TypeError as exc:
            raise RemotePayloadError(
                f'validation event {i} invalid record_validation signature: {exc}'
            ) from exc
        if bound.arguments.get('strategy_id') != sid:
            raise RemotePayloadError(
                f'cross-contaminated validation event: expected {sid!r}, '
                f'got {bound.arguments.get("strategy_id")!r}'
            )
        bound_last = bound

    trials = events.get('trials') or []
    if not isinstance(trials, list):
        raise RemotePayloadError('remote payload trials is not a list')
    for i, tr in enumerate(trials):
        if not isinstance(tr, dict):
            raise RemotePayloadError(f'trial event {i} is not a dict')
        if tr.get('strategy_id') != sid:
            raise RemotePayloadError(
                f'cross-contaminated trial event: expected {sid!r}, got {tr.get("strategy_id")!r}'
            )

    last_status = bound_last.arguments.get('final_status', '')
    ev_passed = str(last_status or '').lower().startswith('pass')
    if bool(payload.get('passed')) != ev_passed:
        raise RemotePayloadError(
            f'passed flag ({bool(payload.get("passed"))}) disagrees with '
            f'captured final_status ({last_status!r})'
        )


def apply_remote_result(candidate: dict, payload: dict,
                        expected_hash: str = None) -> tuple:
    """Apply a worker's captured validation events to THIS process's DB.

    The Mac coordinator stays the only writer of pipeline.db/trials.db. Payload
    integrity is verified BEFORE prepare_candidate() so a corrupt or stale
    remote response never strands a 'proposed' row.
    """
    verify_remote_payload(candidate, payload, expected_hash=expected_hash)
    ok, msg = prepare_candidate(candidate)
    if not ok:
        return False, msg
    events = payload.get('events') or {}
    for ev in events.get('validation') or []:
        _db_record_validation(*ev.get('args', []), **(ev.get('kwargs') or {}))
    try:
        import strategy_honesty as H
        for tr in events.get('trials') or []:
            H.record_trial(TRIALS_DB, tr['strategy_id'], tr['sharpe'],
                           tr.get('passed_wf'), tr.get('passed_ho'),
                           tr.get('failure'), meta=tr.get('meta'))
    except Exception as e:
        print(f"  [honesty] remote trial apply skipped: {e}", flush=True)
    return bool(payload.get('passed')), payload.get('message') or ''


def validate_strategy_captured(candidate: dict) -> dict:
    """Run validation without writing DB: returns passed/message + captured events."""
    old = _get_capture()
    cap = {'validation': [], 'trials': []}
    _set_capture(cap)
    try:
        passed, msg = validate_strategy(candidate, skip_insert=True)
    finally:
        _set_capture(old)
    return {
        'passed': bool(passed),
        'message': msg,
        'events': cap,
        'validator_hash': _BOOT_VALIDATOR_HASH,
    }


def validate_strategy(candidate: dict, skip_insert: bool = False) -> tuple:
    """
    Run full validation pipeline on strategy candidate.

    skip_insert: if True, skip the duplicate-fingerprint check and DB insert.
                 Use this when revalidating strategies that already exist in the DB.

    Returns:
        (passed: bool, message: str)
    """
    strategy_id = candidate['strategy_id']
    code = candidate['code']
    param_grid = candidate['param_grid']
    rationale = candidate['rationale']
    instrument = candidate['instrument']
    timeframe = candidate['timeframe']  # Now validated
    archetype = candidate.get('archetype', 'standard')
    instrument2 = candidate.get('instrument2')

    print(f"\n{'='*70}")
    print(f"Validating: {strategy_id}")
    print(f"Instrument: {instrument}")
    print(f"Archetype: {archetype}")
    if instrument2:
        print(f"Instrument2: {instrument2}")
    print(f"Rationale: {rationale}")
    print(f"{'='*70}\n")

    if skip_insert:
        print("[1/8] Skipping duplicate check (revalidation mode)")
        print("[2/8] Skipping insert (strategy already in DB)")
    else:
        ok, msg = prepare_candidate(candidate)
        if not ok:
            return False, msg
    
    # Step 3: Load strategy function
    print("\n[3/8] Loading strategy function...")
    try:
        strategy_func = create_strategy_function(code)
        print("  OK")
    except Exception as e:
        msg = f'FAIL: Code error: {e}'
        print(msg)
        record_validation(strategy_id, {}, 0.0, 0.0, 0.0, f'fail: {msg}')
        return False, msg
    
    # Step 4: Fetch data for candidate's timeframe
    # Per-instrument DEV window so BTC/ETH/LTC don't fail every validation —
    # OANDA crypto only goes back to ~2019-2020. Both start AND end must shift,
    # otherwise overriding only start can produce start>end (see 2026-05-26
    # ETH/LTC silent-empty-range regression).
    dev_start, dev_end = get_dev_window(instrument)
    print(f"\n[4/8] Fetching data for timeframe [{timeframe}] [{dev_start} to {dev_end}]...")
    results = []
    try:
        dev_data = get_candles_date_range(instrument, dev_start, dev_end, granularity=timeframe)
        print(f"  [{timeframe}] {len(dev_data)} candles")
        if len(dev_data) >= 100:
            # Inject supplementary data based on archetype
            if archetype != 'standard':
                print(f"  Injecting supplementary data for archetype '{archetype}'...")
                dev_data = inject_supplementary_data(
                    dev_data, archetype, instrument, instrument2,
                    dev_start, dev_end, timeframe
                )
                print(f"  Columns now: {list(dev_data.columns)}")
            results.append({'granularity': timeframe, 'dev_data': dev_data, 'error': None})
        else:
            results.append({'granularity': timeframe, 'dev_data': None, 'error': f'Insufficient data: {len(dev_data)} candles'})
    except Exception as e:
        results.append({'granularity': timeframe, 'dev_data': None, 'error': str(e)})

    valid_timeframes = [r for r in results if r['dev_data'] is not None]
    if not valid_timeframes:
        # Surface the underlying error (e.g. a pair archetype missing instrument2
        # or an invalid leg2 symbol) instead of a generic message that hid the
        # real cause — cross-market failures used to all read 'No valid data'.
        underlying = next((r['error'] for r in results if r.get('error')), None)
        msg = f'FAIL: No valid data for timeframe {timeframe}'
        if underlying:
            msg += f' ({underlying})'
        print(f"  {msg}")
        record_validation(strategy_id, {}, 0.0, 0.0, 0.0, msg)
        return False, msg

    print(f"\n[5/8] Validating on {len(valid_timeframes)} timeframe...")

    best_overall = None
    # Track the failing result of the last timeframe attempted so we can record
    # the *actual* IS/WF/HO scores in the DB instead of collapsing every fail
    # to (0, 0, 0). Without this, meta_review can't see the failure distribution.
    last_failing_result = None
    for tf_result in valid_timeframes:
        tf = tf_result['granularity']
        dev_data = tf_result['dev_data']

        try:
            # Fetch full data for walk-forward (also instrument-aware start)
            wf_end = datetime.strptime(HOLDOUT_START, '%Y-%m-%d').strftime('%Y-%m-%d')
            full_data = get_candles_date_range(instrument, dev_start, wf_end, granularity=tf)
            # Inject supplementary data for full_data if needed
            if archetype != 'standard':
                full_data = inject_supplementary_data(
                    full_data, archetype, instrument, instrument2,
                    dev_start, wf_end, tf
                )
        except Exception as e:
            msg = f'FAIL: Data fetch error for full_data [{tf}]: {e}'
            print(f"  {msg}")
            record_validation(strategy_id, {}, 0.0, 0.0, 0.0, msg)
            return False, msg

        try:
            # The loop's holdout STOPS at LOCKED_HOLDOUT_START — the most recent
            # window is locked away (see final_holdout.py) so it can't be mined.
            ho_end = LOCKED_HOLDOUT_START
            holdout_data = get_candles_date_range(instrument, HOLDOUT_START, ho_end, granularity=tf)
            # Inject supplementary data for holdout_data if needed
            if archetype != 'standard':
                holdout_data = inject_supplementary_data(
                    holdout_data, archetype, instrument, instrument2,
                    HOLDOUT_START, ho_end, tf
                )
        except Exception as e:
            # Holdout fetch failed - may be API date range limit. Proceed without holdout.
            print(f"  [{tf}] Holdout fetch warning: {e}")
            holdout_data = None

        print(f"\n  --- [{tf}] Validation ---")
        result = validate_on_timeframe(
            dev_data, full_data, holdout_data,
            strategy_func, param_grid,
            instrument, tf, strategy_id
        )

        is_s = result['is_score']
        wf_s = result.get('wf_score') or 0.0
        ho_s = result.get('ho_score') or 0.0
        min_wf_s = result.get('min_wf_score') or 0.0
        ho_str = f"{ho_s:.4f}" if ho_s else "N/A"
        # Get window info from walk_forward result if available
        wf_info = ""
        if result.get('wf_result'):
            nvw = result['wf_result'].get('num_valid_windows', '?')
            tw = result['wf_result'].get('total_windows', '?')
            wf_info = f" [{nvw}/{tw} windows]"
        print(f"  [{tf}] IS={is_s:.4f} | WF={wf_s:.4f} | MinWF={min_wf_s:.4f} | HO={ho_str} | {result['reason']}{wf_info}")

        if result['passed']:
            if best_overall is None or wf_s > best_overall['wf_score']:
                best_overall = result
        else:
            last_failing_result = result

    # Step 6: Final decision
    print(f"\n[6/8] Validation result:")
    for r in results:
        status = 'OK' if not r['error'] else f'FAIL: {r.get("error", "")}'
        print(f"  [{r['granularity']}] {status}")

    if best_overall is None:
        # Preserve the gate-specific reason and the *actual* scores so meta_review
        # can see the failure distribution. Collapsing to (0,0,0,"did not pass")
        # made all failures look identical and broke pattern analysis.
        if last_failing_result is not None:
            r = last_failing_result
            msg = f'FAIL: {r.get("reason", "Validation did not pass all gates")}'
            record_validation(
                strategy_id,
                r.get('best_params') or {},
                float(r.get('is_score') or 0.0),
                float(r.get('wf_score') or 0.0),
                float(r.get('ho_score') or 0.0),
                msg,
            )
            # Log the loser's Sharpe — losers define the variance the DSR needs.
            _honesty_record(strategy_id, strategy_func, r.get('best_params') or {},
                            full_data, instrument, timeframe,
                            float(r.get('wf_score') or 0.0) >= MIN_WF_SCORE, False, msg)
        else:
            msg = 'FAIL: Validation did not pass all gates'
            record_validation(strategy_id, {}, 0.0, 0.0, 0.0, msg)
        print(f"  {msg}")
        return False, msg

    print(f"\n[7/8] Best result:")
    print(f"  Timeframe: {best_overall['granularity']}")
    print(f"  IS={best_overall['is_score']:.4f} | WF={best_overall['wf_score']:.4f} | MinWF={best_overall['min_wf_score']:.4f} | HO={best_overall.get('ho_score', 'N/A')}")
    print(f"  Best params: {best_overall['best_params']}")

    # Step 7b: Torture tests — post-PASS robustness battery
    print(f"\n[7b/8] Running torture tests...", flush=True)
    torture_flags = []
    torture_skips = []
    try:
        # Reconstruct the SEARCH grid (original param_grid + injected stop sweep) so
        # the param-stability check can measure how far WF-chosen values scatter
        # across actual grid levels (see grid-step-span guard in run_torture_tests).
        torture_grid = dict(param_grid)
        torture_grid.setdefault('stop_mult', list(STOP_MULT_SWEEP))
        torture_flags = run_torture_tests(
            strategy_func=strategy_func,
            best_params=best_overall['best_params'],
            dev_data=dev_data,
            wf_result=best_overall['wf_result'],
            instrument=instrument,
            granularity=best_overall['granularity'],
            param_grid=torture_grid,
            archetype=archetype,
            instrument2=instrument2,
            skips=torture_skips,
        )
    except Exception as e:
        print(f"  [Torture] Battery error (skipped): {e}", flush=True)
    # directional_bias is a hard rejection — not just fragile
    hard_reject = [f for f in torture_flags if f.startswith('directional_bias')]
    if hard_reject:
        msg = f'FAIL: {hard_reject[0]} — trend-riding, not an edge'
        print(f"  ✗ {msg}", flush=True)
        # Pass the flags through. Omitting them stored torture_flags='[]' on a
        # HARD REJECT, so the row carried no trace of why — which is half of how
        # wticousd_auto_20260527_105800_i13 later read as a clean pass.
        record_validation(strategy_id, best_overall['best_params'],
                          best_overall['is_score'], best_overall['wf_score'],
                          best_overall.get('ho_score') or 0.0, msg,
                          torture_flags=torture_flags)
        return False, msg

    if torture_flags:
        print(f"  ⚠ Fragility flags: {torture_flags} → status will be 'passed_but_fragile'", flush=True)
    elif torture_skips:
        # NOT the same as a clean pass: these tests never ran. Kept OUT of
        # torture_flags deliberately — an entry there flips final_status to
        # 'passed_but_fragile' (pipeline_utils.py) and triggers portfolio.py's 50%
        # haircut, which would silently re-weight the live book off a test that
        # merely could not execute.
        print(f"  ✓ No fragility flags, but {len(torture_skips)} test(s) COULD NOT RUN "
              f"→ status 'passed' is weaker evidence than usual", flush=True)
        for sk in torture_skips:
            print(f"      UNTESTED  {sk}", flush=True)
    else:
        print(f"  ✓ All torture tests passed → status will be 'passed'", flush=True)

    # Step 8: Record result
    print(f"\n[8/8] Recording to DB...")
    ho_val = best_overall.get('ho_score') or 0.0

    # Descriptive deflation: where this HO-passer's full-sample Sharpe sits vs the
    # search's expected-max Sharpe. NOTE the axis mismatch (see DSR_MIN comment) —
    # selection is on GT-score, so a low DSR is expected and NOT an overfit verdict.
    # Observe-only by default; the gate below stays off (mismatched as-is).
    cand_ret = _honesty_record(strategy_id, strategy_func, best_overall['best_params'],
                               full_data, instrument, timeframe, True, ho_val > 0,
                               f"PASS ({best_overall['granularity']})")
    promote_ok, dsr = _dsr_gate(cand_ret, strategy_id, timeframe)
    if not promote_ok:
        msg = f'FAIL: ho_decay — deflated Sharpe {dsr:.2f} < {DSR_MIN} (overfit to the {len(best_overall.get("best_params") or {})}-knob search)'
        print(f"  ✗ {msg}", flush=True)
        record_validation(strategy_id, best_overall['best_params'],
                          best_overall['is_score'], best_overall['wf_score'],
                          ho_val, msg, torture_flags=torture_flags)
        return False, msg

    pass_status = f"PASS ({best_overall['granularity']})"
    if dsr is not None:
        pass_status += f" | DSR={dsr:.2f}(desc)"   # DESCRIPTIVE Sharpe-vs-search-max, NOT an
                                                   # overfit verdict — see DSR_MIN comment.
    conc = _concentration(
        cand_ret,
        bars_per_year=max(
            1, int(round(_effective_bars_per_year(best_overall['granularity'], full_data)))
        ),
    )
    if conc is not None:
        pass_status += f" | conc={conc:.0%}"  # observe-only: top-2-year share of gains (regime-beta signal)
    record_validation(
        strategy_id,
        best_overall['best_params'],
        best_overall['is_score'],
        best_overall['wf_score'],
        ho_val,
        pass_status,
        torture_flags=torture_flags,
    )

    fragile_label = " (FRAGILE)" if torture_flags else ""
    print(f"\n{'='*70}")
    print(f"PASS{fragile_label}: Strategy passed all validation gates")
    print(f"  Timeframe: {timeframe}")
    print(f"  In-sample GT-Score:      {best_overall['is_score']:.4f}")
    print(f"  Walk-forward GT-Score:   {best_overall['wf_score']:.4f}")
    print(f"  Min window score:        {best_overall['min_wf_score']:.4f}")
    print(f"  Hold-out GT-Score:       {ho_val:.4f}")
    print(f"  Best Parameters:         {best_overall['best_params']}")
    if torture_flags:
        print(f"  Fragility flags:         {torture_flags}")
        print(f"  DB status:               passed_but_fragile")
    else:
        print(f"  DB status:               passed")
    print(f"{'='*70}\n")

    return True, f"PASS ({timeframe})"


def main():
    """CLI entry point."""
    parser = argparse.ArgumentParser(description='Validate trading strategy candidate')
    parser.add_argument('json_file', help='Path to strategy JSON file')
    args = parser.parse_args()
    
    # Initialize database
    init_db()
    
    # Load and validate
    try:
        candidate = load_strategy_candidate(args.json_file)
        passed, message = validate_strategy(candidate)
        
        # Exit code
        sys.exit(0 if passed else 1)
    
    except Exception as e:
        print(f"\nERROR: {e}")
        print(traceback.format_exc())
        sys.exit(1)


if __name__ == '__main__':
    main()
