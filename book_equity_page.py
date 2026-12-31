#!/usr/bin/env python3
"""Whole-book and per-sleeve equity page for the cTrader PROP account.

WHY THIS EXISTS. `sleeve_equity` tracks the OANDA paper book, while the cTrader
prop account has no historical NAV table — only broker deals and the current
prop_guard snapshot. This page reconstructs REALIZED equity from broker deals
(walking backwards from current broker balance) and separates:

  Actual Account   = all broker deals (active + removed + unattributed)
  Current Book     = live deals from currently deployed sleeves only
  Removed Impact   = live deals from sleeves since retired from the book
  Unattributed     = deals without a `fix_<sleeve>` stamp

so removing or adding sleeves is immediately visible on both the equity curve
and the summary KPIs:

  Actual Net P&L = Current Book P&L + Removed Sleeves P&L + Unattributed P&L

Backtest history (from scripts/build_book_backtest.py) is NEVER stitched onto
the live dollar balance with an artificial offset. Instead, Live view stays on
real account dollars (with an optional rebased Current-Book backtest overlay
starting at the exact same live starting balance), while Backtest view shows
the full simulated history on its own $100k scale.

    ./venv/bin/python book_equity_page.py --days 365
    ./venv/bin/python book_equity_page.py --out /srv/ctrader/data/book_equity.html
    ./venv/bin/python book_equity_page.py --json-in /tmp/deals.json   # offline replay

Run standalone main() only when the prop runner is stopped: cTrader Open API
allows one authenticated account session per token. In production the runner
calls write_from_client() via `touch /srv/ctrader/data/equity_now`.
"""
import argparse
import html
import json
import os
import re
import sqlite3
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from sleeve_prop_pnl import fetch, net_of  # noqa: E402

_SID_RE = re.compile(r'\b[a-z0-9]+_auto_\d{8}_\d{6}_i\d+\b')
_LOG_LINE_RE = re.compile(
    r'^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)\s+(.*?)\s*\|\s*book=(\S+)\s*$'
)
_REMOVE_CNT_RE = re.compile(r'\b(?:remove|removed|retire|retired)\s+(\d+)\b', re.I)
_ADD_CNT_RE = re.compile(r'\b(?:add|added|promote|promoted)\s+(\d+)\b', re.I)
_NOOP_REASON_RE = re.compile(
    r'^(?:code-only|verify deploy|verify live reload|rotate oanda_api_token)', re.I
)


def deal_cash(d):
    """Signed cash flow of one deal in deposit currency.

    An OPEN deal's contribution is its commission (normally negative). A CLOSE
    deal's is net_of(), which already carries gross + swap + both commissions.
    """
    return net_of(d) if d['closed'] else (d.get('commission') or 0.0)


def _lookup(mapping, key):
    if key is None:
        return None
    val = mapping.get(str(key))
    return val if val is not None else mapping.get(key)


def _key(deal, order_owner, pos_owner, names):
    """Attribute a deal to a sleeve, preferring any `fix_<sleeve>` stamp.

    Checking both position_id and order_id for a `fix_` prefix prevents a
    broker-assigned numeric clientOrderId on a close/SL order from shadowing
    the stamped entry order.
    """
    for cid in (_lookup(pos_owner, deal.get('position_id')),
                _lookup(order_owner, deal.get('order_id'))):
        if cid and str(cid).startswith('fix_'):
            return str(cid)[4:], True
    sym = (names.get(deal.get('symbol_id'))
           or names.get(str(deal.get('symbol_id')))
           or ('symbol_%s' % deal.get('symbol_id')))
    return 'unattributed/' + str(sym), False


def _read_strategies(db, where='1=1'):
    if not db or not os.path.exists(db):
        return {}
    conn = None
    try:
        conn = sqlite3.connect(db)
        rows = conn.execute(
            "SELECT id, instrument FROM strategies "
            "WHERE instrument IS NOT NULL AND " + where
        ).fetchall()
        return {sid: inst for sid, inst in rows}
    except Exception:
        return {}
    finally:
        if conn is not None:
            conn.close()


def _read_start_dates(db):
    """Read live_status.start_date (YYYY-MM-DD) for sleeves in the book DB."""
    if not db or not os.path.exists(db):
        return {}
    conn = None
    try:
        conn = sqlite3.connect(db)
        rows = conn.execute(
            "SELECT strategy_id, start_date FROM live_status "
            "WHERE start_date IS NOT NULL"
        ).fetchall()
        out = {}
        for sid, dt in rows:
            s = str(dt)[:10]
            if len(s) == 10:
                out[sid] = s
        return out
    except Exception:
        return {}
    finally:
        if conn is not None:
            conn.close()


def _book_sleeves(db):
    """The currently deployed prop book (`status = 'paper_trading'`)."""
    return _read_strategies(db, "status = 'paper_trading'")


def _instrument_by_sid(db):
    return _read_strategies(db)


def _day(ms):
    return datetime.fromtimestamp(ms / 1000.0, timezone.utc).date()


def load_backtest(path):
    """Load a scripts/build_book_backtest.py snapshot; None if absent/unreadable."""
    if not path or not os.path.exists(path):
        return None
    try:
        return json.load(open(path))
    except Exception:
        return None


def load_guard_state(path):
    """Load prop_guard_state_ctrader.json for live NAV / unrealized P&L context."""
    if not path or not os.path.exists(path):
        return None
    try:
        data = json.load(open(path))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def parse_deploy_log(text):
    """Parse deploy_book_local.log into normalized book-change events.

    Extracts sleeve composition changes (book size transitions, explicit
    added/removed sleeve IDs/counts) and sizing changes, while skipping
    operational no-ops (restarts, deploy-path checks, token rotations).
    """
    events = []
    prev_book = None
    for raw in (text or '').splitlines():
        m = _LOG_LINE_RE.match(raw.strip())
        if not m:
            continue
        at, reason, book_tok = m.group(1), m.group(2).strip(), m.group(3)
        dt = at[:10]
        book_after = int(book_tok) if book_tok.isdigit() else prev_book
        if _NOOP_REASON_RE.search(reason):
            if book_after is not None:
                prev_book = book_after
            continue

        sids = _SID_RE.findall(reason)
        low = reason.lower()
        is_rollback = 'rollback' in low
        is_sizing = (book_tok == 'unchanged'
                     and any(k in low for k in ('base_risk', 'book_scale', 'scale', 'carry scope')))
        book_changed = (
            book_after is not None
            and prev_book is not None
            and book_after != prev_book
        )
        has_sleeve_words = any(
            k in low for k in ('add ', 'remove', 'retire', 'promote', 'cutover', 'rollback', 'swap')
        )

        if not book_changed and not is_sizing and not (book_tok.isdigit() and has_sleeve_words):
            if book_after is not None:
                prev_book = book_after
            continue

        added, removed = [], []
        if is_rollback:
            removed = list(sids)
        elif sids:
            if any(k in low for k in ('retire', 'remove')) and not any(k in low for k in ('add', 'promote')):
                removed = list(sids)
            else:
                added = list(sids)

        rem_m = _REMOVE_CNT_RE.search(reason)
        add_m = _ADD_CNT_RE.search(reason)
        removed_count = int(rem_m.group(1)) if rem_m else len(removed)
        added_count = int(add_m.group(1)) if add_m else len(added)
        if book_changed and prev_book is not None:
            delta = book_after - prev_book
            if removed_count == 0 and added_count == 0:
                if delta > 0:
                    added_count = delta
                elif delta < 0:
                    removed_count = -delta
            elif removed_count > 0 and added_count < delta + removed_count:
                added_count = delta + removed_count
            elif added_count > 0 and removed_count < added_count - delta:
                removed_count = added_count - delta

        events.append({
            'at': at,
            'date': dt,
            'kind': 'sizing' if (is_sizing and not book_changed) else 'book',
            'added': added,
            'removed': removed,
            'added_count': added_count,
            'removed_count': removed_count,
            'book_before': prev_book,
            'book_after': book_after,
            'reason': reason,
            'source': 'deploy_log',
        })
        if book_after is not None:
            prev_book = book_after
    return events


def load_book_changes(changelog_path=None, deploy_log_path=None):
    """Load structured book_changelog.json and backfill older deploys from deploy_book_local.log."""
    structured = []
    if changelog_path and os.path.exists(changelog_path):
        try:
            raw = json.load(open(changelog_path))
            if isinstance(raw, list):
                for item in raw:
                    if not isinstance(item, dict) or not item.get('date'):
                        continue
                    added = list(item.get('added') or [])
                    removed = list(item.get('removed') or [])
                    structured.append({
                        'at': str(item.get('at') or (str(item['date']) + 'T00:00:00Z')),
                        'date': str(item['date'])[:10],
                        'kind': item.get('kind') or 'book',
                        'added': added,
                        'removed': removed,
                        'added_count': int(item.get('added_count', len(added))),
                        'removed_count': int(item.get('removed_count', len(removed))),
                        'book_before': item.get('book_before'),
                        'book_after': item.get('book_after'),
                        'reason': str(item.get('reason') or ''),
                        'source': 'changelog',
                    })
        except Exception:
            pass

    seen_structured = {(e['date'], e.get('book_after'), e['kind']) for e in structured}
    merged = list(structured)
    if deploy_log_path and os.path.exists(deploy_log_path):
        try:
            for ev in parse_deploy_log(open(deploy_log_path).read()):
                key = (ev['date'], ev.get('book_after'), ev['kind'])
                if key not in seen_structured:
                    merged.append(ev)
        except Exception:
            pass
    merged.sort(key=lambda e: (e['date'], e['at']))
    return merged


def _max_dd(curve):
    peak = None
    mdd = 0.0
    for _, eq in curve:
        if peak is None or eq > peak:
            peak = eq
        if peak and peak > 0:
            mdd = min(mdd, eq / peak - 1.0)
    return mdd


def _downsample_weekly(pts):
    """Keep weekly (last point per ISO week) + first and last point for compact UI curves."""
    if len(pts) <= 320:
        return pts
    out = [pts[0]]
    last_wk = None
    for p in pts[1:-1]:
        d = date.fromisoformat(p[0])
        wk = d.isocalendar()[:2]
        if wk != last_wk:
            out.append(p)
            last_wk = wk
        else:
            out[-1] = p
    if out[-1][0] != pts[-1][0]:
        out.append(pts[-1])
    return out


def _build_backtest_view(backtest, live_first, live_last, start_balance, current_book_sids):
    """Prepare clean, un-stitched backtest data and a rebased live-window reference.

    Never offsets live equity onto a 6-year compounded backtest dollar level.
    Instead:
      - `curve`: full simulated equity on the backtest's own $100k scale.
      - `live_ref`: current-book backtest over [live_first .. live_last],
        rebased multiplicatively to start at `start_balance` on `live_first`.
      - `stale_added` / `stale_removed`: highlights when book_backtest.json no
        longer matches the deployed sleeves after an add/remove.
    """
    if not backtest:
        return None
    rows = []
    for p in backtest.get('book') or []:
        try:
            d = date.fromisoformat(str(p[0])[:10])
            eq, pnl = float(p[1]), float(p[2])
        except (ValueError, TypeError, IndexError):
            continue
        rows.append((d, eq, pnl))
    if not rows:
        return None
    rows.sort(key=lambda r: r[0])

    # Rebased live-window reference: anchor on the last backtest point strictly
    # BEFORE live_first (matching start_balance, which precedes live_first deals),
    # falling back to the first point >= live_first if no prior point exists.
    anchor = None
    for d, eq, _ in rows:
        if d < live_first:
            anchor = (d, eq)
        else:
            break
    if anchor is None:
        for d, eq, _ in rows:
            if d >= live_first:
                anchor = (d, eq)
                break

    live_ref = []
    bt_live_return = None
    if anchor and anchor[1] > 0 and start_balance > 0:
        anchor_eq = anchor[1]
        in_win = [(d, eq) for d, eq, _ in rows if live_first <= d <= live_last]
        if in_win:
            if in_win[0][0] > live_first:
                live_ref.append([live_first.isoformat(), round(start_balance, 2)])
            for d, eq in in_win:
                rebased = start_balance * (eq / anchor_eq)
                ds = d.isoformat()
                if live_ref and live_ref[-1][0] == ds:
                    live_ref[-1][1] = round(rebased, 2)
                else:
                    live_ref.append([ds, round(rebased, 2)])
            bt_live_return = (in_win[-1][1] / anchor_eq) - 1.0

    # Per-sleeve cumulative backtest curves (downsampled weekly to stay tiny)
    sleeve_bt = {}
    bt_daily_sleeves = {}
    for sid, pts in (backtest.get('sleeves') or {}).items():
        day_map = {}
        for p in pts:
            try:
                ds = str(p[0])[:10]
                date.fromisoformat(ds)
                v = float(p[1])
            except (ValueError, TypeError, IndexError):
                continue
            day_map[ds] = day_map.get(ds, 0.0) + v
        if not day_map:
            continue
        bt_daily_sleeves[sid] = day_map
        run = 0.0
        cum = []
        for ds in sorted(day_map):
            run += day_map[ds]
            cum.append([ds, round(run, 2)])
        sleeve_bt[sid] = {
            'total': round(run, 2),
            'curve': _downsample_weekly(cum),
        }

    meta = backtest.get('meta') or {}
    bt_sids = set(meta.get('sleeves') or sleeve_bt.keys())
    cur_sids = set(current_book_sids or [])
    stale_added = sorted(cur_sids - bt_sids) if (cur_sids and bt_sids) else []
    stale_removed = sorted(bt_sids - cur_sids) if (cur_sids and bt_sids) else []

    full_curve = [[d.isoformat(), round(eq, 2)] for d, eq, _ in rows]
    bt_daily_book = {d.isoformat(): round(pnl, 2) for d, _, pnl in rows if abs(pnl) >= 0.005}
    return {
        'generated_at': backtest.get('generated_at'),
        'start': backtest.get('start'),
        'end': backtest.get('end'),
        'first_date': rows[0][0].isoformat(),
        'last_date': rows[-1][0].isoformat(),
        'initial_equity': float(backtest.get('initial_equity') or rows[0][1]),
        'end_equity': round(rows[-1][1], 2),
        'curve': full_curve,
        'live_ref': live_ref,
        'live_return': bt_live_return,
        'meta': meta,
        'summary': meta.get('summary') or {},
        'sleeve_count': len(bt_sids),
        'stale_added': stale_added,
        'stale_removed': stale_removed,
        'sleeves': sleeve_bt,
        '_daily_book': bt_daily_book,
        '_daily_sleeves': bt_daily_sleeves,
    }


def _enrich_changes(changes, days, book_equity, daily_book, daily_by_key, series_by_key):
    """Attach equity-before, period P&L after, and added/removed sleeve P&L to each change."""
    if not changes:
        return []
    eq_by_day = {d.isoformat(): eq for d, eq in book_equity}
    live_first = days[0].isoformat()
    live_last = days[-1].isoformat()

    def eq_before(ds):
        # Equity at the end of the day strictly before ds, else start of live window.
        prior = [d for d in eq_by_day if d < ds]
        if prior:
            return eq_by_day[prior[-1]]
        return eq_by_day.get(live_first, 0.0)

    enriched = []
    # Only keep events relevant to the live window (or within 30d before live_first)
    cutoff = (days[0] - timedelta(days=30)).isoformat()
    relevant = [c for c in changes if c['date'] >= cutoff]
    for idx, c in enumerate(relevant):
        ds = c['date']
        # Next strictly later change date so same-day batch adds share the period window
        next_ds = None
        for nxt in relevant[idx + 1:]:
            if nxt['date'] > ds:
                next_ds = nxt['date']
                break
        # Actual book P&L in [ds, next_ds)
        period_pnl = 0.0
        since_pnl = 0.0
        for d, pnl in daily_book.items():
            d_iso = d.isoformat()
            if d_iso >= ds:
                since_pnl += pnl
                if next_ds is None or d_iso < next_ds:
                    period_pnl += pnl

        added_pnl = 0.0
        for sid in c.get('added') or []:
            for d, pnl in daily_by_key.get(sid, {}).items():
                if d.isoformat() >= ds:
                    added_pnl += pnl

        removed_pnl = 0.0
        for sid in c.get('removed') or []:
            if sid in series_by_key:
                removed_pnl += series_by_key[sid]['pnl']

        enriched.append({
            'at': c.get('at', ds),
            'date': ds,
            'kind': c.get('kind', 'book'),
            'added': list(c.get('added') or []),
            'removed': list(c.get('removed') or []),
            'added_count': int(c.get('added_count', len(c.get('added') or []))),
            'removed_count': int(c.get('removed_count', len(c.get('removed') or []))),
            'book_before': c.get('book_before'),
            'book_after': c.get('book_after'),
            'reason': c.get('reason', ''),
            'in_live': live_first <= ds <= live_last,
            'eq_before': round(eq_before(ds), 2),
            'period_pnl': round(period_pnl, 2),
            'since_pnl': round(since_pnl, 2),
            'added_pnl': round(added_pnl, 2) if c.get('added') else None,
            'removed_pnl': round(removed_pnl, 2) if c.get('removed') else None,
        })
    return enriched


def build_page(deals, order_owner, pos_owner, names, balance, db=None, now=None,
               backtest=None, changes=None, guard_state=None):
    """Turn broker deal history into the prop book equity page model.

    Reconstructs:
      - Actual Account equity (every broker deal in the window, ending at `balance`)
      - Current Book equity (live deals of currently deployed sleeves only)
      - Removed Sleeves impact (live deals of sleeves no longer in the book)
      - Unattributed deals impact (deals without a `fix_<sleeve>` stamp)
      - Book-change timeline (sleeve adds/removes & period P&L impact)
      - Optional un-stitched backtest & rebased live-window reference
    """
    order_owner = {str(k): v for k, v in (order_owner or {}).items()}
    pos_owner = {str(k): v for k, v in (pos_owner or {}).items()}
    names = {str(k): v for k, v in (names or {}).items()}
    book = _book_sleeves(db)
    inst_by_sid = _instrument_by_sid(db)
    start_dates = _read_start_dates(db)
    has_book_db = bool(book)
    now = now or datetime.now(timezone.utc)

    # Backfill join dates from changelog when live_status.start_date is missing.
    for ev in (changes or []):
        for sid in ev.get('added') or []:
            start_dates.setdefault(sid, ev['date'])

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
    daily_active = defaultdict(float)
    daily_removed = defaultdict(float)
    daily_unattr = defaultdict(float)

    def _status_of(key):
        if key.startswith('unattributed/'):
            return 'unattributed'
        if not has_book_db or key in book:
            return 'active'
        return 'removed'

    for ts, key, amount in events:
        day = _day(ts)
        daily[key][day] += amount
        daily_book[day] += amount
        st = _status_of(key)
        if st == 'active':
            daily_active[day] += amount
        elif st == 'removed':
            daily_removed[day] += amount
        else:
            daily_unattr[day] += amount

    book_equity, current_book_equity, removed_cum, unattr_cum, floor = [], [], [], [], []
    run_all = run_act = run_rem = run_un = 0.0
    peak = start_balance
    max_dd = 0.0
    for d in days:
        run_all += daily_book[d]
        run_act += daily_active[d]
        run_rem += daily_removed[d]
        run_un += daily_unattr[d]
        eq = start_balance + run_all
        peak = max(peak, eq)
        book_equity.append((d, eq))
        current_book_equity.append((d, start_balance + run_act))
        removed_cum.append((d, run_rem))
        unattr_cum.append((d, run_un))
        floor.append((d, 0.9 * peak))
        max_dd = min(max_dd, eq / peak - 1.0 if peak else 0.0)

    current_book_max_dd = _max_dd(current_book_equity)

    series = []
    for key in sorted(daily, key=lambda k: -sum(daily[k].values())):
        run = 0.0
        curve = []
        for d in days:
            run += daily[key][d]
            curve.append((d, run))
        s = stats[key]
        attributed = not key.startswith('unattributed/')
        in_book = key in book
        status = _status_of(key)
        first_d = _day(s['first']) if s['first'] else None
        last_d = _day(s['last']) if s['last'] else None
        series.append({
            'key': key,
            'instrument': book.get(key) or inst_by_sid.get(key, ''),
            'attributed': attributed,
            'book': in_book,
            'status': status,
            'joined': start_dates.get(key) or (first_d.isoformat() if first_d else None),
            'pnl': run,
            'contrib': (run / start_balance) if start_balance else 0.0,
            'trades': s['trades'],
            'first': first_d,
            'last': last_d,
            'curve': curve,
        })

    traded = {x['key'] for x in series}
    for sid in sorted(set(book) - traded):
        series.append({
            'key': sid,
            'instrument': book[sid],
            'attributed': True,
            'book': True,
            'status': 'active',
            'joined': start_dates.get(sid),
            'pnl': 0.0,
            'contrib': 0.0,
            'trades': 0,
            'first': None,
            'last': None,
            'curve': [(d, 0.0) for d in days],
        })

    series_by_key = {x['key']: x for x in series}
    bt_view = _build_backtest_view(
        backtest, first_day, last_day, start_balance, sorted(book)
    )
    enriched_changes = _enrich_changes(
        changes or [], days, book_equity, daily_book, daily, series_by_key
    )

    # Sparse daily_pnl maps (live dates only for clean reconciliation; backtest stays separate)
    daily_iso = {
        'BOOK': {d.isoformat(): round(v, 2) for d, v in sorted(daily_book.items()) if abs(v) >= 0.005},
        'CURRENT_BOOK': {d.isoformat(): round(v, 2) for d, v in sorted(daily_active.items()) if abs(v) >= 0.005},
        'REMOVED': {d.isoformat(): round(v, 2) for d, v in sorted(daily_removed.items()) if abs(v) >= 0.005},
    }
    for x in series:
        k = x['key']
        daily_iso[k] = {
            d.isoformat(): round(v, 2)
            for d, v in sorted(daily.get(k, {}).items())
            if abs(v) >= 0.005
        }

    # Optional live NAV / floating P&L from prop_guard_state
    nav_info = None
    if isinstance(guard_state, dict) and guard_state.get('last_nav') is not None:
        try:
            last_nav = float(guard_state['last_nav'])
            nav_info = {
                'last_nav': round(last_nav, 2),
                'open_pnl': round(last_nav - float(balance), 2),
                'start_nav': float(guard_state['start_nav']) if guard_state.get('start_nav') else None,
                'peak_nav': float(guard_state['peak_nav']) if guard_state.get('peak_nav') else None,
                'last_updated': guard_state.get('last_updated'),
            }
        except (TypeError, ValueError):
            nav_info = None

    model = {
        'account_id': None,
        'balance': float(balance),
        'start_balance': start_balance,
        'total': total,
        'return': (total / start_balance) if start_balance else 0.0,
        'max_dd': max_dd,
        'current_book_pnl': run_act,
        'current_book_return': (run_act / start_balance) if start_balance else 0.0,
        'current_book_max_dd': current_book_max_dd,
        'removed_pnl': run_rem,
        'removed_return': (run_rem / start_balance) if start_balance else 0.0,
        'unattributed_pnl': run_un,
        'unattributed_return': (run_un / start_balance) if start_balance else 0.0,
        'has_book_db': has_book_db,
        'days': days,
        'live_first': first_day.isoformat(),
        'live_last': last_day.isoformat(),
        'book_equity': book_equity,
        'current_book_equity': current_book_equity,
        'removed_cum': removed_cum,
        'unattr_cum': unattr_cum,
        'floor': floor,
        'series': series,
        'daily_pnl': daily_iso,
        'backtest': bt_view,
        'changes': enriched_changes,
        'guard_state': nav_info,
        'trading_days': len({_day(ts) for ts, _, _ in events}),
        'now': now,
    }
    return model


def _money(v, sign=False):
    if v is None:
        return '—'
    if v < 0:
        return '-$' + f'{abs(v):,.2f}'
    return ('+$' if sign and v > 0 else '$') + f'{v:,.2f}'


def _pct(v, sign=True):
    return ('%+.2f%%' if sign else '%.2f%%') % (100.0 * v)


def _class(v):
    return 'pos' if v > 0 else ('neg' if v < 0 else 'zero')


def _svg_mini_spark(curve, width=88, height=24):
    vals = [v for _, v in curve]
    lo, hi = min(vals + [0.0]), max(vals + [0.0])
    span = (hi - lo) or 1.0
    pad = 3
    n = max(len(vals) - 1, 1)

    def x(i):
        return pad + (width - 2 * pad) * (i / n)

    def y(v):
        return pad + (height - 2 * pad) * (hi - v) / span

    zero = y(0.0)
    out = [
        '<svg class="mspark" viewBox="0 0 %d %d" width="%d" height="%d" aria-hidden="true">'
        % (width, height, width, height),
        '<line class="zero" x1="%d" y1="%.2f" x2="%d" y2="%.2f"/>'
        % (pad, zero, width - pad, zero),
    ]
    if any(abs(v) > 1e-9 for v in vals):
        # Downsample very long curves so the inline spark stays tiny
        step = max(1, len(vals) // 45)
        idxs = list(range(0, len(vals), step))
        if idxs[-1] != len(vals) - 1:
            idxs.append(len(vals) - 1)
        pts = ' '.join('%.1f,%.1f' % (x(i), y(vals[i])) for i in idxs)
        out.append('<polyline class="%s" points="%s"/>'
                   % ('pos' if vals[-1] >= 0 else 'neg', pts))
    out.append('</svg>')
    return ''.join(out)


def render_html(model, title='Prop book equity'):
    s = model['series']
    active = [x for x in s if x['status'] == 'active']
    removed = [x for x in s if x['status'] == 'removed']
    unattributed = [x for x in s if x['status'] == 'unattributed']
    first = model['live_first']
    last = model['live_last']
    bt = model.get('backtest')
    changes = model.get('changes') or []
    nav = model.get('guard_state')
    has_book_db = model.get('has_book_db', False)

    # KPI 1: Balance + optional live NAV
    bal_sub = 'Start %s' % _money(model['start_balance'])
    if nav:
        bal_sub += ' · NAV %s (%s open)' % (
            _money(nav['last_nav']), _money(nav['open_pnl'], True)
        )

    # KPI 2: Actual Net P&L (reconciles to broker balance)
    act_val = '%s <small>%s</small>' % (_money(model['total'], True), _pct(model['return']))
    act_sub = 'Max DD %s · all broker deals' % _pct(model['max_dd'])

    # KPI 3: Current Book Only
    cur_label = 'Current book (%d)' % len(active) if has_book_db else 'Attributed sleeves (%d)' % len(active)
    cur_val = '%s <small>%s</small>' % (
        _money(model['current_book_pnl'], True), _pct(model['current_book_return'])
    )
    cur_sub = 'Max DD %s · active sleeves only' % _pct(model['current_book_max_dd'])

    # KPI 4: Removed + Unattributed impact
    drag_pnl = model['removed_pnl'] + model['unattributed_pnl']
    drag_ret = model['removed_return'] + model['unattributed_return']
    drag_parts = []
    if removed:
        drag_parts.append('%d removed %s' % (len(removed), _money(model['removed_pnl'], True)))
    if unattributed:
        drag_parts.append('unattr %s' % _money(model['unattributed_pnl'], True))
    drag_sub = ' · '.join(drag_parts) if drag_parts else 'No removed or unattributed deals'

    cards = [
        ('Account balance', _money(model['balance']), '', bal_sub),
        ('Actual net P&amp;L', act_val, _class(model['total']), act_sub),
        (cur_label, cur_val, _class(model['current_book_pnl']), cur_sub),
        ('Removed &amp; other', '%s <small>%s</small>' % (_money(drag_pnl, True), _pct(drag_ret)),
         _class(drag_pnl), drag_sub),
    ]
    kpis = ''.join(
        '<div class="kpi"><span class="k-lbl">%s</span>'
        '<b class="%s">%s</b><span class="k-sub">%s</span></div>'
        % (label, cls, value, sub)
        for label, value, cls, sub in cards
    )

    # Stale backtest warning banner (when sleeves were added/removed after backtest snapshot)
    stale_banner = ''
    if bt and (bt.get('stale_added') or bt.get('stale_removed')):
        parts = []
        if bt['stale_added']:
            parts.append('+%d added' % len(bt['stale_added']))
        if bt['stale_removed']:
            parts.append('-%d removed' % len(bt['stale_removed']))
        stale_banner = (
            '<div class="banner warn">Backtest snapshot (%s) differs from current book (%s). '
            'Rebuild with <code>build_book_backtest.py</code> to refresh the Backtest view.</div>'
            % (html.escape(str(bt.get('end') or '?')), ', '.join(parts))
        )

    # Empty state note
    empty = (
        '<div class="banner">No closed deals in the window. The account has not traded yet, '
        'or the deal lookback window is too short.</div>'
        if model['total'] == 0 and not any(x['trades'] for x in s) else ''
    )

    # Book changes table HTML (newest first)
    changes_section = ''
    if changes:
        c_rows = []
        for c in reversed(changes):
            badges = []
            if c['added_count']:
                badges.append('<span class="tag add">+%d</span>' % c['added_count'])
            if c['removed_count']:
                badges.append('<span class="tag rem">-%d</span>' % c['removed_count'])
            if c['kind'] == 'sizing' and not badges:
                badges.append('<span class="tag sz">sizing</span>')
            names_bits = []
            if c['added']:
                names_bits.append('<span class="pos">+%s</span>' % ', '.join(html.escape(x) for x in c['added']))
            if c['removed']:
                names_bits.append('<span class="neg">-%s</span>' % ', '.join(html.escape(x) for x in c['removed']))
            detail = '<div class="c-sids">%s</div>' % ' · '.join(names_bits) if names_bits else ''
            sz_txt = (
                '%s → %s' % (c['book_before'], c['book_after'])
                if c['book_before'] is not None and c['book_after'] is not None and c['book_before'] != c['book_after']
                else (str(c['book_after']) if c['book_after'] is not None else '—')
            )
            c_rows.append(
                '<tr class="pick-day%s" data-day="%s">'
                '<td class="mono nowrap">%s</td>'
                '<td class="num mono nowrap">%s</td>'
                '<td class="nowrap">%s</td>'
                '<td class="num %s">%s</td>'
                '<td class="num %s">%s</td>'
                '<td>%s%s</td></tr>'
                % (
                    ' chg-extra' if len(c_rows) >= 6 else '',
                    html.escape(c['date'], quote=True),
                    html.escape(c['date']),
                    html.escape(sz_txt),
                    ' '.join(badges) or '—',
                    _class(c['period_pnl']), _money(c['period_pnl'], True),
                    _class(c['since_pnl']), _money(c['since_pnl'], True),
                    html.escape(c['reason']),
                    detail,
                )
            )
        more_btn = (
            ' <button class="btn" id="chg-more" data-total="%d">Show all %d</button>'
            % (len(changes), len(changes))
            if len(changes) > 6 else ''
        )
        changes_section = (
            '<section class="panel">'
            '<div class="sec-head"><h2>Book changes (adds &amp; removes)</h2>'
            '<div class="ctrl-right"><span class="muted">%d events · click a row to inspect that day</span>%s</div></div>'
            '<div class="tbl-wrap"><table id="chg-tbl"><thead><tr>'
            '<th>Date</th><th class="num">Sleeves</th><th>Delta</th>'
            '<th class="num">Period P&amp;L</th><th class="num">Since change</th><th>Note</th>'
            '</tr></thead><tbody>%s</tbody></table></div></section>'
            % (len(changes), more_btn, ''.join(c_rows))
        )

    # Pre-rendered initial sleeves rows (also re-sorted/filtered cleanly by JS)
    def _sleeve_row(x):
        badge_cls = {'active': 'st-act', 'removed': 'st-rem', 'unattributed': 'st-un'}[x['status']]
        badge_lbl = {'active': 'Active', 'removed': 'Removed', 'unattributed': 'Unattr'}[x['status']]
        inst = ' <small>%s</small>' % html.escape(x['instrument']) if x['instrument'] else ''
        if x['first'] and x['last']:
            span_txt = '%s → %s' % (x['first'].isoformat()[5:], x['last'].isoformat()[5:])
        elif x['joined']:
            span_txt = 'added %s · idle' % x['joined'][5:]
        else:
            span_txt = 'idle'
        return (
            '<tr class="pick srow" data-entity="%s" data-status="%s" data-search="%s" '
            'data-pnl="%.4f" data-trades="%d" data-last="%s">'
            '<td><span class="tag %s">%s</span> <b>%s</b>%s</td>'
            '<td class="spark-td">%s</td>'
            '<td class="num %s">%s</td>'
            '<td class="num %s">%s</td>'
            '<td class="num">%d</td>'
            '<td class="num mono muted">%s</td></tr>'
            % (
                html.escape(x['key'], quote=True),
                x['status'],
                html.escape((x['key'] + ' ' + x['instrument']).lower(), quote=True),
                x['pnl'],
                x['trades'],
                x['last'].isoformat() if x['last'] else '',
                badge_cls, badge_lbl,
                html.escape(x['key']), inst,
                _svg_mini_spark(x['curve']),
                _class(x['pnl']), _money(x['pnl'], True),
                _class(x['contrib']), _pct(x['contrib']),
                x['trades'],
                html.escape(span_txt),
            )
        )

    sleeve_rows = ''.join(_sleeve_row(x) for x in s)

    # Compact JSON payload for client-side chart + calendar + filtering
    live_dates = [d.isoformat() for d in model['days']]
    bt_payload = None
    if bt:
        bt_payload = {
            'start': bt['start'],
            'end': bt['end'],
            'first_date': bt['first_date'],
            'last_date': bt['last_date'],
            'generated_at': bt['generated_at'],
            'initial_equity': bt['initial_equity'],
            'end_equity': bt['end_equity'],
            'curve': bt['curve'],
            'live_ref': bt['live_ref'],
            'live_return': bt['live_return'],
            'summary': bt['summary'],
            'sleeve_count': bt['sleeve_count'],
            'stale_added': bt['stale_added'],
            'stale_removed': bt['stale_removed'],
        }

    sleeves_payload = []
    bt_sleeves = (bt or {}).get('sleeves') or {}
    for x in s:
        sid = x['key']
        sb = bt_sleeves.get(sid)
        sleeves_payload.append({
            'id': sid,
            'instrument': x['instrument'],
            'status': x['status'],
            'book': x['book'],
            'attributed': x['attributed'],
            'joined': x['joined'],
            'pnl': round(x['pnl'], 2),
            'contrib': round(x['contrib'], 6),
            'trades': x['trades'],
            'first': x['first'].isoformat() if x['first'] else None,
            'last': x['last'].isoformat() if x['last'] else None,
            'daily': model['daily_pnl'].get(sid, {}),
            'bt_total': sb['total'] if sb else None,
            'bt_curve': sb['curve'] if sb else None,
        })

    payload = {
        'live_first': first,
        'live_last': last,
        'start_balance': round(model['start_balance'], 2),
        'balance': round(model['balance'], 2),
        'has_book_db': has_book_db,
        'book': {
            'dates': live_dates,
            'actual': [round(eq, 2) for _, eq in model['book_equity']],
            'current': [round(eq, 2) for _, eq in model['current_book_equity']],
            'removed': [round(v, 2) for _, v in model['removed_cum']],
            'daily': model['daily_pnl'].get('BOOK', {}),
            'daily_current': model['daily_pnl'].get('CURRENT_BOOK', {}),
            'daily_removed': model['daily_pnl'].get('REMOVED', {}),
        },
        'backtest': bt_payload,
        'changes': changes,
        'sleeves': sleeves_payload,
    }
    payload_json = json.dumps(payload, separators=(',', ':')).replace('</', '<\\/')

    meta_parts = [
        'cTrader %s' % html.escape(str(model.get('account_id') or 'prop account')),
        'Live %s → %s' % (html.escape(first), html.escape(last)),
        '%d active sleeves' % len(active),
    ]
    if removed:
        meta_parts.append('%d removed' % len(removed))
    if bt:
        meta_parts.append('Backtest %s → %s' % (
            html.escape(str(bt['first_date'])), html.escape(str(bt['last_date']))
        ))
    meta_line = ' · '.join(meta_parts)

    page = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>__TITLE__</title>
<style>
:root{--bg:#0b1220;--panel:#111b2e;--panel2:#0e1728;--line:#22314a;--text:#e6eef9;
--muted:#8ba0bd;--green:#4ade80;--red:#f87171;--amber:#fbbf24;--blue:#60a5fa;--purple:#a78bfa}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:14px/1.45 ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1140px;margin:0 auto;padding:28px 20px 60px}
header{display:flex;flex-wrap:wrap;align-items:baseline;justify-content:space-between;gap:8px;margin-bottom:18px}
h1{font-size:22px;letter-spacing:-.02em;margin:0}
h2{font-size:13px;font-weight:600;color:var(--muted);text-transform:uppercase;letter-spacing:.08em;margin:0}
.meta{color:var(--muted);font-size:12px}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:10px;margin-bottom:14px}
.kpi{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:13px 15px}
.k-lbl{display:block;color:var(--muted);font-size:11px;text-transform:uppercase;letter-spacing:.07em}
.kpi b{display:block;font-size:20px;margin:4px 0 3px;font-variant-numeric:tabular-nums}
.kpi b small{font-size:13px;font-weight:500;opacity:.88;margin-left:4px}
.k-sub{display:block;color:var(--muted);font-size:11px;font-variant-numeric:tabular-nums}
.banner{background:var(--panel);border:1px solid var(--line);border-radius:9px;padding:10px 13px;margin-bottom:14px;font-size:12px;color:var(--muted)}
.banner.warn{border-color:rgba(251,191,36,.45);color:#fde68a;background:rgba(251,191,36,.07)}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:15px 16px;margin-bottom:14px}
.panel-head,.sec-head{display:flex;flex-wrap:wrap;gap:10px;align-items:center;justify-content:space-between;margin-bottom:10px}
.ctrl-left,.ctrl-right{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
select,input.search{background:var(--bg);color:var(--text);border:1px solid var(--line);border-radius:7px;padding:6px 9px;font:inherit;font-size:12px}
select{max-width:340px}
input.search{width:210px}
button.btn,.seg button{background:var(--bg);color:var(--text);border:1px solid var(--line);border-radius:7px;padding:5px 10px;font:inherit;font-size:12px;cursor:pointer}
button.btn:hover,.seg button:hover{border-color:#445a7c}
.seg{display:inline-flex}
.seg button{border-radius:0;margin-left:-1px}
.seg button:first-child{border-radius:7px 0 0 7px;margin-left:0}
.seg button:last-child{border-radius:0 7px 7px 0}
.seg button.on{background:#1b2c47;border-color:#4d678f;color:#fff}
.toggles{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-bottom:10px;font-size:12px;color:var(--muted)}
.pill{display:inline-flex;align-items:center;gap:6px;background:var(--panel2);border:1px solid var(--line);border-radius:999px;padding:4px 10px;cursor:pointer;user-select:none;font-size:11px;color:var(--text)}
.pill.off{opacity:.45}
.pill i{display:inline-block;width:14px;height:2px;border-radius:2px}
.pill i.dash{border-top:2px dashed;height:0;background:none!important}
.pill i.dot{border-top:2px dotted;height:0;background:none!important}
.pill i.pin{width:2px;height:11px}
.info-strip{display:flex;flex-wrap:wrap;gap:14px;align-items:center;background:var(--panel2);border:1px solid var(--line);border-radius:8px;padding:8px 12px;margin-bottom:10px;font-size:12px}
.chart-wrap{position:relative}
svg.book{display:block;width:100%;height:auto}
.grid{stroke:#1c2a40;stroke-width:1}
.axis{fill:var(--muted);font-size:11px;font-variant-numeric:tabular-nums}
.ref-line{stroke:#334663;stroke-width:1;stroke-dasharray:4 4}
.line{fill:none;stroke-width:2.2;stroke-linejoin:round;stroke-linecap:round}
.line-actual{stroke:var(--green)}
.line-actual.neg-line{stroke:var(--red)}
.line-current{stroke:var(--blue);stroke-dasharray:6 4;stroke-width:1.9}
.line-bt{stroke:var(--purple);stroke-dasharray:3 4;stroke-width:1.7;opacity:.9}
.line-bt-full{stroke:var(--blue);stroke-width:2.1}
.chg-line{stroke:rgba(251,191,36,.42);stroke-width:1;stroke-dasharray:3 3}
.chg-dot{fill:var(--amber)}
.live-shade{fill:rgba(74,222,128,.07)}
.xhair{stroke:#64748b;stroke-width:1;stroke-dasharray:3 3}
.end-lbl{font-size:11px;font-weight:600;font-variant-numeric:tabular-nums;paint-order:stroke;stroke:var(--panel);stroke-width:4px;stroke-linejoin:round}
.nowrap{white-space:nowrap}
tr.chg-extra{display:none}
#chg-tbl.expanded tr.chg-extra{display:table-row}
.chart-tip{position:absolute;pointer-events:none;display:none;background:#080e1a;border:1px solid #354b6e;border-radius:8px;padding:8px 10px;font-size:11px;line-height:1.5;white-space:nowrap;z-index:5;box-shadow:0 8px 24px rgba(0,0,0,.45)}
.tbl-wrap{overflow-x:auto}
table{border-collapse:collapse;width:100%}
th,td{padding:8px 10px;border-bottom:1px solid var(--line);text-align:left;font-size:12px}
th{color:var(--muted);font-weight:500;text-transform:uppercase;letter-spacing:.06em;font-size:10px;white-space:nowrap}
th.sort{cursor:pointer}
th.sort:hover{color:var(--text)}
tbody tr:last-child td{border-bottom:0}
tbody tr.pick:hover,tbody tr.pick-day:hover{background:#16233b;cursor:pointer}
tbody tr.active-row{background:#192946}
tfoot td{border-top:1px solid #334766;font-weight:600;background:var(--panel2)}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
td small{color:var(--muted);font-weight:400}
.mono{font-variant-numeric:tabular-nums;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:11px}
.pos{color:var(--green)}.neg{color:var(--red)}.zero,.muted{color:var(--muted)}
.tag{display:inline-block;font-size:10px;font-weight:600;padding:1px 6px;border-radius:5px;letter-spacing:.02em;vertical-align:middle}
.tag.st-act,.tag.add{background:rgba(74,222,128,.14);color:var(--green)}
.tag.st-rem,.tag.rem{background:rgba(248,113,113,.15);color:var(--red)}
.tag.st-un,.tag.sz{background:rgba(251,191,36,.15);color:var(--amber)}
.c-sids{font-size:11px;margin-top:2px;font-family:ui-monospace,SFMono-Regular,Menlo,monospace}
.spark-td{width:96px;padding-top:4px;padding-bottom:4px}
svg.mspark{display:block}
.mspark .zero{stroke:#2a3b53;stroke-width:1}
.mspark polyline{fill:none;stroke-width:1.6}
.mspark .pos{stroke:var(--green)}.mspark .neg{stroke:var(--red)}
.cal-bar{display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin-bottom:10px}
.cal-bar b{font-size:13px;font-variant-numeric:tabular-nums}
.cal-bar .sp{flex:1}
.cal-month{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));gap:4px}
.cal-wd{color:var(--muted);font-size:10px;text-transform:uppercase;text-align:center;padding:2px 0}
.cell{min-height:60px;border:1px solid var(--line);border-radius:7px;padding:5px 6px;background:var(--panel2);cursor:pointer;display:flex;flex-direction:column;justify-content:space-between}
.cell:hover{border-color:#445a7c}.cell.out{opacity:.26}.cell.today{border-color:var(--blue)}.cell.has-chg{box-shadow:inset 0 2px 0 var(--amber)}
.dn{color:var(--muted);font-size:10px;display:flex;justify-content:space-between;align-items:center}
.chg-pip{width:5px;height:5px;border-radius:50%;background:var(--amber);display:inline-block}
.dv{font-size:11px;font-weight:600;font-variant-numeric:tabular-nums}
.cal-week{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));gap:6px}
.wday{border:1px solid var(--line);border-radius:8px;padding:9px;background:var(--panel2);cursor:pointer;min-height:92px;display:flex;flex-direction:column;justify-content:space-between}
.wday:hover{border-color:#445a7c}
.cal-day{display:grid;grid-template-columns:230px 1fr;gap:14px}
.day-card{border:1px solid var(--line);border-radius:9px;padding:13px;background:var(--panel2)}
.day-card span{color:var(--muted);font-size:11px;text-transform:uppercase;letter-spacing:.06em}
.day-card b{display:block;font-size:24px;margin:5px 0 8px;font-variant-numeric:tabular-nums}
.day-sub{font-size:11px;color:var(--muted);line-height:1.6}
footer.note{color:var(--muted);font-size:11px;line-height:1.55;margin-top:6px;max-width:940px}
code{color:var(--amber);font-size:11px}
@media(max-width:760px){.cal-day{grid-template-columns:1fr}.cal-week{grid-template-columns:repeat(2,1fr)}.cell{min-height:50px}}
</style></head><body><main>
<header>
  <h1>__TITLE__</h1>
  <div class="meta">__META__</div>
</header>
<div class="kpis">__KPIS__</div>
__STALE__
__EMPTY__
<section class="panel">
  <div class="panel-head">
    <div class="ctrl-left">
      <button class="btn" id="back-book" style="display:none">← Book</button>
      <select id="entity" aria-label="Select book or sleeve"></select>
    </div>
    <div class="ctrl-right">
      <div class="seg" id="range-seg">
        <button data-range="live">Live</button>
        <button data-range="90d">90D</button>
        <button data-range="30d">30D</button>
        <button data-range="backtest" id="btn-bt">Backtest</button>
      </div>
    </div>
  </div>
  <div class="toggles" id="chart-toggles"></div>
  <div class="info-strip" id="info-strip" style="display:none"></div>
  <div class="chart-wrap" id="chart-wrap">
    <svg class="book" id="chart" viewBox="0 0 1000 320" role="img" aria-label="Equity curve"></svg>
    <div class="chart-tip" id="chart-tip"></div>
  </div>
</section>
__CHANGES__
<section class="panel">
  <div class="cal-bar">
    <h2>Daily P&amp;L</h2>
    <button class="btn" id="prev" title="Previous">‹</button>
    <button class="btn" id="next" title="Next">›</button>
    <b id="cal-title"></b>
    <span class="sp"></span>
    <button class="btn" id="today">Latest</button>
    <div class="seg" id="cal-seg">
      <button data-view="month">Month</button>
      <button data-view="week">Week</button>
      <button data-view="day">Day</button>
    </div>
  </div>
  <div id="cal"></div>
</section>
<section class="panel">
  <div class="sec-head">
    <h2>Sleeves</h2>
    <div class="ctrl-right">
      <div class="seg" id="tab-seg">
        <button data-tab="active">Active (__N_ACTIVE__)</button>
        <button data-tab="removed">Removed (__N_REMOVED__)</button>
        <button data-tab="unattributed">Unattr (__N_UNATTR__)</button>
        <button data-tab="all">All (__N_ALL__)</button>
      </div>
      <input class="search" id="search" type="search" placeholder="Filter sleeve or instrument…">
    </div>
  </div>
  <div class="tbl-wrap">
    <table id="sleeves-tbl">
      <thead><tr>
        <th class="sort" data-sort="id">Sleeve</th>
        <th>Live curve</th>
        <th class="num sort" data-sort="pnl">Net P&amp;L</th>
        <th class="num sort" data-sort="pnl">Contrib</th>
        <th class="num sort" data-sort="trades">Trades</th>
        <th class="num sort" data-sort="last">Span</th>
      </tr></thead>
      <tbody id="sleeves-body">__SLEEVE_ROWS__</tbody>
      <tfoot id="sleeves-foot"></tfoot>
    </table>
  </div>
</section>
<footer class="note">
  Realized equity walks backwards from the current cTrader balance over closed deals plus entry commissions
  (open positions are not marked on the curve). <b>Actual Account</b> includes every sleeve that traded during the
  window; <b>Current Book</b> isolates currently deployed sleeves so the gap shows the exact P&amp;L impact of removed
  sleeves and unattributed deals. Attribution reads <code>fix_&lt;sleeve&gt;</code> on the entry order via positionId.
</footer>
</main>
<script id="payload" type="application/json">__PAYLOAD__</script>
<script>
const DATA = JSON.parse(document.getElementById('payload').textContent);
const SLEEVES = {};
DATA.sleeves.forEach(s => { SLEEVES[s.id] = s; });
const CHG_BY_DATE = {};
(DATA.changes || []).forEach(c => {
  (CHG_BY_DATE[c.date] = CHG_BY_DATE[c.date] || []).push(c);
});

const fmtMoney = (v, signed) => {
  if (v == null || !isFinite(v)) return '—';
  const a = Math.abs(v).toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2});
  if (v < 0) return '-$' + a;
  return (signed && v > 0 ? '+$' : '$') + a;
};
const fmtPct = v => v == null || !isFinite(v) ? '—' : ((v >= 0 ? '+' : '') + (v * 100).toFixed(2) + '%');
const cls = v => v > 0 ? 'pos' : (v < 0 ? 'neg' : 'zero');
const esc = s => String(s || '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const parseD = s => { const p = s.split('-').map(Number); return new Date(Date.UTC(p[0], p[1] - 1, p[2])); };
const isoD = d => d.toISOString().slice(0, 10);
const addDays = (d, n) => new Date(d.getTime() + n * 86400000);
const mondayOf = d => addDays(d, -((d.getUTCDay() + 6) % 7));

const state = {
  entity: 'BOOK',
  range: 'live',
  showCurrent: true,
  showBtRef: false,
  showChanges: true,
  calView: 'month',
  cursor: parseD(DATA.live_last || isoD(new Date())),
  tab: 'active',
  sortBy: 'pnl',
  sortDir: -1,
  query: '',
};

if (!DATA.backtest) {
  document.getElementById('btn-bt').style.display = 'none';
}

function buildSelect() {
  const sel = document.getElementById('entity');
  const groups = [
    ['Active sleeves', DATA.sleeves.filter(s => s.status === 'active')],
    ['Removed sleeves', DATA.sleeves.filter(s => s.status === 'removed')],
    ['Unattributed', DATA.sleeves.filter(s => s.status === 'unattributed')],
  ];
  let html = '<option value="BOOK">Book — Actual vs Current</option>';
  groups.forEach(([label, list]) => {
    if (!list.length) return;
    html += `<optgroup label="${esc(label)} (${list.length})">` +
      list.map(s => `<option value="${esc(s.id)}">${esc(s.id)}${s.instrument ? ' · ' + esc(s.instrument) : ''} (${fmtMoney(s.pnl, true)})</option>`).join('') +
      '</optgroup>';
  });
  sel.innerHTML = html;
}
buildSelect();

function sleeveLiveCurve(s) {
  const dates = DATA.book.dates || [];
  let run = 0;
  return dates.map(d => {
    run += (s.daily && s.daily[d]) || 0;
    return [d, Math.round(run * 100) / 100];
  });
}

function filterRange(pts) {
  if (state.range === 'live' || state.range === 'backtest' || !pts.length) return pts;
  const days = state.range === '30d' ? 30 : 90;
  const cut = isoD(addDays(parseD(DATA.live_last), -days));
  const sub = pts.filter(p => p[0] >= cut);
  return sub.length >= 2 ? sub : pts;
}

function renderToggles() {
  const box = document.getElementById('chart-toggles');
  const info = document.getElementById('info-strip');
  document.getElementById('back-book').style.display = state.entity === 'BOOK' ? 'none' : '';
  document.querySelectorAll('#range-seg button').forEach(b =>
    b.classList.toggle('on', b.dataset.range === state.range));

  if (state.entity === 'BOOK' && state.range !== 'backtest') {
    info.style.display = 'none';
    const pills = [
      `<span class="pill" style="cursor:default"><i style="background:${DATA.balance >= DATA.start_balance ? 'var(--green)' : 'var(--red)'}"></i>Actual account</span>`,
    ];
    if (DATA.has_book_db || DATA.sleeves.some(s => s.status !== 'active')) {
      pills.push(`<span class="pill${state.showCurrent ? '' : ' off'}" data-toggle="showCurrent"><i class="dash" style="border-color:var(--blue)"></i>Current book only</span>`);
    }
    if (DATA.backtest && DATA.backtest.live_ref && DATA.backtest.live_ref.length >= 2) {
      pills.push(`<span class="pill${state.showBtRef ? '' : ' off'}" data-toggle="showBtRef"><i class="dot" style="border-color:var(--purple)"></i>Backtest ref (rebased)</span>`);
    }
    if ((DATA.changes || []).some(c => c.in_live)) {
      pills.push(`<span class="pill${state.showChanges ? '' : ' off'}" data-toggle="showChanges"><i class="pin" style="background:var(--amber)"></i>Sleeve changes</span>`);
    }
    box.innerHTML = pills.join('');
    box.style.display = 'flex';
  } else if (state.entity === 'BOOK' && state.range === 'backtest' && DATA.backtest) {
    box.style.display = 'none';
    const sm = DATA.backtest.summary || {};
    info.innerHTML = [
      `<b>Current book backtest (${DATA.backtest.sleeve_count} sleeves)</b>`,
      `<span>Start: <b>${fmtMoney(DATA.backtest.initial_equity)}</b></span>`,
      `<span>End: <b>${fmtMoney(DATA.backtest.end_equity)}</b></span>`,
      sm.total_return != null ? `<span>Return: <b class="${cls(sm.total_return)}">${fmtPct(sm.total_return)}</b></span>` : '',
      sm.sharpe != null ? `<span>Sharpe: <b>${Number(sm.sharpe).toFixed(2)}</b></span>` : '',
      sm.max_dd != null ? `<span>Max DD: <b class="neg">${fmtPct(sm.max_dd)}</b></span>` : '',
      `<span class="muted">Shaded right zone = live window (${DATA.live_first} → ${DATA.live_last})</span>`,
    ].filter(Boolean).join('');
    info.style.display = 'flex';
  } else {
    box.style.display = 'none';
    const s = SLEEVES[state.entity];
    if (s) {
      const tagCls = s.status === 'active' ? 'st-act' : (s.status === 'removed' ? 'st-rem' : 'st-un');
      const tagLbl = s.status === 'active' ? 'Active' : (s.status === 'removed' ? 'Removed' : 'Unattributed');
      info.innerHTML = [
        `<span class="tag ${tagCls}">${tagLbl}</span> <b>${esc(s.id)}</b>${s.instrument ? ' <span class="muted">' + esc(s.instrument) + '</span>' : ''}`,
        `<span>Live P&amp;L: <b class="${cls(s.pnl)}">${fmtMoney(s.pnl, true)}</b> (${fmtPct(s.contrib)})</span>`,
        `<span>Trades: <b>${s.trades}</b></span>`,
        s.joined ? `<span>Joined: <b>${esc(s.joined)}</b></span>` : '',
        s.bt_total != null ? `<span>Backtest P&amp;L: <b class="${cls(s.bt_total)}">${fmtMoney(s.bt_total, true)}</b></span>` : '',
      ].filter(Boolean).join('');
      info.style.display = 'flex';
    } else {
      info.style.display = 'none';
    }
  }
}

function renderChart() {
  renderToggles();
  const svg = document.getElementById('chart');
  const tip = document.getElementById('chart-tip');
  tip.style.display = 'none';
  const W = 1000, H = 320, L = 82, R = 20, T = 18, B = 32;
  const iw = W - L - R, ih = H - T - B;

  const isBook = state.entity === 'BOOK';
  let primary = [], secondary = [], tertiary = [];
  let baseline = null;
  let isMoneyEquity = true;

  if (isBook && state.range === 'backtest') {
    primary = (DATA.backtest && DATA.backtest.curve) || [];
    baseline = DATA.backtest ? DATA.backtest.initial_equity : null;
  } else if (isBook) {
    const dates = DATA.book.dates || [];
    const actAll = dates.map((d, i) => [d, DATA.book.actual[i]]);
    const curAll = dates.map((d, i) => [d, DATA.book.current[i]]);
    primary = filterRange(actAll);
    const minD = primary.length ? primary[0][0] : DATA.live_first;
    if (state.showCurrent) secondary = curAll.filter(p => p[0] >= minD);
    if (state.showBtRef && DATA.backtest && DATA.backtest.live_ref && DATA.backtest.live_ref.length >= 2) {
      const refRaw = DATA.backtest.live_ref.filter(p => p[0] >= minD);
      if (refRaw.length >= 2 && primary.length) {
        // Rebase reference to primary's start value when zoomed to 30D/90D
        const scale = primary[0][1] / refRaw[0][1];
        tertiary = refRaw.map(p => [p[0], Math.round(p[1] * scale * 100) / 100]);
      }
    }
    baseline = primary.length ? primary[0][1] : DATA.start_balance;
  } else {
    isMoneyEquity = false;
    const s = SLEEVES[state.entity];
    if (state.range === 'backtest') {
      primary = (s && s.bt_curve) || [];
    } else {
      primary = s ? filterRange(sleeveLiveCurve(s)) : [];
    }
    baseline = 0;
  }

  if (primary.length < 2) {
    svg.innerHTML = `<text class="axis" x="${W/2}" y="${H/2}" text-anchor="middle">No curve data for this view</text>`;
    return;
  }

  const allVals = primary.map(p => p[1])
    .concat(secondary.map(p => p[1]))
    .concat(tertiary.map(p => p[1]));
  if (baseline != null) allVals.push(baseline);
  let lo = Math.min(...allVals), hi = Math.max(...allVals);
  const span = (hi - lo) || Math.max(Math.abs(hi), 100) * 0.02;
  lo -= span * 0.12; hi += span * 0.12;

  const times = primary.map(p => parseD(p[0]).getTime());
  const tmin = Math.min(...times), tmax = Math.max(...times);
  const X_t = t => tmin === tmax ? L + iw / 2 : L + iw * (t - tmin) / (tmax - tmin);
  const X_d = ds => X_t(parseD(ds).getTime());
  const Y = v => T + ih * (hi - v) / (hi - lo);

  const out = [];
  // Shade live window on Full Backtest view
  if (isBook && state.range === 'backtest' && DATA.live_first) {
    const lx = Math.max(L, Math.min(W - R, X_d(DATA.live_first)));
    if (lx < W - R) {
      out.push(`<rect class="live-shade" x="${lx.toFixed(1)}" y="${T}" width="${(W - R - lx).toFixed(1)}" height="${ih}"/>`);
      out.push(`<line class="ref-line" x1="${lx.toFixed(1)}" y1="${T}" x2="${lx.toFixed(1)}" y2="${H - B}"/>`);
      out.push(`<text class="axis" x="${Math.min(W - R - 44, lx + 5).toFixed(1)}" y="${T + 12}">live →</text>`);
    }
  }

  // Horizontal grid + Y axis
  for (let k = 0; k < 5; k++) {
    const v = lo + (hi - lo) * k / 4, yy = Y(v);
    out.push(`<line class="grid" x1="${L}" y1="${yy.toFixed(1)}" x2="${W - R}" y2="${yy.toFixed(1)}"/>`);
    out.push(`<text class="axis" x="${L - 8}" y="${(yy + 4).toFixed(1)}" text-anchor="end">${fmtMoney(v, !isMoneyEquity)}</text>`);
  }
  if (baseline != null && baseline >= lo && baseline <= hi) {
    const by = Y(baseline);
    out.push(`<line class="ref-line" x1="${L}" y1="${by.toFixed(1)}" x2="${W - R}" y2="${by.toFixed(1)}"/>`);
  }

  // X axis ticks
  const ticks = [0, Math.floor((primary.length - 1) / 3), Math.floor(2 * (primary.length - 1) / 3), primary.length - 1];
  [...new Set(ticks)].forEach((idx, n, arr) => {
    const anchor = n === 0 ? 'start' : (n === arr.length - 1 ? 'end' : 'middle');
    out.push(`<text class="axis" x="${X_t(times[idx]).toFixed(1)}" y="${H - 9}" text-anchor="${anchor}">${primary[idx][0]}</text>`);
  });

  // Sleeve add/remove markers on live book chart (de-collide adjacent labels)
  if (isBook && state.range !== 'backtest' && state.showChanges) {
    const drawn = new Set();
    let lastLblX = -1e9;
    (DATA.changes || []).forEach(c => {
      const t = parseD(c.date).getTime();
      if (t < tmin || t > tmax || drawn.has(c.date)) return;
      drawn.add(c.date);
      const cx = X_t(t);
      const list = CHG_BY_DATE[c.date] || [c];
      const addN = list.reduce((a, x) => a + (x.added_count || 0), 0);
      const remN = list.reduce((a, x) => a + (x.removed_count || 0), 0);
      const lbl = (addN ? '+' + addN : '') + (addN && remN ? '/' : '') + (remN ? '-' + remN : '');
      out.push(`<line class="chg-line" x1="${cx.toFixed(1)}" y1="${T}" x2="${cx.toFixed(1)}" y2="${H - B}"/>`);
      out.push(`<circle class="chg-dot" cx="${cx.toFixed(1)}" cy="${T + 4}" r="3"/>`);
      if (lbl && cx - lastLblX >= 34) {
        out.push(`<text class="axis" style="fill:var(--amber);font-size:9px" x="${cx.toFixed(1)}" y="${T - 3}" text-anchor="middle">${lbl}</text>`);
        lastLblX = cx;
      }
    });
  }

  const poly = pts => pts.map(p => `${X_d(p[0]).toFixed(1)},${Y(p[1]).toFixed(1)}`).join(' ');
  if (tertiary.length >= 2) out.push(`<polyline class="line line-bt" points="${poly(tertiary)}"/>`);
  if (secondary.length >= 2) out.push(`<polyline class="line line-current" points="${poly(secondary)}"/>`);

  const endDelta = primary[primary.length - 1][1] - (baseline != null ? baseline : primary[0][1]);
  const pCls = (isBook && state.range === 'backtest')
    ? 'line line-bt-full'
    : ('line line-actual' + (endDelta < 0 ? ' neg-line' : ''));
  out.push(`<polyline class="${pCls}" points="${poly(primary)}"/>`);

  const lastP = primary[primary.length - 1];
  const lx = X_d(lastP[0]), ly = Y(lastP[1]);
  const endColor = (isBook && state.range === 'backtest') ? 'var(--blue)' : (endDelta < 0 ? 'var(--red)' : 'var(--green)');
  out.push(`<circle cx="${lx.toFixed(1)}" cy="${ly.toFixed(1)}" r="3.8" fill="${endColor}"/>`);
  out.push(`<text class="end-lbl" fill="${endColor}" x="${(lx - 8).toFixed(1)}" y="${Math.max(T + 12, ly - 8).toFixed(1)}" text-anchor="end">${fmtMoney(lastP[1], !isMoneyEquity)}</text>`);
  if (secondary.length >= 2) {
    const ls = secondary[secondary.length - 1];
    const sy = Y(ls[1]);
    out.push(`<circle cx="${X_d(ls[0]).toFixed(1)}" cy="${sy.toFixed(1)}" r="3" fill="var(--blue)"/>`);
    if (Math.abs(sy - ly) > 14) {
      out.push(`<text class="end-lbl" fill="var(--blue)" x="${(X_d(ls[0]) - 8).toFixed(1)}" y="${Math.max(T + 12, sy - 6).toFixed(1)}" text-anchor="end">${fmtMoney(ls[1])}</text>`);
    }
  }
  out.push(`<line id="xhair" class="xhair" x1="0" y1="${T}" x2="0" y2="${H - B}" style="display:none"/>`);
  svg.innerHTML = out.join('');

  // Index secondary/tertiary by date for hover tooltip
  const secMap = {}, terMap = {};
  secondary.forEach(p => { secMap[p[0]] = p[1]; });
  tertiary.forEach(p => { terMap[p[0]] = p[1]; });
  const pts = primary.map(p => ({x: X_d(p[0]), y: Y(p[1]), date: p[0], val: p[1]}));

  svg.style.cursor = 'crosshair';
  svg.onmousemove = ev => {
    const rect = svg.getBoundingClientRect();
    if (!rect.width) return;
    const px = (ev.clientX - rect.left) / rect.width * W;
    let best = null, bd = 1e9;
    for (const p of pts) { const d = Math.abs(p.x - px); if (d < bd) { bd = d; best = p; } }
    if (!best) return;
    const xh = document.getElementById('xhair');
    xh.setAttribute('x1', best.x); xh.setAttribute('x2', best.x); xh.style.display = '';
    const lines = [`<b>${best.date}</b>`];
    if (isBook && state.range !== 'backtest') {
      const dp = DATA.book.daily[best.date] || 0;
      lines.push(`Actual: <b>${fmtMoney(best.val)}</b>${dp ? ` (<span class="${cls(dp)}">${fmtMoney(dp, true)}</span>)` : ''}`);
      if (secMap[best.date] != null) {
        const gap = best.val - secMap[best.date];
        lines.push(`Current book: <b style="color:var(--blue)">${fmtMoney(secMap[best.date])}</b>`);
        lines.push(`Removed/other gap: <span class="${cls(gap)}">${fmtMoney(gap, true)}</span>`);
      }
      if (terMap[best.date] != null) {
        lines.push(`Backtest ref: <span style="color:var(--purple)">${fmtMoney(terMap[best.date])}</span>`);
      }
      const chgs = CHG_BY_DATE[best.date];
      if (chgs && chgs.length) {
        chgs.forEach(c => {
          const dstr = (c.added_count ? '+' + c.added_count : '') + (c.added_count && c.removed_count ? '/' : '') + (c.removed_count ? '-' + c.removed_count : '');
          lines.push(`<span style="color:var(--amber)">Change ${dstr || c.kind}: ${esc(c.reason.slice(0, 64))}</span>`);
        });
      }
    } else if (isBook) {
      lines.push(`Simulated equity: <b>${fmtMoney(best.val)}</b>`);
    } else {
      const s = SLEEVES[state.entity];
      const dp = (s && s.daily && s.daily[best.date]) || 0;
      lines.push(`Cumulative: <b class="${cls(best.val)}">${fmtMoney(best.val, true)}</b>`);
      if (dp && state.range !== 'backtest') lines.push(`Day P&amp;L: <span class="${cls(dp)}">${fmtMoney(dp, true)}</span>`);
    }
    tip.innerHTML = lines.join('<br>');
    tip.style.display = 'block';
    const wrap = document.getElementById('chart-wrap').getBoundingClientRect();
    let left = ev.clientX - wrap.left + 14;
    if (left + 260 > wrap.width) left = ev.clientX - wrap.left - 270;
    tip.style.left = Math.max(4, left) + 'px';
    tip.style.top = Math.max(4, ev.clientY - wrap.top - 16) + 'px';
  };
  svg.onmouseleave = () => {
    tip.style.display = 'none';
    const xh = document.getElementById('xhair');
    if (xh) xh.style.display = 'none';
  };
}

function dailyMap() {
  if (state.entity === 'BOOK') return DATA.book.daily || {};
  return (SLEEVES[state.entity] && SLEEVES[state.entity].daily) || {};
}

function intensity(v, maxAbs) {
  if (!v || !maxAbs) return '';
  const a = Math.min(0.50, 0.10 + 0.40 * Math.abs(v) / maxAbs);
  return v > 0 ? `background:rgba(74,222,128,${a.toFixed(2)})` : `background:rgba(248,113,113,${a.toFixed(2)})`;
}

function renderCalendar() {
  const daily = dailyMap();
  const label = state.entity === 'BOOK' ? 'Book' : state.entity;
  if (state.calView === 'month') {
    state.cursor = new Date(Date.UTC(state.cursor.getUTCFullYear(), state.cursor.getUTCMonth(), 1));
  }
  const y = state.cursor.getUTCFullYear(), m = state.cursor.getUTCMonth();
  const months = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
  let title = '';

  if (state.calView === 'month') {
    title = `${months[m]} ${y}`;
    const start = mondayOf(new Date(Date.UTC(y, m, 1)));
    let maxAbs = 0;
    for (let i = 0; i < 42; i++) {
      maxAbs = Math.max(maxAbs, Math.abs(daily[isoD(addDays(start, i))] || 0));
    }
    const wd = ['Mon','Tue','Wed','Thu','Fri','Sat','Sun'].map(x => `<div class="cal-wd">${x}</div>`).join('');
    let cells = '';
    for (let i = 0; i < 42; i++) {
      const d = addDays(start, i), ds = isoD(d), v = daily[ds] || 0;
      const out = d.getUTCMonth() !== m;
      const hasChg = state.entity === 'BOOK' && CHG_BY_DATE[ds];
      cells += `<div class="cell${out ? ' out' : ''}${ds === DATA.live_last ? ' today' : ''}${hasChg ? ' has-chg' : ''}" data-d="${ds}" style="${intensity(v, maxAbs)}" title="${ds}: ${fmtMoney(v, true)}">
        <span class="dn">${d.getUTCDate()}${hasChg ? '<i class="chg-pip" title="Book change"></i>' : ''}</span>
        <span class="dv ${cls(v)}">${v ? fmtMoney(v, true) : ''}</span></div>`;
    }
    document.getElementById('cal').innerHTML = `<div class="cal-month">${wd}${cells}</div>`;
  } else if (state.calView === 'week') {
    const start = mondayOf(state.cursor);
    title = `${isoD(start)} → ${isoD(addDays(start, 6))}`;
    const names = ['Mon','Tue','Wed','Thu','Fri','Sat','Sun'];
    let total = 0, cells = '';
    for (let i = 0; i < 7; i++) {
      const d = addDays(start, i), ds = isoD(d), v = daily[ds] || 0;
      total += v;
      cells += `<div class="wday" data-d="${ds}">
        <div class="muted" style="font-size:11px">${names[i]} · ${ds.slice(5)}</div>
        <div class="dv ${cls(v)}" style="font-size:15px">${fmtMoney(v, true)}</div></div>`;
    }
    document.getElementById('cal').innerHTML = `<div class="cal-week">${cells}</div>
      <div class="muted" style="font-size:12px;margin-top:8px">Week total: <b class="${cls(total)}">${fmtMoney(total, true)}</b></div>`;
  } else {
    const ds = isoD(state.cursor);
    title = ds;
    const v = daily[ds] || 0;
    let right = '';
    let sub = '';
    if (state.entity === 'BOOK') {
      const curV = (DATA.book.daily_current || {})[ds] || 0;
      const remV = (DATA.book.daily_removed || {})[ds] || 0;
      sub = `Active: <span class="${cls(curV)}">${fmtMoney(curV, true)}</span><br>Removed: <span class="${cls(remV)}">${fmtMoney(remV, true)}</span>`;
      const chgs = CHG_BY_DATE[ds];
      if (chgs && chgs.length) {
        sub += '<br><br>' + chgs.map(c => `<span style="color:var(--amber)">Change: ${esc(c.reason)}</span>`).join('<br>');
      }
      const list = DATA.sleeves
        .map(s => ({s, v: (s.daily || {})[ds] || 0}))
        .filter(x => Math.abs(x.v) >= 0.005)
        .sort((a, b) => Math.abs(b.v) - Math.abs(a.v));
      right = list.length
        ? `<table><thead><tr><th>Sleeve</th><th class="num">Day P&amp;L</th></tr></thead><tbody>${
            list.map(x => {
              const tc = x.s.status === 'active' ? 'st-act' : (x.s.status === 'removed' ? 'st-rem' : 'st-un');
              const tl = x.s.status === 'active' ? 'Active' : (x.s.status === 'removed' ? 'Removed' : 'Unattr');
              return `<tr class="pick" data-entity="${esc(x.s.id)}"><td><span class="tag ${tc}">${tl}</span> ${esc(x.s.id)}</td><td class="num ${cls(x.v)}">${fmtMoney(x.v, true)}</td></tr>`;
            }).join('')
          }</tbody></table>`
        : '<div class="muted" style="font-size:12px">No sleeve P&amp;L booked on this day.</div>';
    } else {
      const s = SLEEVES[state.entity];
      right = `<div class="muted" style="font-size:12px">${esc(label)}${s && s.instrument ? ' · ' + esc(s.instrument) : ''}</div>`;
    }
    document.getElementById('cal').innerHTML = `<div class="cal-day">
      <div class="day-card"><span>${esc(label)} · ${ds}</span><b class="${cls(v)}">${fmtMoney(v, true)}</b><div class="day-sub">${sub}</div></div>
      <div>${right}</div></div>`;
  }
  document.getElementById('cal-title').textContent = `${label} · ${title}`;
  document.querySelectorAll('#cal-seg button').forEach(b =>
    b.classList.toggle('on', b.dataset.view === state.calView));
}

function renderTable() {
  document.querySelectorAll('#tab-seg button').forEach(b =>
    b.classList.toggle('on', b.dataset.tab === state.tab));
  const tbody = document.getElementById('sleeves-body');
  const rows = Array.from(tbody.querySelectorAll('tr.srow'));
  const q = state.query.trim().toLowerCase();
  rows.sort((a, b) => {
    let va, vb;
    if (state.sortBy === 'id') { va = a.dataset.entity; vb = b.dataset.entity; return state.sortDir * va.localeCompare(vb); }
    if (state.sortBy === 'last') { va = a.dataset.last || ''; vb = b.dataset.last || ''; return state.sortDir * va.localeCompare(vb); }
    va = parseFloat(a.dataset[state.sortBy] || '0');
    vb = parseFloat(b.dataset[state.sortBy] || '0');
    return state.sortDir * (va - vb);
  });
  let visCount = 0, visPnl = 0, visTrades = 0;
  rows.forEach(r => {
    const okTab = state.tab === 'all' || r.dataset.status === state.tab;
    const okQ = !q || (r.dataset.search || '').includes(q);
    const show = okTab && okQ;
    r.style.display = show ? '' : 'none';
    r.classList.toggle('active-row', r.dataset.entity === state.entity);
    tbody.appendChild(r);
    if (show) {
      visCount++;
      visPnl += parseFloat(r.dataset.pnl || '0');
      visTrades += parseInt(r.dataset.trades || '0', 10);
    }
  });
  const contrib = DATA.start_balance ? visPnl / DATA.start_balance : 0;
  document.getElementById('sleeves-foot').innerHTML =
    `<tr><td>Subtotal (${visCount} shown)</td><td></td>` +
    `<td class="num ${cls(visPnl)}">${fmtMoney(visPnl, true)}</td>` +
    `<td class="num ${cls(contrib)}">${fmtPct(contrib)}</td>` +
    `<td class="num">${visTrades}</td><td class="num muted"></td></tr>`;
}

function renderAll() {
  document.getElementById('entity').value = state.entity;
  renderChart();
  renderCalendar();
  renderTable();
}

document.getElementById('entity').addEventListener('change', e => {
  state.entity = e.target.value;
  renderAll();
});
document.getElementById('back-book').addEventListener('click', () => {
  state.entity = 'BOOK';
  renderAll();
});
document.getElementById('range-seg').addEventListener('click', e => {
  const b = e.target.closest('button[data-range]');
  if (!b) return;
  state.range = b.dataset.range;
  renderChart();
});
document.getElementById('chart-toggles').addEventListener('click', e => {
  const p = e.target.closest('[data-toggle]');
  if (!p) return;
  const k = p.dataset.toggle;
  state[k] = !state[k];
  renderChart();
});
document.getElementById('prev').addEventListener('click', () => {
  if (state.calView === 'month') state.cursor = new Date(Date.UTC(state.cursor.getUTCFullYear(), state.cursor.getUTCMonth() - 1, 1));
  else if (state.calView === 'week') state.cursor = addDays(state.cursor, -7);
  else state.cursor = addDays(state.cursor, -1);
  renderCalendar();
});
document.getElementById('next').addEventListener('click', () => {
  if (state.calView === 'month') state.cursor = new Date(Date.UTC(state.cursor.getUTCFullYear(), state.cursor.getUTCMonth() + 1, 1));
  else if (state.calView === 'week') state.cursor = addDays(state.cursor, 7);
  else state.cursor = addDays(state.cursor, 1);
  renderCalendar();
});
document.getElementById('today').addEventListener('click', () => {
  state.cursor = parseD(DATA.live_last);
  renderCalendar();
});
document.getElementById('cal-seg').addEventListener('click', e => {
  const b = e.target.closest('button[data-view]');
  if (!b) return;
  state.calView = b.dataset.view;
  renderCalendar();
});
document.getElementById('cal').addEventListener('click', e => {
  const cell = e.target.closest('[data-d]');
  if (cell) {
    state.cursor = parseD(cell.dataset.d);
    if (state.calView !== 'day') state.calView = 'day';
    renderCalendar();
    return;
  }
  const pick = e.target.closest('.pick[data-entity]');
  if (pick) {
    state.entity = pick.dataset.entity;
    renderAll();
    document.getElementById('chart').scrollIntoView({behavior: 'smooth', block: 'center'});
  }
});
document.getElementById('tab-seg').addEventListener('click', e => {
  const b = e.target.closest('button[data-tab]');
  if (!b) return;
  state.tab = b.dataset.tab;
  renderTable();
});
document.getElementById('search').addEventListener('input', e => {
  state.query = e.target.value;
  renderTable();
});
document.querySelectorAll('#sleeves-tbl th.sort').forEach(th => {
  th.addEventListener('click', () => {
    const col = th.dataset.sort;
    if (state.sortBy === col) state.sortDir *= -1;
    else { state.sortBy = col; state.sortDir = col === 'id' ? 1 : -1; }
    renderTable();
  });
});
document.getElementById('sleeves-body').addEventListener('click', e => {
  const row = e.target.closest('tr.pick[data-entity]');
  if (!row) return;
  state.entity = row.dataset.entity;
  renderAll();
  document.getElementById('chart').scrollIntoView({behavior: 'smooth', block: 'center'});
});
document.querySelectorAll('tr.pick-day[data-day]').forEach(tr => {
  tr.addEventListener('click', () => {
    state.entity = 'BOOK';
    state.calView = 'day';
    state.cursor = parseD(tr.dataset.day);
    renderAll();
    document.getElementById('cal').scrollIntoView({behavior: 'smooth', block: 'center'});
  });
});
const chgMore = document.getElementById('chg-more');
if (chgMore) {
  chgMore.addEventListener('click', () => {
    const tbl = document.getElementById('chg-tbl');
    const exp = tbl.classList.toggle('expanded');
    chgMore.textContent = exp ? 'Show fewer' : ('Show all ' + chgMore.dataset.total);
  });
}
renderAll();
</script>
</body></html>"""

    page = (page.replace('__TITLE__', html.escape(title))
            .replace('__META__', meta_line)
            .replace('__KPIS__', kpis)
            .replace('__STALE__', stale_banner)
            .replace('__EMPTY__', empty)
            .replace('__CHANGES__', changes_section)
            .replace('__N_ACTIVE__', str(len(active)))
            .replace('__N_REMOVED__', str(len(removed)))
            .replace('__N_UNATTR__', str(len(unattributed)))
            .replace('__N_ALL__', str(len(s)))
            .replace('__SLEEVE_ROWS__', sleeve_rows)
            .replace('__PAYLOAD__', payload_json))
    return page


def _load_json(path):
    payload = json.load(open(path))
    return (payload['deals'], payload.get('order_owner', {}),
            payload.get('pos_owner', {}), payload.get('names', {}),
            float(payload['balance']), payload.get('account_id'))


def _discover_sidecars(db, out):
    """Find book_changelog.json, deploy_book_local.log, prop_guard_state_ctrader.json near db/out."""
    dirs = []
    for p in (db, out):
        if p:
            d = os.path.dirname(os.path.abspath(p))
            if d not in dirs:
                dirs.append(d)
    changelog = deploy_log = guard = None
    for d in dirs:
        if changelog is None and os.path.exists(os.path.join(d, 'book_changelog.json')):
            changelog = os.path.join(d, 'book_changelog.json')
        if deploy_log is None and os.path.exists(os.path.join(d, 'deploy_book_local.log')):
            deploy_log = os.path.join(d, 'deploy_book_local.log')
        if guard is None and os.path.exists(os.path.join(d, 'prop_guard_state_ctrader.json')):
            guard = os.path.join(d, 'prop_guard_state_ctrader.json')
    return changelog, deploy_log, guard


def write_from_client(client, out, days=365, db=None, title='Prop book equity',
                      backtest=None, changes=None, guard_state=None):
    """Fetch through an ALREADY-AUTHENTICATED client and write the page.

    The runner calls this on an equity_now trigger and after the daily pass so page
    generation never opens a second account session: one process, one cTrader
    connection. Standalone use of main() is fine only with the runner stopped.
    """
    if changes is None or guard_state is None:
        cl_path, dl_path, gs_path = _discover_sidecars(db, out)
        if changes is None:
            changes = load_book_changes(cl_path, dl_path)
        if guard_state is None:
            guard_state = load_guard_state(gs_path)
    trader = client.get_trader()
    names = client.get_symbols()
    since_ms = int((datetime.now(timezone.utc) - timedelta(days=days)).timestamp() * 1000)
    deals, order_owner, pos_owner = fetch(client, since_ms, with_positions=True, strict=True)
    model = build_page(
        deals, order_owner, pos_owner, names, trader['balance'],
        db=db, backtest=backtest, changes=changes, guard_state=guard_state,
    )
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
    ap.add_argument('--changelog', help='book_changelog.json path (auto-discovered near --db/--out if omitted)')
    ap.add_argument('--deploy-log', help='deploy_book_local.log path (auto-discovered if omitted)')
    ap.add_argument('--guard-state', help='prop_guard_state_ctrader.json path (auto-discovered if omitted)')
    ap.add_argument('--title', default='Prop book equity')
    a = ap.parse_args()
    backtest = load_backtest(a.backtest_json) if a.backtest_json else None
    cl_auto, dl_auto, gs_auto = _discover_sidecars(a.db, a.out)
    changes = load_book_changes(a.changelog or cl_auto, a.deploy_log or dl_auto)
    guard_state = load_guard_state(a.guard_state or gs_auto)

    if a.json_in:
        deals, order_owner, pos_owner, names, balance, account_id = _load_json(a.json_in)
        model = build_page(
            deals, order_owner, pos_owner, names, balance,
            db=a.db, backtest=backtest, changes=changes, guard_state=guard_state,
        )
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
        model = build_page(
            deals, order_owner, pos_owner, names, trader['balance'],
            db=a.db, backtest=backtest, changes=changes, guard_state=guard_state,
        )
        model['account_id'] = trader['account_id']
        _write_atomic(a.out, render_html(model, title=a.title))
        n = len(deals)

    print('wrote %s | %d deals | actual %+.2f (current %+.2f, removed %+.2f) | %d active sleeves'
          % (os.path.abspath(a.out), n, model['total'],
             model['current_book_pnl'], model['removed_pnl'],
             sum(1 for x in model['series'] if x['status'] == 'active')))


if __name__ == '__main__':
    main()
