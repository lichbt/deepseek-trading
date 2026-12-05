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
from datetime import datetime, timedelta, timezone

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

def build_page(deals, order_owner, pos_owner, names, balance, db=None, now=None):
    """Turn deal history into the page model.

    `deals` is sleeve_prop_pnl.fetch's shape. Duplicate deal ids are collapsed
    because a chunk split can return the same row twice."""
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

    return {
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

    def row(x):
        inst = ' <small>%s</small>' % html.escape(x['instrument']) if x['instrument'] else ''
        return ('<tr><td><b>%s</b>%s</td><td class="num %s">%s</td><td class="num %s">%s</td>'
                '<td class="num">%d</td><td class="num">%s</td><td class="num">%s</td></tr>'
                % (html.escape(x['key']), inst, _class(x['pnl']), _money(x['pnl'], True),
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
        '<div class="sleeve"><div class="sleeve-head"><span class="dot" style="background:%s"></span>'
        '<b>%s</b>%s<span class="%s num">%s</span></div>%s'
        '<div class="sleeve-foot"><span class="%s">%s</span>'
        '<span>%d trades</span></div></div>'
        % (PALETTE[i % len(PALETTE)], html.escape(x['key']),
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
                    '<th>Contribution</th><th>Trades</th><th>First</th><th>Last</th></tr></thead>'
                    '<tbody>%s</tbody></table>' % un_rows)
    empty = ('<p class="note">No closed deals in the window. The account has not traded yet, '
             'or the deal fetch window is too short.</p>' if model['total'] == 0 else '')
    return """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>%(title)s</title>
<style>
:root{--bg:#0b1220;--panel:#111b2e;--line:#243247;--text:#e5edf8;--muted:#8fa3bf;
--green:#4ade80;--red:#f87171;--amber:#fbbf24}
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
.panel{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:16px}
svg.book{display:block;width:100%%;height:auto}
svg.spark{display:block;width:100%%;height:auto;margin:8px 0 5px}
.grid{stroke:#1d2b40;stroke-width:1}.axis{fill:var(--muted);font-size:11px}
.start{stroke:#52637c;stroke-width:1;stroke-dasharray:4 4}
.floor{fill:none;stroke:var(--red);stroke-width:1.2;stroke-dasharray:5 4;opacity:.8}
.area{fill:rgba(74,222,128,.08)}.line{fill:none;stroke:var(--green);stroke-width:2.4;
stroke-linejoin:round;stroke-linecap:round}.tip{fill:var(--green)}
.last{fill:var(--green);font-size:12px;font-weight:600}
.legend{display:flex;gap:18px;color:var(--muted);font-size:12px;margin:10px 2px 0}
.legend i{display:inline-block;width:18px;height:2px;vertical-align:middle;margin-right:6px}
.sleeves{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:10px}
.sleeve{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:12px 13px}
.sleeve-head{display:flex;align-items:center;gap:7px;min-width:0}
.sleeve-head b{font-size:12px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.sleeve-head small,.sleeve-foot{color:var(--muted);font-size:11px}
.sleeve-head .num{margin-left:auto;font-weight:600}
.sleeve-foot{display:flex;gap:10px;justify-content:space-between}
.dot{width:7px;height:7px;border-radius:50%%;flex:none}
.zero{stroke:#2a3b53;stroke-width:1}.spark polyline{fill:none;stroke-width:1.8}
.spark .pos{stroke:var(--green)}.spark .neg{stroke:var(--red)}
table{border-collapse:collapse;width:100%%;background:var(--panel);border:1px solid var(--line);
border-radius:10px;overflow:hidden}
th,td{padding:9px 11px;border-bottom:1px solid var(--line);text-align:left;font-size:12px}
th{color:var(--muted);font-weight:500;text-transform:uppercase;letter-spacing:.06em;font-size:10px}
tbody tr:last-child td{border-bottom:0}td.num,th.num{text-align:right;font-variant-numeric:tabular-nums}
td small, .sleeve small{color:var(--muted);font-weight:400}
.pos{color:var(--green)}.neg{color:var(--red)}.zero{color:var(--muted)}
.note{color:var(--muted);font-size:12px;margin:0 0 12px;max-width:900px}
code{color:var(--amber);font-size:12px}
@media(max-width:600px){main{padding:22px 12px}th,td{padding:8px 7px}}
</style></head><body><main>
<h1>%(title)s</h1>
<div class="meta">cTrader %(account)s · realized from broker deals · %(first)s → %(last)s</div>
<div class="kpis">%(kpis)s</div>
<section class="panel">
%(chart)s
<div class="legend"><span><i style="background:var(--green)"></i>Equity</span>
<span><i style="background:var(--red)"></i>10%% trailing total-DD floor</span></div>
</section>
<p class="note">Equity is reconstructed as current balance minus every deal after the window start.
It is realized equity: open positions are not marked. Sleeve contribution is cumulative net P&amp;L
divided by the book's starting balance, so the attributed contributions plus unattributed rows add
up to the book return. Attribution comes from the <code>fix_&lt;sleeve&gt;</code> clientOrderId on
the entry order, mapped through positionId.</p>
%(empty)s
<h2>Sleeves</h2>
<div class="sleeves">%(sparks)s</div>
<h2>Per-sleeve detail</h2>
<table><thead><tr><th>Sleeve</th><th class="num">Net P&amp;L</th><th class="num">Contribution</th>
<th class="num">Trades</th><th class="num">First</th><th class="num">Last</th></tr></thead>
<tbody>%(rows)s</tbody></table>
%(hist)s
%(un)s
</main></body></html>""" % {
        'title': html.escape(title),
        'account': html.escape(str(model.get('account_id') or 'prop account')),
        'first': first, 'last': last, 'kpis': kpis,
        'chart': _svg_book(model['days'], model['book_equity'], model['floor']),
        'empty': empty, 'sparks': sparks, 'rows': rows, 'hist': hist_block, 'un': un_block,
    }

def _load_json(path):
    payload = json.load(open(path))
    return (payload['deals'], payload.get('order_owner', {}),
            payload.get('pos_owner', {}), payload.get('names', {}),
            float(payload['balance']), payload.get('account_id'))

def write_from_client(client, out, days=365, db=None, title='Prop book equity'):
    """Fetch through an ALREADY-AUTHENTICATED client and write the page.

    The runner calls this on an equity_now trigger so page generation never opens a
    second account session: one process, one cTrader connection. Standalone use of
    main() is fine only with the runner stopped."""
    trader = client.get_trader()
    names = client.get_symbols()
    since_ms = int((datetime.now(timezone.utc) - timedelta(days=days)).timestamp() * 1000)
    deals, order_owner, pos_owner = fetch(client, since_ms, with_positions=True, strict=True)
    model = build_page(deals, order_owner, pos_owner, names, trader['balance'], db=db)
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
    ap.add_argument('--title', default='Prop book equity')
    a = ap.parse_args()

    if a.json_in:
        deals, order_owner, pos_owner, names, balance, account_id = _load_json(a.json_in)
        model = build_page(deals, order_owner, pos_owner, names, balance, db=a.db)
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
        model = build_page(deals, order_owner, pos_owner, names, trader['balance'], db=a.db)
        model['account_id'] = trader['account_id']
        _write_atomic(a.out, render_html(model, title=a.title))
        n = len(deals)

    print('wrote %s | %d deals | net %+.2f | return %+.2f%% | %d sleeves'
          % (os.path.abspath(a.out), n, model['total'], 100.0 * model['return'],
             sum(1 for x in model['series'] if x['attributed'])))

if __name__ == '__main__':
    main()
