<!-- calendar.md — single source for the calendar generation category. Loaded by auto_research._category_constraint('calendar'). One of the ten DEALT buckets: 3 of 31 slots per batch (max_iterations // 10 each, wild takes the remainder — run_forever.sh MAX_ITER decides the shape, not a modulus; it was a forced i%10==0 slot until 2026-09-16). Daily-pinned. The calendar window is the ENTRY trigger; the filter must add an independent price/vol condition. The mechanism is PINNED per visit by _calendar_mode_for and gated on instrument class. -->
# Calendar / seasonal category

## CONSTRAINT

CALENDAR/SEASONAL: design a TWO-SIDED edge from a dated institutional flow with a NAMED origin (month-end index/pension rebalancing, turn-of-month retirement inflows, options-expiry positioning, futures roll, or multi-month seasonality). Build it from the calendar columns (dow, cal_month, tdom, tdom_left, turn_of_month) — NOT df.index. Name the flow and a falsifiable window; do NOT fish for the best weekday. The calendar window is the ENTRY trigger. The filter_condition MUST add a SEPARATE price/volatility regime condition (e.g. realized vol vs its median, ATR-vs-median, trend strength) — restating the entry's calendar window as the filter is a redundant gate and is REJECTED. You MAY repeat the window as ONE conjunct provided a real gate sits beside it (`turn_of_month==1 AND realized_vol > median`). Aim for balanced long/short occurrence (the validator hard-rejects calendar strategies whose minor side is <20% of active bars). If you use a weekday, the mapping is the bar's OPEN stamp — `6`=Mon, `0`=Tue, `1`=Wed, `2`=Thu, `3`=Fri — and `4`/`5` are EMPTY on FX/index/metals (measured 2019 H1: `4` → 0-5 bars, `5` → 0), so a `dow==4` "Friday" condition fires zero times; prefer `tdom`/`turn_of_month` for dated flows.

## GUIDANCE

## Calendar / seasonal data — available for flow-timing theses

A **calendar archetype** injects explicit seasonal columns alongside the OHLC
bars, so a seasonal edge reads `df['dow']` etc. — NEVER `df.index.dayofweek`
(the signal frame is range-indexed at validation time; that crashes).

Columns added (every instrument, daily):

- `dow` — bar-OPEN stamp: **6=Mon, 0=Tue, 1=Wed, 2=Thu, 3=Fri**; `4`/`5` are empty (never use them).
- `cal_month` — calendar month 1–12 (monthly seasonality)
- `tdom` — trading day-of-month, 1-indexed
- `tdom_left` — trading days until month end (1 = the last trading day)
- `turn_of_month` — 1 inside the documented flow window (first 3 + last trading day)

Use it when the edge is a **dated institutional flow with a named origin** —
month-end index/pension rebalancing, turn-of-month retirement inflows,
options-expiry positioning, futures roll, or multi-month seasonality. The code generator
sets `archetype: "calendar"` so the columns are present.

Calendar edges admit genuinely *two-sided* design and are *regime-independent*
(a month-end flow happens in bull and bear alike), so they can diversify a book
that is otherwise directional beta. BUT they are trivially over-fittable (many
day/month buckets) — a thesis MUST name the institutional flow it captures and
define a falsifiable window; fishing for "the best weekday" with no named cause
is rejected, and a one-day bucket with <20 occurrences/year is too thin to trust.

**⚠ Common failure (from live data): plain day-of-week seasonals DON'T survive
holdout.** Calendar has the worst holdout durability of any family (a
"Thursday is directional" edge halves dev→holdout) — these are usually
data-mined artifacts. Only calendar edges tied to a STRONG, dated institutional
flow generalise: **turn-of-month / month-end rebalancing** (`turn_of_month`,
`tdom_left<=1`) beats "day X of week" every time. If you can't name the flow and
why it recurs, don't propose it. **Worked example:** entry LONG `turn_of_month==1`
(pension inflow window) / SHORT `tdom==1 & prev-month-return<0` (rebalancing sells
into the new month), gated by a vol-regime filter, exit when close crosses back
across its 5-bar SMA or after 3 bars.
