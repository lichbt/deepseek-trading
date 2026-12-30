#!/usr/bin/env python
"""Deploy-review a strategy in ONE command — the whole manual lens, compact output.

    ./venv/bin/python evaluate_strategy.py <strategy_id> [--split] [--book-corr]

Given a strategy id it prints: the DB record, the LOOK-AHEAD gate verdict, the
real-sized reconstruction (directionality / Sharpe / concentration / per-year /
recent / maxDD), and a CURATION block — same-instrument incumbents compared
head-to-head with correlation, or (for a new instrument) max |corr| vs the book.
Both curation paths report FULL-SAMPLE and BOTH-IN-MARKET correlation plus the
same-direction %. Read the both-in-market pair: full-sample is diluted by the
in-market fraction and understates real overlap on selective sleeves.

Consolidates the review logic that used to live in throwaway inline bash so the
command text stops re-entering context every review (see CLAUDE.md bash rule).

Flags:
  --split      also split long-leg vs short-leg P&L (for two-sided strategies)
  --book-corr  force full-book correlation even when same-instrument incumbents exist
"""
import argparse
import ast
import hashlib
import json
import os
import re
import sqlite3
import sys
import warnings
from datetime import datetime, timedelta, timezone
from pathlib import Path

warnings.filterwarnings("ignore")
import numpy as np
import pandas as pd

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))
from validator import (create_strategy_function, get_dev_window,
                       truncation_lookahead_flip_rate, LOOKAHEAD_MAX_FLIP_RATE)
from data_fetcher import get_candles_date_range
from supplementary_data import inject_supplementary_data, stale_feed
from pipeline_utils import compute_net_strategy_returns, compute_gt_score
from auto_research import _infer_archetype
# One source of truth for the decay window: portfolio.py owns it because its
# verdict drives live weights/Kelly, and this tool must agree with it exactly.
from portfolio import (_infer_instrument, recent_decay_window,
                       RECENT_DECAY_ENTRIES, RECENT_DECAY_GT_FRACTION,
                       RECENT_DECAY_MAX_MONTHS, RECENT_DECAY_MIN_ENTRIES,
                       RECENT_DECAY_NEAR_MISS_FRACTION)

DB = ROOT / 'pipeline.db'
FULL_START = '2015-01-01'
# End at the last completed session, NOT a hard-coded date. A pinned FULL_END
# silently scores every later run on stale data: the 2026-07-07 pin was still in
# place on 2026-07-25, so a RECENT30 decay check missed 18 days and read a copper
# sleeve at GT 0.26 (marginal pass) when the current window put it at 0.18 (fail).
# Yesterday, not today — OANDA rejects a `to` timestamp in the future.
FULL_END = (datetime.now(timezone.utc) - timedelta(days=1)).strftime('%Y-%m-%d')


def _conn():
    c = sqlite3.connect(str(DB))
    c.row_factory = sqlite3.Row
    return c


def load(sid, c):
    """Return dict with everything needed to reconstruct, or None if not found."""
    s = c.execute('SELECT code, timeframe, rationale, status, archetype, instrument2 '
                  'FROM strategies WHERE id=?', (sid,)).fetchone()
    if not s:
        return None
    v = c.execute('SELECT is_gt_score, walk_forward_gt_score, holdout_gt_score, '
                  'final_status, best_params FROM validation_results WHERE strategy_id=?',
                  (sid,)).fetchone()
    bp = json.loads(v['best_params']) if v and v['best_params'] else {}
    return dict(id=sid, code=s['code'], tf=s['timeframe'] or 'D', rationale=s['rationale'],
                status=s['status'], instrument2=s['instrument2'],
                arch=_infer_archetype(s['code'] or '', s['archetype'] or 'standard',
                                      instrument2=s['instrument2']),
                inst=_infer_instrument(sid), params=bp,
                is_s=(v['is_gt_score'] if v else None),
                wf=(v['walk_forward_gt_score'] if v else None),
                ho=(v['holdout_gt_score'] if v else None),
                final=(v['final_status'] if v else None))


_CANDLE_CACHE = {}
_Q2U_CACHE = {}
_EVAL_BOOK_CACHE_DIR = ROOT / '.cache' / 'eval_book'


def _cost_model_fingerprint() -> str:
    """Short content hash of cost/carry inputs so disk-cached live-book series
    auto-invalidate whenever carry scopes, cost tables, or cost logic change."""
    import oanda_book_simulator as S
    h = hashlib.sha256()
    roll_spec, weekend_spec = S.live_carry_scopes()
    swaps = S.historical_swap_pct_override()
    h.update(f'{roll_spec}|{weekend_spec}|{sorted((swaps or {}).items())}'.encode())
    for name in ('ctrader_costs.py', 'pipeline_utils.py', 'evaluate_strategy.py'):
        p = ROOT / name
        if p.is_file():
            h.update(p.read_bytes())
    return h.hexdigest()[:12]


def _get_live_sleeve_series(bst, start=FULL_START, end=FULL_END):
    """Return `(sig, net)` for a live-book sleeve, cached on disk per day & code/cost hash.

    Avoids reconstructing all 37 live sleeves from scratch on every `--book-corr`
    evaluation while invalidating automatically on any code, best_params, date,
    or cost-model change. Set `EVAL_BOOK_CACHE=0` to disable.
    """
    use_cache = os.environ.get('EVAL_BOOK_CACHE', '1').lower() not in ('0', 'false', 'off')
    cache_path = None
    if use_cache:
        key_src = json.dumps({
            'id': bst['id'],
            'code': bst['code'],
            'params': bst['params'],
            'tf': bst['tf'],
            'arch': bst['arch'],
            'inst2': bst['instrument2'],
            'start': start,
            'end': end,
            'cost': _cost_model_fingerprint(),
        }, sort_keys=True, default=str)
        digest = hashlib.sha256(key_src.encode()).hexdigest()[:16]
        safe_sid = re.sub(r'[^A-Za-z0-9_.-]+', '_', str(bst['id']))[:48]
        cache_path = _EVAL_BOOK_CACHE_DIR / f'{safe_sid}_{digest}.npz'
        if cache_path.is_file():
            try:
                with np.load(cache_path, allow_pickle=False) as z:
                    idx_name = str(z['idx_name'].item()) if 'idx_name' in z else ''
                    idx = pd.DatetimeIndex(z['dates'], name=(idx_name or None))
                    tz_name = str(z['tz'].item()) if 'tz' in z else ''
                    if tz_name:
                        idx = idx.tz_localize('UTC').tz_convert(tz_name)
                    return pd.Series(z['sig'], index=idx), pd.Series(z['net'], index=idx)
            except Exception:
                pass

    bdf = build_data(bst, start=start, end=end)
    bsig = signal(bst, bdf)
    bnet = net_returns(bst, bdf, bsig)

    if cache_path is not None and isinstance(bsig.index, pd.DatetimeIndex):
        try:
            _EVAL_BOOK_CACHE_DIR.mkdir(parents=True, exist_ok=True)
            tmp = cache_path.with_name(f'{cache_path.stem}.tmp.{os.getpid()}.npz')
            tz_name = str(bsig.index.tz) if bsig.index.tz is not None else ''
            dates_arr = (
                bsig.index.tz_convert('UTC').tz_localize(None).to_numpy()
                if bsig.index.tz is not None else bsig.index.to_numpy()
            )
            np.savez(
                tmp,
                dates=dates_arr,
                tz=np.array(tz_name),
                idx_name=np.array(str(bsig.index.name or '')),
                sig=bsig.to_numpy(copy=False),
                net=bnet.to_numpy(dtype=np.float64, copy=False),
            )
            os.replace(tmp, cache_path)
        except Exception:
            pass
    return bsig, bnet


def build_data(st, start=FULL_START, end=FULL_END):
    """OHLC (+ injected archetype columns) with a proper DatetimeIndex."""
    import oanda_book_simulator as S

    key = (st['inst'], st['arch'], st['instrument2'], start, end, st['tf'])
    if key in _CANDLE_CACHE:
        return _CANDLE_CACHE[key]
    df = get_candles_date_range(st['inst'], start, end, st['tf'])
    df = S._drop_stale_flat_bars(df)
    if 'date' in df.columns:
        df = df.set_index(pd.DatetimeIndex(pd.to_datetime(df['date'])))
    if st['arch'] != 'standard':
        df = inject_supplementary_data(df, st['arch'], st['inst'], st['instrument2'],
                                       start, end, st['tf'])
        if not isinstance(df.index, pd.DatetimeIndex) and 'date' in df.columns:
            df = df.set_index(pd.DatetimeIndex(pd.to_datetime(df['date'])))
    _CANDLE_CACHE[key] = df
    return df


def signal(st, df):
    s = create_strategy_function(st['code'])(df.copy(), st['params'])
    if isinstance(s, tuple):
        s = s[0]
    return pd.Series(np.asarray(s), index=df.index).fillna(0)


def _live_cost_net(df, gross, held, instrument, tf, params):
    """Apply the prop account's real cost/carry model to a gross return stream.

    Mirrors oanda_book_simulator.simulate: cTrader spread+commission per side
    (entry/exit/reversal), roll-flat as a daily round trip instead of swap,
    weekend-flat close/reopen on the live scope, measured swap on everything
    else, and fraction-of-notional crypto carry over history.
    """
    import ctrader_costs as cc
    import oanda_book_simulator as S
    import pipeline_utils as pu

    n = len(df)
    if n < 2 or len(gross) == 0:
        return pd.Series(dtype=float)
    if 'date' in df.columns:
        dates = pd.DatetimeIndex(pd.to_datetime(df['date']))
    elif isinstance(df.index, pd.DatetimeIndex):
        dates = df.index
    else:
        dates = pd.date_range('1970-01-01', periods=n, freq='D')
    prices = df['close'].to_numpy(dtype=float)
    q_key = (instrument, str(dates[0]), str(dates[-1]), tf or 'D', n)
    q = _Q2U_CACHE.get(q_key)
    if q is None:
        q = np.ones(n, dtype=float)
        try:
            data = pd.DataFrame({'date': dates})
            data = S._add_quote_to_usd(
                data, instrument, dates[0].strftime('%Y-%m-%d'),
                dates[-1].strftime('%Y-%m-%d'), tf or 'D')
            q = data['quote_to_usd'].to_numpy(dtype=float, copy=True)
        except Exception:
            pass
        _Q2U_CACHE[q_key] = q

    ret = np.asarray(gross, dtype=float).copy()
    pos = np.asarray(held, dtype=float).copy()
    roll_spec, weekend_spec = S.live_carry_scopes()
    roll = S.roll_flat_scope(roll_spec)
    weekend = S.weekend_flat_scope(weekend_spec)
    swaps = S.historical_swap_pct_override()
    bars_per_day = pu._bars_per_day(tf or 'D')
    eff_bars_per_day = pu._effective_bars_per_day(tf or 'D', df)
    daily = (tf or 'D') == 'D'

    # Weekend-flat: close at Thursday-stamped Friday close, stay flat over the
    # Sunday bar, re-open after. Mirrors simulate's Friday branch.
    if daily and S._weekend_flat_applies(weekend, instrument):
        thu_idx = np.flatnonzero(dates.day_of_week == 3)
        for i in thu_idx:
            if 1 <= i < n - 1 and pos[i] != 0:
                pos[i + 1] = 0.0
                ret[i] = 0.0

    # Vectorized per-side spread + commission as a fraction of notional (bars 1..n-1)
    px = prices[1:]
    qq = np.where(np.isfinite(q[1:]) & (q[1:] > 0), q[1:], 1.0)
    valid_px = np.isfinite(px) & (px > 0)
    notional = np.where(valid_px, px * qq, 1.0)

    ct_spread = pu.get_spread_pct(instrument)
    if ct_spread is not None:
        sp_pct = np.full(n - 1, abs(ct_spread) * 0.5, dtype=float)
    else:
        pip_cost = abs(pu.get_spread_pips(instrument) * pu.get_pip_value(instrument)) * 0.5
        sp_pct = np.where(valid_px, pip_cost / np.where(valid_px, px, 1.0), 0.0)

    comm_entry = cc.CTRADER_COMMISSION.get(instrument)
    if comm_entry is None:
        card_row = cc._card_entry(instrument)
        raw_comm = card_row.get('commission') if card_row else None
        if raw_comm and len(raw_comm) == 2:
            comm_entry = (raw_comm[0], float(raw_comm[1]))
    if comm_entry is None:
        cm_pct = 0.0
    elif comm_entry[0] == 'per_base_unit':
        cm_pct = np.where(valid_px, abs(comm_entry[1]) / notional, 0.0)
    else:
        cm_pct = abs(comm_entry[1])

    side = np.where(valid_px, sp_pct + cm_pct, 0.0)

    net = ret.copy()
    p_prev = pos[:-1]
    p_now = pos[1:]
    finite = np.isfinite(net)

    entry_or_exit = finite & (((p_prev == 0) & (p_now != 0)) | ((p_prev != 0) & (p_now == 0)))
    reversal = finite & (p_prev != 0) & (p_now != 0) & (p_prev != p_now)
    held_same = finite & (p_prev != 0) & (p_now != 0) & (p_prev == p_now)

    net[entry_or_exit] -= side[entry_or_exit]
    net[reversal] -= 2.0 * side[reversal]

    if np.any(held_same):
        if roll is None or instrument in roll:
            net[held_same] -= (2.0 * side[held_same]) / eff_bars_per_day
        else:
            if daily:
                gaps = np.ones(n - 1, dtype=float)
                if n > 2:
                    # Resolution-independent vectorized match to `int((dates[i + 1] - dates[i]).days)`
                    raw_days = (dates[2:] - dates[1:-1]).days.to_numpy(dtype=float)
                    gaps[:-1] = np.maximum(1.0, raw_days)
                days = gaps.copy()
                if instrument in cc.SWAP_SEVEN_DAY_PLUS_TRIPLE:
                    days[gaps >= 3.0] += 2.0
            else:
                intraday_gaps = pu._gap_days(df, n - 1, granularity=tf or 'D')
                if intraday_gaps is not None:
                    days = intraday_gaps.copy()
                else:
                    days = np.full(n - 1, 1.0 / bars_per_day, dtype=float)

            # Resolve swap formula once per instrument (exact match to ctrader_costs.swap_charge)
            pct_override = (swaps or {}).get(instrument)
            if pct_override is not None:
                swap_frac = pct_override * days
            elif instrument in cc.SWAP_PER_UNIT_DAY:
                rate = cc.SWAP_PER_UNIT_DAY[instrument]
                swap_frac = np.where(valid_px, (rate * days) / notional, 0.0)
            elif instrument in cc.SWAP_PCT_NOTIONAL_DAY:
                swap_frac = cc.SWAP_PCT_NOTIONAL_DAY[instrument] * days
            else:
                card_row = cc._card_entry(instrument)
                if card_row and card_row.get('swap_pct_notional_day') is not None:
                    swap_frac = float(card_row['swap_pct_notional_day']) * days
                elif card_row and card_row.get('swap_per_unit_day_quote') is not None:
                    fx = 1.0 if instrument.endswith('_USD') else qq
                    swap_frac = np.where(
                        valid_px,
                        (float(card_row['swap_per_unit_day_quote']) * days * fx) / notional,
                        0.0,
                    )
                else:
                    swap_frac = None

            if swap_frac is not None:
                ok = held_same & valid_px & np.isfinite(swap_frac)
                net[ok] += swap_frac[ok]

    return pd.Series(net, index=gross.index if isinstance(gross, pd.Series) else None)

def net_returns(st, df, sig):
    """Net returns aligned to df.index, using the LIVE cost/carry model.

    Keeps the stop-path positional RangeIndex handling, but routes costs through
    the prop account's cTrader spread/commission, swap, roll-flat and
    weekend-flat rules instead of pipeline_utils' legacy research cost table.
    """
    import pipeline_utils as pu
    params = st['params'] if st['params'] else None
    stop_mult = params.get('stop_mult') if params else None
    if stop_mult:
        gross, held = pu.compute_returns_with_stop(
            df, sig, stop_mult, int(params.get('atr_window', pu.DEFAULT_ATR_WINDOW)))
        if gross.empty:
            return gross
        net = _live_cost_net(df, gross, held, st['inst'], st['tf'], params)
    else:
        gross = pu.compute_strategy_returns(df, sig)
        if gross.empty:
            return gross
        held = np.zeros(len(df))
        held[1:] = np.asarray(sig, dtype=float)[:-1]
        net = _live_cost_net(df, gross, held, st['inst'], st['tf'], params)
    if not isinstance(net.index, pd.DatetimeIndex):
        net = pd.Series(np.asarray(net), index=df.index[-len(net):])
    return net.reindex(df.index).fillna(0)


def _maxdd(r):
    eq = (1 + r).cumprod()
    return float((eq / eq.cummax() - 1).min())


def metrics(sig, net, tf='D'):
    import pipeline_utils as pu
    bpy = pu._effective_bars_per_year(tf or 'D', net)
    longs, shorts = int((sig > 0).sum()), int((sig < 0).sum())
    ann, vol = net.mean() * bpy, net.std() * np.sqrt(bpy)
    yr = (1 + net).groupby(net.index.year).prod() - 1
    tot = (1 + net).prod() - 1
    top2 = yr.sort_values(ascending=False).iloc[:2].sum()
    # Both are RETURNS, not drawdowns — maxdd below is the only drawdown here, and
    # the three sit side by side in _fmt where a reader can easily read a negative
    # 12mo as a drawdown figure. The labels say "ret" for that reason.
    r12 = (1 + net[net.index >= net.index.max() - pd.Timedelta(days=365)]).prod() - 1
    # Year-to-date, derived from the data's own last year. This was hardcoded to
    # '2026-01-01', which reads correctly only during 2026 — in 2027 it would have
    # silently become "return since 2 years ago" under a column still labelled for
    # one year. Same failure as the pinned FULL_END the sleeve-ops skill warns about.
    ytd_year = int(net.index.max().year)
    rytd = (1 + net[net.index.year == ytd_year]).prod() - 1
    return dict(inmkt=(sig != 0).mean(), longpct=(longs / (longs + shorts) if longs + shorts else 0),
                longs=longs, shorts=shorts, sharpe=(ann / vol if vol else 0), tot=tot,
                conc=(top2 / tot if tot > 0 else float('nan')), posyr=int((yr > 0).sum()),
                nyr=len(yr), r12=r12, rytd=rytd, ytd_year=ytd_year,
                maxdd=_maxdd(net), vol=vol, yr=yr)


def _fmt(k, m):
    return (f"{k:6} in-mkt {m['inmkt']*100:3.0f}%  long {m['longpct']*100:3.0f}%  "
            f"Sharpe {m['sharpe']:5.2f}  totRet {m['tot']*100:6.0f}%  conc {m['conc']*100:3.0f}%  "
            f"+yrs {m['posyr']:2d}/{m['nyr']}  12mo ret {m['r12']*100:+5.1f}%  "
            f"{str(m['ytd_year'])[-2:]}ytd ret {m['rytd']*100:+5.1f}%  "
            f"maxDD {m['maxdd']*100:4.0f}%")


def distinct_entry_indices(sig):
    s = pd.Series(np.asarray(sig)).fillna(0)
    return s.index[(s != 0) & (s != s.shift(1).fillna(0))].to_list()


# Params that a generated strategy uses to mean "hold at most this many bars".
# 'timeout' is the same idea under a different name — audusd_auto_20260806_110126_i15
# calls it that, and missing the alias hid the defect below on a DEPLOYED sleeve.
_HOLD_CAP_PARAMS = ('max_hold', 'timeout', 'hold_bars', 'max_bars')


def hold_cap_check(sig, params):
    """Does a declared max-hold parameter actually BIND on the reconstructed signal?

    Found 2026-08-22. The common generated shape is a loop over entry indices that
    slice-assigns the position array:

        for i in np.flatnonzero(raw):
            end = min(i + max_hold, len(df))
            ...
            pos[i:end] = direction

    Consecutive entries CHAIN — each new entry extends the run by up to max_hold
    more bars and overwrites past the cross-back exit — so the effective behaviour
    is "hold while the entry condition persists, plus a max_hold tail", not a cap.
    Measured overshoots: usdjpy_auto_20260822_023306_i18 ran 80 bars against a
    declared 15, xagusd_auto_20260719_072203_i16 52 against 15, and
    audusd_auto_20260806_110126_i15 20 against a 'timeout' of 5.

    This is NOT a bug to fix. Measured across all four affected LIVE sleeves
    2026-08-22, against two arms — "hard cap" (exit at k, stay flat for the rest of
    the directional episode) and "cap+reenter" (exit at k, sit out one bar, resume
    while the signal holds, which is the faithful reading of enforcing the param):

        sleeve            cap   as-validated      hard cap       cap+reenter
        gbpusd_..._i3      8    1.03 / -9.0%    0.85 / -7.3%    0.93 / -9.8%
        xauusd_..._i5      3    0.66 / -7.9%    0.49 / -5.4%    0.55 / -7.0%
        audusd_..._i15     5    0.82 / -9.3%    0.60 / -9.1%    0.69 / -8.5%
        xagusd_..._i16    15    0.77 / -25.3%   0.84 / -16.8%   0.64 / -28.9%

    Three of the four are worse capped under BOTH arms — the optimiser searched the
    parameter with the chaining in place, so those extended holds ARE the edge.

    The xagusd row is the trap. It looks like a win under "hard cap" and is WORSE
    under "cap+reenter", so the gain is not from honouring max_hold at all — it is
    from being forced FLAT for the rest of the episode. That is a different rule
    (one entry per directional episode), not this parameter, and it would need its
    own walk-forward and holdout before it went anywhere near a live sleeve.

    So this reports, it does not judge: the point is only that the sleeve being
    validated is not the sleeve the parameter describes. Never re-cap a DEPLOYED
    sleeve — it is a trading change — and if you measure, measure BOTH arms, because
    one arm alone pointed the wrong way on the only sleeve that looked fixable.

    Caveat on all of the above: net_returns does not charge swap, and capping cuts
    xagusd's in-market bars 1827 -> 1367. XAG carries heavily enough to sit on the
    weekend-flat leg, so its capped arm is understated here by an uncounted amount.

    Returns None when no cap parameter is present.
    """
    key = next((k for k in _HOLD_CAP_PARAMS if k in (params or {})), None)
    if key is None:
        return None
    try:
        cap = int(params[key])
    except (TypeError, ValueError):
        return None
    if cap <= 0:
        return None

    p = np.asarray(sig).astype(int)
    if not len(p):
        return None
    runs, cur, n = [], p[0], 1
    for x in p[1:]:
        if x == cur:
            n += 1
        else:
            runs.append((cur, n)); cur, n = x, 1
    runs.append((cur, n))
    held = [n for v, n in runs if v != 0]
    if not held:
        return None
    over = sum(1 for n in held if n > cap)
    return {'param': key, 'cap': cap, 'max_run': max(held), 'runs': len(held),
            'over': over,
            'verdict': 'BINDS' if over == 0 else 'DOES NOT BIND (entries chain)'}


def recent_entry_decay(sig, net, baseline_gt, tf='D'):
    import pipeline_utils as pu
    w = recent_decay_window(sig)
    if w['start'] is None or w['in_window'] < RECENT_DECAY_MIN_ENTRIES:
        return dict(status='INSUFFICIENT', entries=w['entries'],
                    in_window=w['in_window'], capped_by=w['capped_by'], threshold=None)
    start = w['start']
    recent = net.iloc[start:].dropna()
    bpy = pu._effective_bars_per_year(tf or 'D', net)
    recent_gt = compute_gt_score(recent, granularity=tf or 'D', bars_per_year=bpy)
    recent_ret = float((1 + recent).prod() - 1) if len(recent) else 0.0
    threshold = max(0.0, (baseline_gt or 0.0) * RECENT_DECAY_GT_FRACTION)
    decayed = recent_ret <= 0 or recent_gt < threshold
    status, near_miss = ('DECAYED' if decayed else 'OK'), False
    if decayed and recent_ret > 0 and threshold > 0 \
            and recent_gt >= threshold * RECENT_DECAY_NEAR_MISS_FRACTION:
        status, near_miss = 'INSUFFICIENT', True
    return dict(status=status, near_miss=near_miss, entries=w['entries'],
                in_window=w['in_window'], capped_by=w['capped_by'],
                threshold=threshold, recent_gt=recent_gt, recent_ret=recent_ret,
                start=net.index[start], bars=len(recent))


def _fmt_decay(d):
    tag = f'RECENT{RECENT_DECAY_ENTRIES}/{RECENT_DECAY_MAX_MONTHS}mo'
    if d['status'] == 'INSUFFICIENT' and not d.get('near_miss'):
        return (f"{tag} {d['status']} in-window={d['in_window']}/"
                f"{RECENT_DECAY_MIN_ENTRIES} (of {d['entries']} lifetime)")
    # A near miss keeps every number — it was scored, it just landed in the noise.
    if d.get('near_miss'):
        tag += ' NEAR-MISS'
    return (f"{tag} {d['status']} entries={d['in_window']}/{d['entries']} "
            f"since={d['start'].date()} [{d['capped_by']}] bars={d['bars']} "
            f"ret={d['recent_ret']*100:+.1f}% "
            f"GT={d['recent_gt']:.2f} minGT={d['threshold']:.2f}")


# ── Entry-operator conflict check ──────────────────────────────────────────
# A candidate can clear every gate while implementing the OPPOSITE of its
# thesis: entry_long and entry_short each OR in the same regime term, so on
# every bar where it is true BOTH fire and np.where silently resolves the
# first branch (LONG). spx500usd_20260831_i28 had 558 such bars — 62.7% of its
# long entries carried no RSI extreme — and rebuilding with `&` turned
# +98.5%/Sharpe 0.68 into -6.3%/Sharpe -0.26. No existing gate sees it.

_LONG_ENTRY_NAMES = ('entry_long', 'long_entry', 'long_signal', 'long_sig', 'longs',
                     'long_cond', 'long_signal_i')
_SHORT_ENTRY_NAMES = ('entry_short', 'short_entry', 'short_signal', 'short_sig', 'shorts',
                      'short_cond', 'short_signal_i')


def _find_entry_assignments(tree, func):
    """Last simple assignment to each entry name inside generate_signals.

    Last-the-earlier, not first: generated code often reassigns entry_* to the
    AND form in a trailing regime filter, and what np.where consumes is the
    FINAL value — so both the conflict count and the operator flip must key off
    the last assignment, or they measure a stale arm.
    """
    long_node = short_node = None
    for n in ast.walk(func):
        if not isinstance(n, ast.Assign):
            continue
        if len(n.targets) != 1 or not isinstance(n.targets[0], ast.Name):
            continue
        nl = n.targets[0].id.lower()
        if nl in _LONG_ENTRY_NAMES and (long_node is None or n.lineno > long_node.lineno):
            long_node = n
        elif nl in _SHORT_ENTRY_NAMES and (short_node is None or n.lineno > short_node.lineno):
            short_node = n
    return long_node, short_node


def _is_minus_one(node):
    """`-1` parses as UnaryOp(USub, Constant(1)); a bare Constant(-1) also occurs."""
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        return isinstance(node.operand, ast.Constant) and node.operand.value == 1
    return isinstance(node, ast.Constant) and node.value == -1


def _has_short_branch(func):
    """Can this strategy ever hold a SHORT? Decided by INCLUSION, never by
    scanning for the literal -1: `.shift(-1)`, `iloc[-1]` and `index[-1]` are
    everywhere in generated code and would every one of them read as a short.

    Only three shapes actually put -1 into a position: np.where(..., -1, ...),
    an assignment whose value is -1, and an assignment to a short entry name.
    """
    for n in ast.walk(func):
        if isinstance(n, ast.Call):
            fn = n.func
            if (isinstance(fn, ast.Attribute) and fn.attr == 'where'
                    and any(_is_minus_one(a) for a in n.args)):
                return True
        elif isinstance(n, ast.Assign):
            if _is_minus_one(n.value):
                return True
            for t in n.targets:
                if isinstance(t, ast.Name) and t.id.lower() in _SHORT_ENTRY_NAMES:
                    return True
        elif isinstance(n, ast.AugAssign) and _is_minus_one(n.value):
            return True
    return False


def _in_loop(func, node):
    """Is `node` nested inside a for/while within func? Entry conditions written
    there are per-bar SCALARS, not Series, so they cannot be read by truncating
    the body and returning them — they must be logged as the loop runs."""
    for n in ast.walk(func):
        if isinstance(n, (ast.For, ast.While)):
            for inner in ast.walk(n):
                if inner is node:
                    return True
    return False


def _loop_conflict(st, df, code, func, long_node, short_node, long_name, short_name):
    """Conflict count for the scalar `if long_cond: p=1 / elif short_cond: p=-1`
    form. The elif is the same silent-LONG-wins hazard as np.where's first
    truthy branch, but the conditions only exist one bar at a time, so we
    instrument: append (bool, bool) to a module-level list right after the later
    assignment and read the list off the built function's globals afterwards.
    """
    lines = code.split('\n')
    later = long_node if long_node.lineno >= short_node.lineno else short_node
    ins_at = later.end_lineno                      # 0-based index of the line AFTER it
    indent = ' ' * later.col_offset
    probe = (indent + '_conflict_log.append((bool(' + long_name + '), bool('
             + short_name + ')))')
    new_src = '\n'.join(['_conflict_log = []'] + lines[:ins_at] + [probe] + lines[ins_at:])
    try:
        fn = create_strategy_function(new_src)
        fn(df.copy(), st['params'])
        log = fn.__globals__.get('_conflict_log', [])
    except Exception as e:
        return {'status': 'n/a', 'reason': repr(e)[:120]}
    if not log:
        return {'status': 'n/a', 'reason': 'loop probe collected no samples'}
    both = sum(1 for l, sh in log if l and sh)
    long_only = sum(1 for l, sh in log if l and not sh)
    short_only = sum(1 for l, sh in log if sh and not l)
    n = len(log)
    # Branch ORDER decides the overlap, exactly as np.where's does.
    ml = re.search(r'\bif\s+' + re.escape(long_name) + r'\s*:', code)
    ms = re.search(r'\belif\s+' + re.escape(short_name) + r'\s*:', code)
    winner = 'LONG' if (ml and ms and ml.start() < ms.start()) else (
        'SHORT' if ms else 'unknown')
    try:
        shared = _shared_or_terms(long_node, short_node)
    except Exception:
        shared = []
    return {'status': 'ok', 'both': both, 'n': n, 'pct': both / n, 'winner': winner,
            'long_only': long_only, 'short_only': short_only,
            'long_name': long_name, 'short_name': short_name, 'form': 'loop',
            'cause': 'shared-or-term' if shared else 'condition-overlap'}


def _or_operands(node):
    """Flatten a top-level `a | b | c` chain into [a, b, c]. A node with no
    depth-0 BitOr returns [itself]."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return _or_operands(node.left) + _or_operands(node.right)
    return [node]


def _shared_or_terms(long_node, short_node):
    """Sub-expressions OR'd into BOTH entries — the operator defect's signature.

    This is what separates the two causes of an overlap, and they want opposite
    responses:

      * shared OR'd term  — `entry_long = A | G`, `entry_short = B | G`. G alone
        makes both true, so the author wrote | where the thesis meant &. The
        flipped arm is the whole point (spx500usd_auto_20260831_183546_i28:
        +109.7%/0.78 shipped vs -5.7%/-0.24 under the stated AND).
      * plain condition overlap — `entry_long = A & G`, `entry_short = B & G`,
        where A and B simply co-occur sometimes. The operator is already the one
        the thesis means; the real defect is the missing TIE-BREAK. Flipping here
        produces nonsense — on gbpjpy_auto_20260705_161108_i13 it turns
        `(dow==3) & regime` into `(dow==3) | regime`, i.e. nearly always true,
        and reports a 93.8%-in-market arm that describes no strategy anyone
        proposed. Gated off for exactly that reason.
    """
    ldump = {ast.dump(n) for n in _or_operands(long_node.value)}
    sdump = {ast.dump(n) for n in _or_operands(short_node.value)}
    return sorted(ldump & sdump)


def entry_conflict_check(st, df):
    """Are long and short entry conditions mutually exclusive?

    Re-executes ONLY up to the later of the two entry assignments: build a copy
    of the module (imports included, so np/pd stay in scope) whose
    generate_signals body stops at that line and ends with
    `return <long>, <short>`, then count `both = (L & S).sum()`. Any non-zero is
    a DEFECT — a shared term makes the two conditions overlap and np.where's
    first truthy branch wins, so the sleeve trades the opposite of its thesis.
    Never raises: every parse/exec failure degrades to {'status': 'n/a', ...}.
    """
    code = st['code'] or ''
    try:
        tree = ast.parse(code)
    except Exception as e:
        return {'status': 'n/a', 'reason': repr(e)[:120]}
    func = next((n for n in tree.body
                 if isinstance(n, ast.FunctionDef) and n.name == 'generate_signals'), None)
    if func is None:
        return {'status': 'n/a', 'reason': 'no generate_signals'}
    try:
        long_node, short_node = _find_entry_assignments(tree, func)
    except Exception as e:
        return {'status': 'n/a', 'reason': repr(e)[:120]}
    if long_node is None or short_node is None:
        # A one-sided book cannot have a long/short conflict. Saying 'n/a' here
        # reads as "unknown" when the true answer is "structurally impossible",
        # and 9 of the 23 live sleeves are in exactly this case.
        if not _has_short_branch(func):
            return {'status': 'long-only'}
        return {'status': 'n/a', 'reason': 'no recognisable entry_long/entry_short assignment'}
    long_name = long_node.targets[0].id
    short_name = short_node.targets[0].id
    if _in_loop(func, long_node) or _in_loop(func, short_node):
        return _loop_conflict(st, df, code, func, long_node, short_node,
                              long_name, short_name)

    try:
        src = code.split('\n')
        cutoff = max(long_node.end_lineno, short_node.end_lineno)
        head = src[:func.lineno]                       # imports + def line
        body = src[func.body[0].lineno - 1:cutoff]     # body through the later assign
        # MODULE-LEVEL CODE AFTER THE FUNCTION MUST COME TOO. Truncating at the
        # later assignment drops every helper defined BELOW generate_signals, and
        # generators put them there routinely — eurgbp_auto_20260702_205405_i11
        # defines calculate_atr at line 35 and calls it from line 7, so this check
        # died on NameError and reported 'n/a'. A check that silently reports n/a
        # is indistinguishable from one that passed, so that sleeve's entry
        # conditions had never actually been tested. Python resolves globals at
        # CALL time, so appending the tail after the truncated body is enough.
        tail = src[func.end_lineno:]
        indent = ' ' * func.body[0].col_offset
        new_src = '\n'.join(
            head + body + [indent + f'return {long_name}, {short_name}'] + tail)
        out = create_strategy_function(new_src)(df.copy(), st['params'])
        if not (isinstance(out, tuple) and len(out) >= 2):
            return {'status': 'n/a', 'reason': 'entry reconstruction returned no pair'}
        L, S = out[0], out[1]
    except Exception as e:
        return {'status': 'n/a', 'reason': repr(e)[:120]}

    Ls = L if isinstance(L, pd.Series) else pd.Series(np.asarray(L))
    Ss = S if isinstance(S, pd.Series) else pd.Series(np.asarray(S))
    Lb = np.asarray(Ls.fillna(False).astype(bool))
    Sb = np.asarray(Ss.fillna(False).astype(bool))
    both = int((Lb & Sb).sum())
    n = int(len(Lb))
    pct = both / n if n else 0.0
    long_only = int((Lb & ~Sb).sum())
    short_only = int((Sb & ~Lb).sum())

    # Which side wins the overlap is decided by np.where's first truthy branch,
    # read straight off the source text (no need to run the position loop).
    if re.search(r'np\.where\s*\(\s*' + re.escape(long_name) + r'\s*,\s*1\b', code):
        winner = 'LONG'
    elif re.search(r'np\.where\s*\(\s*' + re.escape(short_name) + r'\s*,\s*-1\b', code):
        winner = 'SHORT'
    else:
        winner = 'unknown'

    try:
        shared = _shared_or_terms(long_node, short_node)
    except Exception:
        shared = []
    cause = 'shared-or-term' if shared else 'condition-overlap'
    return {'status': 'ok', 'both': both, 'n': n, 'pct': pct, 'winner': winner,
            'long_only': long_only, 'short_only': short_only,
            'long_name': long_name, 'short_name': short_name, 'cause': cause}


def _flip_depth0(text):
    """Swap | and & in a source snippet, at parentheses depth 0 only and never
    inside a string literal. Depth-0 is the correct scope: a top-level AND/OR
    between two entry arms is the operator the thesis means, while an OR nested
    inside a parenthesised clause must be left alone (au200aud's mirror ORs sit
    inside an AND and would read as a conflict if they flipped too)."""
    out = []
    depth = 0
    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        if c in ('"', "'"):
            q = c
            out.append(c); i += 1
            while i < n and text[i] != q:
                out.append(text[i]); i += 1
            if i < n:
                out.append(text[i]); i += 1
            continue
        if c in '([{':
            depth += 1
        elif c in ')]}':
            depth -= 1
        elif depth == 0 and c in '|&':
            nxt = text[i + 1] if i + 1 < n else ''
            if nxt != '=':
                out.append('&' if c == '|' else '|')
                i += 1
                continue
        out.append(c)
        i += 1
    return ''.join(out)


def _flip_entry_ops(code, long_node, short_node):
    """Line-based rewrite: flip the operators in each entry assignment's source
    lines, nowhere else. ast.unparse is off-limits (3.9 support is spotty), and
    a textual rewrite of just these two line ranges keeps every other line
    byte-identical for the comparison arm."""
    lines = code.split('\n')
    new_lines = []
    cursor = 0
    for node in sorted((long_node, short_node), key=lambda x: x.lineno):
        s0, s1 = node.lineno - 1, node.end_lineno
        new_lines.extend(lines[cursor:s0])
        new_lines.extend(_flip_depth0('\n'.join(lines[s0:s1])).split('\n'))
        cursor = s1
    new_lines.extend(lines[cursor:])
    return '\n'.join(new_lines)


def entry_operator_arm(st, df, sig, net):
    """The thesis-as-stated arm: rebuild with entry operators flipped (| <-> &,
    top level) and score against the shipped signal on the same window/params.

    Only meaningful once entry_conflict_check found both>0; otherwise skipped.
    Line-based flip, then create_strategy_function + net_returns + metrics — the
    exact same helpers the shipped arm ran through, so the two totals are
    directly comparable."""
    ec = entry_conflict_check(st, df)
    if ec['status'] != 'ok' or ec['both'] <= 0:
        return {'status': 'skipped'}
    if ec.get('cause') != 'shared-or-term':
        # Nothing to flip: the operator is already the one the thesis means.
        return {'status': 'not-applicable', 'cause': ec.get('cause')}
    code = st['code']
    try:
        tree = ast.parse(code)
        func = next((n for n in tree.body
                     if isinstance(n, ast.FunctionDef) and n.name == 'generate_signals'), None)
        long_node, short_node = _find_entry_assignments(tree, func)
        new_code = _flip_entry_ops(code, long_node, short_node)
    except Exception as e:
        return {'status': 'n/a', 'reason': repr(e)[:120]}
    try:
        fn = create_strategy_function(new_code)
        sig_flipped = fn(df.copy(), st['params'])
        if isinstance(sig_flipped, tuple):
            sig_flipped = sig_flipped[0]
        sig_flipped = pd.Series(np.asarray(sig_flipped), index=df.index).fillna(0)
        flipped_metrics = metrics(sig_flipped, net_returns(st, df, sig_flipped), tf=st.get('tf', 'D'))
    except Exception as e:
        return {'status': 'n/a', 'reason': repr(e)[:120]}
    return {'status': 'ok', 'flipped_metrics': flipped_metrics,
            'shipped_metrics': metrics(sig, net, tf=st.get('tf', 'D')), 'src': new_code}


def _fmt_entry_op(ec):
    if ec['status'] == 'long-only':
        return "ENTRY-OP  long-only — no short branch, entry conflict structurally impossible"
    if ec['status'] == 'n/a':
        return f"ENTRY-OP  n/a — {ec['reason']}"
    if ec['both'] > 0:
        cause = {'shared-or-term': 'a term OR-ed into BOTH entries — wrong operator',
                 'condition-overlap': 'the two conditions genuinely co-occur — '
                                      'MISSING TIE-BREAK, not a wrong operator'}.get(
            ec.get('cause'), 'cause unknown')
        return (f"ENTRY-OP  CONFLICT both-true {ec['both']}/{ec['n']} ({ec['pct']:.1%}) "
                f"-> resolves {ec['winner']}; "
                f"long-only {ec['long_only']} short-only {ec['short_only']}  "
                f"** DEFECT: {cause} **")
    form = ' [loop form]' if ec.get('form') == 'loop' else ''
    return (f"ENTRY-OP  OK — {ec['long_name']} & {ec['short_name']} never both true "
            f"({ec['both']}/{ec['n']}){form}")


def _fmt_entry_arm(arm):
    fm, sm = arm['flipped_metrics'], arm['shipped_metrics']
    return (f"ENTRY-OP  flipped-arm (| -> &): totRet {fm['tot']*100:+.1f}% "
            f"Sharpe {fm['sharpe']:.2f} in-mkt {fm['inmkt']*100:.1f}% "
            f"long {fm['longpct']*100:.1f}%  vs shipped {sm['tot']*100:+.1f}% / "
            f"{sm['sharpe']:.2f}")


def incumbents(inst, sid, c):
    """Same-instrument sleeves currently in the paper book (excluding this one)."""
    out = []
    for r in c.execute("SELECT id FROM strategies WHERE status='paper_trading'").fetchall():
        if r['id'] != sid and _infer_instrument(r['id']) == inst:
            out.append(r['id'])
    return out


def _median_bar_days(idx):
    if not isinstance(idx, pd.DatetimeIndex) or len(idx) < 2:
        return None
    diffs = pd.Series(idx).diff().dt.total_seconds().to_numpy()[1:] / 86400.0
    valid = diffs[np.isfinite(diffs) & (diffs > 0)]
    return float(np.median(valid)) if valid.size else None


def _resample_to_trading_day(sig, net):
    """Aggregate intraday bar signals & returns onto OANDA NY trading days.

    OANDA daily/H4/H1 bars open at 21:00 (EDT) / 22:00 (EST) UTC, so shifting
    +3h before `.normalize()` groups every intraday bar into the exact same
    trading day as its corresponding daily bar.
    """
    idx = net.index
    if not isinstance(idx, pd.DatetimeIndex):
        return sig, net
    day = (idx + pd.Timedelta(hours=3)).normalize()
    net_d = (1.0 + net.fillna(0.0)).groupby(day).prod() - 1.0
    sig_al = sig.reindex(idx).fillna(0.0)
    # Daily direction: sign of mean signal over the day; if symmetric flip
    # cancelled to 0 while exposed, fall back to the day's last non-zero bar.
    s_mean = sig_al.groupby(day).mean()
    s_any = (sig_al != 0).groupby(day).any()
    s_last = sig_al.where(sig_al != 0).groupby(day).last().fillna(0.0)
    sig_d = np.sign(s_mean)
    tied = (sig_d == 0) & s_any
    if tied.any():
        sig_d = sig_d.where(~tied, np.sign(s_last))
    return sig_d.astype(float), net_d


def _align_pair_series(sig_a, net_a, sig_b, net_b):
    """Align two sleeves on a common cadence; resample to daily if cross-TF."""
    dt_a = _median_bar_days(net_a.index)
    dt_b = _median_bar_days(net_b.index)
    if dt_a is not None and dt_b is not None:
        a_intraday = dt_a < 0.5
        b_intraday = dt_b < 0.5
        ratio = max(dt_a, dt_b) / max(min(dt_a, dt_b), 1e-9)
        if (a_intraday or b_intraday) and ratio >= 1.5:
            sig_a, net_a = _resample_to_trading_day(sig_a, net_a)
            sig_b, net_b = _resample_to_trading_day(sig_b, net_b)
    return sig_a, net_a, sig_b, net_b


def pair_correlation(sig_a, net_a, sig_b, net_b, min_both=30):
    """Correlation between two sleeves, measured BOTH ways.

    Returns {'full', 'both_in_mkt', 'same_dir', 'n_both'}.

    `full` is the ordinary full-sample correlation of the two net-return series.
    It is the WRONG measure for a selective sleeve: a flat sleeve returns 0 and
    contributes nothing to covariance, so a pair that moves together whenever it
    is exposed reads uncorrelated over a history where it is mostly flat.

    `both_in_mkt` restricts to bars where BOTH sleeves hold a position, and
    `same_dir` is the fraction of those bars where they hold the SAME sign. That
    pair is what the curation decision rests on — it is the condition
    `_corr_scale` acts on live, and it is what settled the 2026-08-01 GBP_USD
    swap (full +0.11/+0.28 vs both-in-market +0.52/+0.64 at 96-97% same-dir).

    `both_in_mkt` is NaN below `min_both` overlapping bars rather than a
    small-sample number that would sort noise to the top of a ranking. Callers
    use 10 for a head-to-head against a named incumbent (where the pair is
    already chosen and any signal is informative) and 30 when RANKING a whole
    book. `same_dir` is still reported below the floor — it is a proportion, not
    a correlation, and stays readable on few bars.

    When comparing sleeves on different granularities (e.g. H4/H1 candidate vs
    D incumbent), both series are compounded to OANDA NY trading days first so
    no intraday bars are dropped and correlation is measured on aligned days.
    """
    sig_a, net_a, sig_b, net_b = _align_pair_series(sig_a, net_a, sig_b, net_b)
    al = pd.DataFrame({'a': net_a, 'b': net_b}).dropna()
    if al.empty:
        return {'full': float('nan'), 'both_in_mkt': float('nan'),
                'same_dir': 0.0, 'n_both': 0}
    sig_b_al = sig_b.reindex(sig_a.index).fillna(0)
    live = (sig_a != 0) & (sig_b_al != 0)
    mask = live.reindex(al.index).fillna(False)
    n_both = int(mask.sum())
    both = (al['a'][mask].corr(al['b'][mask])
            if n_both >= min_both else float('nan'))
    same = float(((np.sign(sig_a) == np.sign(sig_b_al)) & live).sum() / n_both) \
        if n_both else 0.0
    return {'full': float(al['a'].corr(al['b'])), 'both_in_mkt': float(both),
            'same_dir': same, 'n_both': n_both}


def record_evaluation(conn, strategy_id, m, decay, verdict, start, end, notes=None):
    """Append one evaluation row.

    `verdict` is machine-generated and records what the gates measured; `notes`
    is the human conclusion (why it was rejected, what it duplicates, whether the
    instrument is even routable). The table is sealed against UPDATE, so a note
    is fixed at insert — a later opinion is recorded as a NEW evaluation.
    """
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute('''
            INSERT INTO evaluations (
                strategy_id, run_at, window_start, window_end,
                recent_gt, gt_floor, decay_status, near_miss,
                entries_in_window, entries_lifetime, capped_by,
                r12, sharpe, maxdd, inmkt, tot_return,
                verdict, notes, source
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'live')
        ''', (
            strategy_id,
            datetime.now(timezone.utc).isoformat(),
            start, end,
            decay.get('recent_gt'), decay.get('threshold'),
            decay.get('status'),
            1 if decay.get('near_miss') else 0,
            decay.get('in_window'), decay.get('entries'),
            decay.get('capped_by'),
            m.get('r12'), m.get('sharpe'), m.get('maxdd'),
            m.get('inmkt'), m.get('tot'),
            verdict, notes,
        ))
        conn.commit()
    except Exception as e:
        print(f"WARNING: failed to record evaluation: {e}", file=sys.stderr)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('sid')
    ap.add_argument('--split', action='store_true', help='split long vs short P&L')
    ap.add_argument('--book-corr', action='store_true', help='force full-book correlation')
    ap.add_argument('--no-record', action='store_true', help='suppress writing to evaluations table')
    ap.add_argument('--note', default=None,
                    help='free-text conclusion stored on the evaluation row '
                         '(why rejected / what it duplicates / venue blocker)')
    a = ap.parse_args()

    c = _conn()
    st = load(a.sid, c)
    if not st:
        print(f'NOT FOUND: {a.sid}'); return
    print(f"=== {a.sid} ===")
    print(f"status={st['status']}  tf={st['tf']}  archetype={st['arch']}"
          + (f"  instrument2={st['instrument2']}" if st['instrument2'] else ""))
    print(f"rationale: {st['rationale']}")
    sc = lambda x: f'{x:.2f}' if x is not None else 'n/a'
    print(f"IS/WF/HO: {sc(st['is_s'])}/{sc(st['wf'])}/{sc(st['ho'])}   {st['final']}")

    df = build_data(st)
    sig = signal(st, df)
    net = net_returns(st, df, sig)

    # LOOK-AHEAD gate (dev-window data, as the validator runs it)
    ddf = build_data(st, *get_dev_window(st['inst']))
    rate, n = truncation_lookahead_flip_rate(create_strategy_function(st['code']), ddf, st['params'])
    verd = ('n/a (untestable)' if rate is None
            else ('FAIL' if rate > LOOKAHEAD_MAX_FLIP_RATE else 'PASS'))
    print(f">>> LOOK-AHEAD: flip={'n/a' if rate is None else f'{rate:.0%}'} of {n} -> {verd}")

    # A dead feed is invisible in the numbers: the column becomes a constant and
    # the sleeve keeps firing on its other inputs. Any reconstruction built on one
    # is not the strategy's edge — say so, loudly, next to the look-ahead gate.
    stale = stale_feed()
    if stale:
        for _s in stale:
            print(f">>> DATA FRESHNESS: FAIL — {_s}")
        print(">>> DATA FRESHNESS: this reconstruction is UNUSABLE until the feed is restored.")
    else:
        print(">>> DATA FRESHNESS: OK — every referenced supplementary feed is current.")

    hc = hold_cap_check(sig, st['params'])
    if hc:
        print(f">>> HOLD CAP: {hc['param']}={hc['cap']} but longest single-direction "
              f"run is {hc['max_run']} ({hc['over']}/{hc['runs']} runs over) -> {hc['verdict']}")

    print("\n-- reconstruction (full-history, at best_params + live stop) --")
    m = metrics(sig, net, tf=st.get('tf', 'D'))
    decay = recent_entry_decay(sig, net, st['wf'], tf=st.get('tf', 'D'))
    print(_fmt('CAND', m))
    print(_fmt_decay(decay))
    print("per-year:", {int(y): round(x * 100) for y, x in m['yr'].items()})

    ec = entry_conflict_check(st, df)
    print(_fmt_entry_op(ec))
    arm = entry_operator_arm(st, df, sig, net)
    if arm['status'] == 'ok':
        print(_fmt_entry_arm(arm))
    elif arm['status'] == 'not-applicable':
        print('ENTRY-OP  no flipped arm — the shipped operator is already the one the '
              'thesis means; flipping it would score a strategy nobody proposed.')

    entryop = ('DEFECT' if ec['status'] == 'ok' and ec['both'] > 0
               else 'OK' if ec['status'] == 'ok'
               else 'LONGONLY' if ec['status'] == 'long-only' else 'NA')
    lookahead_summary = f"LOOKAHEAD={verd} DECAY={decay['status']} ENTRYOP={entryop}"
    if not a.no_record:
        record_evaluation(c, a.sid, m, decay, lookahead_summary, FULL_START, FULL_END,
                          notes=a.note)

    if a.split:
        print("\n-- long/short split --")
        for name, ss in [('LONG', sig.where(sig > 0, 0)), ('SHORT', sig.where(sig < 0, 0))]:
            print(_fmt(name, metrics(ss, net_returns(st, df, ss), tf=st.get('tf', 'D'))))

    inc = incumbents(st['inst'], a.sid, c)
    if inc and not a.book_corr:
        print(f"\n-- CURATION: {len(inc)} same-instrument incumbent(s) --")
        for iid in inc:
            ist = load(iid, c)
            idf = build_data(ist); isig = signal(ist, idf); inet = net_returns(ist, idf, isig)
            print(_fmt(iid.split('_auto_')[0] + '/' + iid[-3:], metrics(isig, inet, tf=ist.get('tf', 'D'))))
            print("       " + _fmt_decay(recent_entry_decay(isig, inet, ist['wf'], tf=ist.get('tf', 'D'))))
            pc = pair_correlation(sig, net, isig, inet, min_both=10)
            print(f"       corr vs CAND: full {pc['full']:+.2f}  "
                  f"both-in-mkt {pc['both_in_mkt']:+.2f}  same-dir {pc['same_dir']:.0%}")
    else:
        print("\n-- CURATION: new instrument — correlation vs whole book --")
        cors = []
        for r in c.execute("SELECT id FROM strategies WHERE status='paper_trading'").fetchall():
            if r['id'] == a.sid:
                continue
            try:
                bst = load(r['id'], c)
                bsig, bnet = _get_live_sleeve_series(bst)
                _, net_al, _, bnet_al = _align_pair_series(sig, net, bsig, bnet)
                al = pd.DataFrame({'a': net_al, 'b': bnet_al}).dropna()
                if len(al) > 50:
                    cors.append((al['a'].corr(al['b']), r['id'], bst, bsig, bnet))
            except Exception:
                pass
        # Rank on BOTH-IN-MARKET correlation, not full-sample. Full-sample is diluted
        # by the in-market fraction — a flat sleeve contributes 0 to covariance — so a
        # selective pair reads uncorrelated over the full history while going the same
        # way whenever it is actually exposed. Measured 2026-08-04 on the live book:
        # 0 pairs exceed 0.5 full-sample, 12 do both-in-market (worst +0.85 at 100%
        # same-direction). This branch previously reported full-sample ONLY, so the
        # measure that decided the 2026-08-01 GBP_USD swap had to be recalled by hand.
        # The same-instrument branch above has always printed it; this is parity.
        scored = []
        for cr, iid, bst, bsig, bnet in cors:
            # min_both=30, not the incumbent branch's 10: this RANKS a whole book,
            # and a 10-bar correlation would sort noise to the top.
            pc = pair_correlation(sig, net, bsig, bnet, min_both=30)
            scored.append((pc['full'], pc['both_in_mkt'], pc['same_dir'],
                           pc['n_both'], iid, bst, bsig, bnet))
        # NaN both-in-market (too few overlapping bars) sorts last, never first.
        scored.sort(key=lambda x: -(abs(x[1]) if x[1] == x[1] else -1))
        finite = [s[1] for s in scored if s[1] == s[1]]
        print("  top |corr| both-in-mkt:",
              [(round(float(b), 2), _infer_instrument(i)) for _, b, _, _, i, *_ in scored[:5]
               if b == b])
        print("  max |corr|: full %s  both-in-mkt %s" % (
            round(float(max(abs(cr) for cr, *_ in cors)), 2) if cors else 'n/a',
            round(float(max(abs(b) for b in finite)), 2) if finite else 'n/a'))
        for cr, both, sd, n_both, iid, bst, bsig, bnet in scored[:5]:
            bstr = f"{both:+.2f}" if both == both else " n/a"
            print(f"       {_infer_instrument(iid)}/{iid[-3:]} full={cr:+.2f} "
                  f"both-in-mkt={bstr} same-dir={sd:.0%} n={n_both}  " +
                  _fmt_decay(recent_entry_decay(bsig, bnet, bst['wf'], tf=bst.get('tf', 'D'))))


if __name__ == '__main__':
    main()
