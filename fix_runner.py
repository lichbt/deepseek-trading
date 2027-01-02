#!/usr/bin/env python3
"""Single-process, non-netting, HEDGING FIX runner for The5ers (cTrader).

One process, one FIX session, all cTrader-tradeable paper_trading sleeves. Each
sleeve owns its own position by PosID (hedging): open -> store PosID; flip/exit ->
close_position(that PosID) then open new. Reuses the existing strategy signal +
sizing; only execute/close is FIX. OANDA netting paper book is untouched.

    ./venv/bin/python fix_runner.py --once            # DRY-RUN one pass (no orders)
    ./venv/bin/python fix_runner.py                   # DRY-RUN loop
    ./venv/bin/python fix_runner.py --live            # place real orders

ponytail ceilings (fill before heavy live use):
  * cTrader per-symbol min/step VOLUME isn't wired — units are the risk-model value
    clipped to a coarse floor. Pull real min/step from the cTrader symbol specs
    (SecurityList 1008/volume fields) before trusting live sizing precision.
  * daily equity reconcile to the broker's real balance is a TODO hook (reconcile()).
"""
import os, sys, json, time, argparse, traceback, random, signal
from datetime import datetime, timedelta, timezone
import numpy as np, pandas as pd
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from validator import create_strategy_function
from pipeline_utils import init_db, ROLL_FLAT_INSTRUMENTS_DEFAULT
from data_fetcher import get_candles_date_range
from supplementary_data import inject_supplementary_data
import portfolio as P
import kelly_policy
from fix_adapter import FixAdapter, _FIX_SYMBOL_ID, FIX_START_EQUITY, _MIN_VOL
from ctrader_adapter import OandaAdapter          # OANDA is the DATA source (price/candles)

# Base risk per trade — the ONLY term that scales the whole book uniformly. Everything
# else in size_units() is per-sleeve (ws, kelly, corr, decay) or a clamp (MAXRISK), so
# this is the knob you move to hold book magnitude constant when the sleeve count
# changes (_apply_cluster_caps drops the risk a binding cap frees instead of
# redistributing it, so N is a magnitude lever too).
#
# BASE_RISK is the ONLY name. FIX_RISK used to be honoured as a fallback because the
# Zeabur dashboard still said FIX_RISK while .env had moved on, and the pod env is a
# hand-maintained list that drifts from .env silently — dropping the old name then would
# have sized the live book off the code default. That migration is COMPLETE: the pod env
# carries BASE_RISK and no FIX_RISK (verified 2026-08-08), so the alias is retired per the
# plan recorded here.
#
# The alias was not free. .env ended up holding BOTH names DISAGREEING (BASE_RISK=0.002
# against FIX_RISK=0.005), so a local runner silently sized at 0.2% while the pod ran
# 0.5%, and deleting one line would have moved the book with nothing in the logs. One
# name cannot drift from itself.
#
# Separate from OANDA's RISK_PER_TRADE, which sizes the paper book.
RISK = float(os.getenv('BASE_RISK') or '0.005')
MAXRISK = float(os.getenv('FIX_MAXRISK', '0.02'))   # per-trade hard cap; skip open if min-lot exceeds it

# Book-magnitude scale, applied on top of BASE_RISK. Separate knob, ONE job:
# BASE_RISK is the per-trade risk budget ("0.5% per position") and BOOK_SCALE is
# how hot the whole book runs. Keeping them apart means the sizing decision and
# the book decision can be reasoned about — and changed — independently.
#
# BE CLEAR ABOUT WHAT THIS IS: it MULTIPLIES BASE_RISK. `BOOK_SCALE=1.10` at
# BASE_RISK 0.005 is byte-identical to BASE_RISK 0.0055 at BOOK_SCALE 1.0 —
# verified over 674 bars, max equity difference 0.0. It is NOT an extra
# dimension of risk, it is the same lever with a clearer name, so setting BOTH
# compounds. The effective figure is printed at startup for exactly that reason.
#
# It lives HERE and not in portfolio.py's weight vector on purpose: live_test
# treats "weights don't sum to 1.0" as evidence of an upstream bug and clamps on
# it (live_test.py:265), so scaling the written weights would trip a real safety
# net and blind it to the bug it exists to catch.
BOOK_SCALE = float(os.getenv('BOOK_SCALE', '1.0'))
EFF_RISK = RISK * BOOK_SCALE                        # what actually sizes a trade

# Optional fixed-dollar risk per trade, OFF by default (0 = percent-of-equity).
# When set, a trade risks FIXED_RISK_USD scaled by the sleeve's RELATIVE
# multipliers (ws / corr / kelly / decay) instead of a fraction of live equity.
# Measured 2026-11-23 on the 38-sleeve book: percent sizing risks $504/trade at
# $100.8k equity and $1,099 at $219.7k, so fixed $504 would run at 46% of the
# intended size at the peak. Trade-off is not symmetric: percent sizing ALSO
# de-risks for free inside a drawdown ($92.5k trough => 8% smaller clips), which
# is what you want against the underwater max-loss line; fixed-$ keeps the dollar risk
# constant and therefore gets sharper near the wall. Kept as a knob, not a
# replacement, so the two can be measured against each other.
FIXED_RISK_USD = float(os.getenv('FIXED_RISK_USD') or '0')
# Account-level prop_risk_model overlays — opt-in via env, OFF by default so
# code deploys never silently move live position sizes without an env change.
PROP_UW_THROTTLE = os.getenv('PROP_UW_THROTTLE', '0') == '1'
PROP_UW_START    = float(os.getenv('PROP_UW_START', '0.03'))
PROP_UW_END      = float(os.getenv('PROP_UW_END', '0.07'))
PROP_UW_FLOOR    = float(os.getenv('PROP_UW_FLOOR', '0.35'))
PROP_MAX_OPEN_RISK = float(os.getenv('PROP_MAX_OPEN_RISK', '0') or '0')
# Execution venue. 'ctrader' is the default and the only funded path — the Open API
# attaches the stop to the position instead of a separate order that can outlive it.
# FAIL CLOSED: a missing or misspelt VENUE must not silently come up on the legacy
# FIX path, whose close-by-dead-PosID OPENS the opposite position. Rollback to FIX is
# therefore VENUE=fix, an explicit flag, never an absent env var.
VENUE = os.getenv('VENUE', 'ctrader').strip().lower()
DEFAULT_STOP_MULT = 2.0
# Kelly constants live in kelly_policy — this book and live_test held separate
# copies that nothing kept in sync. Re-exported so existing readers still work.
KELLY_WIN, KELLY_MIN, KELLY_UP = (kelly_policy.ACTIVE_WINDOW,
                                  kelly_policy.MIN_TRADES,
                                  kelly_policy.UP)
STATE_FILE = os.path.join(os.path.dirname(__file__), 'fix_runner_state.json')

# Trigger-driven scheduling. RUNNER_MODE=cron makes the runner NEVER start a pass on its
# own — no pass on boot, no internal --at schedule — so a redeploy stops being a trading
# action. Something outside (host cron) creates TRIGGER_FILE and the runner picks it up.
#
# Why a file and not `kubectl exec fix_runner --once`: state is loaded ONCE at startup and
# written back, so a second process would clobber the resident's view and silently lose a
# pos_id. One process stays the only writer. The file also waits on disk, so a pod that is
# mid-restart at the trigger time runs the pass late instead of skipping the day.
#
# Both paths resolve through realpath because /app/fix_runner_state.json is a symlink to
# the mounted volume — the trigger and receipt must land on /data, not in the image.
RUNNER_MODE   = os.getenv('RUNNER_MODE', '').strip().lower()
_STATE_DIR    = os.path.dirname(os.path.realpath(STATE_FILE))
TRIGGER_FILE  = os.path.join(_STATE_DIR, 'trade_now')
RECEIPT_FILE  = os.path.join(_STATE_DIR, 'last_pass.json')
# Intraday (H4/H1) trigger and receipt: host cron touches trade_intraday_now at
# :02 past every UTC hour (timezone-independent); fix_runner gates H4 on broker
# 4h bar boundaries (NY DST-aware) and leaves D/W sleeves to the daily pass.
INTRADAY_TRIGGER_FILE = os.path.join(_STATE_DIR, 'trade_intraday_now')
INTRADAY_RECEIPT_FILE = os.path.join(_STATE_DIR, 'last_intraday_pass.json')
SUPPORTED_TIMEFRAMES  = ('D', 'W', 'H4', 'H1')
INTRADAY_TIMEFRAMES   = frozenset({'H4', 'H1'})
# Single-chunk OANDA lookbacks (< INTRADAY_CHUNK_DAYS so each fetch is 1 HTTP
# call while still returning ~770-1,070 H4 bars / ~1,520-2,130 H1 bars).
INTRADAY_LOOKBACK_DAYS = {'H4': 179, 'H1': 89}
# Page refresh rides this same process for the same reason as the pass: a second
# process would open a second cTrader account session and evict the runner's.
EQUITY_TRIGGER = os.path.join(_STATE_DIR, 'equity_now')
EQUITY_PAGE    = os.path.join(_STATE_DIR, 'book_equity.html')
EQUITY_BACKTEST = os.path.join(_STATE_DIR, 'book_backtest.json')
EQUITY_CHANGELOG = os.path.join(_STATE_DIR, 'book_changelog.json')
EQUITY_DEPLOY_LOG = os.path.join(_STATE_DIR, 'deploy_book_local.log')
EQUITY_GUARD_STATE = os.path.join(_STATE_DIR, 'prop_guard_state_ctrader.json')
TRIGGER_POLL  = int(os.getenv('TRIGGER_POLL', '60'))
# Seconds between startup adapter-build attempts. See build_live_adapters_retrying:
# the old behaviour (raise on the first failed handshake) let one 20s cTrader auth
# timeout crash the container 5 times, at which point Zeabur suspended the service
# and deleted the Deployment.
BOOT_RETRY_SECS = int(os.getenv('BOOT_RETRY_SECS', '60'))
# Added spread on top of BOOT_RETRY_SECS. Two processes on one account (prop
# runner + the h1 EA) that boot in lockstep re-auth into each other forever;
# a random extra 0-30s lets them settle on different rounds.
BOOT_RETRY_JITTER_SECS = int(os.getenv('BOOT_RETRY_JITTER_SECS', '30'))
# After this many consecutive failed adapter builds, exit and let the container's
# restart policy supply a fresh process. The long-lived client does NOT recover from a
# long venue outage by itself: on 2026-12-13 a fresh process inside the same container
# authenticated in 2.9s while the resident one kept timing out on attempt 64, two hours
# after the venue returned. `restart: unless-stopped` gives it a new reactor and TCP
# stack, which is the only thing that worked. 0 restores the never-exit behaviour —
# use that on Zeabur, whose control plane suspends a deployment that crash-loops.
BOOT_MAX_FAILURES = int(os.getenv('FIX_BOOT_MAX_FAILURES', '30'))

# ---------------------------------------------------------------------------
# DRAWDOWN CIRCUIT BREAKER (N3/N4)
#
# WHY IN THIS PROCESS. State is loaded once at startup (:656) and written back
# after every pass (:579), so a second process checking equity and closing
# positions would clobber the resident's in-memory view and lose a pos_id — and
# a close aimed at a dead id opens the OPPOSITE position rather than erroring.
# The cron wait loop is already awake every TRIGGER_POLL seconds, so the guard
# rides in it: no new process, no cross-filesystem flag, one state writer.
#
# WHY IT EXISTS. CLUSTER_CAP bounds each cluster (RISK x CLUSTER_CAP, e.g.
# 1.50% at 0.005 x 3.0) and MAXRISK bounds each trade, while aggregate open-risk
# capping (PROP_MAX_OPEN_RISK) is opt-in. Measured 2026-08-05 on the 23-sleeve
# book: the arithmetic max if every sleeve stops on one day is 3.985% against a
# 3% wall, and sized-for exposure has historically peaked at 2.998%.
GUARD_ENABLED    = os.getenv('PROP_GUARD_HALT', '0') == '1'
GUARD_DAILY_LIM  = float(os.getenv('PROP_DAILY_DD_LIMIT', '0.03'))
GUARD_TOTAL_LIM  = float(os.getenv('PROP_TOTAL_DD_LIMIT', '0.10'))
GUARD_FRACTION   = float(os.getenv('PROP_HALT_FRACTION', '0.80'))   # halt at 80% of a limit
GUARD_EVERY      = int(os.getenv('PROP_GUARD_EVERY', '5'))          # sample every Nth poll
# Consecutive equity-less guard ticks before the runner exits for a container
# restart. THE GUARD'S OWN FAILURE MODE IS SILENCE: it samples through the live
# cTrader client, so a wedged client freezes last_updated while the pod stays
# 1/1 Running and every tick prints one line to stderr. 2026-10-03: blind from
# 16:29 until the Mac-side monitor noticed 195 min later. 10 ticks at the pod's
# 60s cadence = 10 min, comfortably inside that 30 min threshold. A restart is
# the one cure the SDK cannot apply in-process: the Twisted reactor is
# process-global and is never re-created, so discarded clients pile up on a
# reactor that no longer completes a handshake — a fresh process is what fixed
# this by hand on 2026-10-03 and again on 2026-10-04.
GUARD_RESTART_AFTER = int(os.getenv('GUARD_RESTART_AFTER', '10'))
HALT_FILE        = os.path.join(_STATE_DIR, 'trading_halt.json')

# ---- ROLL-FLAT: stop paying carry on the instruments that pay the most of it ----
#
# Swap is charged only on a position held THROUGH the broker's midnight roll, so
# closing just before it and reopening after replaces a day of carry with one
# round trip. On this book that is worth +19.33% vs +5.03% over 2024-01-01..
# 2026-08-08 (risk 0.005, swap and spread charged) — the carry is 47% of gross.
#
# SCOPE IS A PER-INSTRUMENT RATIO, not a policy. Roll-flat pays a round trip in
# place of one day's carry and both legs are linear in units, so the test is
# carry/day / round-trip. RE-MEASURED 2026-08-11 on the BROKER'S OWN commission
# card (the earlier figures used pipeline_utils' OANDA card, which overcharged
# gold 4.5x and so understated its headroom):
#     NAS100 17.94x   DE30 2.78x   XAU 2.43x   SPX500 1.44x   XAG 1.39x
#     XCU 1.28x   ETH 0.85x   BTC 0.65x   every FX pair 0.38-0.79x
# Below 1.0 the round trip costs MORE than the swap it avoids, so BTC and ETH
# must never be in this set — measured, a BTC-only arm LOSES 0.17pp.
#
# XAU now clears the same bar DE30 does and is worth +1.08pp, but the DEFAULT
# BELOW IS DELIBERATELY UNCHANGED: the pod does not set ROLL_FLAT_INSTRUMENTS, so
# editing this default would change live behaviour on the next restart without an
# interlock. Add gold by SETTING THE ENV VAR, not by editing this line.
#
# DEFAULT OFF. Like VENUE, this is inert until deliberately set, so rollback is
# unsetting the env var and restarting rather than a code revert.
ROLL_FLAT        = os.getenv('ROLL_FLAT', '0') == '1'
# SINGLE SOURCE OF TRUTH (2026-09-16). This used to be its own literal
# ('NAS100_USD,DE30_EUR,SPX500_USD') while pipeline_utils carried a DIFFERENT one
# (13 instruments, EUR_GBP not AU200_AUD, no SPX500) — so the scorer and the live
# runner disagreed about which sleeves pay a round trip instead of carry. Both now
# read pipeline_utils.ROLL_FLAT_SCOPE, which itself honours the pod's
# ROLL_FLAT_INSTRUMENTS env. In production the env is set, so this default is only
# a fallback; keeping it identical is what stops the two drifting apart again.
ROLL_FLAT_INSTS  = {i.strip() for i in os.getenv(
    'ROLL_FLAT_INSTRUMENTS', ROLL_FLAT_INSTRUMENTS_DEFAULT).split(',') if i.strip()}
# Minutes before the broker's midnight to close in. The index session shuts 10
# minutes BEFORE the roll in both DST regimes (summer 20:50 UTC, winter 21:50),
# so the window is the last sliver of the session, not a UTC constant — a fixed
# UTC time pays the whole carry for the ~4.5 months the offset is +2 instead of
# +3, and nothing would report it.
ROLL_FLAT_LEAD   = int(os.getenv('ROLL_FLAT_LEAD_MIN', '25'))
# Stop trying this many minutes BEFORE the deadline. A close that fills at
# 23:49:59 is a fill; one that arrives at 23:50:01 is a reject, and a rejected
# close after the stop has been cancelled is how the position ended up bare on
# 2026-08-10.
ROLL_FLAT_GRACE  = int(os.getenv('ROLL_FLAT_GRACE_MIN', '3'))
ROLL_FLAT_FILE   = os.path.join(_STATE_DIR, 'roll_flat_state.json')
# POST-ROLL REOPEN: resume roll-flat sleeves right after their own market
# reopens past broker midnight instead of waiting until the 01:15 UTC cron pass.
# Per-instrument session-gated (`session_start` + delay), so US/EU indices and
# gold resume ~5m after their reopen while Asian markets (HK/China/AU200) wait
# for their own exchange open. Default OFF so rollback is unsetting the env var.
ROLL_FLAT_REOPEN         = os.getenv('ROLL_FLAT_REOPEN', '0') == '1'
ROLL_FLAT_REOPEN_DELAY   = int(os.getenv('ROLL_FLAT_REOPEN_DELAY_MIN', '5'))
ROLL_FLAT_REOPEN_BACKOFF = int(os.getenv('ROLL_FLAT_REOPEN_BACKOFF_SEC', '300'))
# Live spread-calm gate: after the session has been open ROLL_FLAT_REOPEN_DELAY
# minutes, check the broker's live spread against CTRADER_SPREAD_PCT[inst] *
# ROLL_FLAT_REOPEN_MAX_SPREAD_MULT. Wait while spread is wide, up to
# ROLL_FLAT_REOPEN_SPREAD_WAIT_MIN minutes after session open (then proceed so
# a volatile night does not sit flat until the 01:15Z pass).
ROLL_FLAT_REOPEN_MAX_SPREAD_MULT = float(os.getenv('ROLL_FLAT_REOPEN_MAX_SPREAD_MULT', '2.0'))
ROLL_FLAT_REOPEN_SPREAD_WAIT     = int(os.getenv('ROLL_FLAT_REOPEN_SPREAD_WAIT_MIN', '25'))

# ---- WEEKEND-FLAT: surrender the position over the weekend ----
#
# A DIFFERENT TRADE FROM ROLL-FLAT, not a longer version of it. Roll-flat swaps one
# day's carry for one round trip and keeps the exposure; weekend-flat SURRENDERS the
# exposure until the strategy says something new. Its cost is therefore FOREGONE
# EDGE, not spread, which is why it cannot be screened with a carry/round-trip ratio
# and had to be simulated.
#
# Measured 2026-08-11 (risk_model_sim, 22 sleeves, ctrader, commission+swap charged,
# 2024-01-01..2026-08-10): weekend-flat on SPX500/XAG/XCU combined with roll-flat on
# NAS100/DE30/XAU returns +18.02% with maxDD -2.65% and worst intraday day -1.44%,
# against the roll-only book's +19.98% / -5.98% / -2.19%. It BUYS TAIL, it does not
# buy return — and the tail is what the daily wall judges. Weekend-flat alone LOSES
# 1.48pp, because sitting out weekends forgoes more edge than the carry it saves.
#
# THE CLOSE PRESERVES THE SIGNAL, AND THAT IS WHAT MAKES THE ARM SAFE. flatten_all
# is called with preserve_signal=True, so each sleeve becomes FLAT(its own signal)
# rather than FLAT(0) — acts_on_signal then returns False on every pass between the
# Friday close and the reopen. A FLAT(0) close on a Friday would instead
# re-establish on the next pass, 21:15 UTC, into a market shut until Sunday.
#
# THE REOPEN IS A SEPARATE STEP, not a flag on the close. weekend_flat_reopen runs
# on the first pass of the NEXT broker week and clears the latched sleeves to
# FLAT(0), so they act on whatever the strategy says that morning. See
# WEEKEND_FLAT_REENTRY below for why it is default on and what it costs.
#
# THE WINDOW IS SHARED WITH ROLL-FLAT ON PURPOSE. The Friday roll instant IS the
# weekly close for these instruments, so roll_flat_due already computes the right
# moment (earlier of the session close and the roll, on both clocks). Weekend-flat
# is that same window, fired only on a broker-clock Friday, latched per week.
#
# DEFAULT OFF, like ROLL_FLAT and VENUE — inert until deliberately set, so rollback
# is unsetting the env var and rolling the pod, never a code revert.
WEEKEND_FLAT       = os.getenv('WEEKEND_FLAT', '0') == '1'
# WHERE THE SCOPE CAME FROM, for the banner. An unset var and a var set to exactly
# the default are indistinguishable in the log otherwise, and the difference
# matters: the default is a CODE constant that a future edit would change silently
# on the next restart, while an explicitly-set var is under the interlock. This is
# the ambiguity that forced the "do NOT edit this default" warning above.
_RF_FROM_ENV       = os.getenv('ROLL_FLAT_INSTRUMENTS') is not None
_WF_FROM_ENV       = os.getenv('WEEKEND_FLAT_INSTRUMENTS') is not None
# Instruments whose WEEKEND carry justifies giving up the exposure. Not the same
# question as roll-flat's: this set is the one the simulation picked, not a ratio.
WEEKEND_FLAT_INSTS = {i.strip() for i in os.getenv(
    'WEEKEND_FLAT_INSTRUMENTS', 'SPX500_USD,XAG_USD,XCU_USD').split(',') if i.strip()}
WEEKEND_FLAT_FILE  = os.path.join(_STATE_DIR, 'weekend_flat_state.json')
# MONDAY RE-ENTRY, and it is DEFAULT ON — the operator's setting, chosen 2026-08-17.
#
# The leg surrenders the exposure over the weekend and takes it back at the first
# pass of the new broker week. That is a DIFFERENT POLICY from the one the
# 2026-08-11 figures were measured on, which sat out until the signal flipped, and
# the difference is not small: measured 2026-08-17 (risk_model_sim, same 22 sleeves,
# ctrader, swap+spread charged, 2024-01-01..2026-08-10) re-entry saves $4,081 of XAG
# carry for $617 of extra entry fee and beats HOLDING on every axis, but at matched
# worst-day-intraday it runs 71% more account drawdown than sitting out (-6.92% vs
# -4.05%). It is armed because it is what the operator wants the book to do, not
# because it dominates. WEEKEND_FLAT_REENTRY=0 restores the sit-out without a code
# revert — the same rollback shape as WEEKEND_FLAT and ROLL_FLAT themselves.
#
# WHY THIS IS NOT `preserve_signal=False`. Clearing the signal at the Friday close
# would re-establish on the NEXT pass, 21:15 UTC Friday, into a market shut until
# Sunday — the hazard the close's docstring calls out. The reopen is therefore a
# separate, explicit step that runs on a LATER broker day, off the latch the close
# already writes. No new state, and the shut-market window is skipped by
# construction rather than by scheduling.
WEEKEND_FLAT_REENTRY = os.getenv('WEEKEND_FLAT_REENTRY', '1') == '1'

# ── DEFERRED ACTIONS: the pass runs at ONE instant, sessions are not all open at it ──
#
# The pod places every order in a single daily pass (RUNNER_MODE=cron, 00:15 UTC).
# Until now the ordinary entry/exit path had NO session check — roll-flat (see
# roll_flat_due) and weekend-flat both consult the venue schedule, but a plain
# signal-change order was simply sent, and a shut market answered with a reject.
#
# That is not hypothetical and not rare. Measured 2026-08-18 against the broker's
# own ProtoOASymbolByIdReq for all 22 routable instruments, at the 00:15 UTC pass:
#   AU200_AUD  open in EU summer only — SHUT from ~26 Oct to ~29 Mar, because it
#              opens 02:50 Europe/Bucharest and the pass lands 02:15 in EU winter.
#   HK33_HKD   SHUT year-round, in every sampled season. An HK33 sleeve on this
#              book would place ZERO fills and nothing would say so.
# The other 20 are open in every regime.
#
# The existing reject path preserves the signal so the order is "retried next pass"
# — but under cron the next pass is 24h later and lands at the same shut instant,
# so for these two the retry never terminates. The signal is held forever and the
# sleeve reads as live while being structurally unable to trade.
#
# DEFERRING IS ALSO A SAFETY FIX, NOT ONLY AN AVAILABILITY ONE. The close path
# cancels the broker stop BEFORE closing, so a close sent into a shut session can
# cancel the stop and then have the close rejected — leaving the position bare.
# That exact sequence left NAS100 unstopped for ~3h on 2026-08-10. Gating on the
# session means we never start a close we cannot finish.
#
# DEFAULT OFF, like ROLL_FLAT, WEEKEND_FLAT and VENUE: inert until deliberately
# set, so rollback is unsetting DEFER_SHUT_MARKET, never a code revert.
DEFER_SHUT_MARKET = os.getenv('DEFER_SHUT_MARKET', '0') == '1'
DEFER_FILE        = os.path.join(_STATE_DIR, 'deferred_actions.json')


from prop_guard import _atomic_write_json  # noqa: E402


def halt_decision(equity, day_anchor, start_equity,
                  daily_limit=None, total_limit=None, fraction=None,
                  day_low=None, total_low=None):
    """-> None | 'daily' | 'total'. Pure: no clock, no I/O, no broker.

    Both drawdowns are measured on EQUITY INCLUDING OPEN POSITIONS, because that
    is what the firm measures — a floating loss counts against the limit exactly
    like a realised one.

    `day_anchor` is the daily BASE: max(balance, equity) snapshotted at midnight
    server time (prop_guard.daily_base), not the equity at whatever moment we
    happened to sample.

    `day_low` is the lowest equity seen today, and it — not `equity` — is what the
    daily test uses. The rule breaches "if your equity drops below your calculated
    daily threshold AT ANY POINT during the day", so comparing only the currently
    sampled tick misses a dip that recovered between samples: the account is gone
    and the guard never saw it. Defaults to `equity` so a caller without a
    persisted low degrades to the old behaviour rather than to no check.

    `total_low` is the chronologically tracked low SINCE `start_equity` (the
    running peak) was established. Passing `day_low` into the total test can
    compare a pre-peak morning dip against an afternoon all-time high and
    fabricate a permanent total halt on a winning day; live callers pass
    `prop_guard`'s chronological `peak_low` here, while prior-peak callers
    (like `risk_model_sim`) may omit it or pass `low_cotimed` directly.

    Total is checked FIRST and is the more serious verdict: the daily anchor
    resets every session, the total peak never does, so a total breach must not
    be reported as the recoverable one.

    `start_equity` is the TOTAL anchor and must be prop_guard's `anchor_nav` —
    the equity HIGH-WATER MARK, because the rule is underwater drawdown (10% off
    the peak). Passing the initial balance here (as this did until 2026-11-24)
    measures an FTMO-style static floor and stays silent through a real DQ.
    """
    daily_limit = GUARD_DAILY_LIM if daily_limit is None else daily_limit
    total_limit = GUARD_TOTAL_LIM if total_limit is None else total_limit
    fraction    = GUARD_FRACTION if fraction is None else fraction
    if not equity or not day_anchor or not start_equity:
        return None                                  # unknown != safe, but unknown != breach
    daily_low = equity if not day_low else min(float(day_low), float(equity))
    if total_low is not None:
        t_low = float(equity) if not total_low else min(float(total_low), float(equity))
    else:
        t_low = daily_low
    # EPS because the thresholds are products of decimals that have no exact
    # binary form: 0.03 * 0.80 is -0.024000000000000004, so an equity exactly
    # 2.40% down compared as strictly-greater and did NOT halt. On a threshold
    # whose whole job is firing before a permanent termination, round toward
    # halting.
    eps = 1e-9
    if (t_low - start_equity) / start_equity <= -abs(total_limit) * fraction + eps:
        return 'total'
    if (daily_low - day_anchor) / day_anchor <= -abs(daily_limit) * fraction + eps:
        return 'daily'
    return None


def halt_is_active(halt, today):
    """Is a recorded halt still binding on `today`?

    A DAILY halt latches for the rest of the trading day and lifts when the
    broker's day rolls; because guard_tick flattens with preserve_signal=True,
    sleeves remain flat until their signal genuinely changes rather than
    auto-reopening the halted losing position on the next pass. A TOTAL halt
    never lifts on its own — clearing it is a human decision: delete
    trading_halt.json.
    """
    if not halt:
        return False
    if halt.get('kind') == 'total':
        return True
    return halt.get('day') == today

# cTrader (min_volume, step) in base-ccy/contract units. FIX SecurityList does NOT
# carry volume specs (only id/name/digits) — these are the Open API's minVolume/
# stepVolume. <<VERIFY EACH against The5ers' cTrader symbol specifications before
# heavy live use; wrong step -> rejected order or mis-size. Applied values are logged.>>
VOL_SPEC = {
    'EUR_USD': (1000, 1000), 'GBP_USD': (1000, 1000), 'USD_CHF': (1000, 1000),
    'GBP_JPY': (1000, 1000), 'EUR_JPY': (1000, 1000), 'EUR_GBP': (1000, 1000),   # FX: 1000 = 0.01 lot
    'XAU_USD': (1, 1), 'XAG_USD': (50, 50), 'XPT_USD': (1, 1), 'XPD_USD': (1, 1),
    'XCU_USD': (2000, 2000),   # copper min is 0.02 lot (not 0.01) per The5ers; locked <\$20k anyway
    # indices: min 0.01 lot confirmed, but FIX units-per-lot NOT derivable here (1 contract? 100?).
    # <<CONFIRM on the first live index fill — the ExecReport shows the accepted 38(qty).>>
    'NAS100_USD': (0.01, 0.01), 'SPX500_USD': (0.01, 0.01), 'DE30_EUR': (0.01, 0.01),
    'AU200_AUD': (0.01, 0.01), 'HK33_HKD': (0.01, 0.01),
    'WTICO_USD': (10, 10), 'NATGAS_USD': (100, 100),
    'BTC_USD': (0.01, 0.01), 'ETH_USD': (0.01, 0.01), 'LTC_USD': (0.01, 0.01),
}
# Under VENUE=ctrader the venue itself reports authoritative minVolume/stepVolume, so
# VOL_SPEC above (hand-maintained, and wrong on WTICO_USD 10-vs-1 and XCU_USD 2000-vs-250)
# must NOT be used for sizing. Loading it here keeps round_vol and min_lot_implied_risk on
# the SAME number the order is actually placed at — otherwise the MAXRISK gate reasons
# from a guess while ctrader_exec places at the real minimum.
_CT_VOL_SPEC = {}
if VENUE == 'ctrader':
    _ctpath = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'ctrader_symbols.json')
    _ctd = json.load(open(_ctpath))
    for _sec in ('instruments', 'unmapped_but_available'):
        for _i, _spec in _ctd.get(_sec, {}).items():
            # wire volume is centi-units; sizing works in units
            _CT_VOL_SPEC[_i] = (_spec['min_volume'] / 100.0, _spec['step_volume'] / 100.0)
    print(f"VENUE=ctrader — volume specs from the venue for {len(_CT_VOL_SPEC)} instruments")


def round_vol(units, inst):
    """VOL_SPEC is the hand-maintained fallback; a min volume LEARNED from a broker reject
    (fix_adapter._MIN_VOL) always wins, so sizing self-corrects per instrument. NOTE this fixes
    the min/step only — it cannot detect a wrong units BASIS (if 1 FIX unit isn't 1 price-unit,
    risk would be mis-scaled); confirm that from the first fill's accepted qty vs the lot size."""
    if VENUE == 'ctrader':
        if inst not in _CT_VOL_SPEC:
            # Loud on purpose: silently sizing off the guess table is the bug this removes.
            raise KeyError('no cTrader volume spec for %s — rebuild ctrader_symbols.json' % inst)
        mn, st = _CT_VOL_SPEC[inst]
    else:
        mn, st = VOL_SPEC.get(inst, (1, 1))
        learned = _MIN_VOL.get(_FIX_SYMBOL_ID.get(inst))   # learned from a FIX reject
        if learned:
            mn = st = learned
    return max(round(units / st) * st, mn), (mn, st)

_q2u_cache = {}
_CONV = {'JPY': ('USD_JPY', True), 'CHF': ('USD_CHF', True), 'CAD': ('USD_CAD', True),
         'HKD': ('USD_HKD', True), 'EUR': ('EUR_USD', False), 'GBP': ('GBP_USD', False),
         'AUD': ('AUD_USD', False)}
_FALLBACK = {'JPY': 1/150., 'CHF': 1/0.91, 'CAD': 1/1.37, 'HKD': 1/7.80,
             'EUR': 1.08, 'GBP': 1.25, 'AUD': 0.66}
def q2usd(inst):
    """Value of 1 quote-ccy unit in USD, from OANDA DATA (FIX has no quote session).
    USD-quoted -> 1.0 exact; else the conversion pair's latest OANDA close (fallback const).
    Cached per UTC date; transient fetch failures are NEVER cached so the next pass retries."""
    q = inst.split('_')[1]
    if q == 'USD': return 1.0
    today = datetime.now(timezone.utc).strftime('%Y-%m-%d')
    cache_key = (q, today)
    if cache_key in _q2u_cache:
        return _q2u_cache[cache_key]
    pair, invert = _CONV.get(q, (None, False))
    r = _FALLBACK.get(q, 1.0)
    if pair:
        try:
            end = (datetime.now(timezone.utc) - timedelta(days=1)).strftime('%Y-%m-%d')
            start = (datetime.now(timezone.utc) - timedelta(days=7)).strftime('%Y-%m-%d')
            px = float(get_candles_date_range(pair, start, end, granularity='D')['close'].iloc[-1])
            if not np.isfinite(px) or px <= 0:
                raise ValueError(f'non-finite/non-positive FX close {px!r}')
            r = (1.0 / px) if invert else px
            _q2u_cache[cache_key] = r
            return r
        except Exception as exc:
            print(f"  [q2usd] live fetch for {pair} failed ({exc!r}); using uncached fallback {r:g}",
                  file=sys.stderr)
            return r
    _q2u_cache[cache_key] = r
    return r

def _atr(df, n=14):
    tr = pd.concat([(df['high']-df['low']),(df['high']-df['close'].shift(1)).abs(),
                    (df['low']-df['close'].shift(1)).abs()],axis=1).max(axis=1)
    return tr.rolling(n).mean().iloc[-1]

def _rolling_kelly(raw):
    """Delegates to kelly_policy so this book and live_test cannot drift apart.
    Behaviour is unchanged — verified identical on all 24 tradeable sleeves."""
    return kelly_policy.kelly_multiplier(raw)

def load_sleeves():
    """paper_trading sleeves whose instrument cTrader offers, with portfolio scaling.

    Called ONCE at boot (and on an explicit SIGHUP live reload — deploy_book_local
    swaps /data/pipeline.db and /data/portfolio_state.json, both symlinked into
    /app, then signals), NOT per pass. This reads /app/portfolio_state.json, which
    is the mounted/IMAGE book state; re-reading every pass would add silent-resize
    hazards, so a signal is the human/deploy checkpoint that a new book is ready.
    """
    wdict = json.load(open(os.path.join(os.path.dirname(__file__),'portfolio_state.json')))
    N, W = wdict['n_strategies'], wdict['weights']
    decay = wdict.get('decay_kelly_scale', {})
    corr_peers = {}
    for pair in wdict.get('correlated_pairs', []):
        a, b = pair.get('a'), pair.get('b')
        if a and b:
            corr_peers.setdefault(a, set()).add(b)
            corr_peers.setdefault(b, set()).add(a)
    out, skipped = [], []
    for row in P.load_strategies():
        sid = row['id']
        if row['status'] != 'paper_trading':
            continue
        tf = (row['timeframe'] or 'D').strip().upper()
        if tf not in SUPPORTED_TIMEFRAMES:
            skipped.append((sid, f'{tf} timeframe not supported')); continue
        inst = row.get('instrument') or P._infer_instrument(sid)  # DB column is authoritative;
        _supported = _CT_VOL_SPEC if VENUE == 'ctrader' else _FIX_SYMBOL_ID
        if inst not in _supported:                                # infer only as fallback
            skipped.append((sid, f'{inst} not on {"cTrader" if VENUE == "ctrader" else "FIX"}')); continue
        if sid not in W or float(W[sid]) <= 0:
            skipped.append((sid, 'no weight' if sid not in W else 'zero weight')); continue
        out.append(dict(sid=sid, inst=inst, tf=tf, code=row['code'],
                        params=json.loads(row['best_params'] or '{}'),
                        arch=P._infer_archetype(row['code'], row.get('archetype') or 'standard',
                                                instrument2=row.get('instrument2')),
                        instrument2=row.get('instrument2'),
                        ws=min(W[sid]*N, 3.0),
                        decay_kelly_scale=float(decay.get(sid, 1.0)),
                        corr_peers=sorted(corr_peers.get(sid, set())),
                        fn=create_strategy_function(row['code'])))
    return out, skipped

_RELOAD = False

def _request_reload(signum, frame):
    global _RELOAD
    _RELOAD = True

def _sleep_interruptible(seconds):
    """Sleep, but wake promptly when SIGHUP asks for a book reload."""
    if _RELOAD:
        return
    if seconds <= 0:
        time.sleep(0)
        return
    deadline = time.monotonic() + seconds
    while not _RELOAD:
        left = deadline - time.monotonic()
        if left <= 0:
            break
        time.sleep(min(0.25, left))

def _apply_reload(sleeves, adapters):
    """Re-read the book in place; keep state and the authenticated session.

    Positions owned by removed sleeves stay in state and are closed by the next
    pass's sweep_orphans, exactly as after a restart. A bad read keeps the old
    book so a partial copy can never leave the runner with zero sleeves.
    """
    global _RELOAD
    _RELOAD = False
    try:
        new, skipped = load_sleeves()
        if not new:
            raise RuntimeError("reload loaded zero sleeves")
        if adapters:
            insts = {s['inst'] for s in new}
            if VENUE == 'ctrader':
                from ctrader_exec import adapter_for as _ct_adapter_for
                _syms = json.load(open(os.path.join(os.path.dirname(__file__),
                                                    'ctrader_symbols.json')))
            for inst in insts:
                if inst not in adapters['price']:
                    adapters['price'][inst] = OandaAdapter(inst)
                if inst not in adapters['fix']:
                    adapters['fix'][inst] = (_ct_adapter_for(inst, _syms)
                                             if VENUE == 'ctrader' else FixAdapter(inst))
    except Exception as e:
        print(f"  [reload] FAILED — keeping {len(sleeves)} sleeves: {e!r}", flush=True)
        return sleeves
    print(f"reloaded {len(new)} cTrader-tradeable sleeves; skipped {len(skipped)}: "
          + ", ".join(f'{s}({r})' for s, r in skipped), flush=True)
    return new

def _corr_scale(sleeve, state, sig=None):
    """Halve size when a correlated peer currently holds a live position in the
    SAME direction as the incoming trade `sig`."""
    if sig is None:
        sig = state.get(sleeve['sid'], {}).get('signal', 0)
    if sig == 0:
        return 1.0
    for peer in sleeve.get('corr_peers', []):
        pst = state.get(peer, {})
        if pst.get('pos_id') and pst.get('side') == sig:
            return 0.5
    return 1.0

def latest(sleeve, now=None):
    """Return (signal, close, atr, kelly) from recent candles, or None on error.

    For daily/weekly sleeves, `end` is keyed off the BROKER day (minus 1 day)
    rather than UTC midnight: OANDA daily candles close at broker midnight
    (21:00Z summer / 22:00Z winter), so at 23:05Z (winter) the new broker day
    has already started and today's bar is complete. Using UTC date there would
    collide with that morning's 01:15Z 24h cache key and miss the just-closed
    candle; at 01:15Z both dates match.

    For intraday sleeves (`H4`, `H1`), `end` is the exact UTC timestamp `now`
    (never in the future -> no OANDA 400) so all completed bars up to the
    current bar close are fetched in a single chunk, and `get_candles()` drops
    the in-progress candle.
    """
    inst = sleeve['inst']
    tf = (sleeve.get('tf') or 'D').strip().upper()
    if now is None:
        now_utc = datetime.now(timezone.utc)
    elif now.tzinfo is None:
        now_utc = now.replace(tzinfo=timezone.utc)
    else:
        now_utc = now.astimezone(timezone.utc)
    if tf in INTRADAY_TIMEFRAMES:
        end = now_utc.strftime('%Y-%m-%dT%H:%M:%SZ')
        lookback = INTRADAY_LOOKBACK_DAYS.get(tf, 89)
        start = (now_utc - timedelta(days=lookback)).strftime('%Y-%m-%d')
    else:
        try:
            import prop_guard as _pg
            ref_date = _pg.broker_now(now_utc).date()
        except Exception:
            ref_date = now_utc.date()
        end = (ref_date - timedelta(days=1)).strftime('%Y-%m-%d')
        start = ('2015-01-01' if tf == 'W'
                 else (ref_date - timedelta(days=1825)).strftime('%Y-%m-%d'))
    df = get_candles_date_range(inst, start, end, granularity=tf).reset_index(drop=True)
    if df.empty:
        raise ValueError(f'no {tf} candles returned for {inst} ({start}..{end})')
    df['date'] = pd.to_datetime(df['date'])
    if sleeve['arch'] != 'standard':
        df = inject_supplementary_data(df, sleeve['arch'], inst, sleeve['instrument2'], start, end, tf)
    sig = np.asarray(sleeve['fn'](df, sleeve['params'])).astype(float)
    raw = (pd.Series(sig).shift(1).fillna(0).values * df['close'].pct_change().fillna(0).values)
    atr_win = int(sleeve['params'].get('atr_window', 14))
    return int(np.sign(sig[-1])), float(df['close'].iloc[-1]), float(_atr(df, n=atr_win)), _rolling_kelly(raw)

def _risk_config(base_risk=None):
    import prop_risk_model as _prm
    return _prm.RiskConfig(
        base_risk=EFF_RISK if base_risk is None else base_risk,
        max_risk=MAXRISK,
        halt_fraction=GUARD_FRACTION,
        daily_limit=GUARD_DAILY_LIM,
        total_limit=GUARD_TOTAL_LIM,
        uw_throttle_enabled=PROP_UW_THROTTLE,
        uw_throttle_start=PROP_UW_START,
        uw_throttle_end=PROP_UW_END,
        uw_throttle_floor=PROP_UW_FLOOR,
        max_open_risk=PROP_MAX_OPEN_RISK,
    )


def _account_state_for_sizing(equity):
    import prop_risk_model as _prm
    peak = float(equity)
    day_base = float(equity)
    day_low = float(equity)
    start_bal = float(equity)
    if PROP_UW_THROTTLE:
        try:
            import prop_guard
            if VENUE == 'ctrader' and prop_guard.VENUE != 'ctrader':
                print(f"  [uw-throttle] WARNING: VENUE=ctrader but prop_guard.VENUE="
                      f"{prop_guard.VENUE!r} — reading wrong venue state; set PROP_GUARD_VENUE=ctrader",
                      file=sys.stderr)
            st = prop_guard._load_state()
            if st:
                peak = max(peak, float(st.get('peak_nav') or equity))
                day_base = float(st.get('day_anchor_nav') or equity)
                day_low = float(st.get('day_low_nav') or equity)
                start_bal = float(st.get('start_nav') or equity)
            else:
                print("  [uw-throttle] WARNING: prop_guard state unavailable — "
                      "cannot compute underwater DD, defaulting multiplier to 1.0",
                      file=sys.stderr)
        except Exception as exc:
            print(f"  [uw-throttle] WARNING: failed to load prop_guard state ({exc!r}) — "
                  f"defaulting multiplier to 1.0", file=sys.stderr)
    return _prm.AccountState(
        equity=float(equity), initial_balance=start_bal,
        step_start_balance=start_bal, day_base=day_base,
        day_low=day_low, peak_equity=peak,
    )


def _current_open_risk_fraction(state, equity, adapters=None, inst_map=None,
                                exclude_sid=None):
    """Aggregate open risk-to-stop as a fraction of current equity across live positions.

    `exclude_sid` omits the sleeve currently flipping (whose old leg was already
    closed before checking the incoming leg). If a live position has no current
    price and no persisted `'entry'`, fall back conservatively to persisted
    `'risk_usd'` or `equity * MAXRISK` (never silently count a live position as 0%).
    """
    if not equity or equity <= 0:
        return 0.0
    total_usd = 0.0
    inst_map = inst_map or {}
    for sid, st in state.items():
        if sid == exclude_sid:
            continue
        if not st.get('pos_id') or not st.get('units') or not st.get('stop') or not st.get('side'):
            continue
        inst = st.get('inst') or inst_map.get(sid)
        if not inst:
            total_usd += float(st.get('risk_usd') or (float(equity) * MAXRISK))
            continue
        px = None
        if adapters and adapters.get('price') and inst in adapters['price']:
            try:
                px = adapters['price'][inst].get_current_price()
            except Exception:
                px = None
        px = px or st.get('entry')
        if not px:
            total_usd += float(st.get('risk_usd') or (float(equity) * MAXRISK))
            continue
        dist = max(0.0, float(st['side']) * (float(px) - float(st['stop'])))
        q = q2usd(inst)
        if np.isfinite(dist) and np.isfinite(q) and q > 0:
            total_usd += dist * float(st['units']) * q
        else:
            total_usd += float(st.get('risk_usd') or (float(equity) * MAXRISK))
    return total_usd / float(equity)


def size_units(sleeve, atr, equity, kelly, corr_scale=1.0, account_state=None):
    import prop_risk_model as _prm
    stop_mult = sleeve['params'].get('stop_mult', DEFAULT_STOP_MULT)
    cfg = _risk_config(base_risk=EFF_RISK)
    acct = account_state if account_state is not None else _account_state_for_sizing(equity)
    if FIXED_RISK_USD > 0:
        # fixed dollars per trade, still scaled by the relative multipliers and
        # still capped by MAXRISK as a fraction of CURRENT equity (the cap has to
        # stay equity-relative or a shrinking account can risk more than it holds)
        mult = sleeve['ws'] * corr_scale * kelly * sleeve.get('decay_kelly_scale', 1.0)
        uw = _prm.m_underwater_throttle(acct, cfg)
        dollars = min(FIXED_RISK_USD * mult, equity * MAXRISK) * uw
    else:
        # Route percent-of-equity sizing through prop_risk_model.size_fraction
        # (reproduces min(EFF_RISK * mult, MAXRISK) identically when overlays are off).
        frac = _prm.size_fraction(
            acct, cfg,
            weight_scale=sleeve['ws'], corr_scale=corr_scale,
            kelly=kelly, decay=sleeve.get('decay_kelly_scale', 1.0),
        )
        dollars = equity * frac
    if not np.isfinite(dollars) or dollars <= 0 or not np.isfinite(atr) or atr <= 0:
        _, spec = round_vol(0, sleeve['inst'])
        return 0.0, spec
    q = q2usd(sleeve['inst'])
    if not np.isfinite(q) or q <= 0 or not np.isfinite(stop_mult) or stop_mult <= 0:
        _, spec = round_vol(0, sleeve['inst'])
        return 0.0, spec
    raw = dollars / (stop_mult * atr * q)
    return round_vol(raw, sleeve['inst'])              # -> (volume, (min, step))


def min_lot_implied_risk(sleeve, atr, equity):
    stop_mult = sleeve['params'].get('stop_mult', DEFAULT_STOP_MULT)
    units, spec = round_vol(0, sleeve['inst'])
    implied = units * stop_mult * atr * q2usd(sleeve['inst']) / max(equity, 1e-9)
    return units, spec, implied

FLAT = lambda sig=0: {'signal': sig, 'pos_id': None, 'units': 0.0, 'side': 0, 'stop': None, 'stop_ref': None}


def acts_on_signal(sig, st):
    """Does this sleeve act this pass? Entries and exits fire on a signal CHANGE.

    `st['signal']` carries the entire memory of WHY a sleeve is flat, and the two
    kinds of flat are one field rather than two flags that could contradict each
    other:

      FLAT(st['signal'])  a broker stop fired, a soft stop fired, or the position
                          was closed at the broker. The signal is PRESERVED, so
                          this returns False until the strategy genuinely says
                          something new. That is what keeps the runner aligned
                          with the validated return stream, which models a fired
                          stop as flat-until-the-signal-changes.

      FLAT(0)             a DELIBERATE pause — the roll-flat policy (and
                          weekend_flat_reopen). The signal is CLEARED, so 0 -> sig
                          reads as a change and the next pass re-establishes.
                          (guard_tick and weekend_flat_close use preserve_signal=True
                          and write FLAT(st['signal']) so halted/weekend-flat sleeves
                          do not auto-reopen unchanged trades.)

    Because both live in ONE field, a sleeve can never be 'stopped out' and
    'deliberately flat' at the same time — the mutual exclusion is structural, not
    a rule someone has to remember. Consequently a policy close needs NO new
    state: close the position and write FLAT(0).

    Strict subscript, not .get(): a state entry without 'signal' is corrupt, and
    the per-sleeve try/except in run_once should catch it and skip that sleeve.
    Defaulting would silently turn a corrupt entry into an ENTRY.
    """
    return sig != st['signal']

def _refresh_marks(adapters):
    """FIX has no quote feed, so equity() would ignore unrealized PnL and book realized in
    quote currency. Feed the session live OANDA prices + quote->USD rates (same convention as
    sizing's q2usd) for each held instrument, so equity reflects USD-converted realized+unrealized.
    Only marks instruments with an open position (bounds the OANDA price calls)."""
    if not adapters: return
    if VENUE == 'ctrader':
        return          # Open API reports a real balance; nothing to mark by hand
    fixmap = adapters['fix']; sess = next(iter(fixmap.values())).fix
    for inst, ad in fixmap.items():
        sess.rate[ad.symbol] = q2usd(inst)
        if sess.positions.get(ad.symbol):
            pad = adapters['price'].get(inst)
            try:
                px = pad.get_current_price() if pad else None
                if px: sess.quotes[ad.symbol] = px
            except Exception:
                pass                               # stale mark is better than aborting the pass

def _read_halt():
    try:
        with open(HALT_FILE) as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            raise ValueError(f'expected JSON object, got {type(data).__name__}')
        return data
    except FileNotFoundError:
        return None
    except Exception as exc:
        # Fail CLOSED if a halt file exists on disk but is corrupt/unreadable.
        print(f"  [guard] could not read {HALT_FILE} ({exc!r}) — failing CLOSED",
              file=sys.stderr)
        return {'kind': 'total', 'day': 'corrupt', 'dd': 0.0, 'error': repr(exc)}


def _write_halt(kind, day, dd, equity):
    try:
        _atomic_write_json(HALT_FILE, {'kind': kind, 'day': day, 'dd': dd, 'equity': equity,
                                       'at': datetime.utcnow().isoformat()}, indent=2)
    except Exception as exc:
        print(f"  [guard] could not persist halt: {exc}", file=sys.stderr)


def _guard_equity(adapters):
    """(balance, equity) — equity INCLUDING open positions — or (None, None).

    adapters['equity'] is bare BALANCE under VENUE=ctrader (:697) because the Open
    API reports no equity field — fine for sizing, useless for a drawdown limit
    that counts floating loss. prop_guard assembles the real figure from the
    broker's own netUnrealizedPnL; import it lazily so a missing tz database
    disables the guard instead of killing the runner at import.

    Balance comes back alongside equity because the daily base is
    max(balance, equity) at the roll — see prop_guard.daily_base.
    """
    try:
        import prop_guard
        if VENUE == 'ctrader':
            return prop_guard._fetch_account_ctrader()
        eq = adapters['equity']()
        return eq, eq
    except Exception as exc:
        print(f"  [guard] equity unavailable — GUARD INACTIVE this tick: {exc}", file=sys.stderr)
        return None, None


def _carry(st, day):
    """The fields a roll-flat close must hand to its own reopen.

    ROLL-FLAT IS ONE TRADE WITH A GAP IN IT, not two trades. The simulator says so
    outright — "the POSITION is deliberately left intact: signal state, stop and
    entry are unchanged" — and every roll-flat figure in the repo is measured that
    way. The runner used to disagree: FLAT(0) nulls `stop`, so the reopen computed a
    NEW stop off the new entry price and a NEW size off the current ATR.

    That is not a trailing stop, it is a RE-ANCHORED one, and it diverges from the
    validated stream in BOTH directions. Long from 100 with a stop at 95: after a
    rise to 110 the reopen stops at 105, so a fall to 104 stops the sleeve out on a
    day the backtest never exits; after a fall to 96 the reopen stops at 91, so the
    backtest exits at 95 and live keeps bleeding. Neither path exists in the numbers
    the sizing was chosen from.

    Carrying stop/entry/units makes the runner honour the model rather than making
    the model describe an accident. `day` stamps it so a stale carry — left by a
    sleeve that errored out of its pass — can never be applied to a later trade.
    """
    return {'carry_stop': st.get('stop'), 'carry_units': st.get('units'),
            'carry_side': st.get('side'), 'carry_entry': st.get('entry'),
            'carry_day': day}


_CARRY_KEYS = ('carry_stop', 'carry_units', 'carry_side', 'carry_entry', 'carry_day')


def keep_carry(new, st):
    """Copy a roll-flat carry from `st` onto `new`, and return `new`.

    FLAT() BUILDS A DICT WITH NO carry_* KEYS, so every path that writes one
    after a policy close silently DESTROYS the carry — and the next pass that
    does fill re-anchors the stop to that day's price. That is the exact defect
    `_carry` exists to prevent, reintroduced through the failure paths.

    It is reachable on an ordinary weekend, not an edge case: roll-flat closes on
    Friday night, and the Saturday and Sunday passes then try to reopen into a
    shut market. One rejected entry is enough. Measured live on
    nas100usd_..._164540_i1 — the sleeve has held signal +1 continuously since the
    2026-07-29 bar, so the model is in ONE trade whose stop belongs at ~27092, but
    the prop book carried 28954.46, re-anchored at Monday 2026-08-17's price. 1862
    points too tight, which exits the sleeve on moves the validated stream rides.

    Only the paths that PRESERVE THE SIGNAL may use this: they are saying "this
    open did not happen, retry it", so the trade the carry describes is still the
    model's trade. A genuine flip must NOT call it — and could not benefit anyway,
    since roll_flat_resume refuses a carry whose `carry_side` differs from `sig`.
    """
    for k in _CARRY_KEYS:
        if k in st:
            new[k] = st[k]
    return new


def _carry_is_fresh(carry_day, now=None):
    """Is this carry from the roll-flat close that just happened?

    THE WINDOW IS FOUR DAYS, NOT ONE, and the reason is the case that is easy to
    miss: roll-flat fires every broker night INCLUDING Friday, so its reopen is the
    Monday pass and the gap is THREE days, not one. A one-day window looked right
    against a weeknight and would have silently refused the carry every Monday —
    re-anchoring NAS100/DE30/XAU stops once a week, which is the exact defect this
    carry exists to remove. Four covers a holiday Monday too.

    It is a staleness bound, not the mechanism: the carry is consumed the moment the
    sleeve re-enters, because state[sid] is replaced wholesale. This only catches a
    carry stranded by a sleeve that threw mid-pass, so that an old trade's stop can
    never be attached to a later one.
    """
    if not carry_day:
        return False
    import prop_guard
    now = now or datetime.now(timezone.utc)
    try:
        d0 = datetime.strptime(carry_day, '%Y-%m-%d').date()
    except ValueError:
        return False
    return 0 <= (prop_guard.broker_now(now).date() - d0).days <= 4


def roll_flat_resume(st, sig, entry_ref, sleeve=None, atr=None, equity=None,
                     kelly=1.0, corr_scale=1.0, now=None):
    """Should this entry RESUME a roll-flat trade, or start a fresh one?

    -> ('resume', stop, units) | ('stopped', stop, None) | ('fresh', None, None)

    Pure, so the three outcomes can be tested without a broker. All of them are
    reachable on an ordinary night and getting any one wrong is silent.

      resume   the sleeve is picking its own position back up. The carried stop is
               kept — it IS the same trade — but SIZE is re-derived from current
               risk/equity via size_units(), so a BASE_RISK change reaches a
               resumed sleeve instead of staying frozen at the units the carry
               was written with. Callers that pass no sizing args get the
               carried units back as-is (pure-callers/tests).
      stopped  price passed the carried stop DURING THE GAP. The model exited there,
               so reopening would hold a position the validated stream has already
               closed — and the broker would reject a wrong-side stop anyway. Caller
               writes FLAT(sig): signal preserved, nothing re-enters until a genuine
               flip, exactly as a fired stop behaves everywhere else in this file.
      fresh    no usable carry — a genuine flip (direction changed, so it IS a new
               trade), a stale carry, or an ordinary entry that never roll-flatted.

    The direction test is `carry_side == sig`, not merely non-zero: a sleeve that
    flipped long->short over the gap must NOT inherit the long's stop, which would
    sit on the wrong side of the market and be rejected.

    `now` is injectable only so the freshness window can be exercised against a
    fixed clock; production passes nothing and reads the real one.

    `sleeve`/`atr`/`equity`/`kelly`/`corr_scale` are the sizing inputs. When
    supplied the resumed units are recomputed through size_units(); the carried
    stop is never recomputed; risk is re-checked against abs(entry_ref - cs)
    and clamped down to MAXRISK if the carried stop would otherwise breach it.
    """
    cs, cu = st.get('carry_stop'), st.get('carry_units')
    if not (cs and cu and st.get('carry_side') == sig
            and _carry_is_fresh(st.get('carry_day'), now)):
        return 'fresh', None, None
    if (sig > 0 and entry_ref <= cs) or (sig < 0 and entry_ref >= cs):
        return 'stopped', cs, None
    if sleeve is not None and atr is not None and equity is not None:
        cu, (mn, step) = size_units(sleeve, atr, equity, kelly, corr_scale=corr_scale)
        # Re-check true risk to the CARRIED stop (not the fresh ATR stop) so a
        # wide carried stop after a favourable move can never exceed MAXRISK.
        carried_dist = abs(float(entry_ref) - float(cs))
        if cu > 0 and carried_dist > 0 and equity > 0:
            q = q2usd(sleeve['inst'])
            carried_risk = cu * carried_dist * q / equity
            if carried_risk > MAXRISK:
                max_u = (equity * MAXRISK) / (carried_dist * q)
                floored = int(max_u // step) * step if step > 0 else 0.0
                cu = floored if floored >= mn else 0.0
    return 'resume', cs, cu


def _reject_text(ack, limit=110):
    """The broker's own words for a refused close, trimmed to one log line.

    WHY THIS EXISTS. flatten_all used to report every refusal as the bare string
    "close rejected", so a shut market and a timed-out session looked identical.
    On 2026-09-07 the roll-flat window logged six such lines for four sleeves and
    the log could not say which it was — the reject text was in the ack the whole
    time and was thrown away. It reaches the Telegram alert too, since that
    renders the same reason string.

    Both adapters shape a refusal the same way (ctrader_exec.close_position
    mirrors FixAdapter deliberately): {'ord_status': '8', 'reject': <text>},
    with FIX also carrying tag 380 as 'rej_code'. A missing ack is its own
    answer — the close never got an answer at all.
    """
    if ack is None:
        return 'no ack'
    txt = ' '.join(str(ack.get('reject') or '').split())
    code = str(ack.get('rej_code') or '').strip()
    if code:
        txt = f'{code}: {txt}' if txt else code
    if not txt:
        txt = f"ord_status {ack.get('ord_status')}"
    return txt if len(txt) <= limit else txt[:limit - 1] + '\u2026'


def flatten_all(state, adapters, live, why, only=None, tag='guard',
                preserve_signal=False, carry_day=None):
    """Close every position the runner owns. Returns (closed, failed).

    `only` restricts it to a set of instruments — the roll-flat pass closes just
    the covered ones and leaves the rest of the book alone. None means every
    position, which is what the guard's halt needs and is the default so that
    path is untouched.

    Mirrors the signal-change close path exactly: cancel the broker stop FIRST and
    ABORT that sleeve if the cancel is unconfirmed, because a stop outliving its
    position fires as a naked entry in the opposite direction.

    `preserve_signal` chooses WHICH KIND OF FLAT this is, per acts_on_signal's
    contract, and the two are not interchangeable:

      False (default)  FLAT(0) — a PAUSE. The signal is cleared, so the next pass
                       reads 0 -> sig as a change and re-establishes. This is what
                       the roll-flat close needs.
      True             FLAT(st['signal']) — a SURRENDER. The signal is preserved, so
                       nothing re-enters until the strategy genuinely says something
                       new. Used by both weekend-flat (avoid ordering into a shut
                       market) and guard_tick (do not auto-reopen a halted losing
                       position on the next pass).

    Getting this backwards is silent in both directions — a pause that preserves the
    signal sits out for weeks, and a surrender that clears it re-enters immediately —
    so it is a parameter rather than a convention.
    """
    closed, failed = [], []
    for sid, st in sorted(state.items()):
        if not st.get('pos_id'):
            continue
        inst = st.get('inst') or P._infer_instrument(sid)
        if only is not None and inst not in only:
            continue
        ad = adapters['fix'].get(inst) if adapters else None
        if live and ad is None:
            failed.append((sid, 'no adapter')); continue
        if not live:
            closed.append(sid)
            nxt = FLAT(st['signal'] if preserve_signal else 0)
            if carry_day is not None:
                nxt.update(_carry(st, carry_day))
            state[sid] = nxt
            continue
        try:
            stop_ref = st.get('stop_ref')
            cancelled = False
            if stop_ref:
                if ad.cancel_stop(stop_ref, st['side']) is None:
                    failed.append((sid, 'stop cancel unconfirmed')); continue
                cancelled = True
            ack = ad.close_position(st['pos_id'], st['units'], st['side'])
            if ack is None or ack.get('ord_status') in ('8', '4', 'C'):
                why_no = _reject_text(ack)
                if 'POSITION_NOT_FOUND' in why_no.upper():
                    # Already gone at the venue (stop fired / manual). Nothing is
                    # left to close or re-protect, and this is a stopped-out flat,
                    # not a policy flat — preserve the signal exactly as reconcile
                    # does so it does not re-enter until the strategy says so.
                    # Do NOT append to `closed`: weekend_flat_reopen uses the
                    # latch's `closed` list as the authority for what to clear to
                    # FLAT(0) on Monday, and re-opening a stopped-out sleeve would
                    # violate that invariant. Leaving `failed` empty still lets
                    # roll-flat / weekend-flat latch cleanly.
                    print(f"  [{tag}] {sid} already gone at venue ({why_no}) — "
                          f"reconciled flat, signal preserved")
                    state[sid] = FLAT(st['signal'])
                    continue
                # THE STOP IS ALREADY GONE. Observed live 2026-08-10: the pre-roll
                # close ran inside the index session break, every close was
                # rejected, and the position sat unstopped at the broker for
                # nearly three hours while this line reported "still stopped".
                # A cancel that is not followed by a close MUST be undone — the
                # software stop only runs during a pass, and passes are daily.
                if cancelled and st.get('stop'):
                    ref = ad.place_stop(st['pos_id'], st['units'], st['side'],
                                        st['stop'])
                    if _stop_ok(ref):
                        st['stop_ref'] = ref
                        failed.append((sid, f'close rejected ({why_no}) — '
                                           'stop re-attached'))
                    else:
                        st['stop_ref'] = None
                        failed.append((sid, f'close rejected ({why_no}) — '
                                            '⚠️ STOP NOT RE-ATTACHED, '
                                            'software stop only'))
                else:
                    failed.append((sid, f'close rejected ({why_no})'))
                continue
            closed.append(sid)
            nxt = FLAT(st['signal'] if preserve_signal else 0)
            if carry_day is not None:
                nxt.update(_carry(st, carry_day))
            state[sid] = nxt
        except Exception as exc:
            failed.append((sid, repr(exc)))
    print(f"  [{tag}] FLATTEN ({why}): closed {len(closed)}, failed {len(failed)}")
    for sid, reason in failed:
        # The reason now carries the stop's real fate, so this no longer asserts
        # "still stopped" — which was false exactly when it mattered most.
        print(f"  [{tag}]   ⚠️ {sid} NOT closed — {reason} (still owned)")
    if live:
        _atomic_write_json(STATE_FILE, state, indent=2)
    return closed, failed


def next_broker_midnight(now):
    """UTC instant of the next broker day roll — when swap is charged."""
    import prop_guard
    local = prop_guard.broker_now(now)
    return now + timedelta(minutes=(24 * 60) - (local.hour * 60 + local.minute),
                           seconds=-local.second, microseconds=-local.microsecond)


def session_start(now, intervals, tzname='Europe/Bucharest'):
    """UTC instant the instrument's CURRENT trading session opened, or None.

    Mirror of `session_end`: returns None when `now` is outside every scheduled
    interval (market shut). Used by `roll_flat_reopen` so each instrument waits
    `ROLL_FLAT_REOPEN_DELAY` minutes after its OWN exchange opens.
    """
    from zoneinfo import ZoneInfo
    local = now.astimezone(ZoneInfo(tzname))
    week_start = (local - timedelta(days=(local.weekday() + 1) % 7)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    here = (local - week_start).total_seconds()
    for start, end in sorted(intervals):
        if start <= here <= end:
            return (week_start + timedelta(seconds=start)).astimezone(timezone.utc)
    return None


def session_end(now, intervals, tzname='Europe/Bucharest'):
    """UTC instant the instrument's CURRENT trading session shuts, or None.

    `intervals` is the broker's own schedule as (start, end) seconds from Sunday
    00:00 in `tzname` — `ProtoOASymbolByIdReq` returns exactly that, alongside
    `scheduleTimeZone`. Read both from the venue rather than hard-coded because
    treating cTrader's America/New_York seconds as Europe/Bucharest shifted the
    week and made Friday 21:15 UTC look shut (skipping roll/weekend flat).
    """
    from zoneinfo import ZoneInfo
    local = now.astimezone(ZoneInfo(tzname))
    week_start = (local - timedelta(days=(local.weekday() + 1) % 7)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    here = (local - week_start).total_seconds()
    for start, end in sorted(intervals):
        if start <= here <= end:
            return (week_start + timedelta(seconds=end)).astimezone(timezone.utc)
    return None


def roll_flat_due(now, latch_day, session_end_utc=None, have_schedule=False):
    """(due, day) — is this poll inside the pre-roll close window, unlatched?

    THE DEADLINE IS WHICHEVER COMES FIRST, the swap roll or the session close.

    Version one closed in the last ten minutes before the broker's midnight and
    was rejected on every attempt of its first live night (2026-08-10): the cash
    indices trade 01:05-23:50 Europe/Bucharest, which in US summer is exactly
    20:50 UTC — the same instant that window OPENED. It sat entirely inside the
    session break, so it could never fill.

    The two clocks are genuinely different — the session is published in
    Europe/Bucharest and the swap roll follows America/New_York + 7h. They agree
    for most of the year and diverge for about four weeks (the EU and US DST
    calendars), and in that gap the session can shut AFTER the roll, so neither
    one alone is the right deadline. `min` is.

    The trading-day label comes back alongside because the latch must key on the
    same clock the deadline is derived from.
    """
    import prop_guard
    day = prop_guard.broker_now(now).strftime('%Y-%m-%d')
    if latch_day == day:
        return False, day
    # A SHUT MARKET IS NEVER DUE. This is the load-bearing clause. Anchoring the
    # window on the roll alone made it re-open after the session closed — the
    # deadline had passed, `min` fell back to the next roll 24h away, and the
    # window looked open again into a market that could only reject.
    if have_schedule and session_end_utc is None:
        return False, day
    grace, lead = ROLL_FLAT_GRACE * 60, ROLL_FLAT_LEAD * 60
    to_roll = (next_broker_midnight(now) - now).total_seconds()
    if not (grace < to_roll <= lead):
        return False, day
    # ...and stop early enough that the last attempt is still inside the session:
    # a close that fills at 23:49:59 is a fill, one arriving at 23:50:01 is a
    # reject, and a reject after the stop was cancelled is how a position ended
    # up bare on 2026-08-10.
    if session_end_utc is not None and (session_end_utc - now).total_seconds() <= grace:
        return False, day
    return True, day


_SESSION_CACHE = {}


def _session_schedule(inst, adapter):
    """(intervals, schedule timezone) for `inst`, cached for the process lifetime.

    Returns ([], None) when it cannot be read, and the caller then falls back to
    the roll alone — which is the OLD behaviour, so a schedule fetch that fails
    degrades to a window that may be rejected, never to one that trades at the
    wrong time.
    """
    if inst in _SESSION_CACHE:
        return _SESSION_CACHE[inst]
    ivs, tz = [], None
    try:
        if adapter is not None:
            if hasattr(adapter, 'session_schedule'):
                ivs, tz = adapter.session_schedule() or ([], None)
            elif hasattr(adapter, 'session_intervals'):
                ivs = adapter.session_intervals() or []
    except Exception as exc:
        print(f"  [roll-flat] schedule for {inst} unavailable: {exc}", file=sys.stderr)
        ivs, tz = [], None
    # NEVER CACHE A FAILURE. The one call that matters happens inside the 20-minute
    # pre-roll window, and on 2026-12-09 the client was wedged when it ran: the empty
    # result was cached for the process lifetime, have_schedule went False, and the
    # due-window fell back to the roll alone — so the retries ran past the session
    # close into a market that could only reject (23:50 Europe/Bucharest = 21:50 UTC).
    # A success is stable for the day and stays cached; a failure is retried.
    if ivs:
        _SESSION_CACHE[inst] = (ivs, tz or 'Europe/Bucharest')
        return _SESSION_CACHE[inst]
    return [], None


def market_shut(inst, adapter, now):
    """True / False / None — is `inst` outside its trading session right now?

    None means UNKNOWN (no schedule readable), and every caller must treat that as
    "proceed exactly as before". `_session_intervals` already degrades that way on
    purpose: a schedule fetch that fails must fall back to the old behaviour, never
    to a new one that silently stops trading a sleeve.

    Uses the same two pieces roll-flat does — the venue's own schedule and
    `session_end` — so there is one definition of "open" in this file, not two.
    """
    ivs, tz = _session_schedule(inst, adapter)
    if not ivs:
        return None
    return session_end(now, ivs, tz) is None


def _read_deferred():
    """{sleeve_id: action} — the queue of intents the pass could not send."""
    try:
        with open(DEFER_FILE) as fh:
            d = json.load(fh)
            return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _write_deferred(q):
    _atomic_write_json(DEFER_FILE, q, indent=2)


def clear_deferred(sid, q=None):
    """Drop `sid`'s pending intent. Returns the queue (caller persists)."""
    q = _read_deferred() if q is None else q
    q.pop(sid, None)
    return q


def defer_action(sid, inst, kind, sig, prev_sig, units, stop_mult, atr, st, now,
                 broker_day, uw_mult=1.0):
    """Record ONE pending intent for `sid`, replacing any earlier one.

    KEYED BY SLEEVE, deliberately. A sleeve can only want one thing at a time, so
    this makes the queue idempotent for free and gives supersession its natural
    boundary: the next broker day's pass overwrites the entry rather than stacking
    a second one behind it. There is no timer and no expiry count — a staleness
    cutoff was measured and rejected twice (2026-07-31, re-confirmed 2026-08-06:
    "there is no k"), and re-introducing one here under another name would be the
    same rejected policy.

    THE STOP PRICE IS DELIBERATELY NOT STORED. Sizing (`units`) comes from the
    pass, so the position is the size the pass decided; but the stop must be
    derived from the live entry price at fill time, exactly as the ordinary path
    does — "a stale close can put the stop on the wrong side of current market ->
    broker rejects it". Carrying a stop computed hours earlier would reinstate
    precisely that bug, so `stop_mult` and `atr` travel instead of `stop`.

    STATE WINS OVER THE SNAPSHOT. `pos_id`, `stop_ref`, `side` and `held_units`
    are recorded here so a queue file is readable after the fact, but the drain
    deliberately reads those four from `state`, never from the entry: a reconcile
    can retire a pos_id between the pass and the fill, and acting on the stale
    copy would aim a close at a position that no longer exists. `created` is
    diagnostic only. This record is authoritative for the DECISION
    (kind/signal/units); `state` is authoritative for the POSITION.
    """
    q = _read_deferred()
    q[sid] = {
        'kind': kind,                       # 'open' | 'close' | 'flip'
        'inst': inst,
        'signal': int(sig),
        'prev_signal': int(prev_sig),
        'units': float(units),
        'stop_mult': float(stop_mult),
        'atr': float(atr),
        'pos_id': st.get('pos_id'),         # close/flip: what must be closed first
        'stop_ref': st.get('stop_ref'),
        'side': st.get('side'),
        'held_units': st.get('units'),
        'broker_day': broker_day,
        'uw_mult': float(uw_mult),
        'created': now.isoformat(),
    }
    _write_deferred(q)
    return q[sid]


def _read_roll_flat_latch():
    try:
        with open(ROLL_FLAT_FILE) as fh:
            return json.load(fh).get('day')
    except Exception:
        return None


# Sleeves already alerted for a given (leg, broker day), so the retry loop cannot
# spam. roll_flat_due stays true for the whole 20-minute window and the pod polls
# every TRIGGER_POLL (60s), so an unlatched notify would send ~20 copies of one
# failure. Bounded to the current day: the key changes daily and older ones are
# dropped, so this cannot grow.
_FLAT_ALERTED = {}


def _alert_flat_failure(tag, day, failed, unit):
    """Telegram once per (leg, day, sleeve) when a pre-roll close is REJECTED.

    Until now this was print-only, so nobody was told: a rejected close is retried
    for as long as the window lasts and the position stays open, in state and
    STOPPED (the 2026-08-11 fix), but if every retry fails the sleeve silently
    carries one more night of swap. That is small per miss — NAS100 is ~0.125% of
    notional — and invisible, which is the part worth fixing. The scope went from
    4 instruments to 13 on 2026-09-03, so there is now more of it to miss.

    A notification failure must NEVER touch the trading path, hence the blanket
    except: this runs inside the close window with real orders in flight.
    """
    try:
        key = (tag, day)
        for stale in [k for k in _FLAT_ALERTED if k != key]:
            _FLAT_ALERTED.pop(stale, None)
        seen = _FLAT_ALERTED.setdefault(key, set())
        fresh = [(sid, why) for sid, why in failed if sid not in seen]
        if not fresh:
            return
        seen.update(sid for sid, _ in fresh)
        from telegram_bot import notify
        lines = '\n'.join(f'  {P._short(sid, 34)}: {why}' for sid, why in fresh)
        notify(f'[{tag}] {len(fresh)} close(s) REJECTED on {day} — retrying while '
               f'the window lasts; each miss carries one {unit} of swap\n{lines}')
    except Exception as exc:
        print(f"  [{tag}] alert failed (ignored): {exc}", file=sys.stderr)


def roll_flat_close(state, adapters, live, now=None):
    """Close the covered positions before the broker's midnight roll.

    Returns (closed, failed) or None when this poll is not the moment.

    ON A REJECTION the position stays open, stays in state and stays stopped —
    identical to the guard's flatten, and the sleeve simply carries one night of
    swap. The latch is only written when EVERY covered position closed, so a
    partial failure is retried on the next poll for as long as the window lasts.
    When the window passes, the miss is accepted and logged: a retry after the
    roll would pay the round trip AND the carry.

    Deliberately does not reopen. The reopen is the next ordinary trading pass,
    which reads FLAT(0) as a change and re-establishes.
    """
    if not ROLL_FLAT:
        return None
    now = now or datetime.now(timezone.utc)
    # The deadline is the EARLIEST session close among the covered instruments,
    # capped by the roll. They share a schedule today, but taking the min means a
    # future instrument with a shorter session cannot silently miss its window.
    ends, have_schedule = [], False
    for inst in sorted(ROLL_FLAT_INSTS):
        ad = adapters['fix'].get(inst) if adapters else None
        ivs, tz = _session_schedule(inst, ad)
        if ivs:
            have_schedule = True
            e = session_end(now, ivs, tz)
            if e:
                ends.append(e)
    due, day = roll_flat_due(now, _read_roll_flat_latch(),
                             min(ends) if ends else None, have_schedule)
    if not due:
        # The window is elapsed-time correct but still false — say which clause
        # said no. Costs nothing outside the 45-minute window, and the 2026-12-11
        # miss left no trace at all: roll-flat returned None on every poll and the
        # book carried the Friday roll with nothing in the log to explain it.
        if (day != _read_roll_flat_latch()
                and (next_broker_midnight(now) - now).total_seconds()
                <= ROLL_FLAT_LEAD * 60):
            print(f"  [roll-flat] window, not due ({day}): "
                  f"ends={[e.isoformat() for e in ends]} "
                  f"sched={have_schedule} now={now.isoformat()}")
        return None
    closed, failed = flatten_all(state, adapters, live,
                                 f'roll-flat {day}', only=ROLL_FLAT_INSTS,
                                 tag='roll-flat', carry_day=day)
    if failed:
        print(f"  [roll-flat] {len(failed)} not closed — retrying while the "
              f"window lasts; each miss carries one night of swap")
        _alert_flat_failure('roll-flat', day, failed, 'night')
        return closed, failed
    if live:
        try:
            _atomic_write_json(ROLL_FLAT_FILE, {'day': day, 'closed': closed,
                                                'at': now.isoformat()}, indent=1)
        except Exception as exc:
            # A lost latch re-runs the close, which finds nothing open and is a
            # no-op — strictly safer than skipping the close entirely.
            print(f"  [roll-flat] could not persist latch: {exc}", file=sys.stderr)
    return closed, failed


_REOPEN_BACKOFF = {}


def _persist_roll_flat_reopen_latch(latch, done, now, live):
    if not live:
        return
    try:
        latch['reopened_sids'] = sorted(done)
        latch['reopened_at'] = now.isoformat()
        latch['reopened'] = set(latch.get('closed') or []).issubset(done)
        _atomic_write_json(ROLL_FLAT_FILE, latch, indent=1)
    except Exception as exc:
        print(f"  [roll-flat-reopen] could not persist latch: {exc} — "
              f"already-open sleeves will be skipped on next poll",
              file=sys.stderr)


def roll_flat_reopen(sleeves, state, adapters, live, now=None):
    """Resume roll-flat sleeves right after broker midnight once their own market opens.

    Per-instrument session-gated: US/EU indices and gold resume ~5m after their
    post-roll reopen (~23:05Z winter / ~22:05Z summer), while any market with
    different open hours (HK33, CN50, AU200) stays pending in `roll_flat_state.json`
    until its OWN session is open + `ROLL_FLAT_REOPEN_DELAY` minutes.

    Re-checks the newly closed daily bar via `latest(s, now=now)` before sending
    an order: if the strategy exited (0) or flipped (-carry_side), it clears the
    stale carry without wasting a round trip reopening the old direction.

    State is persisted BEFORE the latch is updated, matching `weekend_flat_reopen`.
    Returns list of handled sleeve IDs, or None when not due / blocked.
    """
    if not (ROLL_FLAT and ROLL_FLAT_REOPEN):
        return None
    try:
        with open(ROLL_FLAT_FILE) as fh:
            latch = json.load(fh)
    except Exception:
        return None
    closed_sids = latch.get('closed') or []
    if not closed_sids:
        return None
    done = set(latch.get('reopened_sids') or [])
    pending = [sid for sid in closed_sids if sid not in done]
    if not pending:
        return None

    now = now or datetime.now(timezone.utc)
    import prop_guard as _pg
    bnow = _pg.broker_now(now)
    today = bnow.strftime('%Y-%m-%d')
    latch_day = latch.get('day')
    if latch_day == today:
        return None
    if bnow.weekday() >= 5:
        return None
    if not _carry_is_fresh(latch_day, now):
        return None
    if (bnow.hour * 60 + bnow.minute) * 60 + bnow.second < ROLL_FLAT_REOPEN_DELAY * 60:
        return None
    if (next_broker_midnight(now) - now).total_seconds() <= ROLL_FLAT_LEAD * 60:
        return None

    # Fail-closed guard halt gate — identical contract to deferred_drain/run_once.
    if GUARD_ENABLED:
        try:
            halt = _read_halt()
            if halt_is_active(halt, today):
                return None
        except Exception as exc:
            print(f"  [roll-flat-reopen] halt check failed ({exc}) — holding reopen",
                  file=sys.stderr)
            return None

    by_sid = {s['sid']: s for s in sleeves}
    ready = []
    done_changed = False
    for sid in pending:
        s = by_sid.get(sid)
        if s is None:
            done.add(sid); done_changed = True
            continue
        st = state.get(sid, FLAT())
        if (st.get('pos_id') or not st.get('carry_side')
                or not _carry_is_fresh(st.get('carry_day'), now)):
            done.add(sid); done_changed = True
            continue
        if now.timestamp() < _REOPEN_BACKOFF.get(sid, 0.0):
            continue
        inst = s['inst']
        ad = adapters['fix'].get(inst) if adapters else None
        if live and ad is None:
            continue
        ivs, tz = _session_schedule(inst, ad)
        s_start = None
        if ivs:
            s_start = session_start(now, ivs, tz)
            if s_start is None:
                continue
            if (now - s_start).total_seconds() < ROLL_FLAT_REOPEN_DELAY * 60:
                continue
            s_end = session_end(now, ivs, tz)
            if s_end is not None and (s_end - now).total_seconds() <= ROLL_FLAT_LEAD * 60:
                continue
        # Live spread-calm gate: if spread is wider than baseline * max_mult and
        # we have not yet exceeded the max wait cap, defer to the next 60s poll.
        if ROLL_FLAT_REOPEN_MAX_SPREAD_MULT > 0 and ad is not None:
            wait_anchor = s_start or (now - timedelta(
                hours=bnow.hour, minutes=bnow.minute, seconds=bnow.second))
            elapsed_min = (now - wait_anchor).total_seconds() / 60.0
            if elapsed_min < ROLL_FLAT_REOPEN_SPREAD_WAIT:
                baseline = None
                try:
                    from pipeline_utils import CTRADER_SPREAD_PCT
                    baseline = CTRADER_SPREAD_PCT.get(inst)
                except Exception:
                    baseline = None
                live_sp = None
                reader = getattr(ad, 'live_spread_pct', None)
                if baseline and reader is not None:
                    try:
                        live_sp = reader()
                    except Exception:
                        live_sp = None
                if baseline and live_sp is not None and live_sp > baseline * ROLL_FLAT_REOPEN_MAX_SPREAD_MULT:
                    print(f"  [roll-flat-reopen] {sid:42} {inst:9} waiting for spread to calm "
                          f"({live_sp*1e4:.2f} bps > {ROLL_FLAT_REOPEN_MAX_SPREAD_MULT:g}x "
                          f"baseline {baseline*1e4:.2f} bps; {elapsed_min:.0f}/{ROLL_FLAT_REOPEN_SPREAD_WAIT}m)")
                    continue
        ready.append(sid)

    if not ready:
        if done_changed:
            _persist_roll_flat_reopen_latch(latch, done, now, live)
            return []
        return None

    open_ids = {}
    if live and adapters:
        try:
            open_ids = next(iter(adapters['fix'].values())).open_pos_ids()
        except Exception as exc:
            print(f"  [roll-flat-reopen] broker snapshot failed ({exc}) — holding reopen",
                  file=sys.stderr)
            return None
    equity = adapters['equity']() if adapters else FIX_START_EQUITY

    handled = []
    for sid in sorted(ready):
        s = by_sid[sid]
        inst = s['inst']
        st = state.get(sid, FLAT())
        if st.get('pos_id') and (not live or st['pos_id'] in open_ids):
            done.add(sid); done_changed = True
            continue
        ad = adapters['fix'].get(inst) if adapters else None
        try:
            sig, close, atr, kelly = latest(s, now=now)
            carry_side = st.get('carry_side')
            if sig != carry_side:
                print(f"  [roll-flat-reopen] {sid:42} {inst:9} signal changed "
                      f"({carry_side:+d}->{sig:+d}) on new bar — clearing carry, not reopening old side")
                state[sid] = FLAT(0)
                if live:
                    _atomic_write_json(STATE_FILE, state, indent=2)
                done.add(sid); done_changed = True; handled.append(sid)
                continue

            corr_scale = _corr_scale(s, state, sig=sig)
            pad = adapters['price'].get(inst) if adapters else None
            entry_ref = (pad.get_current_price() if pad else None) or close
            stop_mult = s['params'].get('stop_mult', DEFAULT_STOP_MULT)
            fresh_stop = entry_ref - sig * stop_mult * atr
            verdict, cs, cu = roll_flat_resume(
                st, sig, entry_ref, s, atr, equity, kelly, corr_scale, now=now)

            if verdict == 'stopped':
                print(f"  [roll-flat-reopen] {sid:42} {inst:9} ROLL-FLAT STOP-OUT — "
                      f"price {entry_ref:g} passed carried stop {cs:g} while flat; staying flat")
                state[sid] = FLAT(sig)
                if live:
                    _atomic_write_json(STATE_FILE, state, indent=2)
                done.add(sid); done_changed = True; handled.append(sid)
                continue

            if verdict != 'resume':
                done.add(sid); done_changed = True
                continue

            implied = (cu * abs(entry_ref - cs) * q2usd(inst) / max(equity, 1e-9))
            if cu <= 0 or implied > MAXRISK + 1e-9:
                print(f"  [roll-flat-reopen] {sid:42} {inst:9} SKIP RESUME — "
                      f"carried stop {cs:g} exceeds {MAXRISK*100:.0f}% cap ({implied*100:.2f}%)")
                _REOPEN_BACKOFF[sid] = now.timestamp() + ROLL_FLAT_REOPEN_BACKOFF
                continue

            if PROP_MAX_OPEN_RISK > 0:
                import prop_risk_model as _prm
                _inst_map = {sl['sid']: sl['inst'] for sl in sleeves}
                cur_or = _current_open_risk_fraction(
                    state, equity, adapters, _inst_map, exclude_sid=sid)
                if not _prm.admit_open(implied, _account_state_for_sizing(equity),
                                       _risk_config(), open_risk_fraction=cur_or):
                    print(f"  [roll-flat-reopen] {sid:42} {inst:9} SKIP RESUME — "
                          f"open risk {cur_or*100:.2f}% + {implied*100:.2f}% > "
                          f"{PROP_MAX_OPEN_RISK*100:.2f}% cap")
                    _REOPEN_BACKOFF[sid] = now.timestamp() + ROLL_FLAT_REOPEN_BACKOFF
                    continue

            stop_px = cs
            if live:
                pid = ad.execute_order(sig * cu, f'fix_{sid}',
                                       stop_loss=_entry_stop(stop_px))
                if pid is None:
                    print(f"  [roll-flat-reopen] {sid:42} {inst:9} ENTRY FAILED — "
                          f"backing off {ROLL_FLAT_REOPEN_BACKOFF}s (keep carry)")
                    _REOPEN_BACKOFF[sid] = now.timestamp() + ROLL_FLAT_REOPEN_BACKOFF
                    continue
                fill, reader = None, getattr(ad, 'position_entry', None)
                if reader is not None:
                    try:
                        fill = reader(pid)
                    except Exception:
                        fill = None
                if fill and roll_flat_resume(st, sig, fill, now=now)[0] == 'stopped':
                    ack = ad.close_position(pid, cu, sig)
                    if ack is not None and ack.get('ord_status') not in ('8', '4', 'C'):
                        print(f"  [roll-flat-reopen] {sid:42} {inst:9} POST-FILL STOP-OUT @ "
                              f"{fill:g} through {cs:g} — closed, staying flat")
                        state[sid] = FLAT(sig)
                        _atomic_write_json(STATE_FILE, state, indent=2)
                        done.add(sid); done_changed = True; handled.append(sid)
                        continue
                    stop_px = fresh_stop
                new = {'signal': sig, 'pos_id': pid, 'units': cu, 'side': sig,
                       'stop': stop_px, 'stop_ref': None, 'inst': inst,
                       'entry': entry_ref, 'risk_usd': implied * equity}
                state[sid] = new
                ref = ad.place_stop(pid, cu, sig, stop_px)
                if not _stop_ok(ref):
                    ref = ad.place_stop(pid, cu, sig, stop_px)
                if _stop_ok(ref):
                    new['stop_ref'] = ref
                    print(f"  [roll-flat-reopen] {sid:42} {inst:9} RESUMED "
                          f"{'BUY' if sig>0 else 'SELL'} {cu:g}u @~{entry_ref:g} "
                          f"stop@{stop_px:g} (pos {pid}, stop@broker OK)")
                else:
                    why = ref.get('reject') if isinstance(ref, dict) else ref
                    ack = ad.close_position(pid, cu, sig)
                    if ack is not None and ack.get('ord_status') not in ('8', '4', 'C'):
                        new = FLAT(sig)
                        print(f"  [roll-flat-reopen] {sid:42} {inst:9} ⚠️ BROKER STOP FAILED "
                              f"({why}) — position CLOSED rather than held unprotected")
                    else:
                        new['stop_ref'] = None
                        print(f"  [roll-flat-reopen] {sid:42} {inst:9} ⚠️ BROKER STOP FAILED "
                              f"({why}) and CLOSE REFUSED — POSITION IS BARE")
                state[sid] = new
                _atomic_write_json(STATE_FILE, state, indent=2)
            else:
                state[sid] = {'signal': sig, 'pos_id': 'DRY', 'units': cu, 'side': sig,
                              'stop': stop_px, 'stop_ref': None, 'inst': inst,
                              'entry': entry_ref, 'risk_usd': implied * equity}
                print(f"  [roll-flat-reopen] {sid:42} {inst:9} DRY-RUN RESUME "
                      f"{'BUY' if sig>0 else 'SELL'} {cu:g}u @~{entry_ref:g} stop@{stop_px:g}")
            _REOPEN_BACKOFF.pop(sid, None)
            if DEFER_SHUT_MARKET:
                _dq = _read_deferred()
                if sid in _dq:
                    _write_deferred(clear_deferred(sid, _dq))
            done.add(sid); done_changed = True; handled.append(sid)
        except Exception as exc:
            print(f"  [roll-flat-reopen] {sid} {inst} ERROR — {exc!r}; keeping carry",
                  file=sys.stderr)
            _REOPEN_BACKOFF[sid] = now.timestamp() + ROLL_FLAT_REOPEN_BACKOFF
            continue

    if done_changed:
        _persist_roll_flat_reopen_latch(latch, done, now, live)
    return handled


def _read_weekend_flat_latch():
    try:
        with open(WEEKEND_FLAT_FILE) as fh:
            return json.load(fh).get('day')
    except Exception:
        return None


def weekend_flat_close(state, adapters, live, now=None):
    """Close the covered positions before the weekly close, and do NOT reopen.

    Returns (closed, failed) or None when this poll is not the moment.

    FIRES ONLY ON A BROKER-CLOCK FRIDAY, inside the same pre-roll window roll-flat
    uses — because for these instruments the Friday roll instant IS the weekly
    close, so the deadline arithmetic (earlier of the session close and the roll,
    across both clocks) is already correct and is reused rather than re-derived.
    The broker clock is America/New_York + 7h, so 20:50 UTC on a Friday is 23:50
    Friday there and the day label stays Friday through the whole window.

    THE POSITION IS NOT REOPENED HERE, by construction rather than by scheduling.
    preserve_signal=True writes FLAT(the sleeve's own signal), so acts_on_signal
    returns False for every pass that follows — which is why this arm does not have
    roll-flat's shut-market hazard: there is no next-pass re-entry to land on a
    closed market. Taking the exposure back is weekend_flat_reopen's job, and it
    runs on a later broker day. With WEEKEND_FLAT_REENTRY=0 nothing reopens it and
    the sleeve waits for a genuine signal flip, which may be weeks.

    ON A REJECTION nothing is left bare: flatten_all re-attaches the stop it
    cancelled and reports the real fate, and the latch is only written when every
    covered position closed, so a partial failure retries while the window lasts.
    Past the window the miss is accepted — the position carries one weekend of
    carry, which is the thing this was trying to avoid but is not itself a risk.
    """
    if not WEEKEND_FLAT:
        return None
    now = now or datetime.now(timezone.utc)
    import prop_guard
    if prop_guard.broker_now(now).weekday() != 4:      # 4 = Friday
        return None
    # Same deadline as roll-flat: earliest session close among the covered
    # instruments, capped by the roll. Taking the min means an instrument with a
    # shorter Friday session cannot silently miss its window.
    ends, have_schedule = [], False
    for inst in sorted(WEEKEND_FLAT_INSTS):
        ad = adapters['fix'].get(inst) if adapters else None
        ivs, tz = _session_schedule(inst, ad)
        if ivs:
            have_schedule = True
            e = session_end(now, ivs, tz)
            if e:
                ends.append(e)
    due, day = roll_flat_due(now, _read_weekend_flat_latch(),
                             min(ends) if ends else None, have_schedule)
    if not due:
        return None
    closed, failed = flatten_all(state, adapters, live,
                                 f'weekend-flat {day}', only=WEEKEND_FLAT_INSTS,
                                 tag='weekend-flat', preserve_signal=True)
    if failed:
        print(f"  [weekend-flat] {len(failed)} not closed — retrying while the "
              f"window lasts; each miss carries one weekend of swap")
        _alert_flat_failure('weekend-flat', day, failed, 'weekend')
        return closed, failed
    if live:
        try:
            _atomic_write_json(WEEKEND_FLAT_FILE, {'day': day, 'closed': closed,
                                                   'at': now.isoformat()}, indent=1)
        except Exception as exc:
            # A lost latch re-runs the close, which finds nothing open and is a
            # no-op — strictly safer than skipping the close entirely.
            print(f"  [weekend-flat] could not persist latch: {exc}",
                  file=sys.stderr)
    return closed, failed


def weekend_flat_reopen(state, live, now=None):
    """Hand the surrendered sleeves back to the strategy. Returns [sid] or None.

    PURE STATE, NO BROKER CALLS. It does not place the entry — it clears each
    latched sleeve to FLAT(0) so acts_on_signal reads 0 -> sig as a change and the
    ordinary trade loop opens it at whatever the strategy says THIS morning. That
    matters: a sleeve does not get its Friday position back, it gets a fresh
    decision, and if Monday's signal is 0 it simply stays flat.

    FIRES ON A LATER BROKER DAY THAN THE CLOSE, once per latch. The latch carries
    the broker day it was written on (a Friday) and the sleeves that actually
    closed; any pass whose broker day differs consumes it. Two consequences worth
    naming:

      * The 21:15 UTC Friday pass does NOT reopen — same broker day, still Friday.
        That is the shut-market window, and skipping it is the whole reason the
        reopen is a separate step instead of preserve_signal=False.
      * The first pass of the new week reopens whatever hour it lands on. On this
        pod that is 00:15 UTC Monday, about 3.25h after the weekly open at 21:00
        UTC Sunday, so live re-enters LATER than risk_model_sim's --monday-reentry
        models (it fills at the Sunday-stamped bar's open). Any figure quoted from
        that flag is optimistic by that gap.

    ONLY SLEEVES THE CLOSE ACTUALLY CLOSED, and only ones still flat. A sleeve that
    was stopped out later in the week is also FLAT(signal), and clearing that would
    re-enter a position the stop just took off — so the latch's own `closed` list is
    the authority, never a scan of the state. One that already has a pos_id is
    skipped; it got back in on its own and needs nothing.

    THE STATE IS WRITTEN BEFORE THE LATCH IS MARKED, and that order is load-bearing.
    run_once only persists state at the END of a trading pass, so a reopen that ran
    on an ordinary poll lives in memory until then — mark the latch first and a
    restart in between reloads FLAT(signal) from disk against a latch that says
    "reopened", and the sleeve sits out the whole week with nothing reporting it.
    Writing state first makes the failure mode the harmless one: if the latch write
    then fails, the next pass re-clears sleeves that are already FLAT(0).

    IDEMPOTENT. The latch is marked consumed after a successful reopen, so a second
    poll the same day is a no-op.
    """
    if not (WEEKEND_FLAT and WEEKEND_FLAT_REENTRY):
        return None
    now = now or datetime.now(timezone.utc)
    try:
        with open(WEEKEND_FLAT_FILE) as fh:
            latch = json.load(fh)
    except Exception:
        return None
    if latch.get('reopened') or not latch.get('closed'):
        return None
    import prop_guard
    bnow = prop_guard.broker_now(now)
    day = bnow.strftime('%Y-%m-%d')
    if latch.get('day') == day:
        return None
    # A SHUT MARKET IS NEVER DUE — the same clause roll_flat_due needs, for the same
    # reason, and the day check alone does NOT cover it. Broker midnight is 21:00
    # UTC, so the 21:15 UTC Friday poll is already broker SATURDAY and its day label
    # differs from the latch's Friday. Weekday is the honest test: the broker clock
    # is America/New_York + 7h, so broker Monday 00:00 IS the weekly open at 21:00
    # UTC Sunday, and broker Sat/Sun is exactly the closed window. Clearing to
    # FLAT(0) in there would leave a trading pass — a manual trigger, say — free to
    # order into a market that can only reject.
    if bnow.weekday() >= 5:
        return None
    reopened = []
    for sid in latch['closed']:
        st = state.get(sid)
        if not st or st.get('pos_id'):
            continue
        state[sid] = FLAT(0)
        reopened.append(sid)
    print(f"  [weekend-flat] REOPEN ({latch.get('day')} -> {day}): "
          f"{len(reopened)} of {len(latch['closed'])} handed back to the strategy"
          + (f" ({','.join(sorted(reopened))})" if reopened else ""))
    if live:
        try:
            _atomic_write_json(STATE_FILE, state, indent=2)
        except Exception as exc:
            # The latch stays UNCONSUMED, so the next poll retries the whole thing.
            print(f"  [weekend-flat] could not persist the reopened state: {exc} — "
                  f"latch left unconsumed, retrying next poll", file=sys.stderr)
            return reopened
        try:
            latch['reopened'] = True
            latch['reopened_at'] = now.isoformat()
            latch['reopened_sids'] = reopened
            _atomic_write_json(WEEKEND_FLAT_FILE, latch, indent=1)
        except Exception as exc:
            print(f"  [weekend-flat] could not mark the latch consumed: {exc} — "
                  f"the next poll re-clears sleeves that are already FLAT(0)",
                  file=sys.stderr)
    return reopened


def guard_tick(state, adapters, live):
    """Sample equity and halt if a limit is breached.

    Returns True if halted, False if it sampled (or is disarmed), and None when
    NO equity arrived — the caller escalates a None streak to a restart, because
    a tick that never sampled reads from the outside exactly like a calm book.
    Anchors on prop_guard's persisted day state so the runner and the monitor
    agree on which equity 'today' is measured from — a separate anchor here would
    drift from the one the alerts are computed against.
    """
    if not GUARD_ENABLED:
        return False
    balance, equity = _guard_equity(adapters)
    if equity is None:
        return None
    try:
        import prop_guard
        # balance rides along so the midnight base can be max(balance, equity)
        # without a second round trip; prop_guard only consults it at the roll.
        m = prop_guard.update(nav=equity, balance=balance)  # advances peak/day-low, persists
        if not m:
            print("  [guard] prop_guard.update() returned empty — GUARD INACTIVE this tick",
                  file=sys.stderr)
            return None
        # `anchor_nav` is the total-limit anchor (peak under the underwater
        # rule), NOT start_nav. Using start_nav here silently disabled the total
        # halt for any account above water.
        anchor, start = m.get('day_anchor'), m.get('anchor_nav')
        if not anchor or not start:
            print("  [guard] missing anchor/start from prop_guard — GUARD INACTIVE this tick",
                  file=sys.stderr)
            return None
        low = m.get('day_low')
        peak_low = m.get('peak_low', equity)
        today = prop_guard._trading_day(datetime.now(timezone.utc))
    except Exception as exc:
        print(f"  [guard] anchor unavailable — GUARD INACTIVE this tick: {exc}", file=sys.stderr)
        return None

    kind = halt_decision(equity, anchor, start, day_low=low, total_low=peak_low)
    if kind is None:
        return False
    # Report the number the halt was judged on, not the current tick — they differ
    # exactly when the dip that triggered this has already partly recovered.
    if kind == 'total':
        judged = min(equity, peak_low) if peak_low else equity
        dd = (judged - start) / start
    else:
        judged = min(equity, low) if low else equity
        dd = (judged - anchor) / anchor
    prev_halt = _read_halt()
    if halt_is_active(prev_halt, today) and prev_halt.get('day') != 'corrupt':
        # Escalate if a daily halt is already latched today but residual unclosed
        # positions have now pushed equity past the permanent TOTAL limit.
        if not (kind == 'total' and prev_halt.get('kind') != 'total'):
            return True                               # already latched; do not re-flatten
    print(f"  [guard] 🚨 {kind.upper()} LIMIT — equity {equity:,.2f}, dd {dd*100:+.2f}%")
    _write_halt(kind, today, dd, equity)
    # Preserve each sleeve's signal: a guard halt must not auto-reopen the same
    # unchanged signal on the next pass. Each sleeve waits for a genuine flip.
    flatten_all(state, adapters, live, f'{kind} drawdown {dd*100:+.2f}%',
                preserve_signal=True)
    return True


def guard_miss_streak(streak, limit=None, _exit=os._exit):
    """Escalate N consecutive equity-less ticks into a process restart.

    Extracted from the poll loop so the trip wire is testable without running
    the runner. Returns True only when the restart was issued; os._exit kills
    PID 1, the container exits, and k3s restarts it — which is what cleared the
    2026-10-03 wedge by hand. Resets are the caller's job (a sampled tick).
    """
    limit = GUARD_RESTART_AFTER if limit is None else limit
    if streak < limit:
        return False
    print(f"  [guard] NO BROKER EQUITY for {streak} consecutive ticks — exiting so "
          f"the container restarts with a fresh cTrader client", file=sys.stderr, flush=True)
    sys.stdout.flush()
    sys.stderr.flush()
    _exit(1)
    return True

def find_orphans(sleeves, state):
    """State entries still holding a position whose sleeve has LEFT the book.

    load_sleeves() returns only status='paper_trading' and run_once() iterates
    that list, so the moment a sleeve is retired its reconcile, software stop and
    close-on-signal all stop running — while cTrader still holds its position.
    Nothing else sweeps `state`, so the position becomes unmanaged AND unstopped.
    This is exactly how the OANDA book stranded two positions (one for 18 days,
    against its own exit signal). The compact deployment DB is built from
    paper_trading only, so *deploying a retirement* is the normal trigger.
    """
    book = {s['sid'] for s in sleeves}
    return [(sid, st) for sid, st in sorted(state.items())
            if st.get('pos_id') and sid not in book]


def sweep_orphans(sleeves, state, live, adapters, open_ids=None):
    """Close orphaned positions (see find_orphans). Never silent: an orphan that
    cannot be closed is re-reported every pass until it is.

    FIX_CLOSE_ORPHANS=0 downgrades this to report-only — the position then stays
    unmanaged, which on a prop account risks the DD limits with no stop running.
    """
    orphans = find_orphans(sleeves, state)
    if not orphans:
        return
    close = os.getenv('FIX_CLOSE_ORPHANS', '1') == '1'
    for sid, st in orphans:
        inst = P._infer_instrument(sid)
        # A "close" here is just an opposite-side MARKET order tagged with the position's
        # PosMaintRptID(721). cTrader does NOT reject one whose 721 matches nothing — it
        # executes the order for what it literally is, an OPEN. There is no REDUCE_ONLY on
        # this venue (the OANDA path gets that guarantee from positionFill=REDUCE_ONLY), so
        # a stale state entry does not fail safe: it opens a new position in the opposite
        # direction. That is how AUS200 4313903 went from a closed 0.05 long to a live 0.10
        # short on 2026-07-27 — one sell from a dangling stop, one from a close aimed at a
        # position that had already gone. open_ids is the broker's own snapshot, so trust it
        # over our record: if the position is gone, drop the entry and send nothing.
        if open_ids is not None and st['pos_id'] not in open_ids:
            print(f"  ✓ ORPHAN {sid:42} {inst:9} pos {st['pos_id']} already closed at the "
                  f"broker — clearing state, no order sent")
            state.pop(sid, None)
            continue
        print(f"  ⚠️ ORPHAN {sid:42} {inst:9} pos {st['pos_id']} "
              f"units={st.get('units', 0):g} side={st.get('side', 0):+d} "
              f"— sleeve is no longer in the book")
        if not live or not close:
            print("     (report-only: %s) — position stays UNMANAGED and UNSTOPPED"
                  % ('dry-run' if not live else 'FIX_CLOSE_ORPHANS=0'))
            continue
        try:
            ad = adapters['fix'].get(inst) if adapters else None
            if ad is None:
                # Under cTrader, ctrader_exec.adapter_for reuses the SHARED CTraderClient
                # singleton (its __init__ calls get_client().start(), idempotent), so
                # building one here does NOT open a second session. Opposite of FIX,
                # where a bare FixAdapter would open a second TRADE session on the same
                # account - which is what the old blanket refusal protected against.
                #
                # It was costing real positions. adapters['fix'] only holds entries for
                # sleeves CURRENTLY IN THE BOOK, so retiring a sleeve made its live
                # position uncloseable and the sweeper repeated the same line forever.
                # Observed 2026-09-21, usdchf_auto_20260714_142701_i17 retired:
                #   ORPHAN ... USD_CHF pos 4955074 units=16000 side=-1
                #   no adapter for USD_CHF - cannot close, will retry  (every pass)
                if VENUE == 'ctrader':
                    import json as _json
                    from ctrader_exec import adapter_for as _ct_adapter_for
                    try:
                        _syms = _json.load(open(os.path.join(
                            os.path.dirname(os.path.abspath(__file__)),
                            'ctrader_symbols.json')))
                        ad = _ct_adapter_for(inst, _syms)
                    except Exception as exc:
                        print(" no adapter %s (%s) - cannot close, will retry" % (inst, exc))
                        continue
                else:
                    ad = FixAdapter(inst)
            # Cancel first so the close can't orphan the stop, and CHECK the ack — the
            # stop is a standalone opposite-side order, not an attached SL, so one left
            # working behind a closed position is a naked entry that opens an unmanaged
            # position when it triggers. Both signal-close paths already guard this; the
            # sweep discarded the result and did exactly that to AU200 7832089 and NATGAS
            # 7832091 on 2026-07-27. An unconfirmed cancel means try again next pass.
            if st.get('stop_ref') and ad.cancel_stop(st['stop_ref'], st.get('side', 0)) is None:
                raise RuntimeError('stop cancel unconfirmed — not closing behind a live stop')
            ack = ad.close_position(st['pos_id'], st['units'], st['side'])
            # _order returns the ack dict even for a REJECT (the reject handler builds
            # {'ord_status': '8', ...}), so `is None` alone reads a rejected close as a
            # success. That is how AU200 4313903 was reported "closed" on 2026-07-27
            # while the position stayed open AND its state entry — the only record it
            # existed — was dropped. Validate status exactly as both signal-close paths do.
            if ack is None or ack.get('ord_status') in ('8', '4', 'C'):
                raise RuntimeError(f"close rejected/unfilled: {ack.get('reject') if ack else 'no ack'}")
            print(f"     closed {st['pos_id']} — sleeve state cleared")
            state.pop(sid, None)
        except Exception as e:
            # Keep the state entry: it is the only record that this exposure
            # exists, and dropping it would hide the position permanently.
            print(f"     ❌ close FAILED ({e}) — will retry next pass")


def _entry_stop(stop_px):
    """The stop to ATTACH TO THE ORDER ITSELF, or None to attach it afterwards.

    On cTrader a ProtoOANewOrderReq carrying stopLoss is ATOMIC: the broker either
    creates the position WITH the stop or rejects the order. That removes the window
    this whole file has been fighting — between "position exists" and "position is
    protected" there is nothing left to go wrong, and a dead runner cannot strand an
    unstopped position. A wrong-side stop then costs the entry rather than the
    protection, which is the right way round: a stop on the wrong side of the fill IS
    the stop-out condition, so there was no trade to open.

    NOT on FIX. FixAdapter.execute_order sends the stop as a SEPARATE order after the
    fill and raises when it is rejected, leaving a filled, unstopped position and an
    exception mid-sleeve — strictly worse than attaching afterwards and checking. So
    the atomic path is gated on the venue, and VENUE=fix keeps exactly today's
    behaviour, which is what makes unsetting VENUE a real rollback.
    """
    return stop_px if VENUE == 'ctrader' else None


def _stop_ok(ref) -> bool:
    """Did place_stop actually attach the stop?

    place_stop returns {'ord_status':'8','reject':...} on failure, which is TRUTHY — so a
    bare `if ref` logged "stop@broker OK" for a REJECTED stop and stored the reject payload
    as stop_ref. Only ord_status '0' means attached.
    """
    return isinstance(ref, dict) and ref.get('ord_status') == '0'


def _write_receipt(started, error=None):
    """Record that a pass ran, and whether it finished.

    Pod logs retain only ~3 hours, so by morning the log is gone and "the pass never ran"
    is indistinguishable from "it ran and blew up". This file is the durable answer, and
    its age is what an external check watches to notice the runner has died.
    """
    try:
        _atomic_write_json(RECEIPT_FILE, {'started': started.isoformat() + 'Z',
                                          'finished': datetime.utcnow().isoformat() + 'Z',
                                          'ok': error is None,
                                          'error': error}, indent=2)
    except OSError as exc:                     # a receipt failure must never kill the runner
        print(f"  [receipt] could not write {RECEIPT_FILE}: {exc}")


def intraday_bar_slot(tf, now=None):
    """Canonical bar-boundary slot string for an intraday timeframe (`H1` or `H4`).

    H1 bars close every UTC hour (`YYYY-MM-DDTHH`).
    H4 bars align to OANDA's NY 17:00 daily boundary (`00:00` broker time via
    `prop_guard.broker_now`), so boundaries are `00, 04, 08, 12, 16, 20` broker
    time across both US summer (21/01/05/09/13/17Z) and winter (22/02/06/10/14/18Z)
    DST regimes without ever editing cron.
    """
    if now is None:
        now_utc = datetime.now(timezone.utc)
    elif now.tzinfo is None:
        now_utc = now.replace(tzinfo=timezone.utc)
    else:
        now_utc = now.astimezone(timezone.utc)
    tf = str(tf or '').strip().upper()
    if tf == 'H1':
        return now_utc.strftime('%Y-%m-%dT%H')
    if tf == 'H4':
        try:
            import prop_guard as _pg
            bnow = _pg.broker_now(now_utc)
        except Exception:
            bnow = now_utc.replace(tzinfo=None)
        return f"{bnow.strftime('%Y-%m-%d')}#H4-{bnow.hour // 4}"
    raise ValueError(f'not an intraday timeframe: {tf!r}')


def intraday_due_timeframes(sleeves, now=None, last_slots=None):
    """Return the subset of `INTRADAY_TIMEFRAMES` due to run on this trigger.

    * `H1`: runs on every hourly intraday trigger whenever the book has H1 sleeves.
    * `H4`: runs whenever the book has H4 sleeves AND the broker-clock 4h bar
      slot has advanced since `last_slots['H4']` (covers exact 4h closes across
      DST, first pass after boot, catch-up after downtime, and retry after a
      failed H4 pass, while avoiding redundant OANDA fetches on off-H4 hours).
    """
    present = {(s.get('tf') or 'D').strip().upper() for s in sleeves} & INTRADAY_TIMEFRAMES
    if not present:
        return set()
    slots = last_slots or {}
    due = set()
    if 'H1' in present:
        due.add('H1')
    if 'H4' in present:
        if intraday_bar_slot('H4', now) != slots.get('H4'):
            due.add('H4')
    return due


def _read_intraday_slots():
    try:
        with open(INTRADAY_RECEIPT_FILE) as fh:
            data = json.load(fh)
        slots = data.get('slots') if isinstance(data, dict) else None
        return dict(slots) if isinstance(slots, dict) else {}
    except Exception:
        return {}


def _write_intraday_receipt(started, timeframes=(), error=None, slots=None):
    """Persist the hourly intraday trigger receipt (`last_intraday_pass.json`)."""
    try:
        _atomic_write_json(INTRADAY_RECEIPT_FILE, {
            'started': started.isoformat() + 'Z',
            'finished': datetime.utcnow().isoformat() + 'Z',
            'ok': error is None,
            'error': error,
            'timeframes': sorted(timeframes),
            'slots': dict(slots or {}),
        }, indent=2)
    except OSError as exc:
        print(f"  [intraday-receipt] could not write {INTRADAY_RECEIPT_FILE}: {exc}")


def _flat_scope_report(label, scope, sleeves):
    """How many LOADED SLEEVES a carry scope actually covers, plus why if zero.

    WHY THIS IS NOT DECORATION. These scopes are matched against the repo's
    canonical instrument id — the OANDA form, 'XAG_USD' — because that is what
    adapters['fix'] is keyed by and what st['inst'] holds; ctrader_exec translates
    to the broker's own name internally. But the cTrader UI and every fill list show
    the BROKER name: XAGUSD, SP500, CUCUSD, DAX40. Setting those instead matches
    NOTHING, and the failure is completely silent — no error, no rejected order,
    just a book that quietly keeps paying the carry the policy was armed to avoid.
    So the count is printed, and a zero-match scope says so loudly with the
    translation it probably meant.
    """
    held = {s['inst'] for s in sleeves}
    covered = sorted(scope & held)
    print(f"  [{label}] covers {len(covered)} of {len(sleeves)} loaded sleeves"
          + (f": {','.join(covered)}" if covered else ""))
    unknown = sorted(scope - held)
    if not unknown:
        return
    # Is each unmatched name the BROKER's spelling of something real?
    hint = {}
    try:
        import json as _j
        syms = _j.load(open(os.path.join(os.path.dirname(__file__),
                                         'ctrader_symbols.json')))['instruments']
        hint = {v['ctrader_name']: k for k, v in syms.items()}
    except Exception:
        pass
    for name in unknown:
        if name in hint:
            print(f"  [{label}] ⚠️  '{name}' is the BROKER symbol name — this scope "
                  f"takes the canonical id. Did you mean '{hint[name]}'?",
                  file=sys.stderr)
        else:
            print(f"  [{label}] ⚠️  '{name}' matches no loaded sleeve — it is either "
                  f"not in the book or misspelled", file=sys.stderr)
    if not covered:
        print(f"  [{label}] ⚠️⚠️  SCOPE MATCHES NOTHING — the policy is armed but "
              f"will never act, and the carry it exists to avoid is still being "
              f"paid in full", file=sys.stderr)


def refresh_equity_page():
    """Write /data/book_equity.html through the runner's EXISTING client.

    Never call this from a separate process: ProtoOAAccountAuthReq evicts the other
    account session, which is exactly how the 2026-12-05 pass-time auth timeout
    happened. Here the client is already authenticated."""
    if VENUE != 'ctrader':
        print('  [equity] skipped — page needs the cTrader deal history', flush=True)
        return None
    from ctrader_client import get_client
    from book_equity_page import (
        write_from_client, load_backtest, load_book_changes, load_guard_state,
    )
    model = write_from_client(
        get_client(), EQUITY_PAGE,
        db=os.path.join(_STATE_DIR, 'pipeline.db'),
        backtest=load_backtest(EQUITY_BACKTEST),
        changes=load_book_changes(EQUITY_CHANGELOG, EQUITY_DEPLOY_LOG),
        guard_state=load_guard_state(EQUITY_GUARD_STATE),
    )
    attributed = [x for x in model['series'] if x['attributed']]
    current = sum(1 for x in attributed if x.get('book'))
    print('  [equity] wrote %s — %d active (+%d removed, +%d unattr), '
          'actual %+.2f (current %+.2f, removed %+.2f), %+.2f%%'
          % (EQUITY_PAGE, current, len(attributed) - current,
             len(model['series']) - len(attributed), model['total'],
             model.get('current_book_pnl', 0.0), model.get('removed_pnl', 0.0),
             100.0 * model['return']), flush=True)
    return model

def _run_triggered(sleeves, state, live, adapters):
    """RUNNER_MODE=cron: never initiate a pass, wait to be asked.

    Deliberately has no clock of its own — that is the whole point. Boot places no orders,
    so a redeploy is no longer a trading action.
    """
    print(f"RUNNER_MODE=cron — no pass on boot, no internal schedule; "
          f"waiting on {TRIGGER_FILE} (daily/all) and {INTRADAY_TRIGGER_FILE} (H4/H1) "
          f"(poll {TRIGGER_POLL}s)")
    last_recon = None
    last_intraday_slots = _read_intraday_slots()
    ticks = 0
    if GUARD_ENABLED:
        print(f"  [guard] ARMED — daily {GUARD_DAILY_LIM*100:.0f}% / total {GUARD_TOTAL_LIM*100:.0f}%, "
              f"halting at {GUARD_FRACTION*100:.0f}% of a limit "
              f"({GUARD_DAILY_LIM*GUARD_FRACTION*100:.2f}% daily), sampling every "
              f"{GUARD_EVERY*TRIGGER_POLL}s")
    else:
        print("  [guard] not armed (PROP_GUARD_HALT unset) — monitoring only")
    # Say so at boot, for the same reason the guard does: from outside, an armed
    # policy and an unset env var look identical, and this one only acts for ten
    # minutes a day — so its silence is indistinguishable from it being absent
    # until the carry shows up on a statement weeks later.
    if ROLL_FLAT:
        import prop_guard as _pg
        _now = datetime.now(timezone.utc)
        print(f"  [roll-flat] ARMED — closing {','.join(sorted(ROLL_FLAT_INSTS))} "
              f"({'from env' if _RF_FROM_ENV else 'CODE DEFAULT — not set on this host'}) in the "
              f"{ROLL_FLAT_LEAD} min before the broker's midnight "
              f"(broker clock now {_pg.broker_now(_now):%Y-%m-%d %H:%M}, "
              f"day {_pg._trading_day(_now)}); "
              + (f"POST-ROLL REOPEN armed (per-instrument session open + {ROLL_FLAT_REOPEN_DELAY}m, "
                 f"spread calm <= {ROLL_FLAT_REOPEN_MAX_SPREAD_MULT:g}x up to {ROLL_FLAT_REOPEN_SPREAD_WAIT}m)"
                 if ROLL_FLAT_REOPEN else
                 "reopen is the next ordinary pass"))
        _flat_scope_report('roll-flat', ROLL_FLAT_INSTS, sleeves)
    else:
        print("  [roll-flat] not armed (ROLL_FLAT unset) — carry is paid in full")
    # Say whether the book contains an instrument that CANNOT be traded at this
    # pass, armed or not. This is the alarm whose absence let HK33 look deployable:
    # a sleeve shut at the pass places no orders and logs nothing unusual, so from
    # the outside it is indistinguishable from a sleeve whose signal never changed.
    if adapters:
        _now = datetime.now(timezone.utc)
        _shut = []
        for _s in sleeves:
            _ad = adapters['fix'].get(_s['inst'])
            if _ad is not None and market_shut(_s['inst'], _ad, _now):
                _shut.append(_s['inst'])
        if _shut:
            print(f"  [session] {len(set(_shut))} instrument(s) SHUT at this pass: "
                  f"{','.join(sorted(set(_shut)))}"
                  + ("  — deferred to their next open" if DEFER_SHUT_MARKET else
                     "  — orders WILL be rejected (set DEFER_SHUT_MARKET=1)"))
        elif DEFER_SHUT_MARKET:
            print("  [session] every sleeve's market is open at this pass")
    if WEEKEND_FLAT:
        import prop_guard as _pg
        _now = datetime.now(timezone.utc)
        print(f"  [weekend-flat] ARMED — closing "
              f"{','.join(sorted(WEEKEND_FLAT_INSTS))} "
              f"({'from env' if _WF_FROM_ENV else 'CODE DEFAULT — not set on this host'})"
              f" in the {ROLL_FLAT_LEAD} min "
              f"before the FRIDAY close (broker clock now "
              f"{_pg.broker_now(_now):%Y-%m-%d %H:%M}, weekday "
              f"{_pg.broker_now(_now):%a}); "
              + ("REOPEN at the first pass of the next broker week — each sleeve "
                 "gets a fresh decision, not its Friday position back"
                 if WEEKEND_FLAT_REENTRY else
                 "NO reopen (WEEKEND_FLAT_REENTRY=0) — each sleeve waits for a "
                 "genuine signal flip"))
        # READ THE WHOLE LATCH, NOT JUST ITS DAY. Reporting "PENDING" off the day
        # alone says pending for a latch that was consumed days ago — the same shape
        # of lie as the close path's old "still stopped", which is the reason that
        # path now reports the stop's real fate.
        try:
            with open(WEEKEND_FLAT_FILE) as _fh:
                _wf = json.load(_fh)
        except Exception:
            _wf = None
        if _wf:
            if not WEEKEND_FLAT_REENTRY:
                _state = 'DISABLED (WEEKEND_FLAT_REENTRY=0) — those sleeves wait for a flip'
            elif _wf.get('reopened'):
                _state = (f"already consumed at {_wf.get('reopened_at', '?')} "
                          f"({len(_wf.get('reopened_sids') or [])} reopened)")
            else:
                _state = 'PENDING at the next differing broker day'
            print(f"  [weekend-flat] latch on disk: closed "
                  f"{','.join(_wf.get('closed') or []) or 'nothing'} on "
                  f"{_wf.get('day')} — reopen {_state}")
        _flat_scope_report('weekend-flat', WEEKEND_FLAT_INSTS, sleeves)
        overlap = WEEKEND_FLAT_INSTS & ROLL_FLAT_INSTS if ROLL_FLAT else set()
        if overlap:
            print(f"  [weekend-flat] note: also in the roll-flat set "
                  f"({','.join(sorted(overlap))}) — on Fridays weekend-flat wins "
                  f"and those stay out; roll-flat closes them the other four days")
    else:
        print("  [weekend-flat] not armed (WEEKEND_FLAT unset) — weekend carry is "
              "paid in full")
    guard_misses = 0
    while True:
        if _RELOAD:
            sleeves = _apply_reload(sleeves, adapters)
        # Sample BETWEEN passes: this is the only thing awake while positions are
        # open, and a daily breach happens intraday, not at the trigger.
        ticks += 1
        if GUARD_ENABLED and ticks % GUARD_EVERY == 0:
            try:
                sampled = guard_tick(state, adapters, live)
            except Exception as exc:
                print(f"  [guard] tick failed: {exc}", file=sys.stderr)
                sampled = None
            guard_misses = 0 if sampled is not None else guard_misses + 1
            guard_miss_streak(guard_misses)
        # The pre-roll close rides THIS loop rather than a second cron line. The
        # loop is already awake, already reads the broker clock through
        # prop_guard, and the host cron is +08 with no CRON_TZ support — a
        # scheduled UTC time there is exactly the trap that once fired a trading
        # pass inside the index session close.
        # WEEKEND-FLAT RUNS FIRST, and the order is load-bearing whenever the two
        # sets overlap: on a Friday the weekend close must win, because it writes
        # FLAT(signal) and stays out, whereas roll-flat writes FLAT(0) and would
        # re-establish on the next pass — into a market shut until Sunday. Running
        # it first means roll-flat finds nothing open for a shared instrument.
        if WEEKEND_FLAT:
            try:
                weekend_flat_close(state, adapters, live)
            except Exception as exc:
                print(f"  [weekend-flat] close failed: {exc}", file=sys.stderr)
            # THE REOPEN RUNS AFTER THE CLOSE, and the order costs nothing because
            # the two can never both fire: the close only fires on a broker Friday
            # and the reopen only when the broker day differs from the latch's. It
            # sits here rather than inside the trigger block so the state is
            # already FLAT(0) when the pass reads it — placing no orders itself,
            # it is safe on every poll, not just a trading one.
            try:
                weekend_flat_reopen(state, live)
            except Exception as exc:
                print(f"  [weekend-flat] reopen failed: {exc}", file=sys.stderr)
        if ROLL_FLAT:
            try:
                roll_flat_close(state, adapters, live)
            except Exception as exc:
                print(f"  [roll-flat] close failed: {exc}", file=sys.stderr)
            try:
                roll_flat_reopen(sleeves, state, adapters, live)
            except Exception as exc:
                print(f"  [roll-flat-reopen] reopen failed: {exc}", file=sys.stderr)
        # THE DRAIN RUNS LAST OF THE POLL-DRIVEN LEGS, AND BEFORE THE TRIGGER.
        # Last, because both flat legs CLOSE positions and may write state the
        # drain must see — draining first could open a position roll-flat then
        # immediately closes, paying two round trips for nothing. Before the
        # trigger, because a pass that is about to run will re-decide the sleeve
        # anyway: letting the drain settle first means the pass sees a real
        # position instead of a stale intent, and the intent is cleared rather
        # than superseded a day later.
        if DEFER_SHUT_MARKET:
            try:
                deferred_drain(sleeves, state, adapters, live)
            except Exception as exc:
                print(f"  [defer] drain failed: {exc}", file=sys.stderr)
        if os.path.exists(EQUITY_TRIGGER):
            # Consume first, like trade_now: a failed render must not re-fire every
            # poll. The page is a read-only report, so a retry is a fresh touch.
            try:
                os.remove(EQUITY_TRIGGER)
            except OSError as exc:
                print(f"  [equity] could not consume {EQUITY_TRIGGER}: {exc}", file=sys.stderr)
            else:
                try:
                    refresh_equity_page()
                except Exception as exc:
                    print(f"  [equity] page failed: {exc}", file=sys.stderr)
        if os.path.exists(INTRADAY_TRIGGER_FILE):
            # CONSUME FIRST — same crash-safe contract as TRIGGER_FILE.
            try:
                os.remove(INTRADAY_TRIGGER_FILE)
            except OSError as exc:
                print(f"  [intraday-trigger] could not consume {INTRADAY_TRIGGER_FILE}: {exc} — skipping")
                _sleep_interruptible(TRIGGER_POLL); continue
            started = datetime.utcnow()
            now_utc = datetime.now(timezone.utc)
            due_tfs = intraday_due_timeframes(sleeves, now_utc, last_intraday_slots)
            try:
                if due_tfs:
                    run_once(sleeves, state, live, adapters, trade=True, timeframes=due_tfs)
                    for tf in due_tfs:
                        last_intraday_slots[tf] = intraday_bar_slot(tf, now_utc)
                _write_intraday_receipt(started, timeframes=due_tfs, slots=last_intraday_slots)
            except Exception as exc:
                # Do NOT advance last_intraday_slots on failure so a failed H4 pass
                # automatically retries on the next hourly trigger.
                _write_intraday_receipt(started, timeframes=due_tfs, error=repr(exc),
                                        slots=last_intraday_slots)
                print(f"  INTRADAY PASS FAILED ({','.join(sorted(due_tfs))}): {exc!r}")
        if os.path.exists(TRIGGER_FILE):
            today = datetime.utcnow().date()
            if live and today != last_recon:
                maybe_reconcile(adapters); last_recon = today
            # CONSUME FIRST. If the pass dies halfway through, the trigger must not still be
            # sitting there to re-fire on the next poll and re-enter everything.
            try:
                os.remove(TRIGGER_FILE)
            except OSError as exc:
                print(f"  [trigger] could not consume {TRIGGER_FILE}: {exc} — skipping")
                _sleep_interruptible(TRIGGER_POLL); continue
            started = datetime.utcnow()
            try:
                run_once(sleeves, state, live, adapters, trade=True)
                now_utc = datetime.now(timezone.utc)
                for tf in ({(s.get('tf') or 'D').strip().upper() for s in sleeves}
                           & INTRADAY_TIMEFRAMES):
                    last_intraday_slots[tf] = intraday_bar_slot(tf, now_utc)
                _write_receipt(started)
                # The daily pass is the once-a-day dashboard tick: refresh the
                # equity page through this same authenticated session (never a
                # second process — ProtoOAAccountAuthReq would evict it).
                try:
                    refresh_equity_page()
                except Exception as exc:
                    print(f"  [equity] daily page refresh failed: {exc}", file=sys.stderr)
            except Exception as exc:
                # Survive a bad pass: the trigger is already consumed so nothing re-runs,
                # and the receipt carries the reason.
                _write_receipt(started, repr(exc))
                print(f"  PASS FAILED: {exc!r}")
        _sleep_interruptible(TRIGGER_POLL)


def deferred_drain(sleeves, state, adapters, live, now=None):
    """Execute intents the daily pass could not send, the moment their session opens.

    Rides the existing 60s poll rather than a second cron line — the loop is already
    awake for the guard, already reads the broker clock through prop_guard, and the
    host cron is +08 with no CRON_TZ support, which is exactly the trap that once
    fired a trading pass inside an index session close.

    THIS FUNCTION EXECUTES A DECISION, IT DOES NOT MAKE ONE. Signal, direction and
    size were all settled by the pass and recorded; the only thing derived here is
    the stop price, which MUST come from the live entry price at fill time (a stop
    computed hours ago sits on the wrong side of current market and is rejected).
    """
    if not DEFER_SHUT_MARKET:
        return
    q = _read_deferred()
    if not q:
        return
    now = now or datetime.now(timezone.utc)
    import prop_guard as _pg
    day = _pg.broker_now(now).strftime('%Y-%m-%d')

    # (1) A HALT DROPS THE WHOLE QUEUE. This is the load-bearing clause of the
    # entire mechanism. The queue exists to place orders when nothing else is
    # watching, so a queued entry surviving a halt would re-enter a book the
    # breaker had just flattened — defeating the one control between this account
    # and a DQ. Closes are dropped too, not kept: the guard has already flattened,
    # so a queued close aims at a position that no longer exists, and a close
    # against a dead id is not reliably a no-op. The next pass re-decides from
    # scratch, which is the correct and cheapest recovery.
    if GUARD_ENABLED:
        try:
            halt = _read_halt()
            if halt_is_active(halt, _pg._trading_day(now)):
                print(f"  [defer] HALTED ({halt.get('kind')}) — dropping "
                      f"{len(q)} queued intent(s); the next pass re-decides")
                _write_deferred({})
                return
        except Exception as exc:
            # FAIL CLOSED, not open. A halt check that cannot run must hold the
            # queue, never drain it — draining is the action that needs the guard.
            print(f"  [defer] halt check failed ({exc}) — holding the queue",
                  file=sys.stderr)
            return

    # (2) SUPERSESSION, and it is a boundary rather than a timer. An intent belongs
    # to the broker day whose pass created it; once the day rolls, that pass's view
    # is gone and the next one re-decides. No expiry count and no max age — a
    # staleness cutoff was measured and rejected twice (2026-07-31, re-confirmed
    # 2026-08-06: "there is no k").
    stale = [sid for sid, e in q.items() if e.get('broker_day') != day]
    for sid in stale:
        print(f"  [defer] {sid} intent from broker day {q[sid].get('broker_day')} "
              f"superseded (now {day}) — dropped")
        q.pop(sid)
    if stale:
        _write_deferred(q)
    if not q:
        return

    by_sid = {s['sid']: s for s in sleeves}
    ready = [sid for sid, e in q.items()
             if (adapters or {}).get('fix', {}).get(e['inst']) is not None
             and market_shut(e['inst'], adapters['fix'][e['inst']], now) is False]
    if not ready:
        return

    # (3) DOUBLE-SEND GUARD. One broker snapshot, taken before anything is sent.
    # The failure this prevents: the pass opens, dies before writing state, and the
    # drain opens the same sleeve again — doubling size on a book with 0.92pp of
    # margin to the daily wall.
    try:
        open_ids = next(iter(adapters['fix'].values())).open_pos_ids()
    except Exception as exc:
        print(f"  [defer] broker snapshot failed ({exc}) — holding the queue",
              file=sys.stderr)
        return
    equity = adapters['equity']() if adapters else FIX_START_EQUITY

    for sid in sorted(ready):
        e = q[sid]
        inst, kind = e['inst'], e['kind']
        s, st = by_sid.get(sid), state.get(sid, FLAT())
        if s is None:                       # sleeve left the book while queued
            print(f"  [defer] {sid} no longer in the book — intent dropped")
            q = clear_deferred(sid, q); _write_deferred(q); continue
        ad = adapters['fix'][inst]
        act = []
        try:
            # (3a) Reconcile this sleeve's intent against what the broker holds.
            held = st.get('pos_id') and st['pos_id'] in open_ids
            if kind in ('close', 'flip') and not held:
                if kind == 'close':
                    print(f"  [defer] {sid} {inst} position already gone — "
                          f"close intent dropped")
                    state[sid] = FLAT(e['signal'])
                    q = clear_deferred(sid, q); _write_deferred(q)
                    if live: _atomic_write_json(STATE_FILE, state, indent=2)
                    continue
                kind = 'open'               # flip whose close already happened
            if kind == 'open' and held:
                print(f"  [defer] {sid} {inst} already holds {st['pos_id']} — "
                      f"open intent dropped (the pass got there first)")
                q = clear_deferred(sid, q); _write_deferred(q)
                continue

            # (3b) CLOSE leg — cancel the stop first, and abort if that is not
            # confirmed. A stop outliving its position fires as a naked entry.
            if kind in ('close', 'flip') and live:
                if st.get('stop_ref') and ad.cancel_stop(st['stop_ref'], st['side']) is None:
                    print(f"  [defer] {sid} {inst} STOP CANCEL UNCONFIRMED — "
                          f"leaving the position intact, will retry")
                    continue
                ack = ad.close_position(st['pos_id'], st['units'], st['side'])
                if ack is None or ack.get('ord_status') in ('8', '4', 'C'):
                    print(f"  [defer] {sid} {inst} CLOSE FAILED — keeping broker "
                          f"state, will retry")
                    continue
                act.append(f"CLOSE {st['pos_id']} {st['units']:g}u")
                st = FLAT(e['prev_signal'])
                state[sid] = st

            # (3c) OPEN leg.
            new = FLAT(e['signal'])
            if kind in ('open', 'flip') and e['signal'] != 0:
                units = e['units']
                if PROP_UW_THROTTLE and units > 0:
                    import prop_risk_model as _prm
                    uw_now = _prm.m_underwater_throttle(
                        _account_state_for_sizing(equity), _risk_config())
                    uw_at_defer = float(e.get('uw_mult') or 1.0)
                    # Only apply the incremental delta if drawdown deepened since
                    # defer_action() — never square uw_mult on an already-throttled intent.
                    if uw_at_defer > 0 and uw_now < uw_at_defer:
                        units, _ = round_vol(units * (uw_now / uw_at_defer), inst)
                implied = (units * e['stop_mult'] * e['atr'] * q2usd(inst)
                           / max(equity, 1e-9))
                _or_blocked = False
                if PROP_MAX_OPEN_RISK > 0 and units > 0:
                    import prop_risk_model as _prm
                    _inst_map = {sl['sid']: sl['inst'] for sl in sleeves}
                    cur_or = _current_open_risk_fraction(
                        state, equity, adapters, _inst_map, exclude_sid=sid)
                    if not _prm.admit_open(implied, _account_state_for_sizing(equity),
                                           _risk_config(), open_risk_fraction=cur_or):
                        print(f"  [defer] {sid} {inst} SKIP OPEN — open risk "
                              f"{cur_or*100:.2f}% + {implied*100:.2f}% > "
                              f"{PROP_MAX_OPEN_RISK*100:.2f}% cap")
                        _or_blocked = True
                if units <= 0:
                    print(f"  [defer] {sid} {inst} SKIP OPEN — zero sized units")
                    new = FLAT(e['prev_signal'])
                elif _or_blocked:
                    new = FLAT(e['prev_signal'])
                elif implied > MAXRISK:
                    print(f"  [defer] {sid} {inst} SKIP OPEN — {units:g}u = "
                          f"{implied*100:.1f}% risk > {MAXRISK*100:.0f}% cap")
                    new = FLAT(e['prev_signal'])       # do not advance the signal
                elif live:
                    pad = adapters['price'].get(inst)
                    entry_ref = (pad.get_current_price() if pad else None)
                    if not entry_ref:
                        print(f"  [defer] {sid} {inst} no live price yet — "
                              f"holding the intent")
                        continue
                    stop_px = entry_ref - e['signal'] * e['stop_mult'] * e['atr']
                    pid = ad.execute_order(e['signal'] * units, f'fix_{sid}',
                                           stop_loss=_entry_stop(stop_px))
                    if pid is None:
                        print(f"  [defer] {sid} {inst} ENTRY FAILED — will retry")
                        continue
                    act.append(f"OPEN {'BUY' if e['signal']>0 else 'SELL'} "
                               f"{units:g}u ({implied*100:.2f}% risk) "
                               f"@~{entry_ref:g} stop@{stop_px:g}")
                    new = {'signal': e['signal'], 'pos_id': pid, 'units': units,
                           'side': e['signal'], 'stop': stop_px, 'stop_ref': None,
                           'inst': inst, 'entry': entry_ref,
                           'risk_usd': implied * equity}
                    state[sid] = new        # track BEFORE the stop, as run_once does
                    ref = ad.place_stop(pid, units, e['signal'], stop_px)
                    if not _stop_ok(ref):
                        ref = ad.place_stop(pid, units, e['signal'], stop_px)
                    if _stop_ok(ref):
                        new['stop_ref'] = ref; act.append("stop@broker OK")
                    else:
                        # Same rule as the pass: an unprotectable position is closed, not
                        # kept. This path is reached for a sleeve whose market was shut at
                        # the pass, so it is if anything MORE exposed, not less.
                        why = ref.get('reject') if isinstance(ref, dict) else ref
                        ack = ad.close_position(pid, units, e['signal'])
                        if ack is not None and ack.get('ord_status') not in ('8', '4', 'C'):
                            new = FLAT(e['signal'])
                            act.append(f"⚠️ BROKER STOP FAILED ({why}) — position CLOSED "
                                       f"rather than held unprotected")
                        else:
                            act.append(f"⚠️ BROKER STOP FAILED ({why}) and CLOSE REFUSED — "
                                       f"software-stop only, POSITION IS BARE")
                else:
                    new = {'signal': e['signal'], 'pos_id': 'DRY', 'units': units,
                           'side': e['signal'], 'stop': None, 'stop_ref': None,
                           'inst': inst, 'entry': None, 'risk_usd': implied * equity}
            state[sid] = new
            q = clear_deferred(sid, q); _write_deferred(q)
            if live:
                _atomic_write_json(STATE_FILE, state, indent=2)
            print(f"  [defer] {sid:42} {inst:9} DRAINED — {'; '.join(act) or 'flat'}")
        except Exception as exc:
            # Per-intent isolation, same as the pass: one bad sleeve must not stop
            # the others draining. The intent stays queued and retries next tick.
            print(f"  [defer] {sid} {inst} ERROR — {exc!r}; intent kept",
                  file=sys.stderr)
            continue


def _fetch_open_pos_ids(adapters, tries=3, delay=2.0, sleep=time.sleep):
    """Fetch {pos_id: signed_units} from the broker with short retries.

    Returns None (NEVER {}) if every attempt fails so callers skip broker-absence
    reconciliation instead of treating a transient read timeout as 'every open
    position is gone' and cancelling every broker stop.
    """
    fix_map = (adapters or {}).get('fix') or {}
    if not fix_map:
        return {}
    ad = next(iter(fix_map.values()))
    last_exc = None
    for attempt in range(max(1, int(tries))):
        try:
            cl = getattr(ad, 'client', None)
            if cl is not None and hasattr(cl, 'start'):
                cl.start()
            return ad.open_pos_ids()
        except Exception as exc:
            last_exc = exc
            if attempt + 1 < tries:
                wait = delay * (attempt + 1)
                print(f"  [reconcile] open_pos_ids failed (attempt {attempt + 1}/{tries}): "
                      f"{exc} — retrying in {wait:.1f}s", flush=True)
                sleep(wait)
    print(f"  [reconcile] failed after {tries} attempts: {last_exc} "
          f"— skipping broker-absence reconcile this pass", flush=True)
    return None


def run_once(sleeves, state, live, adapters, trade=True, timeframes=None):
    """trade=True: full pass (reconcile + stops + open/close on signal change).
    trade=False: stop-only backstop (reconcile + software stop, NO entries) — used
    for the hourly safety net between daily-close evals when --at is set.
    timeframes: optional iterable of timeframe strings (e.g. {'H4', 'H1'}).
    Always pass the FULL book in `sleeves` so orphan detection, open-risk caps,
    and correlation scaling see every live sleeve; only sleeves matching
    `timeframes` are evaluated."""
    tf_set = None
    if timeframes is not None:
        tf_set = {str(t).strip().upper() for t in timeframes if str(t).strip()}
        active_sleeves = [s for s in sleeves
                          if (s.get('tf') or 'D').strip().upper() in tf_set]
        if not active_sleeves:
            return
    else:
        active_sleeves = sleeves

    _refresh_marks(adapters)                       # feed live px + quote->USD so equity() is USD-correct
    equity = adapters['equity']() if adapters else FIX_START_EQUITY
    open_ids = _fetch_open_pos_ids(adapters) if adapters else {}
    n_pos = len(open_ids) if open_ids is not None else 'UNAVAILABLE'
    tf_tag = f" [{','.join(sorted(tf_set))}]" if tf_set is not None else ""
    slv_tag = (f"{len(active_sleeves)}/{len(sleeves)}"
               if tf_set is not None else f"{len(sleeves)}")
    print(f"[{datetime.utcnow().isoformat()}] {'LIVE' if live else 'DRY-RUN'}{tf_tag}  equity={equity:.2f}  "
          f"sleeves={slv_tag}  broker_positions={n_pos}")
    # A latched halt must block the PASS, not just new ticks. Without this the
    # 21:15 trigger would re-open the whole book minutes after the guard flattened
    # it — the breaker would look like it fired and changed nothing.
    if GUARD_ENABLED and trade:
        try:
            import prop_guard
            today = prop_guard._trading_day(datetime.now(timezone.utc))
            halt = _read_halt()
            if halt_is_active(halt, today):
                print(f"  HALTED ({halt.get('kind')} @ {halt.get('dd', 0)*100:+.2f}% on "
                      f"{halt.get('day')}) — no entries this pass."
                      + ("  Clear trading_halt.json to resume." if halt.get('kind') == 'total' else ""))
                trade = False              # reconcile + software stops still run
        except Exception as exc:
            # Fail CLOSED: if the halt file or broker clock cannot be checked,
            # suppress new entries (reconcile + software stops still run).
            print(f"  [guard] halt check failed — failing CLOSED (no entries): {exc}",
                  file=sys.stderr)
            trade = False

    # Before trading: nothing else ever revisits a departed sleeve's position.
    # Always pass the FULL `sleeves` list (never `active_sleeves`) so an intraday
    # pass never mistakes daily/weekly positions for orphans.
    sweep_orphans(sleeves, state, live, adapters, open_ids)
    for s in active_sleeves:
        sid, inst = s['sid'], s['inst']
        try:                               # per-sleeve isolation: one bad sleeve can't abort the book
            sig, close, atr, kelly = latest(s)
            st = state.get(sid, FLAT())
            ad = adapters['fix'].get(inst) if adapters else None
            min_units, min_spec, min_implied = min_lot_implied_risk(s, atr, equity)

            # (1) RECONCILE: broker no longer holds our position -> broker stop fired or manual close.
            # Guard on `open_ids is not None`: a failed broker snapshot must never look
            # like "zero positions at broker" and cancel every attached stop.
            if live and open_ids is not None and st.get('pos_id') and st['pos_id'] not in open_ids:
                # Cancel the protective stop too: if the stop FIRED it's already filled (cancel is a
                # harmless no-op); if the position was closed manually/by reset, the stop is still
                # pending and would orphan -> a later trigger opens an unwanted hedge.
                if st.get('stop_ref'):
                    ad.cancel_stop(st['stop_ref'], st['side'])
                print(f"  {sid:42} {inst:9} position {st['pos_id']} gone at broker (stop fired / manual) — flat, stop cancelled")
                state[sid] = FLAT(st['signal']); continue

            # (2) SOFTWARE STOP backstop (covers a broker stop that didn't attach). Cancel the
            #     broker stop first so it can't orphan, then close via 721.
            if st.get('pos_id') and st.get('stop'):
                pad = adapters['price'].get(inst) if adapters else None
                px = (pad.get_current_price() if pad else None) or close
                if (st['side'] > 0 and px <= st['stop']) or (st['side'] < 0 and px >= st['stop']):
                    print(f"  {sid:42} {inst:9} 🛑 SOFT STOP @ {px:g} (stop {st['stop']:g}) — close {st['pos_id']}")
                    if live:
                        stop_ref = st.get('stop_ref')
                        if stop_ref and ad.cancel_stop(stop_ref, st['side']) is None:
                            print(f"  {sid:42} {inst:9} stop cancel unconfirmed — keeping broker state")
                            continue
                        close_ack = ad.close_position(st['pos_id'], st['units'], st['side'])
                        if close_ack is None or close_ack.get('ord_status') in ('8', '4', 'C'):
                            print(f"  {sid:42} {inst:9} soft-stop close failed — keeping broker state")
                            continue
                    state[sid] = FLAT(st['signal']); continue

            # (2b) BROKER-STOP RETRY: position tracked but broker stop never attached (rejected/
            #      timed out) -> retry every pass and log the reason. Self-heals software-stop-only
            #      positions once the reject cause is fixed; runs on stop-only passes too.
            if live and ad and st.get('pos_id') and st.get('side') and not st.get('stop_ref'):
                pad = adapters['price'].get(inst) if adapters else None
                ref_px = pad.get_current_price() if pad else None
                sm = s['params'].get('stop_mult', DEFAULT_STOP_MULT)
                stop_px = (ref_px - st['side'] * sm * atr) if ref_px else st.get('stop')
                if stop_px:
                    ref = ad.place_stop(st['pos_id'], st['units'], st['side'], stop_px)
                    if _stop_ok(ref):
                        st['stop'] = stop_px; st['stop_ref'] = ref; state[sid] = st
                        print(f"  {sid:42} {inst:9} ✓ broker stop attached on retry @ {stop_px:g}")
                    else:
                        # `if ref:` was the bug _stop_ok exists to prevent, surviving at the one
                        # call site that never got converted. place_stop returns a TRUTHY reject
                        # dict, so this stored the reject payload as stop_ref and printed the tick.
                        # Harmless only while place_stop could not see a refusal; once it could,
                        # this became the routine outcome of a rejected retry — and a stop_ref
                        # carrying neither 'order_id' nor 'ref' makes cancel_stop return None,
                        # after which the runner refuses to ever close the position.
                        # st['stop'] is deliberately NOT updated here: the success path re-anchors
                        # it to the current price, and doing that on every failed retry would
                        # ratchet the software stop into an accidental trailing stop.
                        why = ref.get('reject') if isinstance(ref, dict) else ref
                        print(f"  {sid:42} {inst:9} ⚠️ broker stop STILL not attached "
                              f"@ {stop_px:g} ({why}) — software-stop only")

            # (3) SIGNAL CHANGE -> close old (cancel stop first) + open new (+ broker stop)
            if not trade:                      # stop-only backstop pass: no entries/exits on signal
                continue
            if not acts_on_signal(sig, st):
                # If a newer bar reverted an intraday (or daily) signal back to the
                # already-recorded state while a shut-market intent was still queued,
                # drop the stale intent so deferred_drain cannot execute it later.
                if DEFER_SHUT_MARKET:
                    _dq = _read_deferred()
                    if sid in _dq:
                        _write_deferred(clear_deferred(sid, _dq))
                continue
            corr_scale = _corr_scale(s, state, sig=sig)
            units, spec = size_units(s, atr, equity, kelly, corr_scale=corr_scale)
            stop_mult = s['params'].get('stop_mult', DEFAULT_STOP_MULT)
            action = []
            if sig != 0 and min_implied > MAXRISK:
                action.append(f"SKIP OPEN — min-lot {min_units:g}u = {min_implied*100:.1f}% risk > {MAXRISK*100:.0f}% cap (retried next pass)")
                # Keep the state EXACTLY as it was. Writing FLAT(sig) here did two
                # harmful things: it advanced the recorded signal, so the skip was
                # never re-evaluated even once equity grew enough to afford the lot;
                # and because this branch runs BEFORE the close block below, it also
                # dropped a live pos_id while the broker still held the position,
                # leaving a position the runner could never close. sweep_orphans
                # iterates STATE, not the broker book, so that loss is permanent.
                state[sid] = st
                print(f"  {sid:42} {inst:9} sig {st['signal']:+d}->{sig:+d}  {'; '.join(action)}")
                continue
            # (3a) SHUT MARKET -> DEFER. Placed here deliberately: after the
            # min-lot risk cap (a lot too big must SKIP regardless of session) and
            # BEFORE the close block, which cancels the broker stop as its first
            # act. Sending a close into a shut session can cancel the stop and then
            # have the close rejected, leaving the position bare — the 2026-08-10
            # NAS100 failure. Not starting is the only way to not finish half of it.
            # LOG THE VERDICT, not only its consequence. On 2026-12-02 the gate
            # judged AU200 open at the 00:15 pass while the venue was shut: the
            # order was sent, rejected, and all the log said was "ENTRY FAILED —
            # retried next pass" — a retry that lands at the same shut instant
            # every day. One line per signal change makes the disagreement between
            # the venue's schedule and the actual session visible next time.
            _shut = None
            if live and ad is not None:
                _shut = market_shut(inst, ad, datetime.now(timezone.utc))
                print(f"  [session] {inst} market_shut={_shut} "
                      f"at {datetime.now(timezone.utc):%H:%M}Z", flush=True)
            if DEFER_SHUT_MARKET and _shut:
                # If roll_flat_reopen already owns resuming this sleeve (same direction,
                # fresh carry, post-roll reopen enabled), do NOT queue a duplicate
                # deferred open — deferred_drain fires at raw session open without the
                # spread-calm gate or carried-stop check.
                if (ROLL_FLAT and ROLL_FLAT_REOPEN and not st.get('pos_id')
                        and sig != 0 and st.get('carry_side') == sig
                        and _carry_is_fresh(st.get('carry_day'))):
                    state[sid] = st
                    action.append(f"HOLD FOR ROLL-FLAT REOPEN — {inst} session shut; "
                                  f"roll_flat_reopen owns carried resume")
                    print(f"  {sid:42} {inst:9} sig {st['signal']:+d}->{sig:+d}  "
                          f"{'; '.join(action)}")
                    continue
                kind = ('flip' if (st['pos_id'] and sig != 0)
                        else 'close' if st['pos_id'] else 'open')
                if kind == 'open' and units <= 0:
                    state[sid] = st
                    action.append("SKIP OPEN — zero sized units (not deferred)")
                    print(f"  {sid:42} {inst:9} sig {st['signal']:+d}->{sig:+d}  "
                          f"{'; '.join(action)}")
                    continue
                _now = datetime.now(timezone.utc)
                import prop_guard as _pg
                import prop_risk_model as _prm
                _day = _pg.broker_now(_now).strftime('%Y-%m-%d')
                _uw_at_defer = (_prm.m_underwater_throttle(
                    _account_state_for_sizing(equity), _risk_config())
                    if PROP_UW_THROTTLE else 1.0)
                defer_action(sid, inst, kind, sig, st['signal'], units,
                             stop_mult, atr, st, _now, _day, uw_mult=_uw_at_defer)
                # State is left EXACTLY as it was, for the same reason the
                # min-lot skip above leaves it: advancing the signal here would
                # mark the sleeve as acted-on and the intent would never be
                # re-evaluated, while dropping pos_id would strand a position
                # sweep_orphans can never see (it iterates STATE, not the book).
                state[sid] = st
                action.append(f"DEFERRED {kind} — {inst} session shut; "
                              f"queued for its next open")
                print(f"  {sid:42} {inst:9} sig {st['signal']:+d}->{sig:+d}  "
                      f"{'; '.join(action)}")
                continue

            close_ack = None
            if st['pos_id']:
                action.append(f"CLOSE {st['pos_id']} {st['units']:g}u")
                if live:
                    stop_ref = st.get('stop_ref')
                    if stop_ref and ad.cancel_stop(stop_ref, st['side']) is None:
                        action.append("⚠️ STOP CANCEL UNCONFIRMED — keeping broker state")
                        state[sid] = st
                        print(f"  {sid:42} {inst:9} sig {st['signal']:+d}->{sig:+d}  {'; '.join(action)}")
                        continue
                    close_ack = ad.close_position(st['pos_id'], st['units'], st['side'])
                    if close_ack is None or close_ack.get('ord_status') in ('8', '4', 'C'):
                        action.append("⚠️ CLOSE FAILED — keeping broker state")
                        state[sid] = st
                        print(f"  {sid:42} {inst:9} sig {st['signal']:+d}->{sig:+d}  {'; '.join(action)}")
                        continue
            new = FLAT(sig)
            if sig != 0:
                implied = units * stop_mult * atr * q2usd(inst) / max(equity, 1e-9)
                if units <= 0:
                    action.append("SKIP OPEN — zero sized units (ws=0 or non-positive risk)")
                    new = keep_carry(FLAT(st['signal']), st)
                elif implied > MAXRISK:                  # broker min-lot > risk cap -> refuse
                    action.append(f"SKIP OPEN — min-lot {units:g}u = {implied*100:.1f}% risk > {MAXRISK*100:.0f}% cap (retried next pass)")
                    # Any close above has already happened, so pos_id must clear —
                    # but the SIGNAL must not advance, or this open is never retried.
                    # keep_carry for the same reason: this open did not happen, so a
                    # roll-flat carry still describes the model's live trade and must
                    # survive to the pass that does fill.
                    new = keep_carry(FLAT(st['signal']), st)
                else:
                    # stop from the LIVE entry price, not yesterday's daily close — a stale close
                    # can put the stop on the wrong side of current market -> broker rejects it.
                    pad = adapters['price'].get(inst) if adapters else None
                    entry_ref = (pad.get_current_price() if pad else None) or close
                    stop_px = entry_ref - sig * stop_mult * atr
                    # ROLL-FLAT REOPEN: resume the SAME trade, do not start a new one.
                    # The carry is honoured only when the direction is unchanged (a
                    # genuine flip IS a new trade) and only for one broker day, so a
                    # carry stranded by a sleeve that errored out cannot be applied
                    # to something else later.
                    verdict, cs, cu = roll_flat_resume(st, sig, entry_ref, s,
                                                      atr, equity, kelly, corr_scale)
                    if verdict == 'stopped':
                        action.append(f"ROLL-FLAT STOP-OUT — price {entry_ref:g} "
                                      f"passed the carried stop {cs:g} while flat; "
                                      f"not reopening")
                        state[sid] = FLAT(sig)
                        print(f"  {sid:42} {inst:9} sig {st['signal']:+d}->{sig:+d}  {'; '.join(action)}")
                        continue
                    fresh_stop = stop_px          # ATR stop, correct side by construction
                    if verdict == 'resume':
                        stop_px, units = cs, cu
                        implied = (units * abs(entry_ref - stop_px) * q2usd(inst)
                                   / max(equity, 1e-9))
                        if units <= 0 or implied > MAXRISK + 1e-9:
                            action.append(f"SKIP RESUME — carried stop {cs:g} exceeds "
                                          f"{MAXRISK*100:.0f}% cap at min lot (retried next pass)")
                            state[sid] = keep_carry(FLAT(st['signal']), st)
                            print(f"  {sid:42} {inst:9} sig {st['signal']:+d}->{sig:+d}  {'; '.join(action)}")
                            continue
                        action.append(f"roll-flat resume (carried stop {cs:g}, {cu:g}u)")
                    cur_or = 0.0
                    if PROP_MAX_OPEN_RISK > 0:
                        import prop_risk_model as _prm
                        _inst_map = {sl['sid']: sl['inst'] for sl in sleeves}
                        cur_or = _current_open_risk_fraction(
                            state, equity, adapters, _inst_map, exclude_sid=sid)
                        if not _prm.admit_open(implied, _account_state_for_sizing(equity),
                                               _risk_config(), open_risk_fraction=cur_or):
                            action.append(
                                f"SKIP OPEN — open risk {cur_or*100:.2f}% + {implied*100:.2f}% "
                                f"> {PROP_MAX_OPEN_RISK*100:.2f}% cap (retried next pass)"
                            )
                            state[sid] = keep_carry(FLAT(st['signal']), st)
                            print(f"  {sid:42} {inst:9} sig {st['signal']:+d}->{sig:+d}  {'; '.join(action)}")
                            continue
                    action.append(f"OPEN {'BUY' if sig>0 else 'SELL'} {units:g}u ({implied*100:.2f}% risk) @~{entry_ref:g} stop@{stop_px:g} k={kelly} corr={corr_scale:.1f} decay={s.get('decay_kelly_scale', 1.0):.1f}")
                    if live:
                        pid = ad.execute_order(sig*units, f'fix_{sid}',
                                              stop_loss=_entry_stop(stop_px))
                        if pid is None and verdict != 'resume':
                            # The reject may have taught us the broker's REAL min volume. Resize,
                            # then RE-CHECK both MAXRISK and PROP_MAX_OPEN_RISK before retrying.
                            units2, _ = size_units(s, atr, equity, kelly, corr_scale=corr_scale)
                            if units2 != units and units2 > 0:
                                implied2 = units2 * stop_mult * atr * q2usd(inst) / max(equity, 1e-9)
                                _or_ok = True
                                if PROP_MAX_OPEN_RISK > 0:
                                    import prop_risk_model as _prm
                                    _or_ok = _prm.admit_open(
                                        implied2, _account_state_for_sizing(equity),
                                        _risk_config(), open_risk_fraction=cur_or)
                                if implied2 > MAXRISK:
                                    action.append(f"SKIP OPEN — learned min {units2:g}u = "
                                                  f"{implied2*100:.1f}% risk > {MAXRISK*100:.0f}% cap")
                                elif not _or_ok:
                                    action.append(f"SKIP OPEN — learned min {units2:g}u exceeds "
                                                  f"{PROP_MAX_OPEN_RISK*100:.2f}% open-risk cap")
                                else:
                                    action.append(f"retry @ learned min {units2:g}u ({implied2*100:.2f}% risk)")
                                    pid = ad.execute_order(sig*units2, f'fix_{sid}',
                                                          stop_loss=_entry_stop(stop_px))
                                    if pid is not None:
                                        units = units2
                                        implied = implied2
                        if pid is None:
                            action.append("⚠️ ENTRY FAILED — no fill / no position (retried next pass)")
                            # Do NOT advance the recorded signal. Writing FLAT(sig)
                            # here marked the sleeve as already-acted-on, so the next
                            # pass compared sig to itself, found no change, and sat
                            # flat — for a daily sleeve that is weeks, until the
                            # signal happens to flip. Observed 2026-07-28: nas100usd
                            # i9's entry was rejected because the pass ran inside the
                            # index close, and the sleeve was then stuck flat with a
                            # live signal it could never act on.
                            # Any close above has already happened, so pos_id clears;
                            # the signal AND any roll-flat carry are preserved. The
                            # carry half was missing until 2026-08-26 and is the
                            # weekend hole: roll-flat closes Friday night, the
                            # Saturday pass is rejected into a shut market, and the
                            # Monday fill then re-anchored the stop.
                            new = keep_carry(FLAT(st['signal']), st)
                        else:
                            # THE GATE ABOVE RAN ON A PRICE THAT IS NOT THE FILL.
                            # roll_flat_resume tests the pre-trade reference, and on a fast
                            # move the market crosses the carried stop in the seconds before
                            # the order lands. Live 2026-08-25 on nas100usd_..._164540_i1:
                            # the gate saw 28969 against a carried stop of 28954.46 and said
                            # 'resume'; the fill came in at 28953.35, putting that stop on the
                            # WRONG SIDE of a long. The broker refused it and the position ran
                            # bare. Re-test against what the broker says it filled at — the
                            # only price that decides whether the model is still in the trade.
                            if verdict == 'resume':
                                fill, reader = None, getattr(ad, 'position_entry', None)
                                if reader is not None:
                                    try:
                                        fill = reader(pid)
                                    except Exception as exc:
                                        action.append(f"fill price unreadable ({exc!r})")
                                if fill and roll_flat_resume(st, sig, fill)[0] == 'stopped':
                                    action.append(f"⚠️ POST-FILL ROLL-FLAT STOP-OUT — filled "
                                                  f"{fill:g} through the carried stop {cs:g}")
                                    ack = ad.close_position(pid, units, sig)
                                    if ack is not None and ack.get('ord_status') not in ('8', '4', 'C'):
                                        # The validated stream exited at the stop, so live
                                        # holds nothing. FLAT(sig) preserves the signal, the
                                        # same shape a fired stop has everywhere else here.
                                        state[sid] = FLAT(sig)
                                        print(f"  {sid:42} {inst:9} sig {st['signal']:+d}->{sig:+d}  {'; '.join(action)}")
                                        continue
                                    # Close refused. Do NOT leave it behind a stop the broker
                                    # will reject — hold on the fresh ATR stop, which cannot be
                                    # wrong-side, and let the next pass resolve the position.
                                    action.append("close refused — holding on the fresh ATR stop")
                                    stop_px = fresh_stop
                            # track the position BEFORE placing the stop: if place_stop throws
                            # or is rejected, reconcile + software-stop still cover it (no orphan).
                            new = {'signal': sig, 'pos_id': pid, 'units': units, 'side': sig,
                                   'stop': stop_px, 'stop_ref': None, 'inst': inst,
                                   'entry': entry_ref, 'risk_usd': implied * equity}
                            state[sid] = new
                            ref = ad.place_stop(pid, units, sig, stop_px)   # BROKER-side protective stop
                            if not _stop_ok(ref):
                                # Retry HERE rather than leaving it to a later pass. The hourly
                                # backstop that used to catch a failed attach does not run under
                                # RUNNER_MODE=cron, so an unprotected position would otherwise
                                # sit that way until the next daily pass.
                                ref = ad.place_stop(pid, units, sig, stop_px)
                            if _stop_ok(ref):
                                new['stop_ref'] = ref
                                action.append("stop@broker OK")
                            else:
                                # IF WE CANNOT PROTECT IT, WE DO NOT HOLD IT.
                                # "software-stop only" sounds like a fallback and is not one
                                # under RUNNER_MODE=cron: run_once fires only on the external
                                # trigger, so the software stop and the attach-retry backstop
                                # both next run a WHOLE DAY later. That is how
                                # nas100usd_..._164540_i1 sat unstopped through a 73-point
                                # excursion past its own stop on 2026-08-24. Closing costs a
                                # round trip; holding costs an uncapped overnight tail on a
                                # prop account with a hard floor.
                                why = ref.get('reject') if isinstance(ref, dict) else ref
                                ack = ad.close_position(pid, units, sig)
                                if ack is not None and ack.get('ord_status') not in ('8', '4', 'C'):
                                    # FLAT(sig), not FLAT(0): a cleared signal re-opens on the
                                    # very next pass and churns a round trip a day against a
                                    # persistent reject. Signal preserved means it sits out
                                    # until the strategy genuinely says something new.
                                    new = FLAT(sig)
                                    action.append(f"⚠️ BROKER STOP FAILED ({why}) — position "
                                                  f"CLOSED rather than held unprotected")
                                else:
                                    # Leave stop_ref None, NOT the reject payload: a dict carrying
                                    # neither 'order_id' nor 'ref' makes cancel_stop return None and
                                    # the runner then refuses to ever close the position. None also
                                    # re-arms the attach-retry path above.
                                    new['stop_ref'] = None
                                    action.append(f"⚠️ BROKER STOP FAILED ({why}) and CLOSE "
                                                  f"REFUSED — software-stop only, POSITION IS BARE")
                    else:
                        new = {'signal': sig, 'pos_id': 'DRY', 'units': units, 'side': sig,
                               'stop': stop_px, 'stop_ref': None, 'inst': inst,
                               'entry': entry_ref, 'risk_usd': implied * equity}
            state[sid] = new
            if DEFER_SHUT_MARKET:
                _dq = _read_deferred()
                if sid in _dq:
                    _write_deferred(clear_deferred(sid, _dq))
            print(f"  {sid:42} {inst:9} sig {st['signal']:+d}->{sig:+d}  {'; '.join(action)}")
        except Exception as e:
            print(f"  {sid:42} {inst:9} ERROR — sleeve skipped this pass: {e}")
            continue
    if live:
        _atomic_write_json(STATE_FILE, state, indent=2)

def _probe_securities(sess, symbols):
    """FIX_PROBE=1: dump every field cTrader returns in SecurityList so we can read the real
    min-volume/step/contract-size per symbol. cTrader only supports SecurityListRequestType=SYMBOL(0),
    so query the no-symbol form (some servers return all) then each mapped symbol id. Read-only."""
    def dump(tag, msgs):
        print(f"[PROBE] {tag}: {len(msgs)} message(s)")
        for mi, pairs in enumerate(msgs):
            print(f"[PROBE]   {tag} msg#{mi} ({len(pairs)} tags): " + " ".join(f"{k}={v}" for k, v in pairs))
    dump("ALL", sess.security_list())                          # no-symbol: maybe returns everything
    for sym in sorted(set(symbols), key=lambda x: int(x) if x.isdigit() else 0):
        msgs = sess.security_list(symbol=sym)
        if msgs:
            dump(f"sym={sym}", msgs)

def maybe_reconcile(adapters):
    """Snap the FIX self-tracked equity to the broker's REAL balance to clear
    swap/commission/rounding drift.

    LEGACY, FIX ONLY. FIX has no NAV, so the balance had to come from a value
    hand-updated from the dashboard (env FIX_BROKER_BALANCE or
    fix_broker_balance.txt). Under VENUE=ctrader — production since 2026-07-27 —
    Open API reports the broker's own equity, so there is nothing to reconcile and
    the variable is no longer used.

    The venue check is FIRST on purpose. It used to sit behind `if not bal`, so
    every production pass printed 'SKIPPED — set FIX_BROKER_BALANCE ... so equity
    can't drift from the real balance' — a warning that reads like the prop DD
    limits are unguarded, for a mechanism that is obsolete on this venue and would
    have been ignored even if the value were set. Fixed 2026-08-09.
    """
    if VENUE == 'ctrader':
        print("  [reconcile] not needed — Open API equity is the broker's own balance")
        return
    bal = os.getenv('FIX_BROKER_BALANCE')
    path = os.path.join(os.path.dirname(__file__), 'fix_broker_balance.txt')
    if bal is None and os.path.exists(path):
        bal = open(path).read().strip()
    if not bal:
        print("  [reconcile] SKIPPED — set FIX_BROKER_BALANCE (or fix_broker_balance.txt) "
              "from the cTrader dashboard so equity can't drift from the real balance")
        return
    try:
        b = float(bal)
        next(iter(adapters['fix'].values())).fix.reconcile(b)
        print(f"  [reconcile] equity snapped to broker balance {b:.2f}")
    except Exception as e:
        print(f"  [reconcile] failed: {e}")

def print_preflight(sleeves, equity, state=None):
    """Returns a process exit code: non-zero when the deployed book would strand
    exposure, so a bad deploy fails loudly instead of orphaning it silently."""
    rc = 0
    orphans = find_orphans(sleeves, state or {})
    if orphans:
        rc = 1
        print(f"❌ {len(orphans)} ORPHANED position(s) — sleeve retired/dropped but "
              f"cTrader still holds it. Nothing in the trading loop will manage or "
              f"stop these; close them before deploying this book:")
        for sid, st in orphans:
            print(f"   {sid:42} {P._infer_instrument(sid):9} pos {st['pos_id']} "
                  f"units={st.get('units', 0):g} side={st.get('side', 0):+d}")
        print()
    print(f"FIX preflight @ equity={equity:.2f}  sleeves={len(sleeves)}  RISK={RISK*100:.2f}%"
          f" x BOOK_SCALE {BOOK_SCALE:g} = EFFECTIVE {EFF_RISK*100:.3f}%  MAXRISK={MAXRISK*100:.2f}%")
    print("-" * 118)
    print(f"{'strategy':42} {'inst':9} {'wtx':>5} {'decay':>5} {'minlot':>10} {'minrisk':>8} {'tradable':>9} reason")
    print("-" * 118)
    for s in sleeves:
        try:
            sig, close, atr, kelly = latest(s)
            min_units, spec, min_implied = min_lot_implied_risk(s, atr, equity)
            tradable = 'YES' if min_implied <= MAXRISK else 'NO'
            reason = '' if tradable == 'YES' else f'min-lot risk {min_implied*100:.2f}% > cap {MAXRISK*100:.2f}%'
            print(f"{s['sid'][:42]:42} {s['inst']:9} {s['ws']:5.2f} {s.get('decay_kelly_scale',1.0):5.1f} {min_units:10g} {min_implied*100:7.2f}% {tradable:>9} {reason}")
        except Exception as e:
            print(f"{s['sid'][:42]:42} {s['inst']:9} {'-':>5} {'-':>5} {'-':>10} {'-':>8} {'ERR':>9} {e}")
    return rc

def _seconds_until(hhmm):
    """Seconds until the next HH:MM UTC (today if still ahead, else tomorrow)."""
    h, m = map(int, hhmm.split(':'))
    now = datetime.utcnow()
    tgt = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if tgt <= now:
        tgt += timedelta(days=1)
    return (tgt - now).total_seconds()

def dump_venue_symbols(cl):
    """Log EVERY symbol id/name the venue carries, once per boot.

    WHY (2026-11-25). `ctrader_symbols.json` only records the instruments we already
    mapped plus a hand-resolved `unmapped_but_available` list, and its `unroutable`
    verdict is computed by guessing the venue's name for an OANDA instrument
    (`UK100_GBP` -> `UK100GBP`, plus a short ALIASES table). That guess was wrong for
    three instruments before (NZD_USD, LTC_USD, BCO_USD) and there is no way from the
    repo to tell "the broker does not carry UK100" apart from "we guessed the wrong
    name for UK100". The venue's own list is the only authority, so print it: a
    candidate we called untradeable can then be confirmed or refuted from the pod log
    instead of re-argued from the mapping tables.

    Never raises: a diagnostic must not be able to block a trading pass.
    """
    try:
        names = sorted(set(cl.get_symbols().values()))
        print(f"VENUE=ctrader — venue carries {len(names)} symbols: {','.join(names)}",
              flush=True)
        return names
    except Exception as e:                      # noqa: BLE001 - diagnostic only
        print(f"VENUE=ctrader — venue symbol dump FAILED ({type(e).__name__}: {e})",
              flush=True)
        return []


def dump_venue_cost_card(cl, syms, out_path=None, active_insts=None):
    """Capture swap, commission, tradingMode & schedule fields for all mapped
    symbols on boot.

    Reuses the already-authenticated cTrader client (`cl`) with a single
    batch `ProtoOASymbolByIdReq` and writes atomically to `ctrader_cost_card.json`
    so `ctrader_costs` / `book_simulator` / `risk_model_sim` automatically price
    new instruments (e.g. LTC_USD, CN50_USD) without manual dict edits or a
    second broker session. Also flags any symbol whose venue `tradingMode` is not
    ENABLED or disallows short selling. Never raises.
    """
    try:
        from ctrader_open_api.messages.OpenApiMessages_pb2 import ProtoOASymbolByIdReq
        import ctrader_costs as _cc

        cat = (syms or {}).get('instruments') or {}
        by_id = {int(v['symbol_id']): inst for inst, v in cat.items()
                 if isinstance(v, dict) and v.get('symbol_id') is not None}
        if not by_id:
            return {}
        req = ProtoOASymbolByIdReq()
        req.ctidTraderAccountId = cl.account_id
        req.symbolId.extend(sorted(by_id))
        res = cl.send(req, timeout=15)
        parsed = {}
        for sym in getattr(res, 'symbol', []):
            inst = by_id.get(int(sym.symbolId))
            if not inst:
                continue
            parsed[inst] = _cc.parse_symbol_cost_payload(sym, cat.get(inst))
        dest = _cc.default_cost_card_write_path() if out_path is None else os.fspath(out_path)
        dest = str(dest)
        os.makedirs(os.path.dirname(dest) or '.', exist_ok=True)
        doc = _cc.build_cost_card_document(parsed, account_id=getattr(cl, 'account_id', None))
        tmp = dest + '.tmp'
        with open(tmp, 'w') as fh:
            json.dump(doc, fh, indent=2, sort_keys=True)
        os.replace(tmp, dest)
        _cc.clear_cost_card_cache()
        print(f"VENUE=ctrader — wrote cost card for {len(parsed)} symbols -> {dest}",
              flush=True)
        active = set(active_insts or ())
        for inst in sorted(parsed):
            row = parsed[inst]
            tm = row.get('trading_mode')
            ess = row.get('enable_short_selling')
            if (tm is not None and tm != 0) or ess is False:
                tag = ' [LIVE BOOK]' if inst in active else ''
                sched = row.get('schedule') or []
                tz = row.get('schedule_timezone') or '?'
                print(
                    f"VENUE=ctrader — ⚠️  {inst}{tag} (symbol {row.get('symbol_id')}) "
                    f"trading_mode={row.get('trading_mode_name')} ({tm}) "
                    f"enable_short_selling={ess} schedule={len(sched)} intervals ({tz})",
                    flush=True,
                )
        return parsed
    except Exception as e:                      # noqa: BLE001 - diagnostic only
        print(f"VENUE=ctrader — cost card dump FAILED ({type(e).__name__}: {e})",
              flush=True)
        return {}


def _ctrader_nav(cl, tries=3, delay=2.0, sleep=time.sleep):
    """Live cTrader equity (balance + net unrealized P&L).

    Retries transient read timeouts (and calls `cl.start()` so a transport
    discarded after REQUEST_REBUILD_AFTER consecutive timeouts rebuilds) rather
    than letting one 10s blip abort the daily pass after `trade_now` was
    already consumed. Falls back to balance if only the unrealized PnL query
    fails transiently.
    """
    bal = None
    last_exc = None
    for attempt in range(max(1, int(tries))):
        try:
            if hasattr(cl, 'start'):
                cl.start()
            bal = float(cl.get_trader()['balance'])
            break
        except Exception as exc:
            last_exc = exc
            if attempt + 1 < tries:
                wait = delay * (attempt + 1)
                print(f"  [equity] get_trader failed (attempt {attempt + 1}/{tries}): "
                      f"{exc} — retrying in {wait:.1f}s", file=sys.stderr, flush=True)
                sleep(wait)
    if bal is None:
        raise last_exc
    try:
        pnl = cl.get_unrealized_pnl()
        return bal + sum(v['net'] for v in pnl.values())
    except Exception as exc:
        print(f"  [equity] unrealized PnL unavailable, falling back to balance: {exc}",
              file=sys.stderr)
        return bal


def build_live_adapters(sleeves):
    """Authenticate to the broker and return the adapter dict. May raise."""
    insts = {s['inst'] for s in sleeves}
    price = {i: OandaAdapter(i) for i in insts}                   # OANDA live price for stop checks
    # VENUE=ctrader routes execution over the Open API. It is also the DEFAULT: the
    # legacy FIX path is reachable only by setting VENUE=fix explicitly (rollback is a
    # flag, not an absent env var — see the constant's comment near the top).
    # Open API wins on two structural counts — the stop is attached to the position
    # (never a standalone order that can outlive it) and a close is by positionId
    # (a stale one is rejected, not executed as a fresh OPEN, as FIX does).
    if VENUE == 'ctrader':
        import json as _json
        from ctrader_exec import adapter_for as _ct_adapter_for
        from ctrader_client import get_client as _ct_get_client
        _syms = _json.load(open(os.path.join(os.path.dirname(__file__),
                                             'ctrader_symbols.json')))
        fix = {i: _ct_adapter_for(i, _syms) for i in insts}       # share one CTraderClient
        # cTrader reports a REAL balance; FIX had no NAV, so equity was self-tracked
        # from a manual start figure plus fills and drifted until reconciled by hand.
        _cl = _ct_get_client()
        print(f"VENUE=ctrader — execution over Open API, stops attached to positions",
              flush=True)
        dump_venue_symbols(_cl)
        dump_venue_cost_card(_cl, _syms, active_insts=insts)
        return {'fix': fix, 'price': price,
                'equity': lambda: _ctrader_nav(_cl)}
    os.environ['BROKER'] = 'fix'
    fix = {i: FixAdapter(i) for i in insts}                       # share one _FixSession
    if os.getenv('FIX_PROBE'):                 # read-only: dump cTrader's per-symbol specs
        _probe_securities(next(iter(fix.values())).fix, [ad.symbol for ad in fix.values()])
    return {'fix': fix, 'price': price, 'equity': next(iter(fix.values())).fix.equity}


def build_live_adapters_retrying(sleeves, build=None, sleep=time.sleep, max_attempts=None):
    """build_live_adapters, but a failed handshake costs a minute, not the runner.

    WHY (2026-11-08). A single cTrader auth request timing out (20s, per-request)
    raised straight out of main() during startup. The container exited, Zeabur
    counted 5 crashes and auto-SUSPENDED the service — and suspending DELETES the
    k8s Deployment. The book then sat dead for 22h: no entries, no stop checks, no
    guard samples, an unconsumed trigger and a volume whose token, state and DB were
    all perfectly healthy. Nothing about that failure was permanent, and the pod was
    not allowed to survive long enough to find out.

    This loop cannot paper over a REAL outage: it only keeps the process (and the
    pod) alive, and an adapter dict that ever fails to build leaves the trigger
    unconsumed and the guard unsampled — both of which prop_health reports as FAIL.

    A LONG OUTAGE ALSO WEDGES THE CLIENT (2026-12-13). After ~2h of failed handshakes
    the resident process kept timing out while a fresh process inside the same
    container authenticated in 2.9s — the reactor/transport does not come back on its
    own. Callers therefore pass max_attempts=BOOT_MAX_FAILURES: raise, and let
    `restart: unless-stopped` supply a new process with a new reactor and TCP stack.
    """
    attempt = 0
    while True:
        attempt += 1
        try:
            return (build or build_live_adapters)(sleeves)
        except Exception as exc:                       # never SystemExit/KeyboardInterrupt
            traceback.print_exc()
            print(f"[boot] broker adapters failed on attempt {attempt}: {exc!r} — "
                  f"retrying in {BOOT_RETRY_SECS}s"
                  + (f" (container restart at {max_attempts} attempts)"
                     if max_attempts else
                     ". The pod STAYS UP on purpose: a crash loop makes Zeabur "
                     "suspend and DELETE the deployment."),
                  flush=True)
            if max_attempts and attempt >= max_attempts:
                print(f"[boot] giving up after {attempt} attempts — exiting so the "
                      f"container restart hands us a fresh cTrader client and TCP "
                      f"stack (FIX_BOOT_MAX_FAILURES=0 disables this)", flush=True)
                raise
            sleep(BOOT_RETRY_SECS + random.uniform(0, BOOT_RETRY_JITTER_SECS))

def main():
    init_db()
    ap = argparse.ArgumentParser()
    ap.add_argument('--live', action='store_true', help='place REAL orders (default: dry-run)')
    ap.add_argument('--once', action='store_true', help='one pass then exit')
    ap.add_argument('--timeframes', default=None,
                    help='comma-separated timeframes to evaluate with --once (e.g. H4,H1)')
    ap.add_argument('--preflight', action='store_true', help='print per-sleeve min-lot feasibility report and exit')
    ap.add_argument('--interval', type=int, default=3600, help='poll seconds (used only when --at unset)')
    # ponytail: OANDA daily bar closes 21:00 UTC (US summer) / 22:00 UTC (US winter) — set to
    # a few min after so the new bar is fetchable. DST shifts it, so it's a knob not a constant.
    ap.add_argument('--at', default=os.getenv('FIX_RUN_AT'),
                    help='HH:MM UTC to run once/day (e.g. 21:05). Overrides --interval. Env: FIX_RUN_AT')
    a = ap.parse_args()
    try:
        signal.signal(signal.SIGHUP, _request_reload)
    except (AttributeError, ValueError):
        pass
    sleeves, skipped = load_sleeves()
    print(f"loaded {len(sleeves)} cTrader-tradeable sleeves; skipped {len(skipped)}: "
          + ", ".join(f'{s}({r})' for s,r in skipped))
    state = json.load(open(STATE_FILE)) if os.path.exists(STATE_FILE) else {}
    print(f"RISK/trade={RISK*100:.2f}% x BOOK_SCALE {BOOK_SCALE:g} = EFFECTIVE {EFF_RISK*100:.3f}%  "
          f"MAXRISK={MAXRISK*100:.0f}%  (set BASE_RISK / BOOK_SCALE in .env to change)")
    if a.preflight:
        sys.exit(print_preflight(sleeves, FIX_START_EQUITY, state))
    adapters = None
    if a.live:
        adapters = build_live_adapters_retrying(
            sleeves, max_attempts=BOOT_MAX_FAILURES or None)
    # An explicit one-shot is always a FULL pass, whatever RUNNER_MODE says — it is a
    # deliberate human or cron ask, and it is how a deploy gets verified.
    if a.once:
        if a.live:
            maybe_reconcile(adapters)
        tfs = ([t.strip().upper() for t in a.timeframes.split(',') if t.strip()]
               if a.timeframes else None)
        run_once(sleeves, state, a.live, adapters, trade=True, timeframes=tfs)
        return

    # RUNNER_MODE=cron removes BOTH ways this process could start a pass by itself: the
    # boot pass (`first`) and the daily `--at` branch below. Unset keeps the old behaviour
    # exactly, so rollback is unsetting the env var, never a code revert.
    if RUNNER_MODE == 'cron':
        _run_triggered(sleeves, state, a.live, adapters)
        return

    STOP_POLL = min(a.interval, 3600)                 # hourly stop-backstop cadence when --at set
    last_recon = None
    first = True
    while True:
        if _RELOAD:
            sleeves = _apply_reload(sleeves, adapters)
        today = datetime.utcnow().date()
        if a.live and today != last_recon:            # once per day, before trading
            maybe_reconcile(adapters); last_recon = today
        if not a.at:                                  # no schedule -> old behavior: trade every poll
            run_once(sleeves, state, a.live, adapters, trade=True)
            if a.once: break
            _sleep_interruptible(a.interval); continue
        secs = _seconds_until(a.at)
        if first or secs <= STOP_POLL:                # startup, or the daily close is within reach
            if not first:
                print(f"  {secs/3600:.2f}h to daily close {a.at} UTC — sleeping")
                _sleep_interruptible(secs)
            run_once(sleeves, state, a.live, adapters, trade=True)   # FULL: entries/exits
            first = False
            if a.once: break
        else:                                         # between evals: stop backstop only
            run_once(sleeves, state, a.live, adapters, trade=False)
            if a.once: break
            print(f"  stop-check only; trade at {a.at} UTC (~{secs/3600:.1f}h) — recheck {STOP_POLL/3600:.1f}h")
            _sleep_interruptible(STOP_POLL)

if __name__ == '__main__':
    main()
