---
name: daily-sleeve-eval
description: >-
  Evaluate yesterday's newly passed candidate sleeves from overnight auto-research
  against the live ds81 prop book: runs the 6-check evaluate lens, live-book
  correlation check (same-instrument incumbents + whole-book both-in-market), and
  real-sized cTrader book simulation + two-step underwater Monte Carlo to decide
  ADD, SWAP, or REJECT for each sleeve. Use for daily morning triage (7:15 AM
  scheduled run) or whenever asked to evaluate yesterday's / recent passed sleeves.
---

# daily-sleeve-eval

This skill mirrors `.agents/skills/daily-sleeve-eval/SKILL.md` so both Claude Code
and Antigravity/T3 Code discover the exact same workflow.

Read and execute `.agents/skills/daily-sleeve-eval/SKILL.md` using its runner:

```bash
./venv/bin/python .agents/skills/daily-sleeve-eval/scripts/daily_eval.py \
    --out-json /tmp/daily_sleeve_eval.json
```

Key invariants:
- Strictly **read-only** — never deploy, retire, or edit `pipeline.db` or `ds81`
  without explicit user `"yes"` naming the sleeve.
- Always evaluates against the **live `ds81` prop book** (not local `pipeline.db`,
  which holds 0 `paper_trading` rows) and live `/srv/ctrader/env` sizing/carry knobs.
- Reports `ADD`, `SWAP` (naming the incumbent), or `REJECT` for each candidate,
  backed by full 6-check evaluation, `both-in-mkt` correlation, and two-step
  underwater `prop_guarded_mc.py` on both `2020-08-01` and `2024-01-01` windows.
