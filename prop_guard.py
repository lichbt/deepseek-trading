#!/usr/bin/env python3
"""
prop_guard.py — account-level drawdown monitor for prop-firm rules.

Tracks the OANDA account NAV and measures it against two hard limits a typical
prop-firm account imposes:

    DAILY_DD_LIMIT  — max loss within one trading day   (default 5%)
    TOTAL_DD_LIMIT  — max trailing drawdown from peak    (default 10%)

Both are measured on OPEN / intraday equity (NAV = balance + unrealized P&L),
which is the strict interpretation. Total drawdown is trailing-from-peak (the
strict variant); switch PEAK_ANCHOR to 'start' for a static-from-start rule.

Run frequently (e.g. every 5 min via launchd) so the intraday low is sampled
finely — the daily limit is about the worst intraday dip, not the close.

Usage:
    python prop_guard.py            # update state, print status, alert if near limit
    python prop_guard.py --quiet    # update state silently (for schedulers)

State is persisted to prop_guard_state.json next to this file.
"""
import os
import sys
import json
import argparse
from datetime import datetime, timedelta, timezone

import requests

try:
    from zoneinfo import ZoneInfo
except ImportError:                                    # pragma: no cover - py<3.9
    ZoneInfo = None

OANDA_ACCOUNT_ID = os.getenv('OANDA_ACCOUNT_ID', '')
OANDA_API_TOKEN  = os.getenv('OANDA_API_TOKEN', '')
OANDA_BASE_URL   = 'https://api-fxpractice.oanda.com'

# WHICH ACCOUNT THIS GUARD WATCHES. Default 'oanda' keeps existing behaviour for
# live_test and hourly_report, which both import this module for the paper book.
#
# This file was named for the prop account but has only ever read the OANDA one —
# so the account with real money on it has never been monitored. PROP_GUARD_VENUE
# =ctrader points it at The5ers via the Open API.
VENUE = os.getenv('PROP_GUARD_VENUE', 'oanda').strip().lower()

# One state file PER VENUE. The two accounts have different balances, different
# peaks and different day anchors; sharing a file would splice one account's
# history onto the other and silently corrupt every drawdown figure in it.
_STATE_NAME = ('prop_guard_state.json' if VENUE == 'oanda'
               else f'prop_guard_state_{VENUE}.json')


def _resolve_state_dir(here=None):
    """Where the anchors live. On the pod that MUST be the mounted volume.

    `here` is injectable so a test can point at a fake layout. Monkeypatching
    os.path.abspath instead does not work: realpath() calls it internally, so the
    patch corrupts the symlink resolution this function is built on.

    This file used to write beside the module, i.e. /app in the container — which
    is not the volume, and is in .dockerignore, so the file never shipped and was
    re-created empty on EVERY pod start. start_nav then re-seeded from whatever
    equity happened to be current, and the total limit (defined as static from the
    INITIAL balance) silently re-based itself downward: restart at 95k on a 100k
    account and the 80%-of-10% halt moves from 92,000 to 87,400 — below the 90,000
    DQ line, so the account is gone before the breaker fires. The daily anchor
    fails the same way across an intraday restart.

    fix_runner already solved this: /app/fix_runner_state.json is a symlink to the
    volume, so realpath'ing it finds /data with no new env var to forget — which
    matters, because PROP_GUARD_VENUE going unset on the pod is precisely what a
    forgotten env var looks like. Falls back to the module directory when there is
    no symlink (every local/dev run), so behaviour off the pod is unchanged.
    """
    override = os.getenv('PROP_GUARD_STATE_DIR', '').strip()
    if override:
        return override
    if here is None:
        here = os.path.dirname(os.path.abspath(__file__))
    runner_state = os.path.join(here, 'fix_runner_state.json')
    if os.path.islink(runner_state):
        volume = os.path.dirname(os.path.realpath(runner_state))
        if os.path.isdir(volume):
            return volume
    return here


STATE_DIR = _resolve_state_dir()
STATE_FILE = os.path.join(STATE_DIR, _STATE_NAME)
HALT_FLAG_FILE = os.path.join(STATE_DIR, 'trading_halt.flag')

# The contractual starting balance the STATIC total limit is measured from.
#
# Its own variable on purpose. FIX_START_EQUITY looks like the right thing and is
# already in the pod env, but it is the FIX-era SIZING figure and still reads 2500
# — the old ~$2.5k account. Anchoring a 100k account's 10% limit to 2500 would put
# it 97% "down" and halt the book on the first tick. A wrong anchor is not a
# degraded guard, it is an inverted one, so this never falls back to that name.
#
# Unset (the default) keeps the old behaviour: seed from the first NAV observed.
_start_env = os.getenv('PROP_START_BALANCE', '').strip()
START_BALANCE = float(_start_env) if _start_env else None

# Kill switch (opt-in). When PROP_GUARD_HALT=1, write trading_halt.flag once a
# drawdown reaches HALT_FRACTION of its limit — SOFTER than the alert WARN so
# trading stops with margin before the hard limit. live_test reads the flag and
# blocks new risk / flattens. Default OFF: absent the env, prop_guard only
# alerts (no behaviour change). PROP_HALT_FLATTEN=1 (default) closes open
# positions on halt (needed to protect the DAILY limit, since open losses
# count); =0 blocks new entries only.
HALT_ENABLED   = os.getenv('PROP_GUARD_HALT', '0') == '1'
# cTrader wire volume is centi-units (ctrader_exec.UNITS_TO_VOLUME). Mirrored rather
# than imported so the oanda path never pulls in the execution stack.
CT_UNITS_TO_VOLUME = 100.0
HALT_FLATTEN   = os.getenv('PROP_HALT_FLATTEN', '1') == '1'
HALT_FRACTION  = float(os.getenv('PROP_HALT_FRACTION', '0.80'))  # halt at 80% of a limit

# --- Prop-firm limits (fractions of the relevant anchor) ---
# Configured for The5ers High Stakes (2-step, 3% daily + 10% max loss).
# Max loss is UNDERWATER drawdown: it trails the equity high-water mark, so a
# 10% fall from the PEAK is the DQ, not a fall below the initial balance
# (confirmed with the user 2026-11-24; the earlier "STATIC from start" reading
# for The5ers was wrong — that is an FTMO/futures convention).
# Both limits are measured intraday on equity (open positions count).
#
# CHANGED 2026-08-05 5% -> 3%: the account being bought is the The5ers 100k
# TWO-STEP, whose daily limit is 3%. At 5% the 80% halt fired at -4.0%, i.e.
# a full percentage point PAST a DQ — the guard would have alerted only after
# the account was already gone. Env-overridable so one file serves both products.
DAILY_DD_LIMIT = float(os.getenv('PROP_DAILY_DD_LIMIT', '0.03'))
TOTAL_DD_LIMIT = float(os.getenv('PROP_TOTAL_DD_LIMIT', '0.10'))  # of the running PEAK
PROFIT_TARGET  = 0.10    # Phase-1 profit target (Phase 2 is 5%); informational
WARN_FRACTION  = 0.70    # alert once a drawdown reaches this fraction of its limit

# Telegram DD alert scope. The OANDA book is incubation-only and is scored
# against The5ers limits it does not have to obey, so it warns every day and
# the noise buries a real prop alert. PROP_DD_ALERT=0 silences both levels for
# one agent, 'breach' keeps only the >=100% message, '1' (default) alerts at
# WARN_FRACTION and at breach. Set per-agent in the launchd plist, never
# globally — the ctrader account must keep both.
ALERT_MODE = os.getenv('PROP_DD_ALERT', '1').strip().lower()
PEAK_ANCHOR    = 'peak'   # 'peak'  = trailing-from-high-water-mark, i.e. UNDERWATER
                          #           drawdown: equity -10% off the running peak
                          #           (The5ers' actual rule, confirmed 2026-11-24)
                          # 'start' = static-from-initial (the superseded reading;
                          #           FTMO 2-step, futures-style fixed floor)

# Daily reset boundary (UTC hour). FTMO resets at 00:00 CE(S)T (= 22:00 UTC in
# summer / 23:00 UTC in winter); The5ers resets at 00:00 broker-server time.
# 22 ≈ 00:00 CEST (current season). Adjust for winter / your broker's server TZ.
# The trading day rolls at 00:00 on the BROKER's clock — not at a fixed UTC hour.
#
# VERIFIED 2026-08-05 against the venue's own D1 trendbars on ctid 48171893: bars
# open at 21:00 UTC, i.e. 00:00 at UTC+3. The previous constant was 22, which is
# the SAME boundary expressed in winter (00:00 at UTC+2 = 22:00 UTC) — so it was
# set once and never followed DST, and was an hour late for half of every year.
#
# CORRECTED 2026-08-06. That verification was run in August, when EU-DST, US-DST
# and a fixed UTC+3 all give the same answer, so it could not identify WHICH +3
# the broker keeps — and 'Europe/Athens' guessed the EU one. Re-measured across
# three seasons of D1 trendbars (EUR_USD, ctid 48171893):
#
#     2026-01-05..31  bars open 22:00 UTC  -> UTC+2
#     2026-03-09..27  bars open 21:00 UTC  -> UTC+3   <- the discriminator
#     2026-07-06..31  bars open 21:00 UTC  -> UTC+3
#
# The broker switched on 2026-03-08, the US date, three weeks before Europe
# (2026-03-29). So the server clock is America/New_York + 7h — the standard MT5
# convention that keeps the daily bar closing at 17:00 New York. Europe/Athens
# tracks the EU dates instead and therefore disagrees for about four weeks a
# year (Mar 8-29 and Oct 25 - Nov 1 in 2026), rolling the day an HOUR LATE in
# exactly the window where FX reopens.
#
# An hour of skew is not cosmetic here: the anchor decides which equity the daily
# loss is measured FROM, so a late roll carries the previous session's loss into
# the new day and can report a breach that did not happen (or hide one that did).
#
# Expressed as an offset FROM a zone rather than as a zone because no Olson zone
# is "UTC+2/+3 on the US DST calendar" — the thing the broker actually uses.
BROKER_CLOCK_TZ  = os.getenv('PROP_BROKER_CLOCK_TZ', 'America/New_York')
BROKER_CLOCK_OFF = timedelta(hours=float(os.getenv('PROP_BROKER_CLOCK_OFFSET_H', '7')))

# Escape hatch for a broker that really does keep a named zone (FTMO resets at
# 00:00 CE(S)T -> PROP_DAY_RESET_TZ=Europe/Berlin). Empty = use the offset above.
DAY_RESET_TZ = os.getenv('PROP_DAY_RESET_TZ', '').strip()

# Fail loudly rather than silently anchoring the daily limit to the wrong clock:
# a guard measuring from the wrong equity is worse than one that does not start.
if ZoneInfo is None:
    raise RuntimeError('prop_guard needs zoneinfo (Python 3.9+) to place the day boundary')
try:
    _DAY_TZ = ZoneInfo(DAY_RESET_TZ) if DAY_RESET_TZ else None
    _CLOCK_TZ = ZoneInfo(BROKER_CLOCK_TZ)
except Exception as _exc:                              # missing tzdata, bad name
    raise RuntimeError(
        f'prop_guard cannot load timezone {DAY_RESET_TZ or BROKER_CLOCK_TZ!r} ({_exc}). '
        'Install tzdata or set PROP_DAY_RESET_TZ / PROP_BROKER_CLOCK_TZ.')


def _fetch_nav_oanda():
    """Return current OANDA account NAV (balance + unrealized P&L), or None on failure."""
    if not OANDA_ACCOUNT_ID or not OANDA_API_TOKEN:
        return None
    try:
        url = f'{OANDA_BASE_URL}/v3/accounts/{OANDA_ACCOUNT_ID}'
        r = requests.get(url, headers={'Authorization': f'Bearer {OANDA_API_TOKEN}'}, timeout=8)
        r.raise_for_status()
        acct = r.json()['account']
        return float(acct.get('NAV', acct.get('balance', 0.0)))
    except Exception as e:
        print(f'[prop_guard] NAV fetch failed: {e}', file=sys.stderr)
        return None


def _fetch_account_ctrader():
    """(balance, equity) for the cTrader account, or (None, None) on failure.

    The Open API reports no equity field — ProtoOATrader carries `balance` only —
    so fix_runner's adapter uses bare balance as its 'equity' (fix_runner.py:697).
    Fine for sizing, wrong for a drawdown limit that counts floating loss.

    Equity comes from the BROKER's own valuation:

        equity = balance + SUM(netUnrealizedPnL)      [ProtoOAGetPositionUnrealizedPnL]

    `net` includes commission and swap. That matters: this used to be assembled
    here from bid/ask, exit-side and a quote->USD conversion, which valued the
    PRICE MOVE ONLY and therefore omitted swap — the book's largest unmodelled
    cost, accruing with holding time, against a limit that counts floating loss.
    The reconstruction also needed every symbol mapped and a live tick for each,
    so one unmapped symbol or one shut market blinded the whole guard.

    BOTH legs are returned because the daily limit needs them separately: The5ers
    snapshots max(balance, equity) at midnight server time, so a day that opens
    with a floating LOSS is measured from the higher BALANCE. Returning equity
    alone made that base unrecoverable.

    Returns (None, None) — never a partial figure — if any leg fails.
    """
    try:
        import ctrader_client
        client = ctrader_client.get_client().start()
        balance = float(client.get_trader()['balance'])
        pnl = client.get_unrealized_pnl()
        return balance, balance + sum(v['net'] for v in pnl.values())
    except Exception as e:
        print(f'[prop_guard] cTrader equity failed: {e}', file=sys.stderr)
        return None, None


def _fetch_nav_ctrader():
    """cTrader account equity only. Kept for callers that don't need the balance
    (fix_runner._guard_equity)."""
    return _fetch_account_ctrader()[1]


def _fetch_account():
    """(balance, equity) for the configured venue. OANDA reports NAV directly and
    its balance is a separate field; only the cTrader path has to assemble it."""
    if VENUE == 'ctrader':
        return _fetch_account_ctrader()
    nav = _fetch_nav_oanda()
    return _fetch_balance_oanda(), nav


def _fetch_balance_oanda():
    """OANDA account balance (realised only), or None."""
    if not OANDA_ACCOUNT_ID or not OANDA_API_TOKEN:
        return None
    try:
        url = f'{OANDA_BASE_URL}/v3/accounts/{OANDA_ACCOUNT_ID}'
        r = requests.get(url, headers={'Authorization': f'Bearer {OANDA_API_TOKEN}'}, timeout=8)
        r.raise_for_status()
        return float(r.json()['account'].get('balance', 0.0))
    except Exception:
        return None



def daily_base(balance, equity):
    """The5ers' daily-loss base: max(balance, equity) at midnight server time.

    Quoted rule: "It compares your starting balance and starting equity, selects
    the higher number, and uses it to set your loss limit for the next 24 hours."

    Anchoring on equity alone (what this did before) agrees with the firm only when
    the day opens in floating PROFIT. Open it in floating LOSS and the firm
    measures from the HIGHER balance, so its floor sits ABOVE ours and the account
    can be disqualified while the guard still reads green — carry -$2,000 into the
    roll on a 100k and the firm's 3% floor is 97,000 while an equity anchor puts it
    at 95,060. The error is one-directional and it is the dangerous direction.

    Pure. `None` legs fall back to whichever is available.
    """
    if balance is None:
        return equity
    if equity is None:
        return balance
    return max(float(balance), float(equity))


def broker_now(now: datetime) -> datetime:
    """`now` as the broker's own wall clock, naive.

    THE ONE DEFINITION OF THE BROKER CLOCK. `_trading_day` is a strftime of this,
    and fix_runner's pre-roll close window is a comparison against it — both must
    read the same clock or the close fires on a different day than the day it is
    latched against. Naive on purpose: it is a wall clock, not an instant, and
    attaching a tzinfo would invite arithmetic that silently re-applies the offset.
    """
    if _DAY_TZ is not None:
        return now.astimezone(_DAY_TZ).replace(tzinfo=None)
    return now.astimezone(_CLOCK_TZ).replace(tzinfo=None) + BROKER_CLOCK_OFF


def _trading_day(now: datetime) -> str:
    """YYYY-MM-DD label for the current trading day, on the broker's clock.

    Default path: the broker keeps America/New_York + 7h (00:00 server = 17:00 NY),
    so DST is handled by the NY zone and the offset rides along with it — correct
    across both US switchovers with no edit, and correct during the weeks when the
    US and EU calendars disagree. Setting PROP_DAY_RESET_TZ switches to a plain
    named zone for a broker that genuinely uses one.
    """
    # The offset is added to the LOCAL wall clock, not to UTC: that is what makes
    # the boundary follow the NY DST transition instead of drifting an hour past
    # it. See broker_now, which owns that arithmetic.
    return broker_now(now).strftime('%Y-%m-%d')


def _load_state() -> dict:
    try:
        with open(STATE_FILE) as fh:
            return json.load(fh)
    except Exception:
        return {}


def _atomic_write_json(path: str, payload: dict, **dump_kw) -> None:
    """Write JSON atomically via sibling temp file + fsync + os.replace.

    Resolves symlinks first so writing through a symlink updates the target
    on the mounted volume rather than replacing the symlink itself.
    """
    path = os.path.realpath(path)
    tmp = f'{path}.tmp.{os.getpid()}'
    try:
        with open(tmp, 'w') as fh:
            json.dump(payload, fh, **dump_kw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise


def _save_state(state: dict) -> None:
    try:
        _atomic_write_json(STATE_FILE, state, indent=1, sort_keys=True)
    except Exception as e:
        print(f'[prop_guard] state save failed: {e}', file=sys.stderr)


def _sane_start_balance(nav: float) -> float:
    """PROP_START_BALANCE if it is credible against live NAV, else NAV.

    A configured anchor beats an observed one — that is the whole point — but a
    STALE one is worse than either, and this is the exact shape of the mistake
    waiting to be made: FIX_START_EQUITY still says 2500, so a copy-paste into
    PROP_START_BALANCE would put a 100k account 97% "down" and halt it on the
    first tick. A prop account cannot be 50% down and still open (the 10% DQ
    fires five times sooner), so that gap can only mean a misconfigured variable.
    Refuse it and fall back rather than act on a figure that cannot be true.
    """
    if START_BALANCE is None or START_BALANCE <= 0:
        return nav
    if abs(nav - START_BALANCE) / START_BALANCE > 0.5:
        print(f'[prop_guard] IGNORING PROP_START_BALANCE={START_BALANCE:g}: live NAV '
              f'{nav:,.2f} is {abs(nav-START_BALANCE)/START_BALANCE*100:.0f}% away — '
              f'that cannot be a live prop account. Anchoring on NAV instead.',
              file=sys.stderr)
        return nav
    return START_BALANCE


def _fetch_balance():
    """Realised balance for the configured venue, or None. Called only at the day
    roll (the base is a midnight snapshot), so it costs one request a day."""
    if VENUE != 'ctrader':
        return _fetch_balance_oanda()
    try:
        import ctrader_client
        return float(ctrader_client.get_client().start().get_trader()['balance'])
    except Exception as e:
        print(f'[prop_guard] balance fetch failed: {e}', file=sys.stderr)
        return None


def update(nav: float = None, balance: float = None) -> dict:
    """Fetch NAV (if not supplied), update the persisted DD state, and return a
    metrics dict. Safe to call frequently — it's the high-frequency sampler that
    keeps peak / daily-low accurate. Never raises into a caller.

    `balance` is only consulted when the trading day rolls, because the daily base
    is a midnight snapshot of max(balance, equity); pass it when the caller already
    has it, otherwise it is fetched at the roll only."""
    try:
        if nav is None:
            balance, nav = _fetch_account()
        if nav is None:
            return {}

        st = _load_state()
        now = datetime.now(timezone.utc)
        day = _trading_day(now)

        # First run — seed everything from current NAV, except the total-limit
        # anchor, which is contractual rather than observed when it is configured.
        seed = _sane_start_balance(nav)
        if not st:
            if balance is None:
                balance = _fetch_balance()
            st = {'peak_nav': max(nav, seed), 'peak_low_nav': nav,
                  'start_nav': seed, 'day': day,
                  'day_anchor_nav': daily_base(balance, nav),
                  'day_base_balance': balance, 'day_base_equity': nav,
                  'day_low_nav': nav,
                  'max_total_dd': 0.0, 'worst_daily_dd': 0.0}
        elif seed == START_BALANCE and st.get('start_nav') != seed:
            # Self-heal state seeded before the balance was configured (or by a
            # restart on the old ephemeral path). Without this the bad anchor is
            # now DURABLE — persisting it to the volume would preserve the very
            # error this change removes.
            #
            # THE CONDITION IS `seed == START_BALANCE`, NOT `START_BALANCE is not
            # None`, and the difference is the whole bug. _sane_start_balance
            # falls back to NAV when the configured value cannot be true, so on
            # the rejection path `seed` IS the current NAV — and this branch then
            # rewrote start_nav to it on every single sample. The static anchor
            # chased equity down, total_dd_now read 0.00% all the way, and the
            # 10% limit could never fire. Heal only toward a value that actually
            # came from the configuration; with no usable anchor, the persisted
            # one is the best available and must be left alone.
            print(f'[prop_guard] start_nav {st.get("start_nav")} -> {seed} '
                  f'(PROP_START_BALANCE)', file=sys.stderr)
            st['start_nav'] = seed

        # A high-water mark below the deposit is impossible — the deposit is the
        # first peak. State seeded on an old ephemeral path can carry a lower one,
        # and with PEAK_ANCHOR='peak' that silently builds the trailing limit from
        # the wrong high (95000 instead of 100000 reads -5% as 0.00%).
        if st.get('peak_nav') is not None and st.get('start_nav'):
            st['peak_nav'] = max(st['peak_nav'], st['start_nav'])

        # New trading day — snapshot the daily base and reset the intraday low.
        # The base is max(balance, equity) at the roll, not equity: The5ers' risk
        # engine "compares your starting balance and starting equity, selects the
        # higher number". Both legs are persisted so a disputed breach can be
        # audited against the figure the firm used.
        if st.get('day') != day:
            if balance is None:
                balance = _fetch_balance()
            st['day'] = day
            st['day_anchor_nav']    = daily_base(balance, nav)
            st['day_base_balance']  = balance
            st['day_base_equity']   = nav
            st['day_low_nav'] = nav

        # Track chronological trough since current peak: a new peak resets
        # peak_low_nav to nav so a pre-peak morning dip followed by an afternoon
        # rally to new highs can never fabricate a post-peak underwater breach.
        prev_peak = st.get('peak_nav')
        if prev_peak is None or nav > prev_peak:
            st['peak_nav'] = nav
            st['peak_low_nav'] = nav
        else:
            st['peak_nav'] = prev_peak
            if 'peak_low_nav' in st:
                st['peak_low_nav'] = min(st['peak_low_nav'], nav)
            elif (st.get('day_low_nav') is not None
                  and st.get('day_anchor_nav') is not None
                  and st['day_anchor_nav'] < prev_peak):
                # Migrating legacy state: today's anchor is below the prior peak,
                # so today's day_low_nav is guaranteed chronologically post-peak.
                st['peak_low_nav'] = min(st['day_low_nav'], nav)
            else:
                st['peak_low_nav'] = nav
        st['day_low_nav'] = min(st.get('day_low_nav', nav), nav)
        st['last_nav']    = nav
        st['last_updated'] = now.isoformat()

        peak   = st['peak_nav'] if PEAK_ANCHOR == 'peak' else st['start_nav']
        anchor = st['day_anchor_nav']
        peak_low = st['peak_low_nav'] if PEAK_ANCHOR == 'peak' else st['day_low_nav']

        total_dd_now   = (nav - peak) / peak if peak else 0.0
        total_dd_worst_since_peak = (min(nav, peak_low) - peak) / peak if peak else 0.0
        daily_dd_now   = (nav - anchor) / anchor if anchor else 0.0
        daily_dd_worst = (st['day_low_nav'] - anchor) / anchor if anchor else 0.0

        st['max_total_dd']   = min(st.get('max_total_dd', 0.0), total_dd_worst_since_peak)
        st['worst_daily_dd'] = min(st.get('worst_daily_dd', 0.0), daily_dd_worst)

        _save_state(st)

        start = st['start_nav']
        gain = (nav - start) / start if start else 0.0
        return {
            'nav': nav, 'anchor_nav': peak, 'start_nav': start, 'day_anchor': anchor,
            # The intraday low, and the two legs the base was chosen from. The
            # limit is breached "at any point during the day", so the low — not
            # the sampled tick — is what a halt must be judged on.
            'day_low': st['day_low_nav'],
            'peak_low': peak_low,
            'day_base_balance': st.get('day_base_balance'),
            'day_base_equity': st.get('day_base_equity'),
            'total_dd_now': total_dd_now,
            'total_dd_worst_since_peak': total_dd_worst_since_peak,
            'daily_dd_now': daily_dd_now,
            'daily_dd_worst': daily_dd_worst,
            'max_total_dd': st['max_total_dd'],
            'worst_daily_dd_all': st['worst_daily_dd'],
            'gain': gain,
        }
    except Exception as e:
        print(f'[prop_guard] update failed: {e}', file=sys.stderr)
        return {}


def _status_icon(dd: float, limit: float) -> str:
    used = max(0.0, -dd) / limit if limit else 0
    if used >= 1.0:
        return '🚨'
    if used >= WARN_FRACTION:
        return '⚠️'
    return '✅'


def _base_legs(m: dict) -> str:
    """How today's base was chosen — or that it predates the snapshot.

    A state file written before the max(balance, equity) rule landed carries an
    anchor but neither leg. Rendering those as $0 would read as a real reading of
    zero balance; say so instead. Self-heals at the next roll.
    """
    bal, eq = m.get('day_base_balance'), m.get('day_base_equity')
    if bal is None and eq is None:
        return '(equity-only anchor — re-snapshots at the next roll)'
    return (f"= max(bal ${bal:,.0f}, eq ${eq:,.0f})" if bal is not None and eq is not None
            else f"= {'bal' if bal is not None else 'eq'} ${bal if bal is not None else eq:,.0f}")


def metrics_from_state(st: dict) -> dict:
    """Report metrics from a guard-state SNAPSHOT — never fetches, never persists.

    The pod owns the cTrader tokens and writes prop_guard_state_ctrader.json on
    its volume. A second host that rebuilds these from the broker has to refresh
    the grant, which rotates the refresh token and revokes the pod's — the
    2026-10-05 NAV failure (Mac launchd prop guard + hourly report both looping on
    CH_ACCESS_TOKEN_INVALID). Readers that only want the NUMBERS take the pod's
    snapshot through scripts/prop_health.run_probe()/pick_guard_state() and render
    it here. Formulas mirror update() so both readers agree to the cent.
    """
    if not st:
        return {}
    nav = st.get('last_nav')
    start = st.get('start_nav')
    anchor = st.get('day_anchor_nav')
    low = st.get('day_low_nav')
    if nav is None or anchor is None:
        return {}
    peak = st.get('peak_nav') if PEAK_ANCHOR == 'peak' else start
    raw_peak_low = st.get('peak_low_nav') if PEAK_ANCHOR == 'peak' else low
    peak_low = nav if raw_peak_low is None else min(nav, raw_peak_low)
    total_dd_now = (nav - peak) / peak if peak else 0.0
    total_dd_worst_since_peak = (peak_low - peak) / peak if peak else 0.0
    daily_dd_now = (nav - anchor) / anchor if anchor else 0.0
    daily_dd_worst = (low - anchor) / anchor if low is not None and anchor else daily_dd_now
    gain = (nav - start) / start if start else 0.0
    return {
        'nav': nav, 'anchor_nav': peak, 'start_nav': start, 'day_anchor': anchor,
        'day_low': low,
        'peak_low': peak_low,
        'day_base_balance': st.get('day_base_balance'),
        'day_base_equity': st.get('day_base_equity'),
        'total_dd_now': total_dd_now,
        'total_dd_worst_since_peak': total_dd_worst_since_peak,
        'daily_dd_now': daily_dd_now,
        'daily_dd_worst': daily_dd_worst,
        'max_total_dd': st.get('max_total_dd', 0.0),
        'worst_daily_dd_all': st.get('worst_daily_dd', 0.0),
        'gain': gain,
    }

def report_section(m: dict = None, compact: bool = False) -> str:
    """Formatted Telegram section. Computes fresh metrics if none supplied.

    `compact` renders the same figures — NAV, daily drawdown vs limit, total
    drawdown vs limit, profit vs target — in two lines instead of seven, for the
    routine 4h report where this is the only account-level block.
    """
    if m is None:
        m = update()
    if not m:
        return '🛡 <b>Prop Limits</b>\n  (account NAV unavailable)'
    total_dd_eff = min(m['total_dd_now'], m.get('total_dd_worst_since_peak', m['total_dd_now']))
    if compact:
        di = _status_icon(m['daily_dd_worst'], DAILY_DD_LIMIT)
        ti = _status_icon(total_dd_eff, TOTAL_DD_LIMIT)
        anchor_label = 'start' if PEAK_ANCHOR == 'start' else 'peak'
        return (
            f"🛡 <b>Prop</b> ({VENUE}) ${m['nav']:,.0f}\n"
            f"  day {m['daily_dd_now']*100:+.2f}% "
            f"(worst {m['daily_dd_worst']*100:+.2f}%) /-{DAILY_DD_LIMIT*100:.0f}% {di}  ·  "
            f"total {m['total_dd_now']*100:+.2f}% from {anchor_label} "
            f"/-{TOTAL_DD_LIMIT*100:.0f}% {ti}  ·  "
            f"P {m['gain']*100:+.2f}%/+{PROFIT_TARGET*100:.0f}%"
        )
    di = _status_icon(m['daily_dd_worst'], DAILY_DD_LIMIT)
    ti = _status_icon(total_dd_eff, TOTAL_DD_LIMIT)
    anchor_label = 'start' if PEAK_ANCHOR == 'start' else 'peak'
    prof_used = m['gain'] / PROFIT_TARGET if PROFIT_TARGET else 0
    pi = '🎯' if m['gain'] >= PROFIT_TARGET else '📈'
    return (
        '🛡 <b>Prop Limits</b> (FTMO 2-step / The5ers — open equity)\n'
        f"  NAV: ${m['nav']:,.0f}  (start ${m['start_nav']:,.0f})\n"
        f"  Daily: {m['daily_dd_now']*100:+.2f}% (worst today {m['daily_dd_worst']*100:+.2f}%) "
        f"/ -{DAILY_DD_LIMIT*100:.0f}% {di}\n"
        f"  Base:  ${m['day_anchor']:,.0f} {_base_legs(m)} — "
        f"floor ${m['day_anchor']*(1-DAILY_DD_LIMIT):,.0f}\n"
        f"  Total: {m['total_dd_now']*100:+.2f}% from {anchor_label} / -{TOTAL_DD_LIMIT*100:.0f}% {ti}\n"
        f"  Profit: {m['gain']*100:+.2f}% / +{PROFIT_TARGET*100:.0f}% target ({prof_used*100:.0f}%) {pi}\n"
        f"  Worst-ever: daily {m['worst_daily_dd_all']*100:+.2f}%, total {m['max_total_dd']*100:+.2f}%"
    )


def _maybe_alert(m: dict) -> None:
    """Send a Telegram alert when a drawdown crosses the warn/breach threshold,
    de-duplicated per day so it doesn't spam every run."""
    if not m or ALERT_MODE in ('0', 'off', 'none', 'false'):
        return
    total_dd_eff = min(m['total_dd_now'], m.get('total_dd_worst_since_peak', m['total_dd_now']))
    daily_used = max(0.0, -m['daily_dd_worst']) / DAILY_DD_LIMIT
    total_used = max(0.0, -total_dd_eff) / TOTAL_DD_LIMIT
    level = None
    if daily_used >= 1.0 or total_used >= 1.0:
        level = 'breach'
    elif daily_used >= WARN_FRACTION or total_used >= WARN_FRACTION:
        level = 'warn'
    if level is None:
        return
    if level == 'warn' and ALERT_MODE in ('breach', 'breach_only'):
        return
    st = _load_state()
    key = f"{st.get('day')}:{level}"
    if st.get('last_alert_key') == key:
        return  # already alerted at this level today
    try:
        from telegram_bot import notify_html
        emoji = '🚨' if level == 'breach' else '⚠️'
        notify_html(
            f"{emoji} <b>PROP DD {level.upper()}</b>\n"
            f"Daily: {m['daily_dd_worst']*100:+.2f}% / -{DAILY_DD_LIMIT*100:.0f}% "
            f"({daily_used*100:.0f}% used)\n"
            f"Total: {total_dd_eff*100:+.2f}% / -{TOTAL_DD_LIMIT*100:.0f}% "
            f"({total_used*100:.0f}% used)\n"
            f"NAV: ${m['nav']:,.0f}"
        )
        st['last_alert_key'] = key
        _save_state(st)
    except Exception as e:
        print(f'[prop_guard] alert failed: {e}', file=sys.stderr)


def _update_halt_flag(m: dict) -> None:
    """Write trading_halt.flag when a DD reaches HALT_FRACTION of its limit;
    remove it once BOTH daily and worst-since-peak total are back under (for
    trailing underwater total, worst-since-peak resets on a new high-water
    mark). No-op unless PROP_GUARD_HALT=1. live_test reads the flag before
    every order."""
    if not HALT_ENABLED or not m:
        return
    total_dd_eff = min(m['total_dd_now'], m.get('total_dd_worst_since_peak', m['total_dd_now']))
    daily_used = max(0.0, -m['daily_dd_worst']) / DAILY_DD_LIMIT
    total_used = max(0.0, -total_dd_eff) / TOTAL_DD_LIMIT
    breached = daily_used >= HALT_FRACTION or total_used >= HALT_FRACTION
    try:
        if breached:
            which = []
            if daily_used >= HALT_FRACTION: which.append(f'daily {m["daily_dd_worst"]*100:+.2f}%')
            if total_used >= HALT_FRACTION: which.append(f'total {total_dd_eff*100:+.2f}%')
            payload = {
                'flatten': HALT_FLATTEN,
                'reason': 'DD ' + ' & '.join(which) + f' >= {HALT_FRACTION*100:.0f}% of limit',
                'daily_dd_worst': m['daily_dd_worst'], 'total_dd_now': m['total_dd_now'],
                'total_dd_worst_since_peak': total_dd_eff,
                'nav': m['nav'], 'ts': datetime.now(timezone.utc).isoformat(),
            }
            _atomic_write_json(HALT_FLAG_FILE, payload, indent=1)
            print(f'[prop_guard] ⛔ HALT flag WRITTEN ({payload["reason"]}, '
                  f'flatten={HALT_FLATTEN})', file=sys.stderr)
        elif os.path.exists(HALT_FLAG_FILE):
            os.remove(HALT_FLAG_FILE)
            print('[prop_guard] ✅ HALT flag cleared (DD recovered under threshold)', file=sys.stderr)
    except Exception as e:
        print(f'[prop_guard] halt-flag update failed: {e}', file=sys.stderr)


def main():
    ap = argparse.ArgumentParser(description='Prop-firm account drawdown monitor')
    ap.add_argument('--quiet', action='store_true', help='update state silently (for schedulers)')
    args = ap.parse_args()
    m = update()
    _maybe_alert(m)
    _update_halt_flag(m)
    if not args.quiet:
        print(report_section(m))


if __name__ == '__main__':
    main()
