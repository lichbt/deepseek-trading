<!-- nnfx.md — NNFX (No Nonsense Forex) generation category. Loaded by auto_research._category_constraint('nnfx'). One of the ten DEALT buckets: 3 of 31 slots per batch (wild takes the remainder; it was a forced residue slot until 2026-09-16). The baseline/confirmation/vol-filter triple is PINNED per visit by _nnfx_mode_for. Strategies use standard OHLC data (archetype='standard').  MEASURED 2026-09-29: 17 NNFX slots died with ZERO entries; 16 of them ANDed the two layers with an explicit quantile cut (`quantile(0.8)`, `percentile > 0.7`), against 21 of the 41 slots that PASSED. The quantile, not the layer choice, is the discriminator.-->
# NNFX (No Nonsense Forex) category

## CONSTRAINT

NNFX MODE: design a lean No Nonsense Forex strategy with TWO mandatory independent layers and ONE optional regime filter:

1. BASELINE — one cheap vectorized direction indicator: EMA slope, Donchian midpoint slope, vectorized linear-regression slope, or Zero-Lag EMA (ZLEMA) slope. Rotate choices; DO NOT default to Kijun-Sen.

2. CONFIRMATION — one independent vectorized momentum/directional family: Stochastic, Awesome Oscillator, Vortex (VI+/VI-), DMI (+DI/-DI), or Williams %R. It must not derive from the baseline family. DO NOT default to MACD.

3. OPTIONAL VOLATILITY/STRUCTURE FILTER — only when it does not starve entries: Bollinger-width vs its 60-bar median, realized-volatility vs its 60-bar median, or ATR vs its 60-bar median. Do not require this fourth gate; when omitted or pinned to `none`, set `filter_condition` to `"None — intentionally ungated per slot pin"`.

EXIT — baseline cross or confirmation reversal PLUS a hard bar-count timeout (e.g. 15–30 bars) so losing trends do not breach the 30% max-DD gate. The validator owns the ATR stop through `compute_returns_with_stop`; generated code MUST NOT implement ATR/Chandelier trailing-stop state or entry-price stop tracking, but ONE causal single-pass loop carrying `(in_pos, bars_held)` for mechanism exit + timeout IS allowed and preferred over `.ffill()`.

Default example: EMA-slope baseline + Stochastic confirmation + optional Bollinger-width regime; exit on baseline cross or Stochastic reversal. Use no more than 3 tunable parameters for this example.

Role orthogonality is mandatory: direction baseline + momentum confirmation + optional volatility/structure filter. Do not generate the repeated Kijun+MACD+ADX template. HARD LIMITS: deterministic code, at most 4 tunable parameters, at most 200 original grid combinations. PERFORMANCE: never call `.rolling(n).apply(...)`; use vectorized `.ewm()`, rolling reductions, `.diff()`, `.shift()`, and `np.where`. This is a standard-archetype strategy (OHLC only). ENTRY TIMING & SIGNAL STARVATION: enter ONLY on a FRESH crossover or fresh alignment transition (`aligned & ~aligned.shift(1).fillna(False)` — confirmation crossing into baseline agreement OR baseline flipping into confirmation agreement), NEVER on a continuous state that re-enters 1 bar after a timeout; implement the volatility layer as a comparison against its own rolling MEDIAN (never a quantile above 0.5) and keep confirmation thresholds at midpoint/zero (`VI+/VI-`, `+DI/-DI`, `%R/-50`, `AO/0`, `Stoch/50`, not outer extremes like `Stoch > 80` or `%R > -20`) with no other gate.

## GUIDANCE

## NNFX (No Nonsense Forex) — multi-layer indicator filtering

The NNFX method combines independent indicator roles. Here, two orthogonal
signal layers are mandatory; a third regime filter is optional to preserve
enough trades for walk-forward testing.

### Layer structure

- **Baseline**: EMA slope, Donchian midpoint slope, vectorized linear-regression
  slope, or Zero-Lag EMA (ZLEMA) slope. Rotate families instead of repeating Kijun.
- **Confirmation**: Stochastic, Awesome Oscillator, Vortex (VI+/VI-), DMI (+DI/-DI),
  or Williams %R. It must measure momentum/direction independently from the baseline.
- **Optional regime filter**: Bollinger bandwidth vs its 60-bar median, realized-volatility vs its 60-bar median, or ATR vs its 60-bar median. Omit it when it starves signals.
- **Exit**: baseline cross or confirmation reversal. The validator applies the
  common ATR stop model; generated signal code stays stateless and vectorized.

### Why this category diversifies the pool

The category combines direction and momentum families while rotating each role.
The optional volatility layer changes market selection without forcing every
strategy into the former Kijun+MACD+ADX+ATR template.
