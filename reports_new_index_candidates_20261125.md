# Three new index candidates — evaluation + book MC

Window 2020-08-02 → 2026-11-25, `--risk 0.005`, `--max-risk 0.02`, `--venue ctrader`,
full carry policy (swap + spread charged, 13-instrument roll-flat incl WTICO_USD,
weekend-flat, Monday re-entry). 20k-path two-step MC.

## 1. Tradeability — two of the three cannot reach the pod

`fix_runner._FIX_SYMBOL_ID` (22 symbols) has **no UK100_GBP and no CN50_USD**:

| sleeve | instrument | cTrader symbol | can trade? |
|---|---|---|---|
| `uk100gbp_auto_20261124_214023_i23` | UK100_GBP | absent | **NO** |
| `cn50usd_auto_20261124_190323_i21` | CN50_USD | absent | **NO** |
| `hk33hkd_auto_20261124_153052_i28` | HK33_HKD | present | yes |

`load_sleeves` would skip both with `'not on cTrader'`, exactly like `CORN_USD`.
Proof in the MC: the 41-sleeve book (all three added) and the 39-sleeve book (HK only)
are **byte-identical** — the simulator sized UK100 and CN50 at zero.

## 2. Sleeve-by-sleeve

| sleeve | status | WF/HO | torture | recon SR | recon ret | maxDD | RECENT30 | note |
|---|---|---|---:|---:|---:|---|---|---|
| `uk100gbp_..._i23` | passed | 0.514 / 0.723 | `[]` | 0.49 | +46% | -15% | OK GT 0.32 | clean, uncorrelated (max 0.23), but unroutable |
| `cn50usd_..._i21` | passed | 0.812 / **1.335** | `[]` | **0.33** | +70% | **-30%** | **DECAYED GT 0.00** (-15.4%) | best validator numbers, worst reality: 82% in-mkt, 5/12 +yrs, 12mo **-14.0%**, short leg SR -0.06. Unroutable anyway |
| `hk33hkd_..._i28` | passed | 0.539 / **0.438** | `[]` | 0.62 | +160% | **-25%** | OK GT 0.53 | tradeable, but corr to live `hk33 i15` **both-in-mkt +0.72, 99% same-dir** — near clone; weaker than both live HK sleeves (`i15` 0.60, `i12` 0.68 on full history) |

## 3. Book MC

| book | return | SR | maxDD | worst day | 2-step pass | daily DQ | total DQ | median funded |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| live 38 | +116.76% | **1.372** | -11.91% | **-2.90%** | **87.39%** | 0.00% | 12.59% | 261d |
| + all three (41) | +119.44% | 1.335 | -11.21% | **-3.12%** | 74.39% | **13.04%** | 12.55% | 242d |
| + HK only (39) | +119.44% | 1.335 | -11.21% | -3.12% | 74.39% | 13.04% | 12.55% | 242d |

Verdict: **none of the three earn a slot.** UK100 and CN50 are untradeable on the venue
(the CN50 numbers would have been attractive — HO 1.335 — which is exactly the kind of
candidate that gets deployed on validator output alone and then silently never trades).
HK `i28` is a 0.72/99%-same-direction clone of `hk33 i15` that pushes the book's worst day
from -2.90% to **-3.12%** at 0.005, i.e. through the 3% wall: daily DQ 0 → 13.04%,
pass 87.39% → 74.39%, for +2.7 pp return and a 0.04 SR loss.

## 4. Reproducibility warning

On 2026-11-23 the same 38-sleeve book measured pass 94.51% / total DQ 5.25%. Today the
same composition measures 87.39% / 12.59%, and truncating today's curve back to 11-23 does
not recover the old figure (87.32% / 12.65%) — so the two runs are not the same curve, not
the same two bars. `portfolio_state.json` was regenerated between them and now carries
decay halving on 6 of 38 sleeves, but `--neutralise-decay` does not move total DQ
(12.64%). Treat yesterday's 94.51% as unreproduced until the weight/decay drift is
explained.
