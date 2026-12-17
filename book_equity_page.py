#!/usr/bin/env python3
"""Whole-book and per-sleeve equity curves for the cTrader PROP account.

WHY THIS EXISTS. sleeve_equity is the PAPER book and the prop account has no
equity history table: prop_guard persists only the current NAV and the two
anchors. The one durable record of what the prop book actually made is the
broker's deal history, so this page reconstructs the curve from closed deals.

Attribution is by positionId, not the closing orderId: a close deal's order is the
close order, while `fix_<sleeve>` is stamped on the ENTRY order. `fetch(...,
with_positions=True)` returns that mapping. Deals opened before the stamp shipped
land in `unattributed/<SYMBOL>` -- a visible data limit, never silently dropped.

The curve is REALIZED equity (current balance walked backwards over every deal in
the window). It does not value open positions, because the venue keeps no daily
NAV history. A sleeve has no capital account of its own, so its series is its
cumulative P&L expressed as a return contribution to the book -- the contributions
sum to the book return.

    ./venv/bin/python book_equity_page.py --days 365
    ./venv/bin/python book_equity_page.py --out /srv/ctrader/book.html
    ./venv/bin/python book_equity_page.py --json-in /tmp/deals.json   # offline replay

Run this when the prop runner is stopped or flat if you care about not evicting its
account session: the Open API allows one authenticated account session per token.
"""
import argparse
import html
import json
import os
import sqlite3
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from sleeve_prop_pnl import fetch, net_of  # noqa: E402

PALETTE = ('#4ade80', '#60a5fa', '#f472b6', '#fbbf24', '#a78bfa', '#22d3ee',
           '#fb923c', '#84cc16', '#e879f9', '#38bdf8')

def deal_cash(d):
    """Signed cash flow of one deal in deposit currency.

    An OPEN deal's contribution is its commission (normally negative). A CLOSE
    deal's is net_of(), which already carries gross + swap + both commissions. The
    old report summed CLOSE deals only, so entry commission vanished from the
    figure the page is supposed to make visible."""
    return net_of(d) if d['closed'] else (d.get('commission') or 0.0)

def _lookup(mapping, key):
    if key is None:
        return None
    return mapping.get(str(key)) or mapping.get(key)

def _key(deal, order_owner, pos_owner, names):
    cid = _lookup(pos_owner, deal.get('position_id')) or _lookup(order_owner, deal.get('order_id'))
    if cid and str(cid).startswith('fix_'):
        return str(cid)[4:], True
    sym = names.get(deal.get('symbol_id')) or names.get(str(deal.get('symbol_id'))) \
        or ('symbol_%s' % deal.get('symbol_id'))
    return 'unattributed/' + str(sym), False

def _read_strategies(db, where='1=1'):
    if not db or not os.path.exists(db):
        return {}
    conn = None
    try:
        conn = sqlite3.connect(db)
        rows = conn.execute("SELECT id, instrument FROM strategies "
                            "WHERE instrument IS NOT NULL AND " + where).fetchall()
        return {sid: inst for sid, inst in rows}
    except Exception:
        return {}
    finally:
        if conn is not None:
            conn.close()

def _book_sleeves(db):
    """The DEPLOYED book, not just the sleeves that happened to trade.

    A sleeve with no closed deal in the window still belongs on the page at 0.00%.
    Counting only deal-bearing sleeves made a 38-sleeve book render as 24."""
    return _read_strategies(db, "status = 'paper_trading'")

def _instrument_by_sid(db):
    return _read_strategies(db)

def _day(ms):
    return datetime.fromtimestamp(ms / 1000.0, timezone.utc).date()

def _attach_history(model, daily, daily_book, start_balance, backtest=None):
    """Attach daily-$ maps and full (backtest + live) curves to the page model.

    Backtest rows before the first live deal are scaled by a single constant so
    the last backtest equity equals the live starting balance. That makes the
    forward live curve an exact continuation rather than a disconnected chart.
    """
    days = model['days']
    live_first = days[0]
    bt_book, bt_sleeves, bt_meta = {}, {}, None
    if backtest:
        rows = []
        for p in backtest.get('book') or []:
            try:
                d = date.fromisoformat(str(p[0])[:10])
                eq, pnl = float(p[1]), float(p[2])
            except (ValueError, TypeError, IndexError):
                continue
            if d < live_first:
                rows.append((d, eq, pnl))
        if rows:
            rows.sort()
            # Keep the backtest's own $100k sizing untouched — never rescale its
            # dollars to the live account balance. Live deals continue the same
            # dollar P&L axis from the last backtest equity point.
            for d, eq, pnl in rows:
                bt_book[d] = (eq, pnl)
            for sid, pts in (backtest.get('sleeves') or {}).items():
                arr = {}
                for p in pts:
                    try:
                        d = date.fromisoformat(str(p[0])[:10])
                        v = float(p[1])
                    except (ValueError, TypeError, IndexError):
                        continue
                    if d < live_first:
                        arr[d] = arr.get(d, 0.0) + v
                if arr:
                    bt_sleeves[sid] = arr
            bt_meta = {
                'generated_at': backtest.get('generated_at'),
                'start': backtest.get('start'),
                'end': backtest.get('end'),
                'initial_equity': backtest.get('initial_equity'),
                'scale': 1.0,
                'meta': backtest.get('meta') or {},
                'sleeves': sorted(bt_sleeves),
            }

    all_dates = sorted(set(bt_book) | set(days))
    combined = {}

    def add(entity, d, v):
        if abs(v) < 0.004:
            return
        mp = combined.setdefault(entity, {})
        mp[d] = round(mp.get(d, 0.0) + v, 2)

    for d, (_, pnl) in bt_book.items():
        add('BOOK', d, pnl)
    for d, pnl in daily_book.items():
        add('BOOK', d, pnl)
    for x in model['series']:
        key = x['key']
        for d, pnl in bt_sleeves.get(key, {}).items():
            add(key, d, pnl)
        for d, pnl in daily.get(key, {}).items():
            add(key, d, pnl)

    curves = {'BOOK': []}
    for d, (eq, _) in sorted(bt_book.items()):
        curves['BOOK'].append([d.isoformat(), round(eq, 2), 'backtest'])
    # Offset live equity onto the backtest level (keeping live daily dollars
    # actual): equity = last backtest equity + live cumulative P&L.
    live_offset = 0.0
    if bt_book:
        live_offset = bt_book[max(bt_book)][0] - start_balance
    for d, eq in model['book_equity']:
        curves['BOOK'].append([d.isoformat(), round(eq + live_offset, 2), 'live'])
    for x in model['series']:
        key = x['key']
        vals = {}
        vals.update(bt_sleeves.get(key, {}))
        for d, pnl in daily.get(key, {}).items():
            vals[d] = vals.get(d, 0.0) + pnl
        run, curve = 0.0, []
        for d in all_dates:
            run += vals.get(d, 0.0)
            curve.append([d.isoformat(), round(run, 2),
                          'live' if d >= live_first else 'backtest'])
        curves[key] = curve

    daily_iso = {ent: {d.isoformat(): v for d, v in sorted(mp.items())}
                 for ent, mp in combined.items()}
    daily_iso.setdefault('BOOK', {})
    for x in model['series']:
        daily_iso.setdefault(x['key'], {})
    model['curves'] = curves
    model['daily_pnl'] = daily_iso
    model['backtest'] = bt_meta
    model['live_first'] = live_first.isoformat()
    model['live_last'] = days[-1].isoformat()
    if bt_meta:
        bt_dates = sorted(bt_book)
        model['backtest']['first_date'] = bt_dates[0].isoformat()
        model['backtest']['last_date'] = bt_dates[-1].isoformat()
    return model


def build_page(deals, order_owner, pos_owner, names, balance, db=None, now=None,
               backtest=None):
    """Turn deal history into the page model.

    `deals` is sleeve_prop_pnl.fetch's shape. Duplicate deal ids are collapsed
    because a chunk split can return the same row twice.

    `backtest` is the optional payload from scripts/build_book_backtest.py. Its
    rows before the first live deal are rescaled so the last backtest point meets
    the live starting balance, then live broker deals continue the same curve."""
    order_owner = {str(k): v for k, v in (order_owner or {}).items()}
    pos_owner = {str(k): v for k, v in (pos_owner or {}).items()}
    names = {str(k): v for k, v in (names or {}).items()}
    book = _book_sleeves(db)
    inst_by_sid = _instrument_by_sid(db)
    now = now or datetime.now(timezone.utc)

    events, seen = [], set()
    stats = defaultdict(lambda: {'trades': 0, 'first': None, 'last': None})
    for d in deals:
        if d.get('deal_id') in seen:
            continue
        seen.add(d.get('deal_id'))
        ts = (d.get('close_ts') or d.get('exec_ts')) if d['closed'] else d.get('exec_ts')
        if not ts:
            continue
        key, _ = _key(d, order_owner, pos_owner, names)
        amount = deal_cash(d)
        events.append((int(ts), key, amount))
        if d['closed']:
            s = stats[key]
            s['trades'] += 1
            s['first'] = ts if s['first'] is None else min(s['first'], ts)
            s['last'] = ts if s['last'] is None else max(s['last'], ts)

    events.sort(key=lambda e: e[0])
    total = sum(a for _, _, a in events)
    start_balance = float(balance) - total
    if not events:
        first_day = last_day = now.date()
    else:
        first_day, last_day = _day(events[0][0]), _day(events[-1][0])

    days, cur = [], first_day
    while cur <= last_day:
        days.append(cur)
        cur += timedelta(days=1)

    daily = defaultdict(lambda: defaultdict(float))
    daily_book = defaultdict(float)
    for ts, key, amount in events:
        daily[key][_day(ts)] += amount
        daily_book[_day(ts)] += amount

    book_equity, floor, peak, max_dd, run = [], [], start_balance, 0.0, 0.0
    for d in days:
        run += daily_book[d]
        eq = start_balance + run
        peak = max(peak, eq)
        book_equity.append((d, eq))
        floor.append((d, 0.9 * peak))
        max_dd = min(max_dd, eq / peak - 1.0 if peak else 0.0)

    series = []
    for key in sorted(daily, key=lambda k: -sum(daily[k].values())):
        run = 0.0
        curve = []
        for d in days:
            run += daily[key][d]
            curve.append((d, run))
        s = stats[key]
        attributed = not key.startswith('unattributed/')
        series.append({
            'key': key,
            'instrument': book.get(key) or inst_by_sid.get(key, ''),
            'attributed': attributed,
            'book': key in book,
            'pnl': run,
            'contrib': (run / start_balance) if start_balance else 0.0,
            'trades': s['trades'],
            'first': _day(s['first']) if s['first'] else None,
            'last': _day(s['last']) if s['last'] else None,
            'curve': curve,
        })
    # A sleeve that did not trade is still part of the book. Its curve is a flat
    # zero line; its absence would understate the sleeve count and look like a
    # deleted sleeve rather than an idle one.
    traded = {x['key'] for x in series}
    for sid in sorted(set(book) - traded):
        series.append({
            'key': sid, 'instrument': book[sid], 'attributed': True, 'book': True,
            'pnl': 0.0, 'contrib': 0.0, 'trades': 0,
            'first': None, 'last': None,
            'curve': [(d, 0.0) for d in days],
        })

    model = {
        'account_id': None,
        'balance': float(balance),
        'start_balance': start_balance,
        'total': total,
        'return': (total / start_balance) if start_balance else 0.0,
        'max_dd': max_dd,
        'days': days,
        'book_equity': book_equity,
        'floor': floor,
        'series': series,
        'trading_days': len({_day(ts) for ts, _, _ in events}),
        'now': now,
    }
    return _attach_history(model, daily, daily_book, start_balance, backtest)

def _money(v, sign=False):
    return '$' + (f'{v:+,.2f}' if sign else f'{v:,.2f}')

def _pct(v, sign=True):
    return ('%+.2f%%' if sign else '%.2f%%') % (100.0 * v)

def _class(v):
    return 'pos' if v > 0 else ('neg' if v < 0 else 'zero')

def _svg_book(days, equity, floor, width=1000, height=340):
    pad_l, pad_r, pad_t, pad_b = 76, 18, 18, 34
    iw, ih = width - pad_l - pad_r, height - pad_t - pad_b
    ys = [v for _, v in equity] + [v for _, v in floor]
    lo, hi = min(ys), max(ys)
    span = (hi - lo) or max(abs(hi), 1.0) * 0.02
    lo -= span * 0.10
    hi += span * 0.10
    n = max(len(days) - 1, 1)

    def x(i):
        return pad_l + iw * (i / n)

    def y(v):
        return pad_t + ih * (hi - v) / (hi - lo)

    out = ['<svg class="book" viewBox="0 0 %d %d" role="img" aria-label="Book equity curve">'
           % (width, height)]
    for k in range(5):
        v = lo + (hi - lo) * k / 4
        yy = y(v)
        out.append('<line class="grid" x1="%d" y1="%.2f" x2="%d" y2="%.2f"/>'
                   % (pad_l, yy, width - pad_r, yy))
        out.append('<text class="axis" x="%d" y="%.2f" text-anchor="end">%s</text>'
                   % (pad_l - 8, yy + 4, _money(v)))
    last = len(days) - 1
    ticks = [(0, 'start')] if last == 0 else (
        (0, 'start'), (last // 2, 'middle'), (last, 'end'))
    for idx, anchor in ticks:
        out.append('<text class="axis" x="%.2f" y="%d" text-anchor="%s">%s</text>'
                   % (x(idx), height - 10, anchor, days[idx].isoformat()))
    out.append('<line class="start" x1="%d" y1="%.2f" x2="%d" y2="%.2f"/>'
               % (pad_l, y(equity[0][1]), width - pad_r, y(equity[0][1])))
    out.append('<polyline class="floor" points="%s"/>'
               % ' '.join('%.2f,%.2f' % (x(i), y(v)) for i, (_, v) in enumerate(floor)))
    out.append('<polygon class="area" points="%d,%.2f %s %d,%.2f"/>'
               % (pad_l, y(lo), ' '.join('%.2f,%.2f' % (x(i), y(v))
                                         for i, (_, v) in enumerate(equity)),
                  width - pad_r, y(lo)))
    out.append('<polyline class="line" points="%s"/>'
               % ' '.join('%.2f,%.2f' % (x(i), y(v)) for i, (_, v) in enumerate(equity)))
    lx, ly = equity[-1]
    out.append('<circle class="tip" cx="%.2f" cy="%.2f" r="4"><title>%s  %s</title></circle>'
               % (x(len(equity) - 1), y(ly), days[-1].isoformat(), _money(ly)))
    out.append('<text class="last" x="%.2f" y="%.2f" text-anchor="end">%s</text>'
               % (x(len(equity) - 1) - 8, y(ly) - 8, _money(ly)))
    out.append('</svg>')
    return '\n'.join(out)

def _svg_spark(curve, width=260, height=64):
    vals = [v for _, v in curve]
    lo, hi = min(vals + [0.0]), max(vals + [0.0])
    span = (hi - lo) or 1.0
    pad = 6
    n = max(len(vals) - 1, 1)

    def x(i):
        return pad + (width - 2 * pad) * (i / n)

    def y(v):
        return pad + (height - 2 * pad) * (hi - v) / span

    zero = y(0.0)
    out = ['<svg class="spark" viewBox="0 0 %d %d" role="img" aria-label="Sleeve P&L">'
           % (width, height),
           '<line class="zero" x1="%d" y1="%.2f" x2="%d" y2="%.2f"/>'
           % (pad, zero, width - pad, zero)]
    if any(v != 0 for v in vals):
        out.append('<polyline class="%s" points="%s"/>'
                   % ('pos' if vals[-1] >= 0 else 'neg',
                      ' '.join('%.2f,%.2f' % (x(i), y(v)) for i, v in enumerate(vals))))
    out.append('</svg>')
    return '\n'.join(out)

def render_html(model, title='Prop book equity'):
    s = model['series']
    current = [x for x in s if x['attributed'] and x.get('book')]
    historical = [x for x in s if x['attributed'] and not x.get('book')]
    unattributed = [x for x in s if not x['attributed']]
    first = model['days'][0].isoformat()
    last = model['days'][-1].isoformat()
    bt = model.get('backtest')

    def row(x):
        inst = ' <small>%s</small>' % html.escape(x['instrument']) if x['instrument'] else ''
        return ('<tr class="pick" data-entity="%s"><td><b>%s</b>%s</td><td class="num %s">%s</td>'
                '<td class="num %s">%s</td>'
                '<td class="num">%d</td><td class="num">%s</td><td class="num">%s</td></tr>'
                % (html.escape(x['key'], quote=True), html.escape(x['key']), inst,
                   _class(x['pnl']), _money(x['pnl'], True),
                   _class(x['contrib']), _pct(x['contrib']), x['trades'],
                   x['first'].isoformat() if x['first'] else '—',
                   x['last'].isoformat() if x['last'] else '—'))

    rows = ''.join(row(x) for x in current)
    hist_rows = ''.join(row(x) for x in historical)
    un_rows = ''.join(row(x) for x in unattributed)
    cards = [
        ('Book return', _pct(model['return']), _class(model['return'])),
        ('Net P&amp;L', _money(model['total'], True), _class(model['total'])),
        ('Current balance', _money(model['balance']), ''),
        ('Max drawdown', _pct(model['max_dd']), _class(model['max_dd'])),
        ('Sleeves', str(len(current)), ''),
        ('Days', '%s → %s' % (first, last), ''),
    ]
    kpis = ''.join('<div class="kpi"><span>%s</span><b class="%s">%s</b></div>'
                   % (label, cls, value) for label, value, cls in cards)
    sparks = ''.join(
        '<div class="sleeve pick" data-entity="%s"><div class="sleeve-head"><span class="dot" style="background:%s"></span>'
        '<b>%s</b>%s<span class="%s num">%s</span></div>%s'
        '<div class="sleeve-foot"><span class="%s">%s</span>'
        '<span>%d trades</span></div></div>'
        % (html.escape(x['key'], quote=True), PALETTE[i % len(PALETTE)],
           html.escape(x['key']),
           ' <small>%s</small>' % html.escape(x['instrument']) if x['instrument'] else '',
           _class(x['pnl']), _money(x['pnl'], True), _svg_spark(x['curve']),
           _class(x['contrib']), _pct(x['contrib']), x['trades'])
        for i, x in enumerate(current))
    hist_block = ''
    if historical:
        hist_block = ('<h2>Not in current book</h2>'
                      '<p class="note">Closed sleeves with deals in the window. They still '
                      'contribute to the book curve and return, but are excluded from the '
                      'current-sleeve count.</p>'
                      '<table><thead><tr><th>Sleeve</th><th class="num">Net P&amp;L</th>'
                      '<th class="num">Contribution</th><th class="num">Trades</th>'
                      '<th class="num">First</th><th class="num">Last</th></tr></thead>'
                      '<tbody>%s</tbody></table>' % hist_rows)
    un_block = ''
    if unattributed:
        un_block = ('<h2>Unattributed</h2>'
                    '<p class="note">Deals whose orders predate the <code>fix_&lt;sleeve&gt;</code> '
                    'clientOrderId stamp. They are included in the book curve; they are not '
                    'silently dropped.</p>'
                    '<table><thead><tr><th>Symbol / sleeve</th><th>Net P&amp;L</th>'
                    '<th>Contribution</th><th class="num">Trades</th><th>First</th><th>Last</th>'
                    '</tr></thead><tbody>%s</tbody></table>' % un_rows)
    empty = ('<p class="note">No closed deals in the window. The account has not traded yet, '
             'or the deal fetch window is too short.</p>' if model['total'] == 0 else '')

    entities = [{
        'id': 'BOOK', 'label': 'Book', 'instrument': '', 'book': True,
        'curve': model.get('curves', {}).get('BOOK', []),
        'daily': model.get('daily_pnl', {}).get('BOOK', {}),
    }]
    for x in s:
        entities.append({
            'id': x['key'], 'label': x['key'], 'instrument': x['instrument'],
            'book': x.get('book', False), 'attributed': x['attributed'],
            'pnl': round(x['pnl'], 2), 'contrib': x['contrib'],
            'trades': x['trades'],
            'curve': model.get('curves', {}).get(x['key'], []),
            'daily': model.get('daily_pnl', {}).get(x['key'], {}),
        })
    payload = {
        'entities': entities,
        'live_first': model.get('live_first', first),
        'live_last': model.get('live_last', last),
        'backtest': bt,
        'start_balance': model.get('start_balance'),
    }
    payload_json = json.dumps(payload, separators=(',', ':')).replace('</', '<\\/')

    if bt:
        meta_line = ('cTrader %s · backtest %s → %s · live %s → %s'
                     % (html.escape(str(model.get('account_id') or 'prop account')),
                        html.escape(str(bt.get('first_date') or bt.get('start') or '?')),
                        html.escape(str(bt.get('last_date') or bt.get('end') or '?')),
                        html.escape(model.get('live_first', first)),
                        html.escape(model.get('live_last', last))))
    else:
        meta_line = ('cTrader %s · realized from broker deals · %s → %s'
                     % (html.escape(str(model.get('account_id') or 'prop account')),
                        html.escape(first), html.escape(last)))

    page = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>__TITLE__</title>
<style>
:root{--bg:#0b1220;--panel:#111b2e;--line:#243247;--text:#e5edf8;--muted:#8fa3bf;
--green:#4ade80;--red:#f87171;--amber:#fbbf24;--blue:#60a5fa}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);
font:14px/1.45 ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1180px;margin:0 auto;padding:32px 22px 64px}
h1{font-size:24px;letter-spacing:-.02em;margin:0 0 4px}
h2{font-size:15px;font-weight:600;color:var(--muted);text-transform:uppercase;
letter-spacing:.08em;margin:34px 0 12px}
.meta{color:var(--muted);font-size:13px}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(165px,1fr));gap:10px;margin:22px 0 18px}
.kpi{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:12px 14px}
.kpi span{display:block;color:var(--muted);font-size:11px;text-transform:uppercase;letter-spacing:.07em}
.kpi b{display:block;font-size:19px;margin-top:5px;font-variant-numeric:tabular-nums}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:16px;margin-bottom:14px}
.panel-head{display:flex;flex-wrap:wrap;gap:12px;align-items:center;justify-content:space-between;margin-bottom:10px}
.panel-head label{color:var(--muted);font-size:12px;display:flex;gap:8px;align-items:center}
select{background:#0b1220;color:var(--text);border:1px solid var(--line);border-radius:7px;padding:6px 9px;font:inherit;max-width:360px}
.legend{display:flex;gap:18px;color:var(--muted);font-size:12px}
.legend i{display:inline-block;width:18px;height:2px;vertical-align:middle;margin-right:6px}
svg.book{display:block;width:100%;height:auto}
svg.spark{display:block;width:100%;height:auto;margin:8px 0 5px}
.grid{stroke:#1d2b40;stroke-width:1}.axis{fill:var(--muted);font-size:11px}
.start{stroke:#52637c;stroke-width:1;stroke-dasharray:4 4}
.line{fill:none;stroke-width:2.2;stroke-linejoin:round;stroke-linecap:round}
.bt-line{stroke:var(--blue)}.live-line{stroke:var(--green)}
.live-mark{stroke:#52637c;stroke-width:1;stroke-dasharray:4 4}
.tipdot{fill:var(--green)}
.last{fill:var(--green);font-size:12px;font-weight:600}
.chart-wrap{position:relative}
.chart-tip{position:absolute;pointer-events:none;display:none;background:#0b1220;border:1px solid var(--line);border-radius:7px;padding:6px 9px;font-size:11px;white-space:nowrap;z-index:2;color:var(--text)}
.sleeves{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:10px}
.sleeve{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:12px 13px;cursor:pointer}
.sleeve:hover,.pick:hover{background:#162238}
.sleeve-head{display:flex;align-items:center;gap:7px;min-width:0}
.sleeve-head b{font-size:12px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.sleeve-head small,.sleeve-foot{color:var(--muted);font-size:11px}
.sleeve-head .num{margin-left:auto;font-weight:600}
.sleeve-foot{display:flex;gap:10px;justify-content:space-between}
.dot{width:7px;height:7px;border-radius:50%;flex:none}
.zero{stroke:#2a3b53;stroke-width:1}.spark polyline{fill:none;stroke-width:1.8}
.spark .pos{stroke:var(--green)}.spark .neg{stroke:var(--red)}
table{border-collapse:collapse;width:100%;background:var(--panel);border:1px solid var(--line);
border-radius:10px;overflow:hidden}
th,td{padding:9px 11px;border-bottom:1px solid var(--line);text-align:left;font-size:12px}
th{color:var(--muted);font-weight:500;text-transform:uppercase;letter-spacing:.06em;font-size:10px}
tbody tr:last-child td{border-bottom:0}td.num,th.num{text-align:right;font-variant-numeric:tabular-nums}
td small, .sleeve small{color:var(--muted);font-weight:400}
.pos{color:var(--green)}.neg{color:var(--red)}.zero{color:var(--muted)}
.pick{cursor:pointer}
.note{color:var(--muted);font-size:12px;margin:0 0 12px;max-width:900px}
code{color:var(--amber);font-size:12px}
.cal-bar{display:flex;flex-wrap:wrap;align-items:center;gap:10px;margin-bottom:12px}
.cal-bar b{font-size:14px;font-variant-numeric:tabular-nums}
.cal-bar .sp{flex:1}
button.nav,.seg button{background:#0b1220;color:var(--text);border:1px solid var(--line);border-radius:7px;padding:6px 10px;font:inherit;cursor:pointer}
button.nav:hover,.seg button:hover{border-color:#415572}
.seg{display:flex;gap:0}
.seg button{border-radius:0;margin-left:-1px}.seg button:first-child{border-radius:7px 0 0 7px}.seg button:last-child{border-radius:0 7px 7px 0}
.seg button.on{background:#1b2a42;border-color:#415572;color:#fff}
.cal-month{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));gap:5px}
.cal-wd{color:var(--muted);font-size:10px;text-transform:uppercase;letter-spacing:.06em;text-align:center;padding:3px 0}
.cell{min-height:76px;border:1px solid var(--line);border-radius:8px;padding:6px 7px;background:#0e1728;cursor:pointer;display:flex;flex-direction:column;justify-content:space-between}
.cell:hover{border-color:#415572}.cell.out{opacity:.28}
.cell.today{border-color:#415572}
.dn{color:var(--muted);font-size:11px}.dv{font-size:12px;font-weight:600;font-variant-numeric:tabular-nums}
.cal-week{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));gap:8px}
.wday{border:1px solid var(--line);border-radius:9px;padding:10px;background:#0e1728;cursor:pointer;min-height:110px;display:flex;flex-direction:column;justify-content:space-between}
.wday:hover{border-color:#415572}.wday b{font-size:16px;font-variant-numeric:tabular-nums}
.wday .wd{color:var(--muted);font-size:11px}.wday .tot{color:var(--muted);font-size:11px;border-top:1px solid var(--line);padding-top:6px}
.cal-day{display:grid;grid-template-columns:220px 1fr;gap:18px}
.day-card{border:1px solid var(--line);border-radius:10px;padding:16px;background:#0e1728}
.day-card span{color:var(--muted);font-size:11px;text-transform:uppercase;letter-spacing:.06em}
.day-card b{display:block;font-size:28px;margin-top:6px;font-variant-numeric:tabular-nums}
@media(max-width:760px){.cal-day{grid-template-columns:1fr}.cal-week{grid-template-columns:repeat(2,1fr)}.cell{min-height:60px}}
@media(max-width:600px){main{padding:22px 12px}th,td{padding:8px 7px}}
</style></head><body><main>
<h1>__TITLE__</h1>
<div class="meta">__META__</div>
<div class="kpis">__KPIS__</div>
<section class="panel">
<div class="panel-head">
<label>Entity <select id="entity"><option value="BOOK">Book — all sleeves</option>__OPTIONS__</select></label>
<div class="legend"><span><i style="background:var(--blue)"></i>Backtest</span>
<span><i style="background:var(--green)"></i>Live</span></div>
</div>
<div class="chart-wrap" id="chart-wrap">
<svg class="book" id="chart" viewBox="0 0 1000 340" role="img" aria-label="Equity curve"></svg>
<div class="chart-tip" id="chart-tip"></div>
</div>
</section>
<section class="panel">
<div class="cal-bar">
<button class="nav" id="prev" title="Previous">‹</button>
<button class="nav" id="next" title="Next">›</button>
<b id="cal-title"></b>
<span class="sp"></span>
<button class="nav" id="today">Latest</button>
<div class="seg" id="seg">
<button data-view="month">Month</button><button data-view="week">Week</button><button data-view="day">Day</button>
</div>
</div>
<div id="cal"></div>
</section>
<p class="note">Equity is reconstructed as current balance minus every deal after the window start.
It is realized equity: open positions are not marked. Daily returns are dollars booked that day
(entry commission included). Backtest history is the current book replayed through the same
cTrader sizing model; the live continuation starts on the first broker deal and is scaled once
so the two curves meet. Sleeve contribution is cumulative net P&amp;L divided by the book's
starting balance, so the attributed contributions plus unattributed rows add up to the book return.
Attribution comes from the <code>fix_&lt;sleeve&gt;</code> clientOrderId on the entry order, mapped through positionId.</p>
__EMPTY__
<h2>Sleeves</h2>
<div class="sleeves">__SPARKS__</div>
<h2>Per-sleeve detail</h2>
<p class="note">Click a row or sleeve card to show that sleeve's curve and calendar.</p>
<table><thead><tr><th>Sleeve</th><th class="num">Net P&amp;L</th><th class="num">Contribution</th>
<th class="num">Trades</th><th class="num">First</th><th class="num">Last</th></tr></thead>
<tbody>__ROWS__</tbody></table>
__HIST__
__UN__
</main>
<script id="payload" type="application/json">__PAYLOAD__</script>
<script>
const DATA = JSON.parse(document.getElementById('payload').textContent);
const ENT = {};
DATA.entities.forEach(e => { ENT[e.id] = e; });
const fmtMoney = (v, signed) => {
  if (v == null || !isFinite(v)) return '—';
  const a = Math.abs(v).toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2});
  if (v < 0) return '-$' + a;
  return (signed && v > 0 ? '+$' : '$') + a;
};
const cls = v => v > 0 ? 'pos' : (v < 0 ? 'neg' : 'zero');
const parseD = s => { const p = s.split('-').map(Number); return new Date(Date.UTC(p[0], p[1] - 1, p[2])); };
const isoD = d => d.toISOString().slice(0, 10);
const addDays = (d, n) => new Date(d.getTime() + n * 86400000);
const mondayOf = d => { const wd = (d.getUTCDay() + 6) % 7; return addDays(d, -wd); };
const monthDays = (y, m) => new Date(Date.UTC(y, m + 1, 0)).getUTCDate();
const shortD = s => s.slice(5);
const state = {entity: 'BOOK', view: 'month', cursor: null};
const latest = DATA.live_last || isoD(new Date());
state.cursor = parseD(latest);

const options = DATA.entities.slice(1).map(e =>
  `<option value="${e.id.replace(/"/g, '&quot;')}">${e.book ? '' : '· '}${e.label}${e.instrument ? ' — ' + e.instrument : ''}</option>`).join('');
document.getElementById('entity').innerHTML = '<option value="BOOK">Book — all sleeves</option>' + options;

function initState() {
  if (!state.cursor) state.cursor = parseD(latest);
  if (state.view === 'month') state.cursor = new Date(Date.UTC(state.cursor.getUTCFullYear(), state.cursor.getUTCMonth(), 1));
}
function dailyOf(id) { return (ENT[id] && ENT[id].daily) || {}; }

function renderChart() {
  const ent = ENT[state.entity] || ENT.BOOK;
  const curve = ent.curve || [];
  const svg = document.getElementById('chart');
  const tip = document.getElementById('chart-tip');
  svg._pts = [];
  if (curve.length < 2) {
    svg.innerHTML = '<text class="axis" x="500" y="170" text-anchor="middle">no curve yet</text>';
    tip.style.display = 'none';
    return;
  }
  const W = 1000, H = 340, L = 78, R = 16, T = 16, B = 32;
  const iw = W - L - R, ih = H - T - B;
  const vals = curve.map(p => p[1]);
  let lo = Math.min(...vals), hi = Math.max(...vals);
  const span = (hi - lo) || Math.max(Math.abs(hi), 1) * 0.02;
  lo -= span * 0.10; hi += span * 0.10;
  const times = curve.map(p => parseD(p[0]).getTime());
  const tmin = Math.min(...times), tmax = Math.max(...times);
  const X = i => tmin === tmax ? L + iw / 2 : L + iw * (times[i] - tmin) / (tmax - tmin);
  const Y = v => T + ih * (hi - v) / (hi - lo);
  let out = [];
  for (let k = 0; k < 5; k++) {
    const v = lo + (hi - lo) * k / 4, yy = Y(v);
    out.push(`<line class="grid" x1="${L}" y1="${yy.toFixed(2)}" x2="${W - R}" y2="${yy.toFixed(2)}"/>`);
    out.push(`<text class="axis" x="${L - 8}" y="${(yy + 4).toFixed(2)}" text-anchor="end">${fmtMoney(v)}</text>`);
  }
  const tickIdx = [0, Math.floor((curve.length - 1) / 2), curve.length - 1];
  tickIdx.forEach((idx, n) => {
    const anchor = n === 0 ? 'start' : (n === 2 ? 'end' : 'middle');
    out.push(`<text class="axis" x="${X(idx).toFixed(2)}" y="${H - 9}" text-anchor="${anchor}">${curve[idx][0]}</text>`);
  });
  const btPts = [], livePts = [];
  curve.forEach((p, i) => {
    const pt = [X(i), Y(p[1])];
    if (p[2] === 'backtest') btPts.push(pt); else livePts.push(pt);
    svg._pts.push({x: pt[0], y: pt[1], date: p[0], value: p[1], phase: p[2]});
  });
  if (btPts.length && livePts.length) {
    const firstLiveIdx = curve.findIndex(p => p[2] === 'live');
    const lastBt = svg._pts[firstLiveIdx - 1], firstLive = svg._pts[firstLiveIdx];
    if (lastBt && firstLive) {
      btPts.push([firstLive.x, firstLive.y]);
      livePts.unshift([lastBt.x, lastBt.y]);
      const lx = lastBt.x;
      out.push(`<line class="live-mark" x1="${lx.toFixed(2)}" y1="${T}" x2="${lx.toFixed(2)}" y2="${H - B}"/>`);
      out.push(`<text class="axis" x="${(lx + 5).toFixed(2)}" y="${T + 12}">live →</text>`);
    }
  }
  const poly = pts => pts.map(p => `${p[0].toFixed(2)},${p[1].toFixed(2)}`).join(' ');
  if (btPts.length) out.push(`<polyline class="line bt-line" points="${poly(btPts)}"/>`);
  if (livePts.length) out.push(`<polyline class="line live-line" points="${poly(livePts)}"/>`);
  const lastPt = svg._pts[svg._pts.length - 1];
  out.push(`<circle class="tipdot" cx="${lastPt.x.toFixed(2)}" cy="${lastPt.y.toFixed(2)}" r="4"/>`);
  out.push(`<text class="last" x="${(lastPt.x - 8).toFixed(2)}" y="${(lastPt.y - 8).toFixed(2)}" text-anchor="end">${fmtMoney(lastPt.value)}</text>`);
  out.push(`<line id="xhair" class="start" x1="0" y1="${T}" x2="0" y2="${H - B}" style="display:none"/>`);
  svg.innerHTML = out.join('');
  svg.style.cursor = 'crosshair';
  svg.onmousemove = ev => {
    const rect = svg.getBoundingClientRect();
    if (!rect.width) return;
    const px = (ev.clientX - rect.left) / rect.width * W;
    let best = null, bd = 1e9;
    svg._pts.forEach(p => { const d = Math.abs(p.x - px); if (d < bd) { bd = d; best = p; } });
    if (!best) return;
    const xh = document.getElementById('xhair');
    xh.setAttribute('x1', best.x); xh.setAttribute('x2', best.x); xh.style.display = '';
    tip.style.display = 'block';
    tip.innerHTML = `<b>${best.date}</b> · ${fmtMoney(best.value, true)}<br><span class="muted">${best.phase}</span>`;
    const wrap = document.getElementById('chart-wrap').getBoundingClientRect();
    let left = ev.clientX - wrap.left + 12;
    if (left + 180 > wrap.width) left = ev.clientX - wrap.left - 190;
    tip.style.left = Math.max(0, left) + 'px';
    tip.style.top = Math.max(0, ev.clientY - wrap.top - 12) + 'px';
  };
  svg.onmouseleave = () => {
    tip.style.display = 'none';
    const xh = document.getElementById('xhair');
    if (xh) xh.style.display = 'none';
  };
}

function intensity(v, maxAbs) {
  if (!v || !maxAbs) return '';
  const a = Math.min(0.55, 0.10 + 0.45 * Math.abs(v) / maxAbs);
  return v > 0 ? `background:rgba(74,222,128,${a.toFixed(2)})` : `background:rgba(248,113,113,${a.toFixed(2)})`;
}
function renderMonth(daily, ent) {
  const y = state.cursor.getUTCFullYear(), m = state.cursor.getUTCMonth();
  const first = new Date(Date.UTC(y, m, 1));
  const start = mondayOf(first);
  let maxAbs = 0;
  for (let i = 0; i < 42; i++) {
    const ds = isoD(addDays(start, i));
    const v = Math.abs(daily[ds] || 0);
    if (v > maxAbs) maxAbs = v;
  }
  const wd = ['Mon','Tue','Wed','Thu','Fri','Sat','Sun'].map(x => `<div class="cal-wd">${x}</div>`).join('');
  let cells = '';
  for (let i = 0; i < 42; i++) {
    const d = addDays(start, i);
    const ds = isoD(d);
    const out = d.getUTCMonth() !== m;
    const v = daily[ds] || 0;
    cells += `<div class="cell${out ? ' out' : ''}${ds === latest ? ' today' : ''}" data-d="${ds}" style="${intensity(v, maxAbs)}" title="${ds}: ${fmtMoney(v, true)}">
      <span class="dn">${d.getUTCDate()}</span>
      <span class="dv ${cls(v)}">${fmtMoney(v, true)}</span></div>`;
  }
  document.getElementById('cal').innerHTML = `<div class="cal-month">${wd}${cells}</div>`;
}
function renderWeek(daily, ent) {
  const start = mondayOf(state.cursor);
  let total = 0, cells = '';
  const names = ['Mon','Tue','Wed','Thu','Fri','Sat','Sun'];
  for (let i = 0; i < 7; i++) {
    const d = addDays(start, i), ds = isoD(d), v = daily[ds] || 0;
    total += v;
    cells += `<div class="wday" data-d="${ds}">
      <div><span class="wd">${names[i]}</span><br><b>${d.getUTCDate()}</b> <span class="wd">${ds.slice(0,7)}</span></div>
      <div class="dv ${cls(v)}" style="font-size:15px">${fmtMoney(v, true)}</div>
      <div class="tot">${d.getUTCDate()} ${['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'][d.getUTCMonth()]}</div></div>`;
  }
  document.getElementById('cal').innerHTML = `<div class="cal-week">${cells}</div>
    <p class="note" style="margin-top:10px">Week total: <b class="${cls(total)}">${fmtMoney(total, true)}</b> · click a day for detail</p>`;
}
function renderDay(daily, ent) {
  const ds = isoD(state.cursor);
  const v = daily[ds] || 0;
  let rows;
  if (state.entity === 'BOOK') {
    const list = DATA.entities.slice(1).map(e => ({id: e.id, v: (e.daily || {})[ds] || 0}))
      .filter(x => Math.abs(x.v) >= 0.005).sort((a, b) => Math.abs(b.v) - Math.abs(a.v));
    rows = list.length ? `<table><thead><tr><th>Sleeve</th><th class="num">Daily P&amp;L</th></tr></thead><tbody>${
      list.map(x => `<tr class="pick" data-entity="${x.id.replace(/"/g, '&quot;')}"><td>${x.id}</td><td class="num ${cls(x.v)}">${fmtMoney(x.v, true)}</td></tr>`).join('')
    }</tbody></table>` : '<p class="note">No sleeve P&amp;L booked on this day.</p>';
  } else {
    rows = `<p class="note">${ent.label}${ent.instrument ? ' · ' + ent.instrument : ''} · ${(ent.trades != null ? ent.trades + ' live trades total' : '')}</p>`;
  }
  document.getElementById('cal').innerHTML = `<div class="cal-day">
    <div class="day-card"><span>${ent.label} · ${ds}</span><b class="${cls(v)}">${fmtMoney(v, true)}</b></div>
    <div>${rows}</div></div>`;
}
function renderCalendar() {
  const ent = ENT[state.entity] || ENT.BOOK;
  const daily = dailyOf(state.entity);
  initState();
  const y = state.cursor.getUTCFullYear(), m = state.cursor.getUTCMonth();
  const months = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
  let title;
  if (state.view === 'month') {
    title = `${months[m]} ${y}`;
    renderMonth(daily, ent);
  } else if (state.view === 'week') {
    const s = mondayOf(state.cursor), e = addDays(s, 6);
    title = `${isoD(s)} → ${isoD(e)}`;
    renderWeek(daily, ent);
  } else {
    title = isoD(state.cursor);
    renderDay(daily, ent);
  }
  document.getElementById('cal-title').textContent = `${ent.label} · ${title}`;
  document.querySelectorAll('#seg button').forEach(b =>
    b.classList.toggle('on', b.dataset.view === state.view));
}
function renderAll() {
  document.getElementById('entity').value = state.entity;
  renderChart();
  renderCalendar();
  document.querySelectorAll('.pick').forEach(el =>
    el.classList.toggle('active', el.dataset.entity === state.entity));
}
document.getElementById('entity').addEventListener('change', e => {
  state.entity = e.target.value;
  renderAll();
});
document.querySelectorAll('.pick').forEach(el => el.addEventListener('click', () => {
  if (!el.dataset.entity) return;
  state.entity = el.dataset.entity;
  renderAll();
  document.getElementById('chart').scrollIntoView({behavior: 'smooth', block: 'center'});
}));
document.getElementById('prev').addEventListener('click', () => {
  if (state.view === 'month') state.cursor = new Date(Date.UTC(state.cursor.getUTCFullYear(), state.cursor.getUTCMonth() - 1, 1));
  else if (state.view === 'week') state.cursor = addDays(state.cursor, -7);
  else state.cursor = addDays(state.cursor, -1);
  renderCalendar();
});
document.getElementById('next').addEventListener('click', () => {
  if (state.view === 'month') state.cursor = new Date(Date.UTC(state.cursor.getUTCFullYear(), state.cursor.getUTCMonth() + 1, 1));
  else if (state.view === 'week') state.cursor = addDays(state.cursor, 7);
  else state.cursor = addDays(state.cursor, 1);
  renderCalendar();
});
document.getElementById('today').addEventListener('click', () => {
  state.cursor = parseD(latest); initState(); renderCalendar();
});
document.getElementById('seg').addEventListener('click', e => {
  const b = e.target.closest('button[data-view]');
  if (!b) return;
  state.view = b.dataset.view; initState(); renderCalendar();
});
document.getElementById('cal').addEventListener('click', e => {
  const cell = e.target.closest('[data-d]');
  if (cell) {
    state.cursor = parseD(cell.dataset.d);
    if (state.view !== 'day') state.view = 'day';
    renderCalendar();
    return;
  }
  const pick = e.target.closest('.pick');
  if (pick && pick.dataset.entity) { state.entity = pick.dataset.entity; renderAll(); }
});
renderAll();
</script>
</body></html>"""
    options = ''.join('<option value="%s">%s%s</option>'
                      % (html.escape(x['key'], quote=True),
                         '' if x.get('book') else '· ',
                         html.escape(x['key'])) for x in s)
    page = (page.replace('__TITLE__', html.escape(title))
            .replace('__META__', meta_line)
            .replace('__KPIS__', kpis)
            .replace('__OPTIONS__', options)
            .replace('__SPARKS__', sparks)
            .replace('__ROWS__', rows)
            .replace('__HIST__', hist_block)
            .replace('__UN__', un_block)
            .replace('__EMPTY__', empty)
            .replace('__PAYLOAD__', payload_json))
    return page


def _load_json(path):
    payload = json.load(open(path))
    return (payload['deals'], payload.get('order_owner', {}),
            payload.get('pos_owner', {}), payload.get('names', {}),
            float(payload['balance']), payload.get('account_id'))

def load_backtest(path):
    """Load a scripts/build_book_backtest.py snapshot; None if absent/unreadable."""
    if not path or not os.path.exists(path):
        return None
    try:
        return json.load(open(path))
    except Exception:
        return None


def write_from_client(client, out, days=365, db=None, title='Prop book equity',
                      backtest=None):
    """Fetch through an ALREADY-AUTHENTICATED client and write the page.

    The runner calls this on an equity_now trigger and after the daily pass so page
    generation never opens a second account session: one process, one cTrader
    connection. Standalone use of main() is fine only with the runner stopped."""
    trader = client.get_trader()
    names = client.get_symbols()
    since_ms = int((datetime.now(timezone.utc) - timedelta(days=days)).timestamp() * 1000)
    deals, order_owner, pos_owner = fetch(client, since_ms, with_positions=True, strict=True)
    model = build_page(deals, order_owner, pos_owner, names, trader['balance'], db=db,
                       backtest=backtest)
    model['account_id'] = trader['account_id']
    _write_atomic(out, render_html(model, title=title))
    return model

def _write_atomic(path, text):
    out = os.path.abspath(path)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    tmp = out + '.tmp'
    open(tmp, 'w').write(text)
    os.replace(tmp, out)

def _save_json(path, deals, order_owner, pos_owner, names, balance, account_id):
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    json.dump({
        'fetched_at': datetime.now(timezone.utc).isoformat(),
        'account_id': account_id,
        'balance': balance,
        'names': {str(k): v for k, v in names.items()},
        'order_owner': {str(k): v for k, v in order_owner.items()},
        'pos_owner': {str(k): v for k, v in pos_owner.items()},
        'deals': deals,
    }, open(path, 'w'), indent=1)

def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--days', type=int, default=365,
                    help='deal lookback window (default 365 days)')
    ap.add_argument('--since', help='window start date (YYYY-MM-DD), overrides --days')
    ap.add_argument('--db', default=os.path.join(ROOT, 'pipeline.db'),
                    help='book DB, for sleeve instrument labels')
    ap.add_argument('--out', default='book_equity.html', help='HTML output path')
    ap.add_argument('--json-in', help='render from a previous --json-out cache (no broker call)')
    ap.add_argument('--json-out', help='save the raw deal payload here')
    ap.add_argument('--backtest-json', help='backtest snapshot from scripts/build_book_backtest.py')
    ap.add_argument('--title', default='Prop book equity')
    a = ap.parse_args()
    backtest = load_backtest(a.backtest_json) if a.backtest_json else None

    if a.json_in:
        deals, order_owner, pos_owner, names, balance, account_id = _load_json(a.json_in)
        model = build_page(deals, order_owner, pos_owner, names, balance, db=a.db,
                           backtest=backtest)
        model['account_id'] = account_id
        _write_atomic(a.out, render_html(model, title=a.title))
        n = len(deals)
    else:
        import ctrader_client
        client = ctrader_client.get_client().start()
        trader = client.get_trader()
        names = client.get_symbols()
        if a.since:
            start = datetime.strptime(a.since, '%Y-%m-%d').replace(tzinfo=timezone.utc)
            since_ms = int(start.timestamp() * 1000)
        else:
            since_ms = int((datetime.now(timezone.utc) - timedelta(days=a.days)).timestamp() * 1000)
        deals, order_owner, pos_owner = fetch(client, since_ms, with_positions=True, strict=True)
        if a.json_out:
            _save_json(a.json_out, deals, order_owner, pos_owner, names,
                       trader['balance'], trader['account_id'])
        model = build_page(deals, order_owner, pos_owner, names, trader['balance'],
                           db=a.db, backtest=backtest)
        model['account_id'] = trader['account_id']
        _write_atomic(a.out, render_html(model, title=a.title))
        n = len(deals)

    print('wrote %s | %d deals | net %+.2f | return %+.2f%% | %d sleeves'
          % (os.path.abspath(a.out), n, model['total'], 100.0 * model['return'],
             sum(1 for x in model['series'] if x['attributed'])))

if __name__ == '__main__':
    main()
