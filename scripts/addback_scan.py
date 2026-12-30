#!/usr/bin/env python3
"""Rank every strategy that once cleared validation by its LAST-2-YEARS behaviour.

What it answers: of the passed / fragile / failed_deployed / retired pool, which are
worth adding back to the book now? Nothing here is a gate — it is a shortlist that
still has to go through evaluate_strategy + the holdout before it earns risk.

Method: signals are reconstructed over the FULL history (2015->), so indicator
warmup and every parameter behave exactly as validated; only the METRICS are
sliced to the trailing 24 months. Rebuilding the candles from a 2-year start would
give every long-lookback filter a NaN warmup and score a different strategy.

Per candidate:
  2y sharpe / return / maxDD / in-mkt / entries   — current-regime edge
  RECENT30 decay verdict                          — same one as decay_scan/evaluate
  max |corr| vs each DEPLOYED sleeve (full and both-in-market) — redundancy

Read-only. Writes nothing to pipeline.db.

    ./venv/bin/python scripts/backfill_scan.py [--years 2] [--top 40] [--csv /tmp/x.csv]
"""
import argparse
import csv
import json
import os
import sqlite3
import sys
import traceback
import warnings
from pathlib import Path

warnings.filterwarnings('ignore')
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import numpy as np
import pandas as pd

import evaluate_strategy as E

STATUSES = ('passed', 'passed_but_fragile', 'failed_deployed', 'retired')
# cTrader is the only venue the prop book can route; an instrument missing here can
# still score, but it can never be deployed, so the shortlist must not rank it first.
ROUTABLE = set(json.load(open(ROOT / 'ctrader_symbols.json'))['instruments'])


def load_book(conn):
    """Reconstruct the deployed sleeves once — they are the correlation reference."""
    sids = [r[0] for r in conn.execute(
        "SELECT id FROM strategies WHERE status='paper_trading'")]
    book = {}
    for sid in sids:
        try:
            st = E.load(sid, conn)
            if not st:
                continue
            df = E.build_data(st)
            sig = E.signal(st, df)
            book[sid] = (E.net_returns(st, df, sig), sig)
        except Exception:
            print(f"[book] skip {sid}: {traceback.format_exc().splitlines()[-1]}",
                  file=sys.stderr)
    return book


def tail_sharpe(net, days):
    """Recent health, the window retire decisions were actually made on: a 2y Sharpe
    can stay healthy on an old run while the last six months bleed."""
    if not isinstance(net.index, pd.DatetimeIndex) or net.empty:
        return float('nan')
    sub = net[net.index >= net.index.max() - pd.Timedelta(days=days)]
    sd = sub.std()
    return round(float(sub.mean() / sd * (252 ** 0.5)), 2) if sd and sd > 0 else float('nan')


def corr_vs_book(sig, net, book):
    worst, worst_key = (float('nan'), float('nan'), ''), -1.0
    for sid, (bnet, bsig) in book.items():
        c = E.pair_correlation(sig, net, bsig, bnet, min_both=30)
        full = 0.0 if c['full'] != c['full'] else abs(c['full'])
        both = 0.0 if c['both_in_mkt'] != c['both_in_mkt'] else abs(c['both_in_mkt'])
        if max(full, both) > worst_key:
            worst, worst_key = (full, both, sid), max(full, both)
    return worst


def scan_one(sid, conn, book, years):
    st = E.load(sid, conn)
    if not st:
        return None
    df = E.build_data(st)
    sig = E.signal(st, df)
    net = E.net_returns(st, df, sig)
    cut = net.index.max() - pd.DateOffset(years=years)
    n2, s2 = net[net.index >= cut], sig[sig.index >= cut]
    if len(n2) < 100:
        return None
    m2 = E.metrics(s2, n2, tf=st['tf'])
    mf = E.metrics(sig, net, tf=st['tf'])

    s6, s12 = tail_sharpe(net, 183), tail_sharpe(net, 365)
    decay = E.recent_entry_decay(sig, net, st['wf'], tf=st['tf'])
    full, both, who = corr_vs_book(sig, net, book)
    entries = len(E.distinct_entry_indices(s2))
    rec = dict(
        id=sid, status=st['status'], final=(st['final'] or '')[:4],
        inst=st['inst'], tf=st['tf'], routable=int(st['inst'] in ROUTABLE),
        wf=st['wf'], ho=st['ho'],
        s2=m2['sharpe'], ret2=m2['tot'], dd2=m2['maxdd'], inmkt2=m2['inmkt'],
        long2=m2['longpct'], conc2=m2['conc'], s6=s6, s12=s12,
        ent2=entries, r12=mf['r12'], sharpe_full=mf['sharpe'],
        decay=decay['status'], rgt=decay.get('recent_gt'),
        corr_full=full, corr_both=both, corr_who=who,
    )
    flags = []
    # Gates: what actually disqualifies a sleeve for the prop book.
    if not rec['routable']:
        flags.append('UNROUTABLE')
    if decay['status'] == 'DECAYED':
        flags.append('DECAYED')
    if max(abs(full) if full == full else 0, abs(both) if both == both else 0) > 0.7:
        flags.append('REDUNDANT')
    # Annotations: read these before trusting the Sharpe, they do not auto-reject.
    if m2['sharpe'] < 0.6:
        flags.append('WEAK2Y')
    if m2['maxdd'] < -0.20:
        flags.append('DD2Y')
    # Collapsing now = not a re-add, whatever the 2-year number says.
    if s12 < 0 or s6 < -0.3:
        flags.append('BROKEN6M')
    if m2['longpct'] > 0.85:
        flags.append('LONGONLY')
    # conc on the FULL history: on a 2-year slice the top-2 positive years ARE the
    # whole slice, so a 2y conc reads ~1.0 for anything that made money and says
    # nothing about regime dependence.
    if mf['conc'] > 0.6:
        flags.append('REGIME')
    rec['verdict'] = '|'.join(flags) or 'CLEAN'
    return rec


def self_check():
    # The two things that silently lie in this scan: the recent-health window and
    # the "is it routable" gate. Both are pure functions of a series / a name.
    idx = pd.date_range('2026-01-01', periods=400, freq='D')
    up = pd.Series(0.001, index=idx)
    down = pd.Series(0.001, index=idx)
    down.iloc[-90:] = -0.004
    assert tail_sharpe(up, 183) > 0, 'all-positive series must read positive'
    assert tail_sharpe(down, 183) < 0, 'last-quarter bleed must read negative'
    assert tail_sharpe(down, 365) < 0
    assert 'HK33_HKD' in ROUTABLE and 'SOYBN_USD' not in ROUTABLE, \
        'ctrader_symbols.json is the only source of routability'
    print('[self-check] ok')
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--years', type=float, default=2.0)
    ap.add_argument('--top', type=int, default=40)
    ap.add_argument('--csv', default='/tmp/backfill_scan.csv')
    ap.add_argument('--statuses', default=','.join(STATUSES))
    ap.add_argument('--limit', type=int, default=None)
    ap.add_argument('--self-check', action='store_true',
                    help='assert the gate arithmetic on synthetic series, no DB/network')
    a = ap.parse_args()
    if a.self_check:
        return self_check()

    conn = sqlite3.connect(str(E.DB))
    conn.row_factory = sqlite3.Row
    sts = [s.strip() for s in a.statuses.split(',') if s.strip()]
    q = ','.join('?' * len(sts))
    sids = [r[0] for r in conn.execute(
        f"""SELECT s.id FROM strategies s
            JOIN validation_results v ON v.strategy_id = s.id
            WHERE s.status IN ({q}) AND v.final_status LIKE 'PASS%'
            ORDER BY s.status, s.id""", sts)]
    if a.limit:
        sids = sids[:a.limit]
    print(f"[scan] {len(sids)} candidates, {a.years}y window", flush=True)

    book = load_book(conn)
    print(f"[scan] book reference: {len(book)} deployed sleeves", flush=True)

    rows, bad = [], 0
    for i, sid in enumerate(sids, 1):
        try:
            r = scan_one(sid, conn, book, a.years)
        except Exception:
            bad += 1
            print(f"[scan] {sid} FAILED: {traceback.format_exc().splitlines()[-1]}",
                  file=sys.stderr, flush=True)
            continue
        if r:
            rows.append(r)
        if i % 10 == 0:
            print(f"[scan] {i}/{len(sids)} ok={len(rows)} fail={bad}", flush=True)
    conn.close()

    if not rows:
        print("[scan] nothing reconstructed")
        return 1
    df = pd.DataFrame(rows).sort_values('s2', ascending=False)
    df.to_csv(a.csv, index=False)
    print(f"[scan] wrote {a.csv} ({len(df)} rows, {bad} failed)")

    cols = ['id', 'status', 'inst', 'tf', 's2', 'ret2', 'dd2', 'inmkt2', 'ent2',
            's6', 's12', 'long2', 'conc2', 'decay', 'corr_full', 'corr_both', 'verdict']
    with pd.option_context('display.width', 250, 'display.max_colwidth', 46):
        print('\n=== top by 2y Sharpe ===')
        print(df.head(a.top)[cols].to_string(index=False,
              float_format=lambda x: f'{x:.2f}'))
        # Shortlist = survives the hard gates (routable, not decaying, not redundant).
        hard = ('UNROUTABLE', 'DECAYED', 'REDUNDANT', 'BROKEN6M')
        cand = df[~df.verdict.apply(lambda v: any(h in v.split('|') for h in hard))]
        print(f'\n=== clears the hard gates ({len(cand)}) ===')
        print(cand[cols].to_string(index=False, float_format=lambda x: f'{x:.2f}'))
    return 0


if __name__ == '__main__':
    sys.exit(main())
