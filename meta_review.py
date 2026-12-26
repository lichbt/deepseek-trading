#!/usr/bin/env python3
"""
Meta-Review: LLM-powered failure pattern analysis + research directive generation.
Falls back to rule-based if LLM fails.

Usage:
    python meta_review.py
"""

import sqlite3
import os
import re
import json
import math
import requests
from collections import Counter, defaultdict
from pathlib import Path
from datetime import datetime, timezone
from typing import Dict, List, Optional, Any

DB_PATH = Path(__file__).parent / 'pipeline.db'
REPO = Path(__file__).parent
STEER_FAMILIES_PATH = Path(os.getenv('STEER_FAMILIES_PATH', REPO / '.auto-research-logs' / 'steer_families.json'))
SATURATION_PATH = Path(os.getenv('SATURATION_PATH', REPO / '.auto-research-logs' / 'saturation.json'))
SATURATION_WINDOW_DAYS = int(os.getenv('SATURATION_WINDOW_DAYS', '30'))
# Cooldown on LLM directive generation (minutes). Batches finish every ~3 min,
# so firing meta_review on deepseek-v4-pro after every batch burns ~167 uncached
# Pro calls/day over a rolling 100-row window that barely moved. Deterministic
# saturation damping still runs every batch; only the LLM directive rewrite is
# gated. Set META_REVIEW_COOLDOWN_MINUTES=0 to run on every trigger.
META_REVIEW_COOLDOWN_MINUTES = float(os.getenv('META_REVIEW_COOLDOWN_MINUTES', '60'))
META_REVIEW_STAMP_PATH = Path(
    os.getenv('META_REVIEW_STAMP_PATH', REPO / '.auto-research-logs' / 'meta_review_last.txt'))
# Set META_REVIEW_LLM=0 to use deterministic rule-based directives only (0 LLM tokens).
META_REVIEW_LLM = os.getenv('META_REVIEW_LLM', '1').strip().lower() not in (
    '0', 'false', 'no', 'off')
_PASSED_STATUSES = ('passed', 'passed_but_fragile', 'paper_trading', 'incubating')
PROGRAM_MD = Path(__file__).parent / 'program.md'
THESIS_MD  = Path(__file__).parent / 'thesis.md'
REVIEWER_MD = Path(__file__).parent / 'reviewer.md'
# Clean-era cutoff: the diversity steerer learns ONLY from generations after the
# 2026-06-29 generation-config overhaul (loosened Role, rebalanced constraints,
# calendar archetype) — excludes the ~30k contaminated pre-fix corpus. A date filter,
# NOT a new DB: the live book + history stay in pipeline.db untouched.
CLEAN_ERA_START = os.getenv('CLEAN_ERA_START', '2026-06-30')
# Jev category triage, shadow only (2026-10-XX). `gate_counts` gives one label
# per failed strategy and conflates a broken generator with a never-firing
# signal and a dead mechanism. Jev scores four atomic modes independently; the
# combination (argmax) happens in code, and nothing in the report changes until
# the log below has been calibrated against refine_codes' MECHANICAL/VERDICT
# partition. Opt-in via JEV_ENABLED, best-effort always.
JEV_CATEGORY_MAX = int(os.getenv('JEV_CATEGORY_MAX', '40'))
JEV_CATEGORY_LOG = os.getenv(
    'JEV_CATEGORY_LOG', str(REPO / '.auto-research-logs' / 'jev_categories.jsonl'))

_VALID_AB_CHAINS = frozenset(('thesis', 'codegen', 'critique'))
_ROLE_MODELS_DEFAULT = (
    'deepseek:deepseek-v4-pro,alibaba:qwen3.8-max,'
    'alibaba:qwen3.7-max,byteplus:deepseek-v4-pro'
)


def active_ab_flags(ab_state: Optional[Dict[str, Any]] = None) -> List[str]:
    """Return the active generation A/B freeze reasons (empty = not frozen).

    Single source of truth shared by auto_research.py and meta_review.py.
    Mirrors auto_research.py's acceptance and mutual-exclusion refusal rules
    (_ab_chain_arm, _ab_novelty_arm, _ab_thesis_quality_arm, AB_TEST_FINGERPRINT)
    so a disabled, invalid, or mutually-refused A/B config can never freeze
    meta-review and saturation updates.
    """
    reasons: List[str] = []
    if ab_state:
        chain = ab_state.get('chain') or 'active'
        reasons.append(f'AB_STATE({chain})')

    fp_raw = os.environ.get('AB_TEST_FINGERPRINT', '').strip()
    fp_on = fp_raw == '1'
    fp_set = bool(fp_raw) and fp_raw != '0'
    if fp_on:
        reasons.append('AB_TEST_FINGERPRINT=1')

    if not ab_state:
        chain_raw = os.environ.get('AB_TEST_CHAIN', '').strip().lower()
        chain_set = bool(chain_raw) and chain_raw != '0'
        novelty_raw = os.environ.get('AB_TEST_NOVELTY_AVOID', '').strip()
        novelty_set = bool(novelty_raw) and novelty_raw != '0'
        tq_on = os.environ.get('AB_TEST_THESIS_QUALITY', '').strip() == '1'

        if (chain_raw in _VALID_AB_CHAINS
                and not fp_on
                and os.environ.get('AB_ARM_CONTROL', '').strip()
                and os.environ.get('AB_ARM_CHALLENGER', '').strip()):
            reasons.append(f'AB_TEST_CHAIN={chain_raw}')
        if novelty_raw == '1' and not chain_set and not fp_set:
            reasons.append('AB_TEST_NOVELTY_AVOID=1')
        if tq_on and not chain_set and not fp_set and not novelty_set:
            reasons.append('AB_TEST_THESIS_QUALITY=1')
    return reasons


def _load_cli_env() -> None:
    """Load .env for standalone CLI invocations and refresh env-derived globals."""
    global OPENROUTER_API_KEY, BYTEPLUS_BASE, BYTEPLUS_KEY
    global ALIBABA_BASE, ALIBABA_KEY, DEEPSEEK_BASE, DEEPSEEK_KEY
    global NINEROUTER_BASE, NINEROUTER_KEY
    global STEERING_MODELS, META_MODELS, META_MODEL, META_MODEL_FALLBACK
    global ROLE_MODELS, ROLE_MODEL, ROLE_PROPOSAL_ENABLED
    global STEER_FAMILIES_PATH, SATURATION_PATH, SATURATION_WINDOW_DAYS
    global META_REVIEW_COOLDOWN_MINUTES, META_REVIEW_STAMP_PATH, META_REVIEW_LLM
    global CLEAN_ERA_START, JEV_CATEGORY_MAX, JEV_CATEGORY_LOG
    try:
        from env_loader import load_env
        load_env(REPO / '.env')
    except Exception:
        pass
    STEER_FAMILIES_PATH = Path(
        os.getenv('STEER_FAMILIES_PATH', REPO / '.auto-research-logs' / 'steer_families.json'))
    SATURATION_PATH = Path(
        os.getenv('SATURATION_PATH', REPO / '.auto-research-logs' / 'saturation.json'))
    SATURATION_WINDOW_DAYS = int(os.getenv('SATURATION_WINDOW_DAYS', '30'))
    META_REVIEW_COOLDOWN_MINUTES = float(os.getenv('META_REVIEW_COOLDOWN_MINUTES', '60'))
    META_REVIEW_STAMP_PATH = Path(
        os.getenv('META_REVIEW_STAMP_PATH', REPO / '.auto-research-logs' / 'meta_review_last.txt'))
    META_REVIEW_LLM = os.getenv('META_REVIEW_LLM', '1').strip().lower() not in (
        '0', 'false', 'no', 'off')
    CLEAN_ERA_START = os.getenv('CLEAN_ERA_START', '2026-06-30')
    JEV_CATEGORY_MAX = int(os.getenv('JEV_CATEGORY_MAX', '40'))
    JEV_CATEGORY_LOG = os.getenv(
        'JEV_CATEGORY_LOG', str(REPO / '.auto-research-logs' / 'jev_categories.jsonl'))
    ROLE_PROPOSAL_ENABLED = os.getenv('ROLE_PROPOSAL', '1') != '0'
    OPENROUTER_API_KEY = os.getenv('OPENROUTER_API_KEY', '')
    BYTEPLUS_BASE = os.getenv('BYTEPLUS_BASE_URL', '')
    BYTEPLUS_KEY = os.getenv('BYTEPLUS_API_TOKEN', '')
    ALIBABA_BASE = os.getenv('ALIBABA_BASE_URL', '')
    ALIBABA_KEY = os.getenv('ALIBABA_API_TOKEN', '')
    DEEPSEEK_BASE = os.getenv('DEEPSEEK_BASE_URL', '')
    DEEPSEEK_KEY = os.getenv('DEEPSEEK_API_TOKEN', '')
    NINEROUTER_BASE = os.getenv('NINEROUTER_ENDPOINT', '')
    NINEROUTER_KEY = os.getenv('NINEROUTER_API_KEY', '')
    STEERING_MODELS = _chain('STEERING_MODELS', _META_MODELS_DEFAULT)
    META_MODELS = _chain('META_MODELS', '') or STEERING_MODELS
    META_MODEL = META_MODELS[0]
    META_MODEL_FALLBACK = META_MODELS[1] if len(META_MODELS) > 1 else META_MODELS[0]
    ROLE_MODELS = _chain('ROLE_MODELS', _ROLE_MODELS_DEFAULT)
    ROLE_MODEL = ROLE_MODELS[0]


def _conversion_trend(days: int = 14) -> List[Dict]:
    """Daily proposed/passed counts for the last `days` days.

    `mined_out` asks whether conversion is declining across successive batches,
    which cannot be answered from one batch's gate_counts. Cheap read of the
    same pipeline.db the loop writes; fail-soft to [].
    """
    marks = "'passed','passed_but_fragile','paper_trading','incubating'"
    try:
        with sqlite3.connect(str(DB_PATH)) as conn:
            rows = conn.execute(
                "SELECT substr(created_at,1,10) d, count(*), "
                f"sum(CASE WHEN status IN ({marks}) THEN 1 ELSE 0 END) "
                "FROM strategies WHERE created_at >= date('now', ?) "
                "GROUP BY d ORDER BY d",
                (f'-{int(days)} day',)).fetchall()
        return [{'day': d, 'proposed': n, 'passed': p or 0} for d, n, p in rows]
    except Exception:
        return []


def record_jev_failure_modes(results: List[Dict]) -> int:
    """Shadow-log ONE batch-level Jev verdict for this meta-review. No output
    change, no directives. Returns rows written (0 when disabled or no failures).

    Batch-level, not per-strategy: the questions are about the generator and the
    batch (reject rate, scoreable sample, conversion trend), so asking them once
    per failed row would answer a different question than the one the spec asks.
    """
    try:
        import jev_client
        if not jev_client.JEV_ENABLED:
            return 0
    except Exception:
        return 0
    failed = [r for r in results
              if 'fail' in (r.get('final_status') or '').lower()]
    if not failed:
        return 0

    def _avg(key):
        vals = [r[key] for r in failed
                if isinstance(r.get(key), (int, float)) and math.isfinite(r[key])]
        return round(sum(vals) / len(vals), 4) if vals else None

    gate_counts = Counter(_classify_gate(r.get('final_status') or '') for r in failed)
    ctx = {
        'batch_size': len(results),
        'failed': len(failed),
        'passed': len(results) - len(failed),
        'reject_rate': round(len(failed) / max(len(results), 1), 3),
        'gate_counts': dict(gate_counts),
        'failed_avg_is': _avg('is_gt_score'),
        'failed_avg_wf': _avg('walk_forward_gt_score'),
        'sample_statuses': [r.get('final_status') for r in failed[:5]],
        'conversion_trend': _conversion_trend(14),
        'jev_recent': _jev_recent_stats(200),
    }
    try:
        jm = jev_client.judge_failure_modes(ctx)
        os.makedirs(os.path.dirname(JEV_CATEGORY_LOG), exist_ok=True)
        with open(JEV_CATEGORY_LOG, 'a') as fh:
            fh.write(json.dumps({
                'at': datetime.now(timezone.utc).isoformat(),
                'available': jm.get('available'),
                'error': jm.get('error'),
                'context': ctx,
                'probs': jm.get('probs'),
                'combined': jm.get('combined'),
                'recommended_action': jm.get('recommended_action'),
            }) + '\n')
        return 1
    except Exception as e:
        print(f'  (jev category log skipped: {e})')
        return 0

def _jev_recent_stats(limit: int = 200) -> Dict[str, Any]:
    """Recent shadow-log rollup: {n, routes, defects}. Cold log -> n=0.

    Shared by the directive evidence block and the batch question context, so the
    batch judge can weigh `generator_broken` against `mined_out` with the same
    near-dup / defect evidence a human reviewer reads.
    """
    log_path = os.getenv('JEV_TRIAGE_LOG') or str(
        REPO / '.auto-research-logs' / 'jev_triage.jsonl')
    rows = []
    try:
        with open(log_path) as fh:
            for line in fh:
                try:
                    rows.append(json.loads(line))
                except Exception:
                    pass
    except OSError:
        return {'n': 0, 'routes': {}, 'defects': {}, 'models': {}}
    rows = rows[-limit:]
    return {
        'n': len(rows),
        'routes': dict(Counter(r.get('route') for r in rows)),
        'defects': dict(Counter(r.get('dominant_defect') for r in rows
                                if r.get('dominant_defect'))),
        'models': dict(Counter(r.get('thesis_model') for r in rows
                               if r.get('thesis_model'))),
    }


def _jev_signal_block(limit: int = 200) -> str:
    """Compact Jev evidence for the directive prompt. '' when Jev is off or cold.

    Shadow-only so far: these are probabilities and route counts, NOT orders. The
    directive LLM sees them as evidence of what the generator keeps getting wrong
    (defect mix) and how much it recycles (near-dup routes), which is the same
    signal a human reviewer would use. Read from the logs, so nothing new is
    stored and a missing log just yields ''.
    """
    try:
        import jev_client
        if not jev_client.JEV_ENABLED:
            return ''
    except Exception:
        return ''
    stats = _jev_recent_stats(limit)
    if not stats['n']:
        return ''
    dom = Counter(stats['defects'])
    routes = Counter(stats['routes'])
    n = stats['n']
    models = stats.get('models') or {}
    lines = []
    if models:
        lines.append("  thesis head mix: " + ", ".join(
            f"{k}={v}" for k, v in Counter(models).most_common()))
    lines += [
        f"  dominant defect mix (n={n} theses): " + ", ".join(
            f"{k}={v} ({v * 100 // n}%)" for k, v in dom.most_common()),
        "  near-dup routes: " + ", ".join(
            f"{k}={routes.get(k, 0)} ({routes.get(k, 0) * 100 // n}%)"
            for k in ('block', 'review', 'proceed')) + f" of {n}",
    ]
    try:
        with open(JEV_CATEGORY_LOG) as fh:
            last = None
            for line in fh:
                try:
                    last = json.loads(line)
                except Exception:
                    pass
        if last:
            lines.append(f"  last batch verdict: {last.get('combined')} "
                         f"(recommended_action={last.get('recommended_action')})")
    except OSError:
        pass
    return "\n".join(lines)


OPENROUTER_API_KEY = os.getenv('OPENROUTER_API_KEY', '')
OPENROUTER_BASE = 'https://openrouter.ai/api/v1'

# BytePlus (paid tier): a 'byteplus:' model prefix routes to the BytePlus endpoint.
BYTEPLUS_BASE = os.getenv('BYTEPLUS_BASE_URL', '')
BYTEPLUS_KEY = os.getenv('BYTEPLUS_API_TOKEN', '')

# Alibaba Cloud MaaS (compatible-mode/v1). Added 2026-09-06: this module knew
# only byteplus/OpenRouter while the three chains in .env had already moved to
# alibaba on 2026-08-20, so meta-review was the last caller stranded on a
# provider whose subscription had lapsed (see META_MODELS below).
ALIBABA_BASE = os.getenv('ALIBABA_BASE_URL', '')
ALIBABA_KEY = os.getenv('ALIBABA_API_TOKEN', '')

# DeepSeek first-party (api.deepseek.com) — OpenAI-compatible. Same role as in
# auto_research: the off-peak fallback tail so a lapsed/over-quota gateway never
# starves directive/role generation.
DEEPSEEK_BASE = os.getenv('DEEPSEEK_BASE_URL', '')
DEEPSEEK_KEY = os.getenv('DEEPSEEK_API_TOKEN', '')

# ninerouter local gateway (9router). Added 2026-10-01: the steering head
# moved to 'ninerouter:steering', a combo alias like :thesis/:codegen/:critique
# in auto_research, so one gateway serves every chain.
NINEROUTER_BASE = os.getenv('NINEROUTER_ENDPOINT', '')
NINEROUTER_KEY = os.getenv('NINEROUTER_API_KEY', '')

_PROVIDERS = {
    'byteplus:': lambda: (BYTEPLUS_BASE, BYTEPLUS_KEY),
    'alibaba:': lambda: (ALIBABA_BASE, ALIBABA_KEY),
    'deepseek:': lambda: (DEEPSEEK_BASE, DEEPSEEK_KEY),
    'ninerouter:': lambda: (NINEROUTER_BASE, NINEROUTER_KEY),
}


def _route_model(model: str):
    """(base_url, api_key, clean_model) — a 'provider:' prefix picks the endpoint,
    an unprefixed id falls through to OpenRouter."""
    for prefix, resolve in _PROVIDERS.items():
        if model and model.startswith(prefix):
            base, key = resolve()
            return base, key, model[len(prefix):]
    return OPENROUTER_BASE, OPENROUTER_API_KEY, model


def _alibaba_thinking_off(model: str) -> dict:
    """Payload fields that switch an Alibaba MaaS model out of thinking mode.

    Same reason as auto_research._alibaba_thinking_off: max_tokens is a budget
    over `reasoning_content` AND the answer, so a thinking model spends the whole
    META_MAX_TOKENS reasoning and returns finish_reason=length with empty
    content. Keyed on the PREFIXED id, before _route_model strips it.
    """
    if not (model or '').startswith('alibaba:'):
        return {}
    if os.getenv('ALIBABA_THINKING', '').strip() in ('1', 'true', 'yes'):
        return {}
    return {'enable_thinking': False}


def _deepseek_thinking_off(model: str) -> dict:
    """Disable a DeepSeek-backed model's CoT so it can't eat the whole budget.

    DeepSeek's models (deepseek-flash AND deepseek-v4-pro) emit `reasoning_content`
    BEFORE the answer, and max_tokens covers both — the correct toggle is
    `{"thinking": {"type": "disabled"}}` (NOT `enable_thinking`, Alibaba's field,
    which DeepSeek silently ignores). Keyed on the PREFIXED id, before _route_model
    strips it. Same per-leg escapes as auto_research._deepseek_thinking_off:
    NINEROUTER_THINKING=1 leaves 9router's own combo config alone.
    """
    m = model or ''
    truthy = ('1', 'true', 'yes')
    if m.startswith('ninerouter:'):
        if os.getenv('NINEROUTER_THINKING', '').strip().lower() in truthy:
            return {}
    elif not m.startswith('deepseek:'):
        return {}
    if os.getenv('DEEPSEEK_THINKING', '').strip().lower() in truthy:
        return {}
    return {'thinking': {'type': 'disabled'}}


def _llm_available() -> bool:
    """True if ANY configured provider has credentials.

    Was `if OPENROUTER_API_KEY` at all three call sites, which meant an
    alibaba-only chain was skipped without a single request being sent — the
    OpenRouter key gated providers it has nothing to do with.
    """
    return bool(OPENROUTER_API_KEY or BYTEPLUS_KEY or ALIBABA_KEY or DEEPSEEK_KEY
                or NINEROUTER_KEY)

# Fallback rule-based thresholds
SILENCE_THRESHOLD = 0.6   # if >=60% fail with WF=0
LOW_IS_THRESHOLD = 0.6    # if >=60% have IS < 0.1
DECAY_THRESHOLD = 0.4     # if >=40% have holdout decay

# LLM prompt template for directive generation
LLM_USER_TEMPLATE = """Analyze recent validation failures and generate new research directives.

Recent Stats:
- Total: {total}
- Passed: {passed_count}
- Avg IS: {avg_is:.4f}
- Avg WF: {avg_wf:.4f}
- Regime silence: {regime_silence}
- Low IS: {low_is}
- Holdout decay: {decay}

Gate failure breakdown:
{gate_breakdown}

Generator defect mix (Jev shadow judge; probabilities and counts, not orders — treat as evidence for what keeps going wrong):
{jev_signals}

Timeframe breakdown:
{tf_breakdown}

Instrument breakdown:
{inst_breakdown}

Strategy-family survival (which designs get past the IS gate):
{family_breakdown}

Near-miss themes (reached WF/holdout, just missed — steer EXPLORATION toward these families/instruments; do NOT prescribe specific structures to clone):
{near_miss_themes}

Demonstrated real edge, blocked ONLY by drawdown (passed WF + torture across history, failed the DD gate — these instrument families HAVE genuine edge but blow the drawdown limit; prioritise DD-CONTROLLED designs for them — regime gating, tighter stops, smaller size — rather than avoiding them):
{dd_blocked}

Measured features (the fence on design claims — grid shape, filters, exits,
frequency; do not advise on a feature with no row below):

{measured_features}

Recent failed rationales:
{failed_rationales}

Current directive:
{current_directive}

Scheduler allocation for the NEXT batch (fixed in Python BEFORE the thesis model sees any slot — steering.md bucket_weights + saturation):
{scheduler_slots}

Generate 3 new bullet points (under 100 chars each) for research focus. Base them on the OVERALL picture above: push toward families/instruments that survive or near-miss, away from those dying at the IS gate. Coarse direction only.

FOUR HARD RULES for these bullets:

1. Do NOT prescribe a TIMEFRAME. Timeframe is chosen in Python by the scheduler BEFORE the thesis model is ever called, from the rotation in steering.md — a directive cannot move it, so timeframe advice is inert to the pipeline and misleading to the humans reading it. Say it in steering.md or not at all. (The same applies to instrument SELECTION: name instruments only as context for a mechanism, never as "generate more X".)

2. Do NOT infer from a difference this window cannot resolve. The bracketed baselines above give the all-time rate and the number of passes this window could even show — where that expected number is below ~1, a '0 passed' is what the base rate predicts and is NOT evidence the timeframe or family is broken. Only claim something has stopped working when the window is large enough to have seen it work.

Advise on MECHANISM and DESIGN — the things a thesis prompt can actually change.
3. Jev signals are EVIDENCE, not instructions. Base the research DIRECTION on them, but never tell the pipeline to hand-craft strategies, to retire or switch the generator, or to change process -- the only lever here is which mechanism the next theses try.
4. Do NOT prescribe FAMILY/BUCKET ALLOCATION ("push the MACRO slot", "generate MORE event", "cut pair slots"). Family shares are fixed in Python by steering.md bucket_weights + saturation before the thesis model is called; the Scheduler allocation block above is fixed for the next batch. Advise on MECHANISM and DESIGN inside whatever slot the model is given — never on which family gets more slots."""


# ============================================================================
# DATABASE HELPERS
# ============================================================================

# Results scored before the macro publication-lag fix (commit 91daa4f,
# 2026-06-10) were graded against unpublished macro data — the look-ahead
# leak. Mixing eras teaches the generator that leak-favoured shapes "work"
# (it spent a week flooding NZD/H4 intraday-macro ideas for exactly this
# reason), so pattern analysis and role proposals learn from honest-era
# results only.
HONEST_ERA_START = '2026-06-10T02:00:00'


def get_recent_results(limit: int = 30) -> List[Dict]:
    """Fetch recent validation results from DB (honest era only)."""
    if not DB_PATH.exists():
        return []

    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    cur.execute('''
        SELECT v.strategy_id, v.final_status, v.is_gt_score,
               v.walk_forward_gt_score, v.holdout_gt_score, v.tested_at,
               s.rationale, s.code, s.param_grid, s.timeframe, s.instrument,
               s.slot_label
        FROM validation_results v
        JOIN strategies s ON s.id = v.strategy_id
        WHERE v.tested_at >= ?
        ORDER BY v.tested_at DESC
        LIMIT ?
    ''', (HONEST_ERA_START, limit))
    rows = cur.fetchall()
    conn.close()

    # PREFER THE STORED COLUMN, fall back to the id prefix (2026-08-03).
    # strategies.instrument was added 2026-07-08 and is 100% populated from
    # August (68% in July); the old comment here claimed the column did not
    # exist, so every row went through _infer_instrument_from_id — whose prefix
    # list is missing 11 of the 31 pool instruments (all 8 indices plus
    # XCU/XPT/XPD). Those collapsed to 'unknown', which was 33-38% of every
    # analysis window and the LARGEST single row in the instrument breakdown
    # shown to the directive model. Because the directive prompt says "focus on
    # instruments with passes or near-misses", those 11 could never be named in
    # a directive at all. Pre-July rows still need the prefix path, so this
    # falls back rather than replacing it.
    out = []
    for r in rows:
        d = dict(r)
        stored = (d.get('instrument') or '').strip().upper()
        d['instrument'] = stored or _infer_instrument_from_id(d.get('strategy_id', ''))
        out.append(d)
    return out


# Known instrument prefixes used by auto-generated IDs (e.g. "gbpusd_auto_...")
# and by manually named strategies (e.g. "xau_usd_volatility_v1").
# Backstop for rows predating strategies.instrument (see get_recent_results).
# The indices and XCU/XPT/XPD were MISSING here until 2026-08-03, so a third of
# every analysis window read as 'unknown'. Keep this in sync with
# auto_research.AutoResearcher.DEFAULT_INSTRUMENT_POOL — a test pins that.
_INSTRUMENT_PREFIXES = [
    'EUR_USD', 'GBP_USD', 'USD_JPY', 'USD_CHF', 'AUD_USD', 'NZD_USD',
    'GBP_JPY', 'EUR_JPY', 'EUR_GBP', 'XAU_USD', 'XAG_USD', 'BCO_USD',
    'BTC_USD', 'ETH_USD', 'LTC_USD', 'WTICO_USD', 'NATGAS_USD',
    'CORN_USD', 'SOYBN_USD', 'WHEAT_USD',
    # added 2026-08-03
    'SPX500_USD', 'NAS100_USD', 'DE30_EUR', 'UK100_GBP', 'JP225_USD',
    'AU200_AUD', 'HK33_HKD', 'CN50_USD', 'XCU_USD', 'XPT_USD', 'XPD_USD',
]


def _infer_instrument_from_id(strategy_id: str) -> str:
    """Best-effort instrument inference from strategy_id naming convention."""
    if not strategy_id:
        return 'unknown'
    sid = strategy_id.lower()
    # Compact form: "gbpusd_auto_..." or "gbpusd_v1"
    compact = sid.split('_auto_')[0].replace('_', '')
    for inst in _INSTRUMENT_PREFIXES:
        if compact.startswith(inst.lower().replace('_', '')):
            return inst
    # Expanded form: "xau_usd_volatility_v1" → starts with "xau_usd"
    for inst in _INSTRUMENT_PREFIXES:
        if sid.startswith(inst.lower() + '_'):
            return inst
    return 'unknown'


def get_current_program_md() -> str:
    """Read current research directives (from thesis.md markers, fallback to program.md)."""
    for path in (THESIS_MD, PROGRAM_MD):
        if path.exists():
            text = path.read_text()
            if '<!-- RESEARCH_PHASE_START -->' in text:
                return text
    return ''


def get_reviewer_system_prompt() -> str:
    """Read the reviewer.md system prompt file."""
    if not REVIEWER_MD.exists():
        print(f'  WARNING: {REVIEWER_MD} not found, using embedded prompt')
        return _get_embedded_system_prompt()
    return REVIEWER_MD.read_text()


def _get_embedded_system_prompt() -> str:
    """Fallback embedded system prompt (when reviewer.md is missing)."""
    return """You are a quantitative trading strategy research analyst. Your job is to analyze failure patterns
from recent backtest results and generate actionable research directives.

Generate exactly 3 bullet points (under 100 chars each) that become new research directives.
Rules:
- Each bullet must be ACTIONABLE and SPECIFIC
- Focus on what is different from the failed patterns
- Suggest specific indicator combinations, timeframe changes, or archetype switches
- Do NOT repeat directives already in current program.md
- CRITICAL: No volume, COT, order book, or sentiment. Only OHLC data.
- CRITICAL: Timeframes allowed are M30, H1, H4, D, W only.
- Output ONLY the 3 bullets, no explanation, no preamble, each starting with "- " """


def extract_current_directive() -> Optional[str]:
    """Get what's currently in the RESEARCH_PHASE section."""
    content = get_current_program_md()
    if not content:
        return None

    start = content.find('<!-- RESEARCH_PHASE_START -->')
    end = content.find('<!-- RESEARCH_PHASE_END -->')
    if start == -1 or end == -1:
        return None

    # Extract the content between markers (but not the markers themselves)
    start += len('<!-- RESEARCH_PHASE_START -->')
    section = content[start:end].strip()
    return section if section else None


# ============================================================================
# PATTERN ANALYSIS (rule-based, used for fallback + LLM context)
# ============================================================================

def _classify_gate(status: str) -> str:
    """Map a failed final_status string to its gate bucket. Single source of
    truth for gate classification (gate_counts + family/near-miss stats)."""
    s = (status or '').lower()
    if 'duplicate' in s:
        return 'duplicate'
    if 'code error' in s or 'syntax' in s or 'strategy timed out' in s:
        return 'code'
    if 'data' in s or 'candles' in s:
        return 'data'
    # The validator has emitted two phrasings across versions — abbreviated
    # ("IS 0.18 < 0.3", "IS score non-finite", "WF 0.0 < 0.5") and full
    # ("In-sample GT-Score 0.18 ...", "Walk-forward GT-Score 0.0 ..."). Anchor
    # the abbreviated IS form so plain English " is " in holdout/drawdown/code
    # messages cannot hijack them into the IS bucket.
    if (re.search(r'(?:^|[;:]\s*|fail:\s*)is(?:\s+score)?\s+(?:[-\d.]|non-finite)', s)
            or 'in-sample' in s):
        return 'is'
    if 'sparse trades' in s:
        return 'sparse'
    if 'holdout' in s or 'decay' in s:
        return 'holdout'
    # 'single-regime edge: N/M windows' and 'min window GT-Score' are walk-forward
    # robustness failures — previously mis-bucketed as 'other', understating WF.
    if ('wf' in s or 'walk forward' in s or 'walk-forward' in s
            or 'single-regime' in s or 'window' in s):
        return 'wf'
    return 'other'


def _infer_family(code: str) -> str:
    """Coarse strategy archetype (macro/session/news/pair/spread/standard) from
    the code. Lazy import keeps meta_review decoupled; fail-safe to 'standard'."""
    try:
        from portfolio import _infer_archetype
        return _infer_archetype(code or '')
    except Exception:
        return 'standard'


def analyze_patterns(results: List[Dict]) -> Dict:
    """Rule-based pattern analysis. Used both as LLM context and fallback."""
    if not results:
        return {'total': 0, 'message': 'No results yet'}

    passed = [r for r in results if 'pass' in (r.get('final_status') or '').lower()]
    failed = [r for r in results if 'fail' in (r.get('final_status') or '').lower()]

    statuses = [r.get('final_status', '') for r in results]
    # Exclude non-finite scores (-inf/nan): a degenerate GT computation stored as
    # -inf would otherwise drag the whole average to -inf and corrupt the trigger.
    is_scores = [r['is_gt_score'] for r in results
                 if r.get('is_gt_score') is not None and math.isfinite(r['is_gt_score'])]
    wf_scores = [r['walk_forward_gt_score'] for r in results
                 if r.get('walk_forward_gt_score') is not None and math.isfinite(r['walk_forward_gt_score'])]

    regime_silence = sum(1 for s in statuses if 'WF 0' in s or s == 'FAIL: Validation did not pass all gates')
    low_is = sum(1 for s in is_scores if s is not None and s < 0.1)
    decay = sum(1 for r in failed if 'decay' in (r.get('final_status') or '').lower())
    no_wf_trades = sum(1 for wf in wf_scores if wf is not None and wf == 0.0)

    # Failure reason counts by gate
    gate_counts = {
        'duplicate': 0,
        'code': 0,
        'data': 0,
        'is': 0,
        'wf': 0,
        'sparse': 0,
        'holdout': 0,
        'other': 0,
    }
    # Per-gate IS/WF score lists, so a Role proposal can report the DOMINANT
    # COHORT's avg/max (the strategies that failed AT that stage) instead of the
    # window-wide average. The window-wide average blends edgeless IS-failures
    # with the much higher scores of strategies that CLEARED the IS gate, which
    # made the trigger unreadable (2026-06-14: a headline avg_IS=0.34 hid an
    # is-cohort that actually averaged ~0.06 — masking "edgeless ideas dying at
    # the gate" as "borderline overfit" and firing a bad core-prompt proposal).
    gate_scores = {g: {'is': [], 'wf': []} for g in gate_counts}

    inst_stats = {}
    tf_stats = {}
    # Family survival ("which designs get past the IS gate") + near-miss themes
    # ("reached WF/holdout, just missed") — coarse direction signal for the
    # directive LLM. Deliberately family/instrument-level, NOT specific-structure:
    # near-misses say "explore this family more", never "clone this strategy".
    arch_stats = {}
    near_misses = []

    for r in results:
        status = (r.get('final_status') or '').lower()
        timeframe = r.get('timeframe', 'D')
        instrument = r.get('instrument', 'unknown')
        passed_flag = 'pass' in status
        gate = None if passed_flag else _classify_gate(status)

        if instrument not in inst_stats:
            inst_stats[instrument] = {'total': 0, 'passed': 0, 'failed': 0, 'avg_is': []}
        inst_stats[instrument]['total'] += 1
        inst_stats[instrument]['passed' if passed_flag else 'failed'] += 1
        if r.get('is_gt_score') is not None and math.isfinite(r['is_gt_score']):
            inst_stats[instrument]['avg_is'].append(r['is_gt_score'])

        if timeframe not in tf_stats:
            tf_stats[timeframe] = {'total': 0, 'passed': 0, 'failed': 0, 'wf_zeros': 0}
        tf_stats[timeframe]['total'] += 1
        tf_stats[timeframe]['passed' if passed_flag else 'failed'] += 1
        if r.get('walk_forward_gt_score') == 0.0:
            tf_stats[timeframe]['wf_zeros'] += 1

        if not passed_flag:
            gate_counts[gate] += 1
            _is = r.get('is_gt_score')
            _wf = r.get('walk_forward_gt_score')
            if _is is not None and math.isfinite(_is):
                gate_scores[gate]['is'].append(_is)
            if _wf is not None and math.isfinite(_wf):
                gate_scores[gate]['wf'].append(_wf)

        # Family survival: a strategy "reached WF" if it got past the IS gate
        # (IS / code / data / duplicate failures never compute a WF score).
        # Prefer the PRODUCING SLOT over the code-inferred archetype. They are
        # different axes: archetype is a data-shape label (calendar/macro/pair
        # columns), inferred from the code, so a WILD- or ASSET- or ACADEMIC-slot
        # thesis that happens to read df['dow'] is counted as "calendar" and the
        # family survival the directive LLM sees is a mix of five producers.
        # Measured 2026-09-16: archetype='calendar' post-08-28 = 594 from the
        # CALENDAR slot + 202 ACADEMIC + 210 CREATIVE + 104 WILD + 104 ASSET.
        # slot_label is recorded from the rendered schedule (auto_research
        # ._slot_label), so it cannot drift. NULL pre-2026-08-27 -> fall back.
        arch = r.get('slot_label') or _infer_family(r.get('code') or '')
        ast = arch_stats.setdefault(arch, {'total': 0, 'passed': 0, 'reached_wf': 0})
        ast['total'] += 1
        if passed_flag:
            ast['passed'] += 1
            ast['reached_wf'] += 1
        elif gate in ('wf', 'sparse', 'holdout', 'other'):
            ast['reached_wf'] += 1

        # Near-miss: cleared WF but failed holdout (had real WF edge), or landed
        # just under the WF bar. These cluster around genuine edges worth more
        # exploration — surfaced as themes, never as clone-this-strategy.
        if not passed_flag:
            wf = r.get('walk_forward_gt_score')
            ho = r.get('holdout_gt_score')
            if gate == 'holdout':
                near_misses.append({'inst': instrument, 'arch': arch, 'tf': timeframe,
                                    'wf': wf, 'ho': ho, 'why': 'reached holdout'})
            elif gate == 'wf' and isinstance(wf, (int, float)) and math.isfinite(wf) and 0.4 <= wf < 0.5:
                near_misses.append({'inst': instrument, 'arch': arch, 'tf': timeframe,
                                    'wf': wf, 'ho': ho, 'why': 'WF just under bar'})

    return {
        'total': len(results),
        'passed_count': len(passed),
        'failed_count': len(failed),
        'avg_is': round(sum(is_scores) / len(is_scores), 4) if is_scores else 0,
        'avg_wf': round(sum(wf_scores) / len(wf_scores), 4) if wf_scores else 0,
        'regime_silence': regime_silence,
        'low_is': low_is,
        'decay': decay,
        'no_wf_trades': no_wf_trades,
        'gate_counts': gate_counts,
        'gate_scores': gate_scores,
        'inst_stats': inst_stats,
        'tf_stats': tf_stats,
        'arch_stats': arch_stats,
        'near_misses': near_misses[:20],
        'recent_rationales': [r.get('rationale', '') for r in failed[:10] if r.get('rationale')],
    }


# ============================================================================
# LLM DIRECTIVE GENERATION
# ============================================================================

# Meta-review LLM (OpenRouter). Returns RAW TEXT (directive bullets, or
# PROPOSE/NO_CHANGE), not JSON.
#
# HISTORY: DeepSeek V4 Pro was switched OFF 2026-06-04 — via OpenRouter it
# billed hidden-reasoning tokens on every directive call (~$5/day). BACK ON
# 2026-07-02 via the BytePlus coding plan (flat-rate, so the per-token
# reasoning cost no longer applies). The directive is a single unbatched
# low-volume call (~18/day), so v4-pro's ~28s latency is harmless here —
# unlike the batched thesis path, where it times out. gpt-oss:free dropped
# as primary: it 429'd ~75% of runs (global free-tier load), so the fallback
# served most directives anyway. META_MAX_TOKENS stays generous so
# reasoning-style models don't truncate `content` with finish_reason="length".
#
# 2026-09-06: MOVED TO ALIBABA, and to an .env-driven chain like the other three.
# The BytePlus CodingPlan on this account had EXPIRED — both byteplus entries
# returned HTTP 400 `InvalidSubscription` (account 3003378632) in ~0.4s on every
# batch, so ~20 batches ran on the rule-based fallback while the log said only
# "LLM failed". It is an account-level failure, not a per-model one, so byteplus
# is kept as the LAST link only: it costs one 0.4s round-trip and starts working
# again by itself if the plan is renewed.
#
# Measured on the real directive prompt (2981 in / ~60 out), 3 runs each, all
# 3/3 valid: qwen3.8-max 2.1-2.6s, qwen3.7-plus 2.2-2.5s, qwen3.7-max 2.6-3.0s,
# qwen3.6-flash 1.3-1.6s, deepseek-v4-pro-0813 2.2s.
#
# WHY qwen AND NOT deepseek, despite deepseek-v4-pro-0813 being the trusted
# coding head: THESIS_MODELS and CODEGEN_MODELS are both deepseek. Steering with
# deepseek would hand the meta-reviewer the same family blind spots as the
# generator it exists to correct. It also produced the most generic bullets of
# the five. Different family is the point, not a tiebreak.
#
# Cost at ~18 directives/night: qwen3.8-max ~$0.11/night against a ~$1.25/night
# bill and a $14/wk cap. Drop the primary to qwen3.7-plus (~$0.02/night) if the
# cost cap ever becomes the binding constraint again.
# 2026-10-01: directive generation is STEERING_MODELS, head 'ninerouter:steering'
# (a dedicated combo), same shape as THESIS_MODELS/CODEGEN_MODELS. The old
# deepseek:deepseek-v4-pro head 401'd on the lapsed subscription every night
# before falling through; dropped rather than kept as a wasted first attempt.
_META_MODELS_DEFAULT = 'ninerouter:steering,alibaba:qwen3.8-max,alibaba:qwen3.7-plus'


def _chain(env_var: str, default: str):
    """Ordered model chain from .env, else the tracked default.

    Same shape as THESIS_MODELS/CODEGEN_MODELS/CRITIQUE_MODELS. The default lives
    HERE, in tracked code, for the reason scripts/token_budget.py spells out: a
    .env wipe once silently disabled a gate, and a wiped chain here would silently
    demote every directive to the rule-based template.
    """
    raw = os.getenv(env_var, '') or default
    return [m.strip() for m in raw.split(',') if m.strip()]


STEERING_MODELS = _chain('STEERING_MODELS', _META_MODELS_DEFAULT)
# Back-compat: META_MODELS still wins outright when set.
META_MODELS = _chain('META_MODELS', '') or STEERING_MODELS
# Back-compat aliases: nothing in-tree reads these any more, but a stray
# `from meta_review import META_MODEL` should not explode.
META_MODEL = META_MODELS[0]
META_MODEL_FALLBACK = META_MODELS[1] if len(META_MODELS) > 1 else META_MODELS[0]
META_MAX_TOKENS = 4000

# Directive analysis window. The per-batch directive used to read only the last
# 30 results (≈ ONE batch), so it reacted to a single noisy snapshot rather than
# the overall trend — "barely checks the overall" (2026-06-13). Widened to ~3
# batches so directives reflect a stable multi-batch picture. Still re-evaluated
# every trigger; only the lookback is wider.
DIRECTIVE_WINDOW = 100

# Role-revision proposals are rare (<=1/day, 24h cooldown) and quality-sensitive:
# the free model kept dropping/mangling parts of the role when reproducing it.
# Use the paid v4-pro reasoning model JUST for this call (cents/day), with the
# free model as backstop. ROLE_MAX_TOKENS is large because v4-pro spends hidden
# reasoning tokens before emitting content — too small and the role comes back
# truncated (which is what caused earlier dropped-paragraph proposals).
# 2026-09-06: same dead-subscription fix as META_MODELS. Kept as its OWN chain
# because this call is rare, long, and quality-sensitive in a different way — it
# reproduces the whole Role section, so the head can differ from the steering head.
ROLE_MODELS = _chain('ROLE_MODELS', _ROLE_MODELS_DEFAULT)
ROLE_MODEL = ROLE_MODELS[0]
ROLE_MAX_TOKENS = 8000


def _post_chat_logged(base, headers, payload, timeout, stage):
    """POST through auto_research's choke point so the call lands in usage.jsonl.

    Added 2026-09-06: this module logged NOTHING, so every directive and role
    call was invisible to scripts/token_budget.py — the gate that now decides
    whether the research window opens at all. Imported lazily: auto_research
    imports THIS module from inside two functions, and a module-level import
    back would close the cycle at import time.

    Falls back to a plain POST if the import fails. Accounting must never be
    able to break steering.
    """
    try:
        from auto_research import _post_chat
    except Exception:
        return requests.post(f'{base}/chat/completions', headers=headers,
                             json=payload, timeout=timeout)
    return _post_chat(base, headers, payload, timeout, stage=stage)


def call_llm(system_prompt: str, user_prompt: str, model: str = None,
             max_tokens: int = None, models: List[str] = None,
             stage: str = 'meta_review') -> Optional[str]:
    """
    Call the meta-review model chain for text generation. Returns the model's raw
    text output, or None on any failure (callers fall back to rule-based).

    Chain resolution, first match wins:
      `models=[...]` explicit chain | `model='x'` that head then the META tail |
      neither: STEERING_MODELS (.env, else _META_MODELS_DEFAULT; META_MODELS wins if set).
    max_tokens defaults to META_MAX_TOKENS.
    """
    if not _llm_available():
        print('  LLM: no provider credentials — skipping LLM')
        return None

    # Load reviewer system prompt if using the sentinel
    if system_prompt == 'REVIEWER_PROMPT':
        system_prompt = get_reviewer_system_prompt()

    tok = max_tokens or META_MAX_TOKENS
    if models:
        chain = list(models)
    elif model:
        chain = [model] + [m for m in META_MODELS if m != model]
    else:
        chain = list(META_MODELS)
    for m in chain:
        _base, _key, _m = _route_model(m)   # 'provider:' prefix picks the endpoint
        if m != _m and (not _base or not _key):  # prefixed model but env not sourced
            print(f'  LLM: {m} skipped — provider env not set', flush=True)
            continue
        headers = {
            'Authorization': f'Bearer {_key}',
            'Content-Type': 'application/json',
        }
        payload = {
            'model': _m,
            'messages': [
                {'role': 'system', 'content': system_prompt},
                {'role': 'user', 'content': user_prompt},
            ],
            'temperature': 0.7,
            'max_tokens': tok,
            # 9router streams unless told not to: its body is `{json}data: [DONE]`
            # and resp.json() dies on the trailing marker. Every OpenAI-compatible
            # endpoint accepts stream:false (same fix as auto_research 2094).
            'stream': False,
        }
        # Keyed on the PREFIXED id — `_m` has already been stripped.
        payload.update(_alibaba_thinking_off(m))
        payload.update(_deepseek_thinking_off(m))
        try:
            resp = _post_chat_logged(
                _base, headers, payload,
                # 120s: v4-pro is a reasoning model (~28s typical, fat tail) —
                # don't let the primary lose to its own timeout (see the
                # thesis-batch 150s lesson, auto_research 030d62c).
                120, stage,
            )
            resp.raise_for_status()
            data = resp.json()
            if 'error' in data and 'choices' not in data:
                err = data.get('error')
                msg = err.get('message') if isinstance(err, dict) else str(err)
                print(f'  LLM: {m} error — {str(msg)[:150]}')
                continue
            content = data['choices'][0]['message'].get('content')
            if content:
                return content.strip()
            finish = data['choices'][0].get('finish_reason', 'unknown')
            print(f'  LLM: {m} empty content (finish_reason={finish})')
        except Exception as e:
            print(f'  LLM: {m} failed — {str(e)[:150]}')
            continue

    return None


def dd_blocked_families(min_wf: float = 0.5, top: int = 8) -> str:
    """Instruments with DEMONSTRATED real edge (WF>=min_wf, clean torture) that
    failed ONLY the drawdown gate, across ALL history. These are the
    'real edge but too risky' near-wins — rare and slow to accumulate, so a WIDE
    window, not the recent directive window. Steers the generator to design
    DD-CONTROLLED edges for these families rather than ignore them. '' on error.
    (Seeded 2026-06-16 by the reclaim of pre-honest-era price-based candidates.)"""
    try:
        items = _dd_blocked_counter(min_wf).most_common(top)
        if not items:
            return ''
        return '\n'.join(f"  {inst}: {c} (real edge, blew drawdown)" for inst, c in items)
    except Exception:
        return ''


def _dd_blocked_counter(min_wf: float = 0.5):
    """Counter of instruments with real edge (WF>=min_wf, clean torture) that
    failed ONLY the drawdown gate, across ALL history (excludes 'unknown')."""
    conn = sqlite3.connect(str(DB_PATH)); conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT strategy_id FROM validation_results "
        "WHERE walk_forward_gt_score >= ? "
        "AND (torture_flags IS NULL OR torture_flags = '[]') "
        "AND lower(final_status) LIKE '%max drawdown%'", (min_wf,)).fetchall()
    conn.close()
    return Counter(i for i in (_infer_instrument_from_id(r['strategy_id']) for r in rows)
                   if i != 'unknown')


def dd_blocked_instruments(min_wf: float = 0.5) -> list:
    """Ordered DD-blocked-edge instruments (most-frequent first), or [] on error.
    Seeds auto_research's bounded 'exploit' slots — families with demonstrated
    real edge that need drawdown control."""
    try:
        return [inst for inst, _ in _dd_blocked_counter(min_wf).most_common()]
    except Exception:
        return []


def _tf_baselines() -> Dict[str, tuple]:
    """Honest-era (passed, total) per timeframe, for calibrating the window.

    DIRECTIVE_WINDOW is 100 results and the best timeframe passes at ~0.09%, so a
    window contains well under ONE expected pass on ANY timeframe. Handing the
    reviewer a bare '0 passed' per timeframe therefore guarantees it reads noise
    as signal — which it did: the live directive said 'shift focus from daily to
    H4/H1' while daily holds 35 of the 36 honest-era passes and H1 has never
    produced one (measured 2026-08-09). Fail-soft to {} — the caller then just
    omits the baseline and the prompt is no worse than before.
    """
    try:
        conn = sqlite3.connect(str(DB_PATH))
        placeholders = ','.join('?' for _ in _PASSED_STATUSES)
        rows = conn.execute(
            f"SELECT timeframe, COUNT(*), "
            f"SUM(CASE WHEN status IN ({placeholders}) THEN 1 ELSE 0 END) "
            f"FROM strategies WHERE created_at >= ? GROUP BY timeframe",
            (*_PASSED_STATUSES, HONEST_ERA_START),
        ).fetchall()
        conn.close()
        return {tf: (passed or 0, total or 0) for tf, total, passed in rows if tf}
    except Exception:
        return {}


def _measured_feature_block(days: int = 14) -> str:
    """Measured feature -> WF rates, for the directive writer. Fail-soft to ''.

    WHY (2026-10-09). The directive channel is prose, and the prose was
    asserting design facts nothing had measured: the live block said "Simplify
    param grids to 2-3 key params" while 14.7k theses measured the OPPOSITE
    (WF-pass 2.86% at <=60 grid combos, 3.07% at 61-150, 3.34% at 151-400,
    5.24% at 400+). A number in the evidence is the cheapest fix for that class
    of error -- the writer can only repeat what it is shown, and the next
    unmeasured design claim is checkable by adding a row here.

    Window is days, D only (non-D produced 0 passes in the honest era), and the
    grid size counts the 3-value stop_mult sweep the validator injects into
    every search grid. Deliberately era-mixed: it measures the pool that exists.
    """
    try:
        import json as _json
        buckets = [('<=60', 0, 60), ('61-150', 61, 150),
                   ('151-400', 151, 400), ('400+', 401, 10 ** 9)]
        agg = {label: [0, 0, 0] for label, _, _ in buckets}   # n, is_pass, wf_pass
        slots = {}
        with sqlite3.connect(str(DB_PATH)) as conn:
            rows = conn.execute(
                "SELECT s.param_grid, s.slot_label, v.is_gt_score, "
                "       v.walk_forward_gt_score "
                "FROM strategies s JOIN validation_results v "
                "  ON v.strategy_id = s.id "
                "WHERE v.tested_at >= datetime('now', ?) "
                "  AND s.timeframe = 'D'",
                (f'-{int(days)} day',)).fetchall()
        for grid, slot, is_s, wf_s in rows:
            try:
                obj = _json.loads(grid or '{}')
                combos = 1
                for v in obj.values():
                    combos *= max(1, len(v) if isinstance(v, list) else 1)
                combos *= 3          # validator.STOP_MULT_SWEEP
            except Exception:
                continue
            for label, lo, hi in buckets:
                if lo <= combos <= hi:
                    a = agg[label]
                    a[0] += 1
                    a[1] += 1 if (is_s or 0) >= 0.3 else 0
                    a[2] += 1 if (wf_s or 0) >= 0.5 else 0
                    break
            s = slots.setdefault(slot or '(none)', [0, 0])
            s[0] += 1
            s[1] += 1 if (wf_s or 0) >= 0.5 else 0
        total_n = sum(v[0] for v in agg.values())
        if not total_n:
            return ''
        lines = [f"  grid combos {label}: n={a[0]}, IS>=0.3 "
                 f"{100 * a[1] / a[0]:.1f}%, WF>=0.5 {100 * a[2] / a[0]:.2f}%"
                 for label, a in ((l, agg[l]) for l, _, _ in buckets) if a[0]]
        lines += [f"  slot {slot}: n={n}, WF>=0.5 {100 * wf / n:.2f}%"
                  for slot, (n, wf) in sorted(slots.items(),
                                              key=lambda kv: -kv[1][0])[:8] if n]
        return (f"Measured features (last {days}d, D only, n={total_n}) -- the "
                f"ONLY sanctioned source for design claims (grids, filters, "
                f"exits, frequency). A feature with no row here is NOT measured: "
                f"do not advise on it.\n" + '\n'.join(lines))
    except Exception:
        return ''


def _scheduler_slots_block() -> str:
    """Current effective bucket allocation for the directive prompt.

    Fail-soft: steering.md / saturation.json may be missing or malformed; the
    directive still needs to render with a placeholder rather than crash.
    """
    try:
        import steering
        s = steering.load()
        ew = steering.effective_weights(s)
        weights = ', '.join(
            f"{b}={ew[b]['effective']}"
            + (f" (raw {ew[b]['raw']}/{ew[b]['divisor']})"
               if ew[b]['divisor'] != 1 or ew[b]['effective'] != ew[b]['raw'] else '')
            for b in steering.KNOWN_BUCKETS
        )
        try:
            import auto_research as ar
            from collections import Counter
            deal = ar._weighted_deal(31, s.bucket_weights)
            slots = ', '.join(f"{b}={n}" for b, n in Counter(deal).most_common())
        except Exception:
            slots = '(deal unavailable)'
        return (f"  mode={s.bucket_weights_mode}; effective weights: {weights}\n"
                f"  31-slot deal: {slots}")
    except Exception as e:
        return f"  (unavailable: {e})"


def _build_llm_prompt(analysis: Dict, current_directive: Optional[str]) -> str:
    """Build the LLM prompt from analysis data."""
    total = analysis.get('total', 0)

    # Timeframe breakdown
    tf_lines = []
    baselines = _tf_baselines()
    for tf, stats in analysis.get('tf_stats', {}).items():
        pass_rate = f"{stats['passed']}/{stats['total']}" if stats['total'] else '0/0'
        pct_zeros = stats['wf_zeros'] / stats['total'] if stats['total'] else 0
        line = f"  {tf}: {pass_rate} pass, {pct_zeros:.0%} WF=0"
        # Carry the all-time base rate and the passes this window could even
        # SHOW. Without it a guaranteed '0 passed' reads as a verdict.
        b_passed, b_total = baselines.get(tf, (0, 0))
        if b_total:
            rate = b_passed / b_total
            line += (f"  [all-time {b_passed}/{b_total} = {rate:.3%};"
                     f" expected in a {stats['total']}-result window:"
                     f" {rate * stats['total']:.2f}]")
        tf_lines.append(line)
    tf_breakdown = '\n'.join(tf_lines) or '  (none)'

    # Instrument breakdown
    inst_lines = []
    for inst, stats in analysis.get('inst_stats', {}).items():
        pass_rate = f"{stats['passed']}/{stats['total']}" if stats['total'] else '0/0'
        avg_is = sum(stats['avg_is']) / len(stats['avg_is']) if stats['avg_is'] else 0
        inst_lines.append(f"  {inst}: {pass_rate} pass, avg IS={avg_is:.4f}")
    inst_breakdown = '\n'.join(inst_lines) or '  (none)'

    # Gate failure counts
    gate_counts = analysis.get('gate_counts', {})
    gate_lines = [f"  {k}: {v}" for k, v in sorted(gate_counts.items()) if v > 0]
    gate_breakdown = '\n'.join(gate_lines) or '  (none)'

    # Family survival — which SLOTS (falling back to inferred archetype for rows
    # written before slot_label existed) get past the IS gate, sorted by volume.
    fam_lines = []
    for arch, st in sorted(analysis.get('arch_stats', {}).items(),
                           key=lambda kv: -kv[1].get('total', 0)):
        fam_lines.append(f"  {arch}: {st.get('reached_wf', 0)}/{st.get('total', 0)} "
                         f"reached WF, {st.get('passed', 0)} passed")
    family_breakdown = '\n'.join(fam_lines) or '  (none)'

    # Near-miss themes — coarse (archetype × instrument) clusters, not structures
    theme_counts = Counter(
        (m.get('arch', '?'), m.get('inst', '?')) for m in analysis.get('near_misses', [])
    )
    nm_lines = [f"  {arch} on {inst}: {c} near-miss(es)"
                for (arch, inst), c in theme_counts.most_common(6)]
    near_miss_themes = '\n'.join(nm_lines) or '  (none)'

    # Failed rationales
    failed_rationales = '\n'.join(
        f"  - {r}" for r in analysis.get('recent_rationales', [])[:5]
    ) or '  (none)'

    current = current_directive or '(none — fresh start)'

    return LLM_USER_TEMPLATE.format(
        total=total,
        passed_count=analysis.get('passed_count', 0),
        avg_is=analysis.get('avg_is', 0),
        avg_wf=analysis.get('avg_wf', 0),
        regime_silence=analysis.get('regime_silence', 0),
        low_is=analysis.get('low_is', 0),
        decay=analysis.get('decay', 0),
        gate_breakdown=gate_breakdown,
        tf_breakdown=tf_breakdown,
        inst_breakdown=inst_breakdown,
        family_breakdown=family_breakdown,
        near_miss_themes=near_miss_themes,
        dd_blocked=(analysis.get('dd_blocked') or '  (none)'),
        jev_signals=(_jev_signal_block() or '  (none)'),
        failed_rationales=failed_rationales,
        measured_features=(_measured_feature_block() or '  (unavailable)'),
        current_directive=current,
        scheduler_slots=_scheduler_slots_block(),
    )


# ============================================================================
# FALLBACK: RULE-BASED DIRECTIVE
# ============================================================================

def generate_rule_based_directive(analysis: Dict) -> str:
    """Rule-based fallback when LLM is unavailable or fails.

    Follows LLM_USER_TEMPLATE Hard Rule #1: never prescribes a timeframe
    (the batch scheduler owns timeframe assignment).
    """
    if 'error' in analysis or 'message' in analysis:
        return (
            "- Test distinct structural, macro, and cross-market drivers across the pool.\n"
            "- Pair each entry with an independent regime gate and an explicit mechanism exit."
        )

    total = analysis.get('total', 0)
    if total == 0:
        return (
            "- Test distinct structural, macro, and cross-market drivers across the pool.\n"
            "- Pair each entry with an independent regime gate and an explicit mechanism exit."
        )

    gate_counts = analysis.get('gate_counts', {})
    silence_pct = analysis['regime_silence'] / total if total else 0
    low_is_pct = analysis['low_is'] / total if total else 0
    decay_pct = analysis['decay'] / total if total else 0

    lines = []

    # Use gate failure counts to steer directive
    top_gates = sorted(gate_counts.items(), key=lambda x: -x[1])
    if top_gates and top_gates[0][1] > 0:
        top_gate, top_count = top_gates[0]
        if top_gate == 'sparse' or top_gate == 'wf':
            lines.append(f"- Walk-forward / sparse-trade failures dominant ({top_count}/{total}). Loosen restrictive entry thresholds and use an independent regime gate so signals fire across multiple regimes.")
        elif top_gate == 'holdout':
            lines.append(f"- Holdout decay dominant ({top_count}/{total}). Anchor entries on durable structural/macro/cross-market drivers with mechanism-matched exits rather than curve-fit thresholds.")
        elif top_gate == 'is':
            lines.append(f"- In-sample failures dominant ({top_count}/{total}). Match each mechanism to the instrument's measured STRUCTURE (autocorrelation, ER, vol clustering).")
        elif top_gate == 'code':
            lines.append(f"- Code/syntax errors dominant ({top_count}/{total}). Keep generate_signals vectorized, pandas/numpy-only, and free of non-existent columns.")
        elif top_gate == 'duplicate':
            lines.append(f"- Duplicate fingerprints dominant ({top_count}/{total}). Vary entry primitives, drivers, and lookback scales across instruments.")
        else:
            if silence_pct >= SILENCE_THRESHOLD:
                lines.append(f"- Regime silence dominant ({analysis['regime_silence']}/{total}). Avoid stacking >2 entry filters and loosen gate thresholds so strategies trade across regimes.")
            elif low_is_pct >= LOW_IS_THRESHOLD:
                lines.append(f"- Low IS scores ({analysis['low_is']}/{total}). Align entry mechanics with measured instrument structure and use clean mechanism exits.")
            elif decay_pct >= DECAY_THRESHOLD:
                lines.append(f"- Holdout decay ({analysis['decay']}/{total}). Favor economically grounded regime-gated edges over fragile threshold tuning.")
    else:
        if silence_pct >= SILENCE_THRESHOLD:
            lines.append(f"- Regime silence dominant ({analysis['regime_silence']}/{total}). Loosen gate thresholds so strategies trade across regimes.")
        elif low_is_pct >= LOW_IS_THRESHOLD:
            lines.append(f"- Low IS scores ({analysis['low_is']}/{total}). Simplify indicator combinations and match measured instrument structure.")
        elif decay_pct >= DECAY_THRESHOLD:
            lines.append(f"- Holdout decay ({analysis['decay']}/{total}). Focus on regime-gated structural drivers with clear exits.")

    # WF score guidance
    avg_wf = analysis.get('avg_wf', 0)
    if avg_wf < 0.05:
        lines.append(f"- Avg WF score {avg_wf:.4f} very low; target strategies that generate steady multi-regime trade counts.")

    if not lines:
        lines.append("- Explore diverse structural, macro, and cross-market mechanisms with clear regime gates and mechanism exits.")

    return '\n'.join(lines)


# ============================================================================
# UPDATE THESIS.MD (primary) — falls back to program.md if markers not found
# ============================================================================

def update_research_phase(directive: str) -> bool:
    """Replace the RESEARCH_PHASE section in thesis.md (primary) or program.md (fallback)."""
    start_marker = '<!-- RESEARCH_PHASE_START -->'
    end_marker   = '<!-- RESEARCH_PHASE_END -->'

    # Prefer thesis.md; fall back to program.md for backward compat
    target = None
    for path in (THESIS_MD, PROGRAM_MD):
        if path.exists() and start_marker in path.read_text():
            target = path
            break

    if target is None:
        print('ERROR: RESEARCH_PHASE markers not found in thesis.md or program.md')
        return False

    content  = target.read_text()
    start_pos = content.find(start_marker)
    start_idx = start_pos + len(start_marker)
    end_idx   = content.find(end_marker, start_idx)
    if start_pos < 0 or end_idx < start_idx:
        print(f'ERROR: RESEARCH_PHASE_END marker missing or out of order in {target.name}')
        return False

    new_content = (
        content[:start_idx]
        + '\n' + directive.strip() + '\n'
        + content[end_idx:]
    )

    tmp = target.with_name(f'.{target.name}.{os.getpid()}.tmp')
    try:
        tmp.write_text(new_content)
        os.replace(tmp, target)
    except Exception as e:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        print(f'ERROR: failed to write {target.name}: {e}')
        return False
    print(f'  ✓ Research phase written to {target.name}')
    return True


# ============================================================================
# ROLE-PROMPT REVISION (propose-only; human approves before apply)
# ============================================================================
# Unlike research directives (small, bounded, auto-applied to a delimited
# block), the Role section is the stable identity/contract of the thesis
# prompt. meta_review may PROPOSE a revision when a systematic blind spot
# dominates a batch, but it NEVER edits the Role section itself — it writes a
# proposal file + Telegram summary, and a human approves before apply.

ROLE_START_MARKER = '<!-- ROLE_START -->'
ROLE_END_MARKER   = '<!-- ROLE_END -->'
ROLE_PROPOSALS_DIR = Path(__file__).parent / '.role-proposals'
ROLE_REVIEWER_MD = Path(__file__).parent / 'role_reviewer.md'
# Fire when one failure stage holds this fraction of (idea-quality) failures.
# Lowered 0.80 -> 0.55 (2026-06-13): the honest-era reset left failures diffuse
# but still LOPSIDED — e.g. ~68% die at the IS gate, a clearly actionable
# "ideas lack in-sample edge" signal that the 0.80 bar silently suppressed
# (no role proposal fired for 5 days). A simple majority over the wide window
# below is enough signal, and it's still propose-only (a human approves), still
# rate-limited to once/24h — so a lower bar surfaces real patterns without
# thrashing the core prompt.
ROLE_PATTERN_DOMINANCE = 0.55
# Role proposals change the CORE prompt and fire at most once/24h, so the
# dominance % must reflect a PERSISTENT pattern, not one batch. Evaluate the
# trigger over the last ~5 batches rather than the single-batch window the
# per-batch directive uses.
ROLE_PROPOSAL_WINDOW = 150
# Don't propose more than once per this many hours (rate limit).
ROLE_PROPOSAL_COOLDOWN_HOURS = 24
# Auto Role-proposal RE-ENABLED 2026-07-08 after re-aiming role_reviewer.md to be
# BIDIRECTIONAL. It was paused 2026-06-29 because its only lever was TIGHTEN/demand-
# causal-depth — the exact muzzle loosened for diversity (554af03), so leaving it on
# risked reverting that loosening. role_reviewer.md now also receives the POOL MECHANISM
# MIX (_mechanism_mix_block) and can propose a LOOSEN/diversify steer when the pool is a
# monoculture — the mirror of the tighten signals — so it no longer only ratchets one way.
# Still PROPOSE-ONLY (a human approves; never auto-applied), still rate-limited to once/24h,
# still gated by the edgeless-IS hard-gate. Set ROLE_PROPOSAL=0 to pause again.
ROLE_PROPOSAL_ENABLED = os.getenv('ROLE_PROPOSAL', '1') != '0'
# Hard-gate: an IS-dominant cohort whose AVERAGE in-sample score is below this
# (half the ~0.30 IS gate) is a hopelessly-edgeless distribution — the typical idea
# scores near zero, so no Role wording manufactures edge: force NO_CHANGE without an
# LLM call. Gating on the AVG (not max) spares a cohort clustering just below the
# gate, where a steer might help and the LLM (now with success context) should decide.
EDGELESS_IS_AVG = 0.15


def extract_current_role() -> Optional[str]:
    """Read the current Role-section text between the ROLE markers in thesis.md."""
    if not THESIS_MD.exists():
        return None
    content = THESIS_MD.read_text()
    s = content.find(ROLE_START_MARKER)
    e = content.find(ROLE_END_MARKER)
    if s == -1 or e == -1:
        return None
    s += len(ROLE_START_MARKER)
    section = content[s:e].strip()
    return section or None


def _dominant_failure_pattern(analysis: Dict) -> Optional[Dict]:
    """
    Detect whether a SINGLE failure stage dominates the batch. Returns a dict
    {stage, count, total, fraction} if one stage is >= ROLE_PATTERN_DOMINANCE
    of all failures, else None. This is the trigger gate for a Role proposal —
    a Role-level steer is only warranted when the pool shares one structural
    flaw, not when failures are diffuse.
    """
    gate_counts = analysis.get('gate_counts', {}) or {}
    # Stages that reflect an *idea-quality* blind spot the Role wording could
    # plausibly influence. Code/data/duplicate failures are plumbing, not the
    # Role's job — exclude them so we don't propose prompt edits for bugs.
    idea_stages = {'is', 'wf', 'sparse', 'holdout', 'other'}
    relevant = {k: v for k, v in gate_counts.items() if k in idea_stages and v > 0}
    total = sum(relevant.values())
    if total < 5:  # too little signal to justify a core-prompt change
        return None
    stage, count = max(relevant.items(), key=lambda kv: kv[1])
    frac = count / total
    if frac < ROLE_PATTERN_DOMINANCE:
        return None
    # Cohort-specific score stats for the dominant stage — what the reviewer
    # actually needs to tell "overfit (high IS, ~0 WF)" apart from "edgeless
    # (IS at/below the gate)". WF is only a genuine measurement for stages that
    # actually reached walk-forward; an IS-stage cohort stores a PLACEHOLDER
    # wf=0.0 it never computed, so report its WF as n/a (None) rather than a
    # misleading 0.0.
    scores = (analysis.get('gate_scores') or {}).get(stage, {})
    is_list = [s for s in scores.get('is', []) if s is not None and math.isfinite(s)]
    reached_wf = stage in ('wf', 'sparse', 'holdout', 'other')
    wf_list = ([s for s in scores.get('wf', []) if s is not None and math.isfinite(s)]
               if reached_wf else [])
    return {
        'stage': stage, 'count': count, 'total': total, 'fraction': round(frac, 3),
        'cohort_avg_is': round(sum(is_list) / len(is_list), 4) if is_list else None,
        'cohort_avg_wf': round(sum(wf_list) / len(wf_list), 4) if wf_list else None,
        'cohort_max_is': round(max(is_list), 4) if is_list else None,
        'cohort_n_is': len(is_list),
    }


def _role_proposal_on_cooldown() -> bool:
    """True if a proposal was written within the cooldown window."""
    if not ROLE_PROPOSALS_DIR.exists():
        return False
    # Count ALL prior proposals, including ones already applied/rejected (which get
    # renamed to *.md.applied / *.md.rejected). Globbing only '*.md' meant that
    # acting on a proposal cleared the cooldown, letting a new one fire immediately
    # — which is why several proposals could appear within the 24h window.
    proposals = list(ROLE_PROPOSALS_DIR.glob('role_proposal_*.md')) \
              + list(ROLE_PROPOSALS_DIR.glob('role_proposal_*.md.applied')) \
              + list(ROLE_PROPOSALS_DIR.glob('role_proposal_*.md.rejected'))
    if not proposals:
        return False
    newest_mtime = max(p.stat().st_mtime for p in proposals)
    age_h = (datetime.now().timestamp() - newest_mtime) / 3600.0
    return age_h < ROLE_PROPOSAL_COOLDOWN_HOURS


# Embedded fallback used only if role_reviewer.md is missing. The live prompt
# lives in role_reviewer.md so it can be tuned without code changes.
_ROLE_PROPOSAL_PROMPT_FALLBACK = """You are a quant research lead reviewing the ROLE section of a \
thesis-generation prompt. Decide whether a dominant batch-failure pattern reveals a systematic \
blind spot in the Role wording.

Dominant failure stage: {stage} ({count}/{total} = {pct}% of idea-quality failures)
Dominant-cohort avg in-sample score: {avg_is}   (max in cohort: {cohort_max_is})
Dominant-cohort avg walk-forward score: {avg_wf}
NOTE: scores are for the strategies that failed AT the dominant stage. "Overfit"
means high IS with ~0 WF; if the cohort's IS is at or below the in-sample gate,
that is edgeless rejection (the validator doing its job) -> NO_CHANGE.
Sample failing rationales:
{rationales}

CURRENT ROLE SECTION:
\"\"\"
{current_role}
\"\"\"

If a revision is warranted, output EXACTLY:
PROPOSE
<the full revised Role section text>
Otherwise output EXACTLY:
NO_CHANGE

Rules: keep the same 2-paragraph shape; no numeric thresholds; never say "optimize to pass the \
validator"; stay direction-agnostic and economically grounded."""


def _load_role_proposal_prompt() -> str:
    """Load the role-proposal prompt template (role_reviewer.md), with fallback."""
    if ROLE_REVIEWER_MD.exists():
        return ROLE_REVIEWER_MD.read_text()
    print(f'  [Role] WARNING: {ROLE_REVIEWER_MD.name} not found — using embedded fallback.')
    return _ROLE_PROPOSAL_PROMPT_FALLBACK


def propose_role_revision(analysis: Dict, force: bool = False) -> Optional[Dict]:
    """
    PROPOSE-ONLY. If a systematic failure pattern dominates the recent batch,
    ask the LLM whether the Role section should be revised. Saves a proposal
    file + sends a Telegram summary. NEVER edits thesis.md.

    force=True bypasses the 24h cooldown (for manual `--propose-role` runs);
    the dominance gate and LLM discretion still apply.

    Returns the proposal dict if one was written, else None.
    """
    pattern = _dominant_failure_pattern(analysis)
    if not pattern:
        print('  [Role] No dominant failure pattern — no Role proposal.')
        return None

    # Hard-gate: an IS-dominant cohort whose AVG in-sample score is hopelessly low
    # is edgeless ideas dying at the first gate — no Role wording manufactures edge,
    # so force NO_CHANGE without spending an LLM call (the reviewer kept proposing on
    # this; 2026-06-17). Genuine overfit (high IS, ~0 WF) still reaches the reviewer.
    # force=True (manual --propose-role) bypasses the gate.
    _cavg = pattern.get('cohort_avg_is')
    if (not force and pattern['stage'] == 'is'
            and _cavg is not None and _cavg < EDGELESS_IS_AVG):
        print(f'  [Role] Edgeless IS cohort (avg {_cavg:.3f} < {EDGELESS_IS_AVG}) — normal '
              f'rejection of no-edge ideas, NO_CHANGE (no LLM call).')
        return None

    if not force and _role_proposal_on_cooldown():
        print(f'  [Role] On cooldown (<{ROLE_PROPOSAL_COOLDOWN_HOURS}h since last proposal) — skipping.')
        return None

    current_role = extract_current_role()
    if not current_role:
        print('  [Role] ROLE markers not found in thesis.md — cannot propose.')
        return None

    rationales = analysis.get('recent_rationales', [])[:8]
    rationale_block = '\n'.join(f'    - {r}' for r in rationales) or '    (none recorded)'
    # Dominant-COHORT stats (the strategies that failed AT the dominant stage),
    # NOT the window-wide average that blends in strategies which cleared this
    # gate. An IS-stage cohort never reaches WF, so its WF reads n/a rather than
    # borrowing the window's passing-strategy WF — that distinction is exactly
    # what lets the reviewer separate "overfit" from "edgeless rejection".
    c_is, c_wf, c_max = pattern.get('cohort_avg_is'), pattern.get('cohort_avg_wf'), pattern.get('cohort_max_is')
    avg_is_str = f'{c_is}' if c_is is not None else 'n/a'
    avg_wf_str = f'{c_wf}' if c_wf is not None else 'n/a (cohort failed before the WF stage)'
    max_is_str = f'{c_max}' if c_max is not None else 'n/a'
    # Success-side context so the reviewer sees WHAT WORKS, not just failures —
    # otherwise it reflexively restricts failing rationales (incl. styles that ALSO
    # win) and can't tell a real blind spot from normal edgeless rejection. (2026-06-17)
    arch_stats = analysis.get('arch_stats', {}) or {}
    fam_lines = [f"    {a}: {st.get('reached_wf', 0)}/{st.get('total', 0)} reached WF, "
                 f"{st.get('passed', 0)} passed"
                 for a, st in sorted(arch_stats.items(), key=lambda kv: -kv[1].get('passed', 0))[:6]]
    family_survival = '\n'.join(fam_lines) or '    (none)'
    nm = Counter((m.get('arch', '?'), m.get('inst', '?')) for m in (analysis.get('near_misses') or []))
    nm_lines = [f"    {a} on {i}: {c} near-miss(es)" for (a, i), c in nm.most_common(6)]
    near_miss_themes = '\n'.join(nm_lines) or '    (none)'
    dd_blocked = analysis.get('dd_blocked') or dd_blocked_families() or '    (none)'
    # Full-pool mechanism mix so the reviewer can detect MONOCULTURE and propose a
    # LOOSEN/diversify steer — the mirror of the tighten signals (bidirectional).
    mechanism_mix = _mechanism_mix_block() or '    (mix unavailable — <30 clean-era theses)'
    prompt = _load_role_proposal_prompt().format(
        stage=pattern['stage'], count=pattern['count'], total=pattern['total'],
        pct=int(pattern['fraction'] * 100),
        avg_is=avg_is_str, avg_wf=avg_wf_str, cohort_max_is=max_is_str,
        family_survival=family_survival, near_miss_themes=near_miss_themes,
        dd_blocked=dd_blocked, mechanism_mix=mechanism_mix,
        rationales=rationale_block, current_role=current_role,
    )

    print(f'  [Role] Dominant pattern: {pattern["stage"]} '
          f'({pattern["count"]}/{pattern["total"]}) — asking LLM for a Role proposal...')
    raw = call_llm('You are a quant research lead reviewing a strategy-generation prompt.', prompt,
                   models=ROLE_MODELS, max_tokens=ROLE_MAX_TOKENS,
                   stage='role_proposal')
    if not raw:
        print('  [Role] LLM call failed — no proposal.')
        return None

    raw = raw.strip()
    if raw.upper().startswith('NO_CHANGE'):
        print('  [Role] LLM judged no Role change warranted (NO_CHANGE).')
        return None
    if not raw.upper().startswith('PROPOSE'):
        print('  [Role] LLM output not in expected format — discarding.')
        return None

    proposed_role = raw[len('PROPOSE'):].strip().strip('"').strip()
    if len(proposed_role) < 50:
        print('  [Role] Proposed Role text too short — discarding.')
        return None

    proposal = {
        'timestamp': datetime.now().isoformat(),
        'pattern': pattern,
        'avg_is': avg_is_str,   # dominant-cohort avg (see comment above), not window-wide
        'avg_wf': avg_wf_str,
        'current_role': current_role,
        'proposed_role': proposed_role,
    }
    _save_role_proposal(proposal)
    _notify_role_proposal(proposal)
    return proposal


def _save_role_proposal(proposal: Dict) -> Path:
    """Persist a proposal as a human-readable + machine-readable file."""
    ROLE_PROPOSALS_DIR.mkdir(exist_ok=True)
    ts = datetime.now().strftime('%Y%m%d_%H%M%S')
    path = ROLE_PROPOSALS_DIR / f'role_proposal_{ts}.md'
    p = proposal['pattern']
    path.write_text(
        f'# Role-revision proposal — {proposal["timestamp"]}\n\n'
        f'**Trigger:** dominant failure stage `{p["stage"]}` '
        f'({p["count"]}/{p["total"]} = {int(p["fraction"]*100)}% of idea-quality failures)\n'
        f'**dominant-cohort avg_IS={proposal["avg_is"]} (max {p.get("cohort_max_is")})  '
        f'avg_WF={proposal["avg_wf"]}**\n\n'
        f'## CURRENT Role\n\n```\n{proposal["current_role"]}\n```\n\n'
        f'## PROPOSED Role\n\n```\n{proposal["proposed_role"]}\n```\n\n'
        f'---\nTo apply: review the diff, then run\n'
        f'`python meta_review.py --apply-role-proposal`\n'
        f'(or tell Claude "apply the role proposal").\n'
    )
    # machine-readable sibling for apply step
    (path.with_suffix('.json')).write_text(json.dumps(proposal, indent=2))
    print(f'  [Role] Proposal saved: {path.name}')
    return path


def _notify_role_proposal(proposal: Dict) -> None:
    """Send a short Telegram summary; swallow failures (notify is best-effort)."""
    try:
        from telegram_bot import notify_html
        p = proposal['pattern']
        msg = (
            '<b>Role-revision proposal</b>\n'
            f'Trigger: <code>{p["stage"]}</code> dominates '
            f'{p["count"]}/{p["total"]} ({int(p["fraction"]*100)}%)\n'
            f'cohort avg_IS={proposal["avg_is"]} (max {p.get("cohort_max_is")}) '
            f'avg_WF={proposal["avg_wf"]}\n\n'
            'Proposed new Role:\n'
            f'<i>{proposal["proposed_role"][:500]}</i>\n\n'
            'Not applied. Approve by telling Claude "apply the role proposal".'
        )
        notify_html(msg)
    except Exception as e:
        print(f'  [Role] Telegram notify skipped: {e}')


def apply_role_proposal(proposal_path: Optional[str] = None) -> bool:
    """
    Apply a saved Role proposal to thesis.md by swapping the ROLE block.
    Run ONLY after human approval. Uses the newest proposal if path omitted.
    """
    if proposal_path:
        json_path = Path(proposal_path)
        if json_path.suffix != '.json':
            json_path = json_path.with_suffix('.json')
    else:
        if not ROLE_PROPOSALS_DIR.exists():
            print('No .role-proposals directory.')
            return False
        jsons = sorted(ROLE_PROPOSALS_DIR.glob('role_proposal_*.json'))
        if not jsons:
            print('No saved Role proposals.')
            return False
        json_path = jsons[-1]

    if not json_path.exists():
        print(f'Proposal not found: {json_path}')
        return False

    proposal = json.loads(json_path.read_text())
    proposed_role = proposal['proposed_role']

    content = THESIS_MD.read_text()
    s = content.find(ROLE_START_MARKER)
    e = content.find(ROLE_END_MARKER)
    if s == -1 or e == -1:
        print('ERROR: ROLE markers not found in thesis.md')
        return False
    s += len(ROLE_START_MARKER)
    new_content = content[:s] + '\n' + proposed_role.strip() + '\n' + content[e:]
    THESIS_MD.write_text(new_content)
    print(f'  ✓ Applied Role proposal from {json_path.name} to thesis.md')
    return True


# ============================================================================
# MAIN ENTRY POINT
# ============================================================================

# ---- Data-driven diversity steerer (clean era) --------------------------------
# Buckets recent rationales by MECHANISM (under-used families listed FIRST so a mixed
# rationale counts toward the one we want to encourage). Steers the DISTRIBUTION, not
# pass-rate — safe (won't amplify the beta that 'passes'; see thesis-gen-diversity).
_MECH_BUCKETS = [
    ('calendar',      ['month-end', 'turn-of-month', 'day-of-week', 'seasonal', 'rebalanc', 'expiry', 'calendar', 'weekday']),
    ('cross-market',  ['cross-market', 'related instrument', 'divergence', ' vs ', 'spread between', 'lead-lag', 'inter-market', 'intermarket']),
    ('event',         ['nfp', 'cpi release', 'fomc', 'central bank', 'announcement',
                       'surprise release', 'scheduled release', 'post-cpi', 'post-nfp',
                       'high-impact', 'economic release', 'macro release', 'us release',
                       'release calendar', 'event_window', 'days_to_event', 'scheduled us']),
    ('volatility',    ['volatil', 'squeeze', 'compress', 'vol regime', 'atr expansion', 'contraction before']),
    ('flow',          ['order flow', 'order-flow', 'liquidity', 'stop-hunt', 'imbalance', 'spread blow']),
    ('carry/macro',   ['carry', 'yield', 'rate differ', 'policy', 'dxy', ' cpi', 'real yield']),
    ('mean-reversion', ['revert', 'mean-revers', 'overreact', 'fade', 'oversold', 'overbought', 'extreme', 'exhaust']),
    ('trend',         ['trend', 'momentum', 'persist', 'breakout', 'continuation']),
]
_MECH_FAMILIES = [name for name, _ in _MECH_BUCKETS]


def _mechanism_of(rationale: str) -> str:
    r = (rationale or '').lower()
    for name, kws in _MECH_BUCKETS:
        if any(k in r for k in kws):
            return name
    return 'other'


def _mechanism_mix_block(limit: int = 250) -> str:
    """Full-POOL mechanism distribution (clean era) for the Role reviewer. Lets it
    see MONOCULTURE — one mechanism dominating what's GENERATED — which is a
    loosen/diversify blind spot, the mirror of the overfit/one-sided tighten
    signals. Reuses _mechanism_of. Fail-soft to '' (reviewer then skips the
    diversity branch). Uses the POOL, not just failures, because monoculture is
    about what we PRODUCE, not only what dies."""
    if not DB_PATH.exists():
        return ''
    try:
        conn = sqlite3.connect(str(DB_PATH))
        rows = [r[0] for r in conn.execute(
            "SELECT rationale FROM strategies WHERE created_at >= ? AND rationale IS NOT NULL "
            "ORDER BY created_at DESC LIMIT ?", (CLEAN_ERA_START, limit)).fetchall()]
        conn.close()
    except Exception:
        return ''
    rows = [r for r in rows if r and r.strip()]
    if len(rows) < 30:
        return ''
    c = Counter(_mechanism_of(r) for r in rows)
    n = len(rows)
    lines = [f"    {name}: {cnt} ({cnt * 100 // n}%)" for name, cnt in c.most_common()]
    dom, dom_n = c.most_common(1)[0]
    lines.append(f"    -> dominant mechanism = {dom} at {dom_n * 100 // n}% of {n} recent theses "
                 f"(one mechanism >~40% of the POOL = MONOCULTURE, a diversity blind spot)")
    return '\n'.join(lines)


# Saturation v2 (2026-12-08, issue #2 phase 1): the divisor is a PASS RATE with
# a denominator, not a raw count. The v1 curve `2 ** (passes // 2)` damped on
# passes alone, so a bucket generated 640 times that passed 7 times (1.1%) got the
# same treatment as one generated 20 times that passed 2 (10%) — and with 4-6
# passes it reached 8x, which is how `macro` lost 87% of its generation share on
# 7 events while `wild` (292 attempts, 1 pass) was untouched. See the 2026-12-08
# analysis in issue #2.
SATURATION_ALPHA = 25        # pseudo-count: a 2/2 bucket must not look saturated
SATURATION_MIN_GEN = 50      # below this many attempts there is no evidence
SATURATION_MIN_PASSES = 2    # one pass is never a signal
SATURATION_RATIO_FLOOR = 2.0 # must be >=2x the book's base pass rate
SATURATION_CAP = 4           # v1 allowed 8x; 4x is the most 7 events can justify


def _saturation_divisor(passed: int, generated: int = 0,
                        base_rate: float = 0.0) -> int:
    """Rate-based damping divisor for one bucket/instrument, 1 (no damping) .. 4.

    `passed`/`generated` are within the window; `base_rate` is the book-wide pass
    rate over the same window. Shrinkage (alpha) keeps small samples honest, and
    `base_rate <= 0` means there is nothing to compare against — never damp.

    Returns the integer divisor directly (1 = untouched). v1's separate
    `if n >= 2` filter at the call site is gone: the gates live here so both
    callers cannot drift apart.
    """
    passed, generated = int(passed), int(generated)
    if (generated < SATURATION_MIN_GEN or passed < SATURATION_MIN_PASSES
            or base_rate <= 0):
        return 1
    p_hat = (passed + SATURATION_ALPHA * base_rate) / (generated + SATURATION_ALPHA)
    ratio = p_hat / base_rate
    if ratio < SATURATION_RATIO_FLOOR:
        return 1
    d = 2 ** int(math.floor(math.log2(ratio)))
    return max(1, min(SATURATION_CAP, d))


def _bucket_of_slot(label: str) -> str:
    """Map a persisted slot label to its categories/*.md bucket.

    The scheduler labels the standard bucket CREATIVE[n] (see
    auto_research._slot_label), so it needs the same translation here.
    """
    l = (label or '').strip().lower()
    if not l:
        return ''
    if l.startswith('creative'):
        return 'standard'
    return l.split('[')[0].strip()


def compute_saturation(window_days: int = None) -> Dict[str, Any]:
    """Recent pass RATES by bucket, mechanism and instrument, with divisors.

    A pass counts AGAINST future generation share (diversity), the opposite of
    the pass-rate steerer. The unit of damping is a rate, not a count — see
    `_saturation_divisor`. Window keeps it from being an all-time ratchet.

    `bucket_divisor` / `instrument_divisor` keep the v1 key names and are applied
    by `steering.load()`. `mechanism_divisor` is COMPUTED BUT NOT APPLIED (phase 1
    of issue #2): the slot label is a scheduling bucket, and today's data shows
    the same bucket merging different mechanisms (7 macro-slot passes were
    volatility 3 / carry-macro 3 / cross-market 1). Applying a mechanism divisor
    needs a mechanism->bucket mapping and a batch of evidence; until then it is
    recorded so the mapping can be judged on real numbers.

    Fail-soft to {} — generation keeps the previous weights.
    """
    if not DB_PATH.exists():
        return {}
    days = SATURATION_WINDOW_DAYS if window_days is None else int(window_days)
    try:
        with sqlite3.connect(str(DB_PATH)) as conn:
            rows = conn.execute(
                "SELECT instrument, slot_label, rationale, status FROM strategies "
                "WHERE created_at >= date('now', ?)", (f'-{days} day',)).fetchall()
    except Exception:
        return {}
    import steering
    bucket_gen, bucket_pass = Counter(), Counter()
    bucket_mech_pass = defaultdict(Counter)
    mech_gen, mech_pass = Counter(), Counter()
    inst_gen, inst_pass = Counter(), Counter()
    total_rows = total_passes = 0
    for inst, label, rationale, status in rows:
        total_rows += 1
        passed = status in _PASSED_STATUSES
        total_passes += 1 if passed else 0
        bucket = _bucket_of_slot(label)
        mech = _mechanism_of(rationale)
        if bucket in steering.KNOWN_BUCKETS:
            bucket_gen[bucket] += 1
            if passed:
                bucket_pass[bucket] += 1
                bucket_mech_pass[bucket][mech] += 1
        mech_gen[mech] += 1
        if passed:
            mech_pass[mech] += 1
        if inst:
            key = str(inst).strip().upper()
            inst_gen[key] += 1
            if passed:
                inst_pass[key] += 1
    base_rate = (total_passes / total_rows) if total_rows else 0.0

    def _mech_div(m):
        return _saturation_divisor(mech_pass[m], mech_gen[m], base_rate)

    # PHASE 2 (issue #2): a bucket is damped by its own rate AND by the mechanism
    # that dominates ITS passes. No mechanism->bucket table: the co-occurrence in
    # the window IS the mapping, which is why it needs a majority, not a keyword
    # match. Take the MAX, never the product — the same passes would otherwise be
    # charged twice for one concentration.
    #
    # Today's data is the reason for the majority gate: the 7 macro-slot passes
    # split volatility 3 / carry-macro 3 / cross-market 1, so macro keeps its own
    # rate divisor (2x) and inherits nothing from the mechanisms.
    #
    # 2026-12-26 guard: require a STRICT majority (`share > 0.5`) AND at least
    # `SATURATION_MIN_PASSES` passes in that mechanism (`cnt >= 2`), and only
    # inherit a mechanism divisor onto buckets performing at or above the book's
    # base pass rate (`n * total_rows >= total_passes * bucket_gen[b]`).
    # Without this, a 1-vs-1 tie on a cold bucket (`academic`: 2/3,483 = 0.057%
    # vs 0.152% base, 1 carry/macro + 1 trend) arbitrarily picked carry/macro at
    # 50% and damped academic /2 because `macro` had saturated carry/macro.
    slot_only = {b: _saturation_divisor(bucket_pass[b], bucket_gen[b], base_rate)
                 for b in bucket_gen}
    effective, dominant = {}, {}
    for b in bucket_gen:
        n = bucket_pass.get(b, 0)
        eff = slot_only[b]
        if n >= SATURATION_MIN_PASSES:
            mech, cnt = bucket_mech_pass[b].most_common(1)[0]
            share = cnt / n
            if cnt >= SATURATION_MIN_PASSES and share > 0.5:
                m_div = _mech_div(mech)
                at_or_above_base = (total_rows > 0
                                    and n * total_rows >= total_passes * bucket_gen[b])
                if at_or_above_base:
                    eff = max(eff, m_div)
                dominant[b] = {'mechanism': mech, 'share': round(share, 3),
                               'divisor': m_div if at_or_above_base else 1}
        effective[b] = eff

    return {
        'window_days': days,
        'rows_in_window': total_rows,
        'passes_in_window': total_passes,
        'base_rate': base_rate,
        'bucket_passes': dict(bucket_pass),
        'bucket_generated': dict(bucket_gen),
        # 'bucket_divisor' is what steering.load() applies: slot rate + dominant
        # mechanism, strongest evidence wins.
        'bucket_divisor': effective,
        'bucket_divisor_slot_only': slot_only,
        'bucket_dominant_mechanism': dominant,
        'mechanism_passes': dict(mech_pass),
        'mechanism_generated': dict(mech_gen),
        'mechanism_divisor': {m: _mech_div(m) for m in mech_gen},
        'instrument_passes': dict(inst_pass),
        'instrument_generated': dict(inst_gen),
        'instrument_divisor': {i: _saturation_divisor(inst_pass[i], inst_gen[i],
                                                      base_rate)
                               for i in inst_gen},
    }

def write_saturation(window_days: int = None) -> bool:
    """Atomically persist the saturation divisors for steering.load().

    Same telemetry contract as write_steer_families: MUST NOT raise, any failure
    returns False and leaves generation running on the previous/default weights.
    """
    try:
        data = compute_saturation(window_days)
        if not data:
            return False
        path = Path(SATURATION_PATH)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = dict(data)
        payload['ts'] = datetime.now(timezone.utc).isoformat(timespec='seconds')
        tmp = path.with_suffix(path.suffix + '.tmp')
        tmp.write_text(json.dumps(payload, sort_keys=True))
        os.replace(tmp, path)
        return True
    except Exception:
        return False


def write_steer_families(boost, damp, n) -> bool:
    """Atomically persist the diversity steer as structured data for downstream
    consumers (the batch scheduler reads families, not prose). Atomic = write a
    sibling `.tmp` then `os.replace`; the parent dir is created as needed.
    Accounting/telemetry contract (identical to _record_usage in auto_research):
    it MUST NOT raise — any failure returns False and leaves the pipeline running."""
    try:
        path = Path(STEER_FAMILIES_PATH)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            'boost': list(boost),
            'damp': damp,
            'n': int(n),
            'ts': datetime.now(timezone.utc).isoformat(timespec='seconds'),  # UTC, to match usage.jsonl
        }
        tmp = path.with_suffix(path.suffix + '.tmp')
        tmp.write_text(json.dumps(payload))
        os.replace(tmp, path)
        return True
    except Exception:
        return False


def diversity_directive() -> Optional[str]:
    """Data-driven steer: from the CLEAN-ERA mechanism mix, emit one bullet pushing
    the under-used families. Steers the DISTRIBUTION (variety), never pass-rate, so it
    can't amplify beta. Returns None until >=50 clean-era gens accrue (no steering on noise)."""
    if not DB_PATH.exists():
        return None
    try:
        conn = sqlite3.connect(str(DB_PATH))
        rows = [r[0] for r in conn.execute(
            "SELECT rationale FROM strategies WHERE created_at >= ? AND rationale IS NOT NULL",
            (CLEAN_ERA_START,)).fetchall()]
        conn.close()
    except Exception:
        return None
    rows = [r for r in rows if r and r.strip()]
    if len(rows) < 50:
        return None
    from collections import Counter
    c = Counter(_mechanism_of(r) for r in rows)
    n = len(rows)
    top, top_n = c.most_common(1)[0]
    under = [f for f in _MECH_FAMILIES if c.get(f, 0) / n < 0.05]
    if not under:
        return None
    write_steer_families(under[:3], top, n)
    return (f"- Mechanism mix ({n} clean-era gens): {top} {top_n * 100 // n}% dominant; "
            f"under-used [{', '.join(under[:3])}] <5% — generate MORE of those, less {top}.")


def _meta_review_on_cooldown() -> bool:
    """True when a directive refresh ran within META_REVIEW_COOLDOWN_MINUTES."""
    if META_REVIEW_COOLDOWN_MINUTES <= 0:
        return False
    path = Path(META_REVIEW_STAMP_PATH)
    if not path.exists():
        return False
    try:
        age_min = (datetime.now().timestamp() - path.stat().st_mtime) / 60.0
    except OSError:
        return False
    return age_min < META_REVIEW_COOLDOWN_MINUTES


def _record_meta_review_run() -> None:
    """Touch META_REVIEW_STAMP_PATH so subsequent batches observe the cooldown."""
    try:
        path = Path(META_REVIEW_STAMP_PATH)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(datetime.now(timezone.utc).isoformat(timespec='seconds') + '\n')
    except OSError:
        pass


def run_meta_review(trigger_threshold: int = 15, force: bool = False) -> str:
    """
    Run LLM-powered meta-review.
    1. Fetch recent results from DB
    2. Analyze patterns
    3. Try LLM directive generation
    4. Fall back to rule-based on failure
    5. Update program.md
    """
    print(f'[Meta-Review] {datetime.now().isoformat()}')

    # Belt-and-braces with the caller-side freeze in auto_research: an active A/B
    # pins the research directives because this function rewrites the
    # <!-- RESEARCH_PHASE --> block that every thesis prompt splices in.
    ab_reasons = active_ab_flags()
    if ab_reasons:
        print(f'  FROZEN ({", ".join(ab_reasons)}) — a generation A/B is active; '
              'the research directives must not move mid-experiment. No directive written.')
        return ''

    # Saturation damp rides every meta-review, even when the directive itself is
    # skipped below for a thin batch or cooldown: it only moves the next
    # schedule's weights and costs zero LLM tokens.
    if write_saturation():
        print(f'  Saturation updated -> {SATURATION_PATH}')

    if not force and _meta_review_on_cooldown():
        print(f'  On cooldown (<{META_REVIEW_COOLDOWN_MINUTES:g}m since last directive) '
              '— skipping LLM directive refresh.')
        return ''

    # Step 1: Fetch data (wide enough to reflect the overall trend, not 1 batch)
    results = get_recent_results(limit=DIRECTIVE_WINDOW)
    print(f'  Fetched {len(results)} results from DB (window={DIRECTIVE_WINDOW})')

    if len(results) < 5:
        print('  Too few results for meaningful analysis. Skipping.')
        return ''

    # Step 2: Pattern analysis
    analysis = analyze_patterns(results)
    # Wide-window "real edge, blocked only by drawdown" steer (rare/slow to
    # accumulate, so all-history, not the recent window).
    analysis['dd_blocked'] = dd_blocked_families()
    # Step 2b (shadow): four atomic Jev mode probabilities per failed strategy.
    # Logged only -- analysis/gate_counts/directives are untouched until the
    # calibration window closes.
    _jev_rows = record_jev_failure_modes(results)
    if _jev_rows:
        print(f'  Jev category triage (shadow): {_jev_rows} rows -> {JEV_CATEGORY_LOG}')
    print(f'  Pattern analysis: avg_IS={analysis["avg_is"]:.4f} avg_WF={analysis["avg_wf"]:.4f}')
    print(f'  Regime silence: {analysis["regime_silence"]}/{analysis["total"]} | Low IS: {analysis["low_is"]}/{analysis["total"]}')

    # Step 3: Get current directive (avoid repetition)
    current_directive = extract_current_directive()
    if current_directive:
        print(f'  Current directive: {current_directive[:60]}...')

    # Step 4: Try LLM first
    directive = None
    llm_raw = None

    if not META_REVIEW_LLM:
        print('  LLM directive disabled (META_REVIEW_LLM=0) — using deterministic rule-based directive.')
    elif _llm_available():
        print('  Attempting LLM directive generation...')
        llm_prompt = _build_llm_prompt(analysis, current_directive)
        llm_raw = call_llm('REVIEWER_PROMPT', llm_prompt)

        if llm_raw:
            print(f'  LLM raw output: {llm_raw[:100]}...')
            # Parse: expect 3 bullets, each starting with "- "
            bullets = []
            for line in llm_raw.split('\n'):
                line = line.strip()
                if line.startswith('- '):
                    bullets.append(line)
                elif line.startswith('-'):
                    bullets.append('- ' + line[1:].strip())

            # Valid: need at least 2 bullets
            if len(bullets) >= 2:
                directive = '\n'.join(bullets[:3])
                print(f'  LLM generated {len(bullets)} directives')
            else:
                print(f'  LLM returned {len(bullets)} bullets — too few, using fallback')
        else:
            print('  LLM failed — using rule-based fallback')
    else:
        print('  No provider credentials — using rule-based fallback')

    # Step 5: Fallback if no directive
    if not directive:
        print('  Generating rule-based directive...')
        directive = generate_rule_based_directive(analysis)

    # Step 5b: prepend the data-driven diversity steer (clean-era mechanism mix),
    # capping the RESEARCH_PHASE block to 3 bullets total. Safe: steers variety, not
    # pass-rate. No-op until enough clean-era data has accrued.
    div = diversity_directive()
    if div:
        keep = [b for b in directive.split('\n') if b.strip().startswith('-')][:2]
        directive = '\n'.join([div] + keep)
        print(f'  + diversity steer: {div[:72]}...')

    # Step 6: Update research phase block (thesis.md primary, program.md fallback)
    if update_research_phase(directive):
        _record_meta_review_run()
        print(f'  ✓ Research phase updated')
        print(f'  New directive: {directive[:80]}...')
    else:
        print('  ✗ Failed to update research phase')

    # Step 7: (advisory) Propose a Role-section revision IF a systematic failure
    # pattern PERSISTS across multiple batches. Propose-only — never auto-applied.
    # Uses a wider window than the per-batch directive above so a single skewed
    # batch can't trigger a core-prompt change (the 24h cooldown means this fires
    # at most once/day, so it should reflect a stable pattern, not one snapshot).
    if not ROLE_PROPOSAL_ENABLED:
        print('  [Role] auto-proposal paused (ROLE_PROPOSAL=0) — see constant comment.')
    elif _llm_available():
        try:
            role_results = get_recent_results(limit=ROLE_PROPOSAL_WINDOW)
            role_analysis = analyze_patterns(role_results) if len(role_results) >= 5 else analysis
            propose_role_revision(role_analysis)
        except Exception as e:
            print(f'  [Role] proposal step skipped: {e}')

    return directive


def run_role_proposal(force: bool = True) -> Optional[Dict]:
    """
    Manual entry point: analyze recent results and run ONLY the Role-proposal
    step on demand (bypassing the 15-consecutive-failures gate). The dominance
    gate and LLM discretion still apply; force defaults to True so the 24h
    cooldown doesn't block a deliberate test.
    """
    print(f'[Role-Proposal] {datetime.now().isoformat()}')
    results = get_recent_results(limit=ROLE_PROPOSAL_WINDOW)
    print(f'  Fetched {len(results)} results from DB (window={ROLE_PROPOSAL_WINDOW})')
    if len(results) < 5:
        print('  Too few results for meaningful analysis. Skipping.')
        return None
    analysis = analyze_patterns(results)
    pattern = _dominant_failure_pattern(analysis)
    if not pattern:
        gc = analysis.get('gate_counts', {})
        print(f'  No dominant idea-quality pattern (>= {int(ROLE_PATTERN_DOMINANCE*100)}% '
              f'of >=5 failures). gate_counts={gc}')
        return None
    return propose_role_revision(analysis, force=force)


# ============================================================================
# CLI
# ============================================================================

if __name__ == '__main__':
    import sys
    _load_cli_env()
    if '--apply-role-proposal' in sys.argv:
        # Optional explicit path after the flag
        idx = sys.argv.index('--apply-role-proposal')
        path = sys.argv[idx + 1] if len(sys.argv) > idx + 1 else None
        apply_role_proposal(path)
    elif '--propose-role' in sys.argv:
        # Manual on-demand Role proposal (bypasses cooldown; still needs a
        # dominant pattern + LLM PROPOSE verdict).
        run_role_proposal(force=True)
    else:
        run_meta_review(force=True)