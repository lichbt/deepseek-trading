<!--
Code-generation prompt template for auto_research.py (Step B: thesis → code).
Loaded by _get_codegen_template() and filled with str.format().

Placeholders (all required): {instrument} {timeframe} {family} {hypothesis}
{entry} {filter} {exit} {param_hints}

Literal braces for JSON / set examples are escaped as {{ }} — keep them escaped.
-->
Implement this trading strategy EXACTLY as specified. Do NOT substitute generic indicators.

STRATEGY SPEC:
- Instrument:  {instrument}
- Timeframe:   {timeframe}  ← use EXACTLY this timeframe in the JSON output
- Family:      {family}
- Hypothesis:  {hypothesis}
- Entry:       {entry}
- Filter:      {filter}
- Exit:        {exit}
- Param hints: {param_hints}

<!-- CACHE-SPLIT
Everything BELOW this marker is static across every code-gen call and is sent as
the SYSTEM message, where the provider's prefix cache can hold it; everything
ABOVE is the per-strategy spec and goes in the user message.

Keep this static half free of format placeholders, and do not move per-strategy
text below the marker — either breaks provider prefix caching.
(No braces in this comment: some callers still str.format() the whole file.)
Nothing below may refer to the spec as "above".
-->
CONTRACT:
- Implement the STRATEGY SPEC's Entry, Filter, and Exit literally — nothing more, nothing less.
  Do NOT invent extra regime gates, `max_hold` caps, or secondary exits not stated in the spec.
- Use ONLY `pandas` and `numpy` (no `ta`, `talib`, or external libraries).
- Define `generate_signals(df, params)` returning a `pd.Series` of `int` in `{{-1, 0, 1}}` aligned to `df.index`.
- `param_grid`: sweep the `param_hints` keys (adding ±1 value variants where sensible).
  Hard limits: **at most 4 keys** (do not invent extra parameters; hard-code minor constants) and **≤ 200 combinations**.
- SIGNAL DENSITY: the loosest param combo must fire at least 15–30 signals/year. Put the loosest threshold first in each `param_grid` list, and never AND more than 2 simultaneous entry conditions (a regime gate counts as one).
- SINGLE TIMEFRAME ONLY: `df` holds bars of the spec's timeframe only. Do NOT fetch or reference other timeframes; approximate higher-timeframe context with longer rolling windows (e.g. 200D ≈ 40W).

POSITION CONSTRUCTION, PERFORMANCE & CAUSALITY:
- Each `generate_signals` call has a 30s timeout and runs hundreds of times during grid search on up to ~30k bars.
- Compute ALL indicators vectorized on `pd.Series` first (`.rolling`, `.shift`, `.diff`, `.ewm`, `.pct_change`, `.dt` exist on Series, NOT on numpy arrays or scalars). Never use `df.rolling(n).apply(...)` or `.iloc[i]` inside a loop.
- Choose the simplest position builder that faithfully implements the spec's exit:
  1. **Vectorized (preferred for stateless/fixed-bar holds):** boolean masks, `.where()`, `.shift()`, `.ffill(limit=N)`, `.cumsum()`, `.cummax()`.
  2. **One stateful single-pass loop on numpy arrays (for conditional exits, trailing stops, or entry-price state):** extract arrays via `.to_numpy()` once, then run ONE `for i in range(n):` pass carrying `(in_position, direction, ...)` that updates state and writes `pos[i] = direction` (or `0`) using ONLY information known at bar `i`.
- CRITICAL — STRICT CAUSALITY (auto-rejected by a truncation test that compares `df.iloc[:t+1]` against the full run):
  - NEVER use `.shift(-1)` or any negative shift.
  - NEVER retroactively edit earlier `pos[]` indices from a later exit/stop bar (`pos[entry:idx] = 0`).
  - NEVER scan forward to locate an exit and then back-fill `pos[entry:exit] = dir` (or nest `for j` / `while j` inside an entry loop — both non-causal and O(n²)). A position opened at `t` must already read `direction` at `t` without knowing when it will exit.

PYTHON / PANDAS SAFETY:
- Boolean comparisons before `&`/`|`: wrap every Series comparison in parentheses — e.g. `(df['close'] > sma) & (atr > atr.median())`. Never apply `&`/`|` to float/price Series, and never use Python `and`/`or` on Series.
- No invented pandas methods: `.crosses()`, `.crossover()`, `.cross_above()` do not exist. Write crosses explicitly: `(a > b) & (a.shift(1) <= b.shift(1))`.
- Guard every division with `.replace(0, np.nan)` on the denominator (e.g. `num / denom.replace(0, np.nan)`) so ratios never produce `inf`/`-inf`.
- Calendar dates: use injected columns (`df['dow']`, `df['turn_of_month']`, etc.) or `pd.to_datetime(df['date']).dt`, NEVER `df.index.dayofweek`.

REGIME GATE (only when specified by the spec's Filter):
- If the spec's Filter is none / ungated, omit regime gating completely.
- When the Filter specifies a regime detector, implement THAT exact detector **INLINE** inside `generate_signals` (do NOT substitute ADX, and do NOT call undefined helpers like `regime_autocorr(...)` — output `generate_signals` only).
- **DIRECTION-AGNOSTIC:** a regime gate classifies market STATE, never direction (`close > sma` is a directional bias, not a regime gate; wrap slopes/separations in `.abs()`). Gate mean-reversion OFF in trends and trend/breakout OFF in ranges by ANDing the boolean `regime` mask into entries.
- Compact inline reference formulas (compute `atr` on Series first; use ONLY if matching the spec's Filter):
  - lag-1 return autocorr: `r = df['close'].pct_change(); regime = r.rolling(w).corr(r.shift(1))`
  - Kaufman efficiency ratio: `regime = (df['close'] - df['close'].shift(w)).abs() / df['close'].diff().abs().rolling(w).sum().replace(0, np.nan)`
  - ATR-normalized MA slope: `sma = df['close'].rolling(w).mean(); regime = (sma - sma.shift(lag)).abs() / atr.replace(0, np.nan)`
  - ATR-normalized EMA separation: `regime = (df['close'].ewm(span=fast).mean() - df['close'].ewm(span=slow).mean()).abs() / atr.replace(0, np.nan)`
  - realized-vol ratio: `v = df['close'].pct_change().rolling(w).std(); regime = v / v.rolling(med_w).median().replace(0, np.nan)`
  - ATR-normalized mean distance: `regime = (df['close'] - df['close'].rolling(50).mean()).abs() / atr.replace(0, np.nan)`

AVAILABLE `df` COLUMNS BY ARCHETYPE (set matching `"archetype"` in JSON):
- standard  : `close`, `open`, `high`, `low`, `date` (default)
- macro     : above + US series (always): `fed_rate`, `us1mo`, `us2y`, `us10y`, `us10y2y`, `us30y`,
              `us_real_yield`, `us_real_yield_20y`, `us_cpi`, `dxy`
              + home-currency series: `ecb_rate`/`eu10y`/`eu_cpi` (EUR), `boe_rate`/`uk10y`/`uk_cpi` (GBP),
              `jp10y`/`jp_cpi` (JPY), `au10y` (AUD), `ch_cpi` (CHF)
              (reference only series for the spec's instrument — others inject as NaN)
- session   : above + `session` (`'London'`, `'New_York'`, `'Asian'`, `'Overlap'`, `'Closed'`)
- calendar  : above + `dow` (bar-OPEN stamp: `6=Mon`, `0=Tue`, `1=Wed`, `2=Thu`, `3=Fri`; 4/5 empty on FX/index/metals; 0..6 on crypto),
              `cal_month` (1..12), `tdom` (1-indexed trading day of month), `tdom_left` (1=last), `turn_of_month` (1 in first 3 + last trading day)
- news      : above + `days_to_event`, `days_since_event` (calendar days, capped 60), `event_window` (1 on release day + next bar) — FRED release schedule timing (CPI/NFP/GDP/PPI/PCE), public in advance; timing only, no surprise values
- spread    : above + `spread` (OANDA close-time bid-ask spread in price units, `>= 0`)
- pair      : above + `close_leg2`, `spread` (must also set `"instrument2"` in JSON and actually reference `close_leg2` or `spread`)

CRITICAL: `volume`, `tick_count`, `bid`, and `ask` do NOT exist — referencing them causes a hard failure.

LINT-CLEAN CODE (auto-checked by ruff F/E9 except F401/F841):
- Define every name before use (`df` and `params` are provided; `pandas`/`numpy` imports are added if missing).
- No duplicate definitions, syntax errors, or empty f-strings (avoid unused local variables and dead params).
- Keep `generate_signals` untyped; mypy is not run on the snippet.

Output EXACTLY two fenced blocks (no extra prose, no JSON wrapping of code):
```python
def generate_signals(df, params):
    ...  # your implementation
```
```json
{{"param_grid": {{"param1": [v1, v2, v3]}}, "archetype": "standard"}}
```
