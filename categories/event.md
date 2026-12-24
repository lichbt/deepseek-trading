<!-- event.md — single source for the event generation category. Loaded by auto_research._category_constraint('event'). One of the ten DEALT buckets: 3 of 31 slots per batch (wild takes the remainder; it was a forced i%10==5 slot until 2026-09-16). Daily-pinned. Must literally contain 'days_to_event'/'event_window' so the schedule's is_event daily-pin fires.  MEASURED 2026-09-29: all 16 event slots that died with ZERO entries were a <=5-bar window (`days_to_event<=2`, or `event_window==1 AND days_since_event<=1`) ANDed with a 10-bar extreme, a prior-close break or an ATR band. The clause stays SHORT because this constraint rides the heaviest prompt chunk.-->
# Economic-event (news) category

## CONSTRAINT

EVENT-TIMING: build a TWO-SIDED edge timed by the US economic-release calendar using the injected columns days_to_event, days_since_event, event_window (TIMING ONLY — there is NO surprise/actual value). The thesis MUST reference at least one of days_to_event / days_since_event / event_window by name; this visit's GATE SITE pin decides whether the event timing sits in ENTRY or FILTER — follow the pin, and do not put the timing in both places. If the pin puts timing in filter_condition (filter-when), entry_condition MUST be a frequent price/vol trigger that fires inside that window (`close > prior close`, `close > SMA(3)`, or a move >= 0.5 ATR); if the pin puts timing in entry_condition, filter_condition MUST add a SEPARATE price/volatility regime state. A second event column in the other condition is usually redundant (event_window==1 implies days_to_event<=5) and is REJECTED as a redundant gate. You MAY repeat an event column as ONE conjunct provided a real gate sits beside it (`event_window==1 AND realized_vol > median`). A thesis that does NOT reference an event column is OFF-SPEC and will be DISCARDED — do NOT fall back to a price-only strategy. Design every window for DAILY bars (these columns are day-resolution). Do NOT AND the event gate with a weekday (`dow`) condition — the stamp mapping is not the intuitive one (6=Mon … 3=Fri, and 4/5 are empty) and pairing the two is what starves entries: 19 of the 24 event zero-signal deaths on 2026-09-28 carried a `dow`. SIGNAL STARVATION: the window is ALREADY the rare part — never AND it with a 10-bar extreme, a prior-close break or an ATR band; use ONE trigger that fires on most bars inside the window (`close > prior close`, `close > SMA(3)`, or a move >= 0.5 ATR), and keep the volatility state in the filter when the pin puts timing in the entry. HARD LIMITS: deterministic vectorized code, at most 4 tunable parameters, at most 200 grid combinations. The validator owns the ATR stop through `compute_returns_with_stop` — do NOT add `atr_stop_mult`, `stop_atr`, or ungridded `max_bars` params.

## GUIDANCE

## Economic-event data — available for release-timing theses

An **event archetype** injects the TIMING of high-impact scheduled US releases —
CPI, Employment Situation (NFP), GDP, PPI, PCE — from the FRED release calendar.
A release schedule is published in ADVANCE, so "days until the next release" is
known at bar time — these columns are look-ahead-safe.

Columns added (every instrument, daily):

- `days_to_event` — calendar days until the NEXT high-impact release (capped 60)
- `days_since_event` — calendar days since the LAST one (capped 60)
- `event_window` — 1 on the release day AND the bar after (the reaction window)

Reference any of these in `entry_condition` / `filter_condition` and the code
generator sets `archetype: "news"` so they're present. Two classic, opposite
mechanisms:
- **Pre-event compression** — vol/positioning contracts as `days_to_event` → 0
  (e.g. fade short-horizon moves when `days_to_event <= 2`).
- **Post-event reaction** — the print lands and the market over/under-reacts;
  trade the drift or fade when `event_window == 1` or `days_since_event <= 1`.

There is NO surprise/actual-value column (the free calendar gives timing only) —
design around TIMING, not the released number. Direction/regime rules still apply.
The visit's GATE SITE pin decides where the timing lives:
- `filter-when`: event window in `filter_condition` (WHEN), frequent price/vol
  trigger in `entry_condition` (WHAT).
- `entry-gated`: event window inside `entry_condition` beside the price trigger;
  `filter_condition` is a separate price/volatility state.
- `countdown-scaled`: distance to/since the event scales the price threshold
  rather than acting as a boolean gate.
Never put the event timing in both fields — the second copy is a redundant gate.

**⚠ Common failure (from live data): the event column ALONE fires too rarely →
zero signals → IS=0.** Releases are ~monthly, so `days_to_event<=2` on its own
gives only a handful of bars/year; layered with another filter it produces
*nothing* and the strategy fails at the IS gate. For `filter-when` pins, put the
event column in `filter_condition` (WHEN) and a PRICE/VOL trigger in
`entry_condition` (WHAT) that fires often inside that window — the two multiply
to enough trades. **Worked example (`filter-when`):** `filter` = `event_window==1`
(reaction window), `entry` = go LONG when `close > SMA(3)` / SHORT when `close < SMA(3)`,
exit when `close` crosses `SMA(3)` or after 2 bars. Event strategies are pinned to DAILY (the columns are day-resolution —
weekly makes them meaningless).
