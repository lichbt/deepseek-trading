<!-- wild.md — single source for the wild generation category. Loaded by auto_research._category_constraint('wild'). One of the ten DEALT buckets and the only one that is not one-of-ten: it takes 3 slots plus the whole remainder at 31 (4). Its timeframe is left free and its MECHANISM is pinned per visit by _wild_mode_for. Overrides constraint + detector; timeframe left free. -->
# Wild (exploration floor) category

## CONSTRAINT

WILD MODE: Ignore conventional strategy families. Propose something structurally different — unusual timeframe (`H4`, `H1`, `D`, or `W`), non-standard entry logic, path/bar geometry, or exotic exit rule. On `W` bars, keep every rolling lookback `<= 16` bars so walk-forward windows (~52 weekly bars) do not abort `[too_short]`, and respect the instrument's measured weekly autocorrelation sign. On `H4`/`H1` bars, keep holding periods multi-bar so spread does not dominate edge.

## GUIDANCE

The protected exploration floor: dealt 3 of 31 slots plus the batch remainder (4 at 31), never exploit or focus. Each visit still pins one off-taxonomy mechanism (bar geometry, run length, level memory, session clock, exit-as-edge, etc.) while leaving timeframe free; the constraint sets the charter, the pin narrows the mechanism. This keeps generation from collapsing to a monoculture.
