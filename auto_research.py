"""
Auto Research: Automated strategy generation + validation loop.
Uses OpenRouter (Gemini Flash / Claude) to generate candidates, then runs them
through the validator, records results, and iterates.

Usage:
    python auto_research.py --target 3 --max-iter 20 --instrument EUR_USD

Or programmatically:
    from auto_research import AutoResearcher
    ar = AutoResearcher(instruments=['EUR_USD'])
    ar.run(target_passed=3, max_iterations=20)
"""

import traceback
import os
import re
import sys
import json
import math
import time
import random
import hashlib
import argparse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Any

import requests

import jev_candidates
import jev_client

import pipeline_utils as pu
from validator import (validate_strategy, apply_remote_result,
                       RemotePayloadError, create_strategy_function,
                       get_dev_window)
from telegram_bot import notify_strategy_passed, notify_research_complete


# ============================================================================
# CONFIGURATION
# ============================================================================


def _load_dotenv() -> None:
    """Delegates to env_loader — this was a third private copy of the same parser
    (see portfolio._load_dotenv). Same semantics: existing env vars win."""
    from env_loader import load_env
    load_env(Path(__file__).parent / '.env')


_load_dotenv()

# Thesis-quality A/B switch (2026-12-20). 1 = bundle: calendar multi-month
# seasonal + cal_month validator, relaxed NNFX pins / half 'none' vol phase,
# wild path-asymmetry, pruned weekday asset concepts. 0 = legacy control.
THESIS_QUALITY_V2 = os.getenv('THESIS_QUALITY_V2', '1') != '0'

OPENROUTER_API_KEY = os.getenv('OPENROUTER_API_KEY', '')
OPENROUTER_BASE = 'https://openrouter.ai/api/v1'

# BytePlus (ModelArk coding plan) — the PAID tier. A model id prefixed 'byteplus:'
# routes to the BytePlus OpenAI-compatible endpoint; everything else stays on
# OpenRouter (the free tier). Keeps one code path, per-model routing.
BYTEPLUS_BASE = os.getenv('BYTEPLUS_BASE_URL', '')
BYTEPLUS_KEY = os.getenv('BYTEPLUS_API_TOKEN', '')
_BYTEPLUS_PREFIX = 'byteplus:'
CLINE_BASE = os.getenv('CLINE_BASE_URL', '')
CLINE_KEY = os.getenv('CLINE_API_TOKEN', '')
_CLINE_PREFIX = 'cline:'
OPENCODE_BASE = os.getenv('OPENCODE_BASE_URL', '')
OPENCODE_KEY = os.getenv('OPENCODE_API_TOKEN', '')
_OPENCODE_PREFIX = 'opencode:'
NINEROUTER_BASE = os.getenv('NINEROUTER_ENDPOINT', '')
NINEROUTER_KEY = os.getenv('NINEROUTER_API_KEY', '')
_NINEROUTER_PREFIX = 'ninerouter:'
# Alibaba Cloud MaaS (compatible-mode/v1) — reasoning models; see the max_tokens
# note at THESIS_SINGLE_MAX_TOKENS, a tight cap is spent on reasoning and returns
# empty content.
ALIBABA_BASE = os.getenv('ALIBABA_BASE_URL', '')
ALIBABA_KEY = os.getenv('ALIBABA_API_TOKEN', '')
_ALIBABA_PREFIX = 'alibaba:'
# DeepSeek first-party (api.deepseek.com) — OpenAI-compatible. The fallback tail
# for every chain: it bills at a 50-75% off-peak discount and routes straight to
# DeepSeek, so it neither competes for the paid gateways' quota nor shares their
# expiry. A model id prefixed 'deepseek:' routes here; the bare ids used by the
# chains (deepseek-chat / deepseek-reasoner) are what the endpoint expects.
DEEPSEEK_BASE = os.getenv('DEEPSEEK_BASE_URL', '')
DEEPSEEK_KEY = os.getenv('DEEPSEEK_API_TOKEN', '')
_DEEPSEEK_PREFIX = 'deepseek:'


def _route_model(model: str, api_key: str = None):
    """(base_url, api_key, clean_model, is_direct) for a model id."""
    if model and model.startswith(_BYTEPLUS_PREFIX):
        return BYTEPLUS_BASE, BYTEPLUS_KEY, model[len(_BYTEPLUS_PREFIX):], True
    if model and model.startswith(_CLINE_PREFIX):
        return CLINE_BASE, CLINE_KEY, model[len(_CLINE_PREFIX):], True
    if model and model.startswith(_OPENCODE_PREFIX):
        return OPENCODE_BASE, OPENCODE_KEY, model[len(_OPENCODE_PREFIX):], True
    if model and model.startswith(_NINEROUTER_PREFIX):
        return NINEROUTER_BASE, NINEROUTER_KEY, model[len(_NINEROUTER_PREFIX):], True
    if model and model.startswith(_ALIBABA_PREFIX):
        return ALIBABA_BASE, ALIBABA_KEY, model[len(_ALIBABA_PREFIX):], True
    if model and model.startswith(_DEEPSEEK_PREFIX):
        return DEEPSEEK_BASE, DEEPSEEK_KEY, model[len(_DEEPSEEK_PREFIX):], True
    return OPENROUTER_BASE, (api_key or OPENROUTER_API_KEY), model, False


# ── Provider circuit breaker ────────────────────────────────────────────────
# Every chain is mirrored across two providers (opencode + cline). Plain
# sequential failover is CORRECT during a provider outage but slow: each call
# re-walks the dead provider's entries first, paying a full timeout per entry.
# The breaker demotes a provider that keeps failing at the TRANSPORT level, so
# the healthy provider is tried first for a cooldown and the outage is paid for
# once instead of on every call.
_PROVIDER_TRIP_THRESHOLD = 3     # consecutive provider-level failures to trip
_PROVIDER_COOLDOWN = 300         # seconds a tripped provider stays demoted
_PROVIDER_HEALTH: Dict[str, Dict[str, float]] = {}   # prefix -> {fails, until}


def _provider_of(model: str) -> str:
    """The provider prefix of a chain entry ('opencode:', 'cline:', ...)."""
    for p in (_BYTEPLUS_PREFIX, _CLINE_PREFIX, _OPENCODE_PREFIX, _NINEROUTER_PREFIX,
              _ALIBABA_PREFIX, _DEEPSEEK_PREFIX):
        if model and model.startswith(p):
            return p
    return 'openrouter:'


def _is_provider_level_err(err: str) -> bool:
    """True only for failures that indict the PROVIDER, not the model.

    Empty content, JSON parse failures and model errors are MODEL-level: one bad
    generation must never sideline a provider that is answering fine. Only
    transport failures (timeout / connection / 5xx / 429) count toward a trip.
    """
    e = (err or '').lower()
    if ('empty content' in e or 'failed to parse' in e or 'model error' in e
            or 'prompt too large' in e or 'not set' in e):
        return False
    return ('timeout' in e or 'connection' in e or 'remotedisconnected' in e
            or 'api error' in e or 'request error' in e
            or ' 429' in e or 'http 5' in e)


def _record_provider_result(model: str, ok: bool, err: str = None) -> None:
    """Feed one call outcome into the breaker."""
    prov = _provider_of(model)
    st = _PROVIDER_HEALTH.setdefault(prov, {'fails': 0, 'until': 0.0})
    if ok:
        if st['fails'] or st['until']:
            print(f'  [Provider] {prov.rstrip(":")} healthy again', flush=True)
        st['fails'], st['until'] = 0, 0.0
        return
    if not _is_provider_level_err(err):
        return                                   # model-level — provider not blamed
    st['fails'] += 1
    if st['fails'] >= _PROVIDER_TRIP_THRESHOLD and time.time() >= st['until']:
        st['until'] = time.time() + _PROVIDER_COOLDOWN
        print(f'  [Provider] {prov.rstrip(":")} tripped after {int(st["fails"])} '
              f'transport failures — demoted for {_PROVIDER_COOLDOWN}s', flush=True)


def _chain_order(models):
    """Chain reordered so tripped providers go LAST (stable within each group).

    Never drops an entry. If every provider is tripped, or none is, the order is
    returned unchanged — so there is no 'all models skipped' failure mode and the
    cooldown expiring naturally re-promotes the provider for a half-open probe.
    """
    now = time.time()
    healthy, tripped = [], []
    for m in models:
        (tripped if _PROVIDER_HEALTH.get(_provider_of(m), {}).get('until', 0.0) > now
         else healthy).append(m)
    if not tripped or not healthy:
        return list(models)
    print(f'  [Provider] chain reordered — {healthy[0]} first, '
          f'{len(tripped)} demoted entr{"y" if len(tripped) == 1 else "ies"} last', flush=True)
    return healthy + tripped


# ── Reasoning effort cap ────────────────────────────────────────────────────
# The opencode/cline gateways proxy DeepSeek reasoning models that, left
# uncapped, burn 50k+ chain-of-thought tokens into reasoning_content BEFORE the
# first answer token — so an answer-sized max_tokens budget is spent entirely on
# reasoning and returns finish_reason=length with content=''. Measured
# 2026-07-23: deepseek-v4-pro at max_tokens=12000 hit length with 0 content every
# call. `reasoning:{effort:'low'}` (object form) is honored by the gateway and
# drops it to ~5k completion tokens with a clean finish=stop; `reasoning_effort:
# 'none'` 400s upstream and `{enabled:false}` is ignored — so 'low' is the lever.
# Applies only to gateway-proxied providers (opencode/cline); '' disables.
REASONING_EFFORT = os.getenv('REASONING_EFFORT', 'low').strip()
_REASONING_PROVIDERS = (_OPENCODE_PREFIX, _CLINE_PREFIX)

# Not every gateway-proxied model accepts the field. Measured 2026-07-24:
# opencode:glm-5.2 400s on 100% of requests carrying `reasoning`, with an opaque
# body ("Error from provider (Console Go): Upstream request failed") that never
# names the field. glm-5.2 leads the CODEGEN and CRITIQUE chains, so every call
# opened with a guaranteed 400 and fell through to slow models — batches went
# from 31 iterations in ~25 min to hitting the 2 h watchdog at ~20 iterations.
# Rejections are learned at runtime and remembered process-wide, so a model pays
# the wasted round-trip once per batch instead of once per call.
_REASONING_UNSUPPORTED = set()


def _mark_reasoning_unsupported(model: str):
    """Remember that `model` 400s when sent the `reasoning` field."""
    if model and model not in _REASONING_UNSUPPORTED:
        _REASONING_UNSUPPORTED.add(model)
        print(f'  [Reasoning] {model} rejects the reasoning field — '
              f'omitting it for the rest of this batch', flush=True)


# Per-model reasoning-effort overrides. REASONING_EFFORT is the global default
# for every gateway model; this lets a specific model diverge. Format (comma sep):
#   REASONING_EFFORT_OVERRIDES=opencode:deepseek-v4-flash=none,opencode:foo=low
# An empty value (…=) omits the field entirely for that model. Keys are the
# PREFIXED chain ids. Measured 2026-07-24: flash accepts effort:none cleanly (no
# 400 in 9 calls, 8/8 valid, marginally faster/leaner than low) — the pro-era
# note above (none 400s) does NOT apply to flash on the current gateway.
def _parse_reasoning_overrides(raw: str) -> dict:
    out = {}
    for pair in raw.split(','):
        pair = pair.strip()
        if not pair or '=' not in pair:
            continue
        mdl, _, eff = pair.partition('=')
        out[mdl.strip()] = eff.strip()
    return out


_REASONING_OVERRIDES = _parse_reasoning_overrides(os.getenv('REASONING_EFFORT_OVERRIDES', ''))


def _alibaba_thinking_off(model: str) -> dict:
    """Extra payload fields that switch an Alibaba MaaS model out of thinking mode.

    Alibaba's compatible-mode models emit `reasoning_content` BEFORE any answer
    token, and max_tokens is a budget over both — so deepseek-v4-pro-0813 spends
    the whole thesis (2500) and even the codegen (12000) budget reasoning and
    returns finish_reason=length with empty content. `reasoning` (the OpenRouter
    cap field) is not understood here; `enable_thinking: false` is. Set
    ALIBABA_THINKING=1 to keep thinking on (then raise max_tokens accordingly).
    """
    if not (model or '').startswith(_ALIBABA_PREFIX):
        return {}
    if os.getenv('ALIBABA_THINKING', '').strip() in ('1', 'true', 'yes'):
        return {}
    return {'enable_thinking': False}


def _deepseek_thinking_off(model: str) -> dict:
    """Payload field that disables DeepSeek first-party thinking mode.

    DeepSeek's api.deepseek.com models (deepseek-flash AND deepseek-v4-pro) emit
    `reasoning_content` BEFORE the answer, and max_tokens is a single budget over
    both — so an answer-sized budget returns finish_reason=length with content=''.
    The correct toggle is `{"thinking": {"type": "disabled"}}` (NOT `enable_thinking`,
    which is Alibaba's field and is silently IGNORED here — measured 2026-09-12:
    codegen still emitted 6613 reasoning tokens with enable_thinking:false). With
    thinking disabled, reasoning_tokens=0 and completion collapses to the answer.

    This applies to EVERY leg, codegen included. An earlier version kept thinking ON
    for codegen on the theory that its CoT prevented a signal-density retry storm;
    the billing data disproved that (2026-09-15 analysis of usage.jsonl). Density
    failures ("min 5 needed") run at the SAME rate per iteration either way
    (0.29 OFF / 0.22 OFF / 0.24 ON); the real call-count explosion was the
    broken-provider night at 2.96 codegen calls/iteration, a config fault. Meanwhile
    thinking-ON codegen cost 1.8x more per iteration ($0.0023 vs $0.0012) and 23% of
    its calls hit finish_reason=length with the CoT eating the whole token budget.
    Set DEEPSEEK_THINKING=1 to force thinking on EVERYWHERE (then raise max_tokens).

    Also covers `ninerouter:` legs: the `codegen` combo serves ds/deepseek-flash
    first-party and passes the field through (measured 2026-09-16 on the codegen
    prompt: reasoning_tokens 1345 -> 0, completion 2381 -> 643, 8.0s -> 2.7s).
    ponytail: assumes that combo stays DeepSeek-backed — drop _NINEROUTER_PREFIX
    here if it is repointed at a non-DeepSeek model.

    ponytail: the combo is equivalent to direct FIRST-PARTY for thinking only, NOT
    for instruction fidelity. Measured 2026-09-17: the same ~13.4k-char codegen
    prompt costs 3,779 prompt tokens on api.deepseek.com and 6,442 through the
    `codegen` combo, and promoting that combo to the chain head took hard Errors
    from 0.50 to 5.48 per batch and Fidelity-lost from 0 to 40 theses/night (20 of
    those claimed "syntactically broken" and 0 of the 20 failed to compile). A combo
    is a wrapper, not a pipe: measure Errors/batch and Fidelity-lost on it before it
    becomes a chain head.

    Per-leg escapes, so turning CoT back on for one route does not turn it on for
    the other: NINEROUTER_THINKING=1 leaves 9router thinking (its own combo config
    then governs); DEEPSEEK_THINKING=1 leaves it on for api.deepseek.com legs and,
    being the older global, ALSO covers ninerouter.
    """
    m = model or ''
    truthy = ('1', 'true', 'yes')
    if m.startswith(_NINEROUTER_PREFIX):
        if os.getenv('NINEROUTER_THINKING', '').strip().lower() in truthy:
            return {}
    elif not m.startswith(_DEEPSEEK_PREFIX):
        return {}
    if os.getenv('DEEPSEEK_THINKING', '').strip().lower() in truthy:
        return {}
    return {'thinking': {'type': 'disabled'}}


def _reasoning_param(model: str):
    """The `reasoning` payload field for a chain entry, or None to omit it.

    Keyed on the ORIGINAL prefixed model id (before _route_model strips it), so
    call it with the chain entry, not the cleaned model name.
    """
    if (not model or not model.startswith(_REASONING_PROVIDERS)
            or model in _REASONING_UNSUPPORTED):
        return None
    effort = _REASONING_OVERRIDES.get(model, REASONING_EFFORT)
    if effort:
        return {'effort': effort}
    return None


# Thesis generation.
#
# EXPERIMENT (2026-05-26): swapped primary to deepseek-v4-flash:free to compare
# thesis quality / JSON reliability / fallback rate.
# REVERTED (2026-06-01): deepseek-v4-flash:free returned HTTP 429 on 53/53
# batches on 2026-05-31 — a 100% fallback rate, so every thesis was actually
# generated by gpt-oss-120b anyway (just after a wasted 429 + retry per batch).
# 2026-06-28: deepseek-v4-flash (PAID) leads THESIS for reliability — paid models route to
# paid providers with real capacity, so no free-tier upstream 429s (fully-free cascaded to
# ~26 errors/batch). v4-flash is the cheap paid model that ran thesis primary for weeks (~26k
# calls); thesis is one batched call/batch so cost is small. Free + deepseek-chat back it up;
# CODE is gpt-oss:free-led + paid deepseek-chat backstop below.
def _configured_models(*models):
    """Filter a raw model list: drop empty entries and tokens ending with ':'
    (an unresolved `cline:`/`ninerouter:` prefix with no model after it)."""
    return [m for m in models if m and not m.endswith(':')]


def _parse_model_chain(env_var, default):
    """Parse a comma-separated model chain from an env var into a clean list.

    Values look like: THESIS_MODELS=cline:foo,byteplus:bar,ninerouter:thesis
    Returns the default when the env var is unset or effectively empty. Trims
    whitespace per entry and drops empty entries and entries ending with ':'
    after trim (so a bare `cline:` from an unresolved token is skipped). Falls
    back to the default when filtering leaves nothing, so a misconfigured env
    can never produce an empty chain. Stdlib only — no new dependency.
    """
    raw = os.environ.get(env_var, '').strip()
    if not raw:
        return list(default)
    out = []
    for part in raw.split(','):
        part = part.strip()
        if part and not part.endswith(':'):
            out.append(part)
    return out if out else list(default)


_DEFAULT_THESIS_MODELS = _configured_models(
    'byteplus:deepseek-v4-flash',
    f"cline:{os.getenv('CLINE_THESIS_MODEL', os.getenv('CLINE_MODEL', ''))}",
    f"ninerouter:{os.getenv('NINEROUTER_THESIS_MODEL', 'thesis')}",
)
# THESIS_MODELS is the env-configured chain (THESIS_MODELS=a,b,c) — the single
# source both the batch + single-thesis cascades iterate. The legacy
# THESIS_MODEL/THESIS_FALLBACK/THESIS_FINAL_FALLBACK aliases below are derived
# from it for back-compat with code/tests that index them directly.
THESIS_MODELS = _parse_model_chain('THESIS_MODELS', _DEFAULT_THESIS_MODELS)
THESIS_MODEL = THESIS_MODELS[0]
THESIS_FALLBACK = THESIS_MODELS[1] if len(THESIS_MODELS) > 1 else THESIS_MODELS[0]
THESIS_FINAL_FALLBACK = THESIS_MODELS[-1] if len(THESIS_MODELS) > 1 else THESIS_MODELS[0]
# Budget for a SINGLE thesis (the per-iteration regeneration path). Sized for
# reasoning + answer, not the answer alone — see SELF_CRITIQUE_MAX_TOKENS below
# for the mechanism.
THESIS_SINGLE_MAX_TOKENS = 2500

# Self-critique gate: a reflection pass run AFTER a thesis passes structural
# validation and BEFORE code-gen, so flawed designs don't burn code-gen +
# validation compute. It enforces the DESIGN principles already in the role
# prompt — catching the failure modes a strict *backtest* validator cannot see
# and that have repeatedly required manual rejection on review (post-hoc
# mechanism, thesis↔logic contradiction, circular regime gate, look-ahead
# shape). It is NOT a performance predictor and never sees validation scores,
# so it cannot optimise toward the validator. Deliberately conservative (reject
# only on a clear fatal flaw; pass when in doubt) and fail-open (any LLM/parse
# error → pass, so a flaky API never starves the batch).
# OFF BY DEFAULT (2026-12-19): measured over the last 7 days this LLM gate cost
# 20.8M tokens for 83 rejects / 4,024 calls (~4.4k prompt tokens per verdict,
# ~5x the codegen cost each reject prevented). The deterministic thesis
# validation, pin check and bleed guard already run before codegen. Re-enable
# for a control experiment with SELF_CRITIQUE_ENABLED=1.
SELF_CRITIQUE_ENABLED = os.getenv('SELF_CRITIQUE_ENABLED', '0') == '1'
# The post-codegen LLM fidelity judge is also off by default for the same
# measured reason (16.3M tokens / 3,863 calls, ~7% reject rate). The free
# deterministic pin check in _fidelity_verdict always runs.
FIDELITY_CRITIQUE_ENABLED = os.getenv('FIDELITY_CRITIQUE_ENABLED', '0') == '1'
# Budget covers reasoning tokens, not just the answer. The opencode models emit
# their chain of thought into reasoning_content first; _chat_content reads only
# content, so a budget sized for the answer alone returns '' with
# finish_reason=length and the model is scored as a hard failure. Measured
# 2026-07-23: minimax-m3 fails this gate at 400, passes at 2000.
SELF_CRITIQUE_MAX_TOKENS = 2000
# ...but that headroom is only needed where the chain of thought CANNOT be turned
# off. Alibaba models get enable_thinking:false (see _alibaba_thinking_off), so
# they emit the answer directly — measured 2026-08-22 over 24 control-set calls,
# qwen3.7-plus averaged ~30 completion tokens and qwen3.6-flash ~60. Against that,
# a 2000 budget does nothing except let a rambling model burn 2000 tokens before
# returning finish_reason=length with empty content (observed in production: one
# call in five, 3,551 tokens for no verdict). 300 is ~5-10x the typical answer and
# caps that waste at ~15% of what it was. Non-thinking-off models keep 2000.
SELF_CRITIQUE_MAX_TOKENS_NO_THINK = 700
# 2026-10-01: the head is now ninerouter:critique (deepseek combo, thinking
# off). It writes a sentence of preamble, then the JSON; at 300, 7 of 594
# overnight verdicts were cut mid-object -> parse failure -> fail-open. 700
# leaves room for the preamble plus a long reason while still bounding waste.

# Prompt-size guard for every call_openrouter request. WAS 12,000 until
# 2026-10-06: the shared thesis system block grew to ~7.8k and the heaviest
# 5-item user chunk (GAP + ACADEMIC constraints, novelty-avoid block, failure
# context) to ~4.0-4.3k, so every batch-thesis chunk landed at 12,007-12,131
# and all four models refused the whole sub-batch client-side (0/31 batch
# theses; per-iteration fallback regenerated at ~11,992). 14,000 restores
# ~1.9k of headroom; tests/test_category_files.py still fails first on creep.
# Override per-deploy with PROMPT_TOKEN_LIMIT.
# Raised 14,000 -> 16,000 (2026-12-22): static constraint-library blocks for the
# six fixed-base families live once in the cached system prompt and moved their
# text out of every user chunk; the remaining user payload + system estimate
# peaked at 14,230 on the heaviest chunk.
PROMPT_TOKEN_LIMIT = int(os.getenv('PROMPT_TOKEN_LIMIT', '16000'))


def _critique_max_tokens(model: str) -> int:
    """Token budget for one critique call, by whether the model will ramble."""
    return (SELF_CRITIQUE_MAX_TOKENS_NO_THINK
            if (_alibaba_thinking_off(model) or _deepseek_thinking_off(model))
            else SELF_CRITIQUE_MAX_TOKENS)
# INDEPENDENCE RULE (2026-08-09): the critique head must never equal the THESIS head.
# It silently did for an unknown period — .env pinned CRITIQUE_MODELS and THESIS_MODELS
# to the SAME byteplus:deepseek-v4-flash, so the generator graded its own theses, while
# this comment still described a deepseek-chat setup that no longer existed. .env is
# untracked, so the drift left no history and nothing failed loudly. Now glm-5.2 (a
# different family) with v4-flash demoted to fallback. Re-qualify any change with
# scripts/critique_control.py, and read its docstring first: the set proves ABSENCE OF
# OVER-REJECTION, it does not rank models (its one discriminating case is unstable at
# temperature 0). A gate that over-rejects starves generation silently, which is the
# expensive direction; picking a "smarter" grader on a 6-case sample is not supported.
#
# Historical: self-critique moved OFF gpt-oss:free 2026-06-30
# to de-conflict the single working free model: gpt-oss was triple-booked (code-gen +
# 527 self-critiques/day + meta-review) and 429ing, pushing code-gen onto the paid
# backstop. Self-critique is a SMALL prompt, so cheap-paid here is nearly free and it
# frees gpt-oss's free quota for the expensive code-gen prompt. deepseek-chat verified
# 4/4 on the control set (passes valid MR+macro, rejects circular+look-ahead, all
# parseable); nemotron:free FAILED (3/4 unparseable -> fail-open would disable the
# gate) and v4-flash over-rejected valid macro. gpt-oss:free is the free fallback on a
# rare deepseek miss, then fail open — so a hiccup can never starve the batch.
_DEFAULT_CRITIQUE_MODELS = _configured_models(
    'byteplus:deepseek-v4-flash',
    f"cline:{os.getenv('CLINE_CRITIQUE_MODEL', os.getenv('CLINE_MODEL', ''))}",
    f"ninerouter:{os.getenv('NINEROUTER_CRITIQUE_MODEL', 'critique')}",
)
# CRITIQUE_MODELS is the env-configured chain (CRITIQUE_MODELS=a,b,c). The
# self-critique gate iterates this list directly; SELF_CRITIQUE_MODELS and
# SELF_CRITIQUE_MODEL are kept as aliases for back-compat.
CRITIQUE_MODELS = _parse_model_chain('CRITIQUE_MODELS', _DEFAULT_CRITIQUE_MODELS)
SELF_CRITIQUE_MODELS = CRITIQUE_MODELS
SELF_CRITIQUE_MODEL = CRITIQUE_MODELS[0]
# Greedy decoding (temp 0) — this is a binary judgment gate, not a creative task,
# so we want the single most-likely verdict, not sampled variety. Verified to make
# every clear-cut control case fully consistent (8/8 across all genuine flaws and
# blessed regime detectors). NOTE: one narrow construct — a positive `.shift(n)`
# in a filter — remains a stubborn conservative over-reject (gpt-oss strongly
# priors `.shift` → look-ahead; a worked prompt example did NOT move it and risked
# anchoring, so it was dropped). That miss is in the safe direction (the idea just
# returns to the pool) and is accepted rather than over-tuned.
SELF_CRITIQUE_TEMPERATURE = 0.0

# Jev near-duplicate triage, pre-codegen (2026-10-XX). The fingerprint guard
# catches an EXACT re-proposal; it cannot see a 20-bar Donchian momentum thesis
# as the same idea as a 25-bar one. Jev judges the thesis TEXT against a cheap
# shortlist (jev_candidates) and returns probabilities per candidate plus one
# Choice pick; the bands below live in code, never in prose. Shadow by default:
# log every decision alongside the fingerprint result, block nothing, and only
# flip JEV_TRIAGE_MODE=enforce once the >BLOCK calls agree with what a human
# would call a near-duplicate (see jev_client.summarize_shadow_log).
JEV_DUP_BLOCK = float(os.getenv('JEV_DUP_BLOCK', '0.70'))
JEV_DUP_REVIEW = float(os.getenv('JEV_DUP_REVIEW', '0.45'))
JEV_TRIAGE_LOG = os.getenv(
    'JEV_TRIAGE_LOG', os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                   '.auto-research-logs', 'jev_triage.jsonl'))
# Novelty feedback: feed the most recent near-duplicates back into the batch
# thesis prompt so the generator stops restating the same mechanisms in new
# words (74% of one night's theses landed in Jev's block band, and the matches
# were genuine). Capped and truncated on purpose: a previous "recently generated
# macro theses" block was removed 2026-09-15 because it pushed the tightest chunk
# over call_openrouter's prompt-token (then 12k, now PROMPT_TOKEN_LIMIT) guard and silently killed whole chunks, so
# this one is size-checked per chunk and dropped rather than allowed to fail it.
JEV_NOVELTY_FEEDBACK = os.getenv('JEV_NOVELTY_FEEDBACK', '1') != '0'
JEV_NOVELTY_MAX = int(os.getenv('JEV_NOVELTY_MAX', '6'))
JEV_NOVELTY_CHAR_CAP = int(os.getenv('JEV_NOVELTY_CHAR_CAP', '110'))
JEV_NOVELTY_TOKEN_HEADROOM = int(
    os.getenv('JEV_NOVELTY_TOKEN_HEADROOM', str(PROMPT_TOKEN_LIMIT - 500))
)
# Regenerate-on-block: when Jev flags a thesis as a near-duplicate, ask for a
# DIFFERENT mechanism for the same slot instead of just skipping it. Measured
# 2026-10-02 on a 70-row labelled sample: block-band precision 40/40, so the flag
# is right, but 74% of volume landed there -- skipping at that rate starves the
# loop, while novel mechanisms are what the loop actually needs. One extra small
# thesis call per blocked slot; fail-open to the old behaviour.
JEV_NOVELTY_REGEN = os.getenv('JEV_NOVELTY_REGEN', '1') != '0'
# Randomized control for novelty re-roll, same reasoning as the repair holdout:
# 'block, no regen' (n=778) is the BEST cohort (46% IS>=0.3, med 0.267) while
# 'regen' (n=248) is near the worst (31%, med 0.103) -- consistent with rewriting
# hurting, but both cohorts are self-selected. Hold back this fraction of
# block-band theses UNROllED and log them, so the comparison becomes causal.
JEV_NOVELTY_HOLDOUT = float(os.getenv('JEV_NOVELTY_HOLDOUT', '0.2'))
# Defect repair: Jev names a DOMINANT defect (fidelity/regime/mechanism) with a
# Choice probability. When it is confident, repair the thesis once before codegen
# instead of paying self-critique + codegen + validation on a thesis the judge
# already identified. A deterministic regex guard was tried first (rationale must
# contain a directional term): measured 29% precision against Jev's fidelity flag,
# too weak to ship, so the judge that actually measures the defect drives this.
JEV_DEFECT_REPAIR = os.getenv('JEV_DEFECT_REPAIR', '1') != '0'
JEV_DEFECT_REPAIR_P = float(os.getenv('JEV_DEFECT_REPAIR_P', '0.7'))
# Per-type bars, measured 2026-10-05 over 2972 theses with strengths:
#   mechanism median 0.75, fires >=0.7 in 53% -- saturated, so its "flag" is the
#   norm rather than a signal; raised to 0.9. density median 0.25, fires >=0.7 in
#   0% -- inert at the global bar, and never-fires is the top IS=0 cause, so it
#   is lowered to 0.4. fidelity (median 0.63, 36%) and regime (0.11, 2%) keep 0.7.
# Randomized control for repair. The cohorts so far are self-selected (a thesis is
# repaired because it was flagged), so 'repaired vs proceed' cannot separate
# 'rewriting helps' from 'flagged theses were worse'. Hold back this fraction of
# would-be repairs UNREPAIRED and log them; repaired vs held-out is then a real
# comparison. 0 disables the holdout (old behaviour).
JEV_DEFECT_REPAIR_HOLDOUT = float(os.getenv('JEV_DEFECT_REPAIR_HOLDOUT', '0.2'))
JEV_DEFECT_REPAIR_P_BY_TYPE = {
    'fidelity': float(os.getenv('JEV_DEFECT_REPAIR_P_FIDELITY', '0.7')),
    'regime': float(os.getenv('JEV_DEFECT_REPAIR_P_REGIME', '0.7')),
    'density': float(os.getenv('JEV_DEFECT_REPAIR_P_DENSITY', '0.4')),
    'mechanism': float(os.getenv('JEV_DEFECT_REPAIR_P_MECHANISM', '0.9')),
}
# mechanism DROPPED 2026-10-08. Even at its 0.9 bar it fired on 1055/2630 theses
# (40% of everything generated) because `mechanism_named` is near-zero in most
# rationales, i.e. the question saturates instead of discriminating. Its repaired
# cohort was also the weakest (26% IS>=0.3, 47% IS=0). Re-enable only with a
# question that separates (see JEV_DEFECT_REPAIR_P_BY_TYPE for the old bar).
JEV_DEFECT_REPAIRABLE = ('fidelity', 'regime', 'density')


# What "fix it" means per defect. A single generic brief told the model to make
# entry/exit match the mechanism, which is wrong for density: the mechanism is
# fine, it just trades too rarely. Each repairable defect gets its own ask.
_DEFECT_REPAIR_BRIEF = {
    'fidelity': ('the rationale, entry and exit must express the SAME economic '
                 'mechanism and the SAME directional prediction'),
    'regime': ('the filter adds no state the entry did not already require; make '
               'the regime gate measure a DIFFERENT, independent quantity'),
    'mechanism': ('the rationale names no real economic driver; name the '
                  'counterparty/flow and why it moves price'),
    'density': ('the design will not trade often enough to score; widen the entry '
                '(fewer simultaneous AND conditions, looser thresholds) while '
                'keeping the same mechanism'),
}


def _novelty_holdout(roll: float = None) -> bool:
    """True -> leave this block-band thesis as-is (control), skip divergence.

    `roll` injectable so the branch is testable without patching random.
    """
    if JEV_NOVELTY_HOLDOUT <= 0 or not JEV_NOVELTY_REGEN:
        return False
    r = random.random() if roll is None else roll
    return r < JEV_NOVELTY_HOLDOUT


def _repair_holdout(rep, roll: float = None) -> bool:
    """True when this repair is held back as the randomized control.

    `roll` is injectable so the decision is testable without patching random.
    """
    if not rep or JEV_DEFECT_REPAIR_HOLDOUT <= 0:
        return False
    r = random.random() if roll is None else roll
    return r < JEV_DEFECT_REPAIR_HOLDOUT


def _defect_repair_wanted(defects: dict, route, threshold: float = None):
    """(defect, probability) when the judge named a repairable dominant defect.

    Blocked duplicates are excluded: they are re-rolled by novelty regen instead,
    and two rewrites of the same thesis in one iteration waste a call each.
    """
    if not JEV_DEFECT_REPAIR or route == 'block':
        return None
    d = defects or {}

    def bar(kind):
        if threshold is not None:
            return threshold
        return JEV_DEFECT_REPAIR_P_BY_TYPE.get(kind, JEV_DEFECT_REPAIR_P)

    # Prefer the per-type strengths (polarity already resolved in code); the
    # Choice confidence is a weaker, often-diffuse fallback. A type is eligible
    # only above ITS OWN bar, because the strengths are not on a common scale.
    cands = [(k, float(v)) for k, v in (d.get('strengths') or {}).items()
             if k in JEV_DEFECT_REPAIRABLE and isinstance(v, (int, float))]
    eligible = [(k, v) for k, v in cands if v >= bar(k)]
    if eligible:
        return max(eligible, key=lambda kv: kv[1])
    dom = d.get('dominant_defect')
    p = d.get('dominant_probability')
    if dom in JEV_DEFECT_REPAIRABLE and isinstance(p, (int, float)) and p >= bar(dom):
        return dom, float(p)
    return None


def _jev_avoid_mechanisms(limit=None):
    """Recent near-duplicate rationales, newest first, deduped and truncated.

    Reads the shadow log the previous batches wrote. Empty when Jev is off,
    feedback is disabled, or there is no log yet -- so the first batch is
    unaffected and a broken log can never starve generation.
    """
    if not (JEV_NOVELTY_FEEDBACK and jev_client.JEV_ENABLED):
        return []
    if globals().get('_AB_NOVELTY_AVOID') is False:
        return []          # control arm of the novelty-AVOID A/B: block withheld
    limit = limit or JEV_NOVELTY_MAX
    rows = []
    try:
        with open(JEV_TRIAGE_LOG) as fh:
            for line in fh:
                try:
                    rows.append(json.loads(line))
                except Exception:
                    pass
    except OSError:
        return []
    out, seen = [], set()
    for r in reversed(rows):
        if r.get('route') not in ('block', 'review'):
            continue
        rationale = str((r.get('thesis') or {}).get('rationale') or '').strip()
        key = re.sub(r'[^a-z0-9]', '', rationale.lower())[:60]
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(rationale[:JEV_NOVELTY_CHAR_CAP])
        if len(out) >= limit:
            break
    return out


def _jev_avoid_block():
    """Prompt fragment, or '' when there is nothing to avoid."""
    avoid = _jev_avoid_mechanisms()
    if not avoid:
        return ''
    return ("\nAVOID -- these mechanisms were just proposed and flagged as "
            "near-duplicates. Do NOT restate them in new words; pick a different "
            "mechanism:\n" + "\n".join(f"- {a}" for a in avoid) + "\n")

def _jev_dup_route(jev: dict):
    """Map one Jev verdict to ('block'|'review'|'proceed', match_id, probability).

    Choice-with-'unclear' means "matches nothing here" and proceeds even if some
    Noul pair scored high — that is the escape hatch doing its job. A named
    Choice pick combined with its Noul probability drives the bands.
    """
    if not jev.get('available'):
        return 'proceed', None, None
    noul = jev.get('noul') or {}
    closest = jev.get('closest')
    if closest in (None, 'unclear'):
        # Escape hatch: the judge saw every option and named none. Proceed even
        # if some Noul pair scored high -- forcing a label here is the documented
        # recruiter-dedupe failure.
        return 'proceed', None, (max(noul.values()) if noul else None)
    else:
        cid = closest
        p = noul.get(closest, jev.get('closest_probability'))
    if not isinstance(p, (int, float)):
        return 'proceed', cid, None
    if cid and p > JEV_DUP_BLOCK:
        return 'block', cid, float(p)
    if p >= JEV_DUP_REVIEW:
        return 'review', cid, float(p)
    return 'proceed', cid, float(p)


# Data-grounded thesis generation (2026-06-16): feed each item the instrument's
# MEASURED in-sample structure (autocorrelation, efficiency ratio, vol clustering,
# skew, calendar) so the model designs FOR the data instead of recalling a
# textbook pattern, and reject theses whose core assumption contradicts the
# measurement. Computed on the dev window only (no holdout leak) and fully
# fail-soft. Default OFF — the feature stays inactive until either explicitly
# enabled (FINGERPRINT_ENABLED=1) or chosen per-batch by the A/B controller below.
FINGERPRINT_ENABLED = os.environ.get('FINGERPRINT_ENABLED', '1') != '0'  # on by default — DRIVEN graduated 2026-06-18


def _fp_compact(instrument: str, granularity: str) -> str:
    """Compact measured-structure line for a batch item, or '' (fail-soft)."""
    if not FINGERPRINT_ENABLED:
        return ''
    try:
        import fingerprint
        return fingerprint.format_compact(
            fingerprint.compute_fingerprint(instrument, granularity or 'D'))
    except Exception:
        return ''


def _driven_for_batch(n: int, ratio: float) -> bool:
    """Deterministic Bresenham / largest-remainder split: returns True (DRIVEN) for
    `ratio` fraction of batches, kept temporally interleaved rather than blocked into
    long single-arm runs. ratio=0.5 -> N,D,N,D...  ratio=0.7 -> 7 DRIVEN / 3 NORMAL
    per 10 (spread F,T,T,F,T,T,F,T,T,T). Clamped to [0,1]."""
    ratio = min(1.0, max(0.0, ratio))
    return (int((n + 1) * ratio) - int(n * ratio)) > 0


def _ab_select_fingerprint_arm() -> bool:
    """A/B controller (active only when AB_TEST_FINGERPRINT=1): alternate the
    data-grounded arm per batch via a persistent counter and append the arm +
    timestamp to .ab_test/ledger.jsonl, so the two arms' IS-score distributions
    can be split by created_at afterward. Returns the arm (True=fingerprint on).
    Best-effort — any error defaults the batch to the OFF (control) arm."""
    import json
    from pathlib import Path
    n = 0
    try:
        d = Path(__file__).parent / '.ab_test'
        d.mkdir(exist_ok=True)
        cf = d / 'counter'
        try:
            n = int(cf.read_text().strip())
        except Exception:
            n = 0
        cf.write_text(str(n + 1))
        try:
            ratio = float(os.environ.get('AB_DRIVEN_RATIO', '0.5'))
        except Exception:
            ratio = 0.5
        ratio = min(1.0, max(0.0, ratio))
        driven = _driven_for_batch(n, ratio)
        with open(d / 'ledger.jsonl', 'a') as f:
            f.write(json.dumps({'batch': n, 'arm': 'on' if driven else 'off',
                                'ratio': ratio,
                                'start': datetime.utcnow().isoformat()}) + '\n')
    except Exception:
        return False
    return driven


# ─── Generic chain-head A/B (AB_TEST_CHAIN) ────────────────────────────────────
#
# Swaps the HEAD of one model chain per batch and tags every candidate that reaches
# validation with the arm that produced it. Chain-generic by design: THESIS_MODELS,
# CODEGEN_MODELS and CRITIQUE_MODELS all parse through _parse_model_chain, so the swap
# is one code path — only the outcome metric is chain-specific, and that lives in the
# analysis, not here.
#
# Separate from the AB_TEST_FINGERPRINT controller above, which tests a generation
# PACKAGE rather than a model id. Both can be off; running both at once is untested and
# would confound two factors, so _ab_chain_arm refuses if the fingerprint A/B is live.
#
# Design constraints (see .scratch/thesis-ab/map.md):
#   - PAIRED SEEDS. Consecutive batches form a twin sharing one seed, so both arms see an
#     identical instrument/constraint/timeframe schedule and schedule variance cancels.
#   - EXPLICIT strategy_id in every sidecar row. The arm must never be recoverable only
#     by created_at inference — that is the defect in the fingerprint A/B's ledger.
#   - PROVENANCE. Each row stamps the git sha/branch and the model id actually resolved,
#     so a mid-run code change is DETECTABLE at analysis time instead of silent.
#   - FAIL CLOSED to the control arm, loudly.
_AB_CHAIN_VARS = {
    'thesis': 'THESIS_MODELS',
    'codegen': 'CODEGEN_MODELS',
    'critique': 'CRITIQUE_MODELS',
}
_AB_DIR = Path(__file__).parent / '.ab_test'
_AB_PAIR_SEED: Optional[int] = None      # set when active; pins _asset_mode_for rotation
_AB_STATE: Dict[str, Any] = {}
# Pinned rotation-walk offsets for the challenger half of an A/B twin; set from
# the control half's snapshot in _ab_pin_pair_offsets().
_AB_PAIR_OFFSETS: Optional[Dict[str, int]] = None
_AB_PAIR_OFFSET_KEYS = (
    ('academic', '_academic_rotation_offset'),
    ('creative', '_creative_rotation_offset'),
    ('exploit', '_exploit_rotation_offset'),
    ('macro', '_macro_rotation_offset'),
    ('pair', '_pair_tf_offset'),
    ('nnfx', '_nnfx_rotation_offset'),
    ('calendar', '_calendar_rotation_offset'),
    ('gap', '_gap_rotation_offset'),
    ('wild', '_wild_rotation_offset'),
    ('event', '_event_rotation_offset'),
)

def _ab_pool_offset(n_instruments: int) -> int:
    """Per-batch instrument rotation start. Under an A/B both twins share the
    seed, so the offset must be seed-derived too — an unseeded randint gave the
    two arms different instruments and defeated the paired schedule."""
    if n_instruments <= 0:
        return 0
    if _AB_PAIR_SEED is not None:
        return random.Random(int(_AB_PAIR_SEED)).randrange(n_instruments)
    # Paired A/B arms run as separate processes; an explicit per-batch seed lets
    # both arms start at the same instrument while keeping production random.
    _seed = os.getenv('AB_POOL_OFFSET_SEED', '').strip()
    if _seed:
        try:
            return random.Random(int(_seed)).randrange(n_instruments)
        except ValueError:
            pass
    return random.randint(0, n_instruments - 1)

def _ab_pin_pair_offsets() -> None:
    """Pin the persistent rotation walks to one starting point per A/B twin.

    Batches run as separate processes, so the control batch snapshots the
    offsets it started from to `.ab_test/pair-<chain>.json`; the challenger
    batch replays those exact offsets. Both builds advance the counter files to
    the same values, so the next pair resumes where the pair left off.
    Fail-soft to the live counters (with a loud warning) if the snapshot is
    missing or belongs to another seed.
    """
    global _AB_PAIR_OFFSETS
    _AB_PAIR_OFFSETS = None
    if _AB_PAIR_SEED is None or not _AB_STATE:
        return
    chain = str(_AB_STATE.get('chain') or '')
    path = _AB_DIR / f'pair-{chain}.json'
    batch = int(_AB_STATE.get('batch', 0) or 0)
    try:
        if batch % 2 == 0:
            offsets = {k: int(globals()[fn]()) for k, fn in _AB_PAIR_OFFSET_KEYS}
            _AB_DIR.mkdir(exist_ok=True)
            path.write_text(json.dumps({'seed': _AB_PAIR_SEED, 'offsets': offsets}))
            return
        data = json.loads(path.read_text())
        if int(data.get('seed', -1)) != int(_AB_PAIR_SEED):
            raise ValueError(f"snapshot seed {data.get('seed')!r} != {_AB_PAIR_SEED}")
        _AB_PAIR_OFFSETS = {k: int(data['offsets'][k])
                            for k, _ in _AB_PAIR_OFFSET_KEYS}
    except Exception as exc:
        print(f"  [A/B] twin schedule snapshot unavailable ({exc}) — using live "
              f"rotation counters; twin schedules may differ", flush=True)

# Novelty-AVOID A/B (AB_TEST_NOVELTY_AVOID): toggles the AVOID-list prompt block per
# batch. None = A/B not running (feature keeps its own env default). False = this batch
# is the CONTROL arm, so the block is withheld and `gen_sha` stays comparable.
_AB_NOVELTY_AVOID: Optional[bool] = None           # this batch's arm, for _ab_tag_candidate


def _ab_git_provenance() -> Dict[str, str]:
    """(sha, branch) of the tree the loop is running from — best effort, never raises.

    The research loop runs the WORKING TREE, so an edit or a checkout mid-run changes the
    code generating the sample. Stamping it makes that detectable rather than silent.
    """
    out = {'git_sha': '', 'git_branch': ''}
    try:
        import subprocess
        root = str(Path(__file__).parent)
        for key, cmd in (('git_sha', ['git', 'rev-parse', 'HEAD']),
                         ('git_branch', ['git', 'rev-parse', '--abbrev-ref', 'HEAD'])):
            r = subprocess.run(cmd, cwd=root, capture_output=True, text=True, timeout=5)
            if r.returncode == 0:
                out[key] = r.stdout.strip()
    except Exception:
        pass
    return out


# The files that decide what a candidate IS: the generation loop, the thesis prompt it
# splices, the steering that picks the slot, and the validator that scores the endpoint.
# A change to any of them mid-run is a different experiment; a change anywhere else
# (fix_runner, simulators, the prop guard) is not.
_AB_GEN_PATHS = (
    'auto_research.py', 'validator.py', 'thesis.md', 'codegen.md', 'steering.md',
    'fingerprint.py', 'steering.py', 'reason_codes.py', 'strategy_honesty.py',
    'data_fetcher.py', 'macro_fetcher.py', 'fred_events.py', 'supplementary_data.py',
)


def _ab_gen_fingerprint() -> Dict[str, Any]:
    """Hash the CONTENT of the generation-path files, not the commit they came from.

    WHY THIS EXISTS AND git_sha DOES NOT SUFFICE. The loop runs the working tree, and
    two of these files are routinely dirty: meta_review.run_meta_review() REWRITES the
    <!-- RESEARCH_PHASE --> directives inside thesis.md while the loop is running, and
    that edit is never committed. A sha stamp therefore reports 'unchanged' across a
    prompt rewrite that changed what every later batch was asked to produce. Content
    hashing catches it; the sha cannot, in principle.

    Returns {'gen_sha': <hash over the set>, 'gen_files': {path: <per-file hash>}} so a
    split can be localised to the file that moved instead of merely detected.
    """
    import hashlib
    root = Path(__file__).parent
    per_file: Dict[str, str] = {}
    rels = list(_AB_GEN_PATHS)
    cat_dir = root / 'categories'
    if cat_dir.is_dir():
        rels.extend(f'categories/{p.name}' for p in sorted(cat_dir.glob('*.md')))
    for rel in rels:
        try:
            per_file[rel] = hashlib.sha256((root / rel).read_bytes()).hexdigest()[:12]
        except Exception:
            per_file[rel] = 'MISSING'
    joined = '\n'.join(f'{k}:{v}' for k, v in sorted(per_file.items()))
    return {'gen_sha': hashlib.sha256(joined.encode()).hexdigest()[:12],
            'gen_files': per_file}


def _ab_chain_arm() -> Optional[Dict[str, Any]]:
    """Select this batch's arm for AB_TEST_CHAIN and pin the paired seed.

    Returns the arm dict, or None when the A/B is not active. Any failure falls back to
    the CONTROL arm and says so — a silently mis-armed batch is worse than a lost one.
    """
    chain = os.environ.get('AB_TEST_CHAIN', '').strip().lower()
    if not chain:
        return None
    if chain not in _AB_CHAIN_VARS:
        print(f"  [A/B] IGNORED — AB_TEST_CHAIN={chain!r} is not one of "
              f"{sorted(_AB_CHAIN_VARS)}", flush=True)
        return None
    if os.environ.get('AB_TEST_FINGERPRINT', '0').strip() == '1':
        print("  [A/B] REFUSING — AB_TEST_FINGERPRINT is also active; running two A/Bs "
              "at once confounds both. Disable one.", flush=True)
        return None

    control = os.environ.get('AB_ARM_CONTROL', '').strip()
    challenger = os.environ.get('AB_ARM_CHALLENGER', '').strip()
    if not control or not challenger:
        print("  [A/B] REFUSING — AB_ARM_CONTROL and AB_ARM_CHALLENGER must both be set "
              "(no model id is hardcoded in the harness).", flush=True)
        return None

    batch, failed_closed = 0, False
    try:
        _AB_DIR.mkdir(exist_ok=True)
        cf = _AB_DIR / f'counter-{chain}'
        try:
            batch = int(cf.read_text().strip())
        except Exception:
            batch = 0
        cf.write_text(str(batch + 1))
    except Exception as exc:
        failed_closed = True
        print(f"  [A/B] counter FAILED ({exc}) — falling back to CONTROL arm", flush=True)

    # Twin batches share a seed: (0,1) -> 0, (2,3) -> 1, ... Even batch = control.
    is_challenger = (not failed_closed) and (batch % 2 == 1)
    arm = {
        'chain': chain,
        'arm': 'challenger' if is_challenger else 'control',
        'model': challenger if is_challenger else control,
        'batch': batch,
        'seed': batch // 2,
        'failed_closed': failed_closed,
    }
    arm.update(_ab_git_provenance())
    arm.update(_ab_gen_fingerprint())

    global _AB_PAIR_SEED
    _AB_PAIR_SEED = arm['seed']

    try:
        with open(_AB_DIR / f'ledger-{chain}.jsonl', 'a') as f:
            f.write(json.dumps({**arm, 'start': datetime.utcnow().isoformat()}) + '\n')
    except Exception as exc:
        print(f"  [A/B] ledger write failed ({exc}) — continuing", flush=True)
    return arm


def _ab_novelty_arm() -> Optional[Dict[str, Any]]:
    """Select this batch's arm for AB_TEST_NOVELTY_AVOID (the AVOID-list block).

    Same shape as the chain-head A/B: alternate batches (even = control/off), twin
    batches share a seed, stamp provenance, tag every candidate that reaches
    validation via _AB_STATE -> .ab_test/tags-novelty-avoid.jsonl. The treatment is
    a PROMPT BLOCK, not a model id, so nothing is swapped in a chain.
    """
    if os.environ.get('AB_TEST_NOVELTY_AVOID', '').strip() != '1':
        return None
    for other in ('AB_TEST_CHAIN', 'AB_TEST_FINGERPRINT'):
        if os.environ.get(other, '').strip() and os.environ.get(other, '').strip() != '0':
            print(f"  [A/B] REFUSING novelty-avoid — {other} is also active; two live "
                  f"generation A/Bs confound each other.", flush=True)
            return None

    batch, failed_closed = 0, False
    try:
        _AB_DIR.mkdir(exist_ok=True)
        cf = _AB_DIR / 'counter-novelty-avoid'
        try:
            batch = int(cf.read_text().strip())
        except Exception:
            batch = 0
        cf.write_text(str(batch + 1))
    except Exception as exc:
        failed_closed = True
        print(f"  [A/B] counter FAILED ({exc}) — falling back to CONTROL arm", flush=True)

    is_challenger = (not failed_closed) and (batch % 2 == 1)
    arm = {
        'chain': 'novelty-avoid',
        'arm': 'challenger' if is_challenger else 'control',
        'model': 'avoid-on' if is_challenger else 'avoid-off',
        'batch': batch,
        'seed': batch // 2,
        'failed_closed': failed_closed,
    }
    arm.update(_ab_git_provenance())
    arm.update(_ab_gen_fingerprint())

    global _AB_NOVELTY_AVOID, _AB_PAIR_SEED
    _AB_NOVELTY_AVOID = is_challenger
    _AB_PAIR_SEED = arm['seed']
    _AB_STATE.clear()
    _AB_STATE.update(arm)              # tag stream reuses the chain A/B sidecar writer

    try:
        with open(_AB_DIR / 'ledger-novelty-avoid.jsonl', 'a') as f:
            f.write(json.dumps({**arm, 'start': datetime.utcnow().isoformat()}) + '\n')
    except Exception as exc:
        print(f"  [A/B] ledger write failed ({exc}) — continuing", flush=True)
    print(f"  [A/B] novelty-avoid batch {batch} → {arm['arm'].upper()} "
          f"(AVOID-list {'ON' if is_challenger else 'OFF'}), seed {arm['seed']}"
          + ("  [FAILED CLOSED]" if failed_closed else ''), flush=True)
    return arm

def _ab_thesis_quality_arm() -> Optional[Dict[str, Any]]:
    """Alternate the thesis-quality bundle per batch (AB_TEST_THESIS_QUALITY=1).

    Even batch = CONTROL (legacy prompts/validation), odd batch = CHALLENGER
    (THESIS_QUALITY_V2 bundle). Same twin-seed / ledger / candidate-tag contract
    as the other batch A/Bs; refuses to run alongside one of them.
    """
    if os.environ.get('AB_TEST_THESIS_QUALITY', '').strip() != '1':
        return None
    for other in ('AB_TEST_CHAIN', 'AB_TEST_FINGERPRINT', 'AB_TEST_NOVELTY_AVOID'):
        val = os.environ.get(other, '').strip()
        if val and val != '0':
            print(f"  [A/B] REFUSING thesis-quality — {other} is also active; two live "
                  f"generation A/Bs confound each other.", flush=True)
            return None

    batch, failed_closed = 0, False
    try:
        _AB_DIR.mkdir(exist_ok=True)
        cf = _AB_DIR / 'counter-thesis-quality'
        try:
            batch = int(cf.read_text().strip())
        except Exception:
            batch = 0
        cf.write_text(str(batch + 1))
    except Exception as exc:
        failed_closed = True
        print(f"  [A/B] counter FAILED ({exc}) — falling back to CONTROL arm", flush=True)

    is_challenger = (not failed_closed) and (batch % 2 == 1)
    arm = {
        'chain': 'thesis-quality',
        'arm': 'challenger' if is_challenger else 'control',
        'model': 'v2' if is_challenger else 'legacy',
        'batch': batch,
        'seed': batch // 2,
        'failed_closed': failed_closed,
    }
    arm.update(_ab_git_provenance())
    arm.update(_ab_gen_fingerprint())

    _apply_thesis_quality_v2(is_challenger)
    global _AB_PAIR_SEED
    _AB_PAIR_SEED = arm['seed']
    _AB_STATE.clear()
    _AB_STATE.update(arm)

    try:
        with open(_AB_DIR / 'ledger-thesis-quality.jsonl', 'a') as f:
            f.write(json.dumps({**arm, 'start': datetime.utcnow().isoformat()}) + '\n')
    except Exception as exc:
        print(f"  [A/B] ledger write failed ({exc}) — continuing", flush=True)
    print(f"  [A/B] thesis-quality batch {batch} → {arm['arm'].upper()} "
          f"({arm['model']}), seed {arm['seed']}"
          + ("  [FAILED CLOSED]" if failed_closed else ''), flush=True)
    return arm

def _ab_apply_arm(arm: Dict[str, Any]) -> None:
    """Put the arm's model at the HEAD of its chain, in-process for this batch."""
    var = _AB_CHAIN_VARS[arm['chain']]
    chain = [m for m in globals().get(var, []) if m != arm['model']]
    globals()[var] = [arm['model']] + chain
    if arm['chain'] == 'thesis':                 # keep the derived aliases consistent
        globals()['THESIS_MODEL'] = arm['model']
        globals()['DEFAULT_MODEL'] = arm['model']
    _AB_STATE.clear()
    _AB_STATE.update(arm)
    print(f"  [A/B] {arm['chain']} batch {arm['batch']} → {arm['arm'].upper()} "
          f"({arm['model']}), seed {arm['seed']}"
          + ("  [FAILED CLOSED]" if arm['failed_closed'] else ''), flush=True)


def _ab_tag_candidate(strategy_id: str, instrument: str = '', timeframe: str = '') -> None:
    """Record which arm produced this candidate. Best effort — never breaks the loop.

    Called once the candidate has been through validation, so the sidecar contains
    exactly the population the analysis joins to validation_results.
    """
    if not _AB_STATE or not strategy_id:
        return
    try:
        _AB_DIR.mkdir(exist_ok=True)
        row = {
            'strategy_id': strategy_id,          # the join key — never inferred
            'chain': _AB_STATE['chain'],
            'arm': _AB_STATE['arm'],
            'model': _AB_STATE['model'],
            'batch': _AB_STATE['batch'],
            'seed': _AB_STATE['seed'],
            'instrument': instrument,
            'timeframe': timeframe,
            'git_sha': _AB_STATE.get('git_sha', ''),
            'git_branch': _AB_STATE.get('git_branch', ''),
            # content hash of the generation path — catches the uncommitted thesis.md
            # directive rewrite that git_sha is blind to. Digest only; the per-file map
            # is in the batch's ledger row, so a split can be localised without paying
            # for eleven hashes on every candidate.
            'gen_sha': _AB_STATE.get('gen_sha', ''),
            'tagged_at': datetime.utcnow().isoformat(),
        }
        with open(_AB_DIR / f"tags-{_AB_STATE['chain']}.jsonl", 'a') as f:
            f.write(json.dumps(row) + '\n')
    except Exception as exc:
        print(f"  [A/B] tag write failed for {strategy_id} ({exc})", flush=True)


# Code generation: gpt-oss:free leads (the proven code formatter), then PAID deepseek-chat
# catches any 429 overflow. nemotron-3-super:free was dropped 2026-06-30 — on the complex
# codegen prompt it parse-failed ~97% (returns no ```python block), wasting the first
# attempt every call; it works on SIMPLE prompts but not this one.
# ORDER FLIPPED 2026-07-02: gpt-oss:free was primary but OpenRouter's global
# free-tier capacity 429'd it on ~60% of code calls (measured 157/262 served by
# ark), so most calls paid a wasted attempt + retry latency before landing on
# BytePlus anyway. ark is flat-rate (coding plan), fast (~6s) and reliable —
# it's now PRIMARY; free gpt-oss is the backstop if BytePlus has an outage.
_DEFAULT_CODEGEN_MODELS = _configured_models(
    'byteplus:ark-code-latest',
    f"cline:{os.getenv('CLINE_CODEGEN_MODEL', os.getenv('CLINE_MODEL', ''))}",
    f"ninerouter:{os.getenv('NINEROUTER_CODEGEN_MODEL', 'codegen')}",
)
# CODEGEN_MODELS is the env-configured chain (CODEGEN_MODELS=a,b,c). The
# code-gen retry loop iterates this list; CODE_FALLBACK_MODELS is kept as an
# alias for back-compat.
CODEGEN_MODELS = _parse_model_chain('CODEGEN_MODELS', _DEFAULT_CODEGEN_MODELS)
CODE_FALLBACK_MODELS = CODEGEN_MODELS

# Creative constraints rotated per iteration — forces structural diversity in thesis proposals.
# Wild mode (every 8th iteration) overrides the constraint with an open exploration directive.
# 2026-06-29 rebalanced: the pool was ~40% autocorrelation/efficiency-ratio mean-reversion
# because three constraints (forced-statistical, bar-range, autocorr-regime) all pushed it.
# Those are replaced with directional-momentum, cross-market, and volatility/calendar gates
# that push AWAY from the autocorr/reversion monoculture.
# ── Category instruction files: categories/<name>.md ───────────────────────
# Each generation category (macro, calendar, event, pair, asset, standard, wild)
# has ONE md: a `## CONSTRAINT` block (the text the generator injects) + a
# `## GUIDANCE` block (reference prose, spliced into the thesis prompt). The md
# is the single source a maintainer edits; the code loads it once per process and
# FAILS SOFT to the inline fallback below, so a missing/edited file can never
# break the live loop. Dynamic categories (macro/asset) carry {instrument}/{cols}/
# {chosen} tokens replaced by str.replace — NOT .format(), because asset's prose
# has literal braces. Added 2026-07-08.
_CATEGORY_DIR = Path(__file__).parent / 'categories'
_CATEGORY_CACHE: Dict[str, Optional[dict]] = {}


def _parse_category_md(text: str) -> dict:
    c = re.search(r'(?ms)^##\s+CONSTRAINT\s*$(.*?)(?=^##\s+GUIDANCE\s*$|\Z)', text)
    g = re.search(r'(?ms)^##\s+GUIDANCE\s*$(.*)\Z', text)
    return {'constraint': (c.group(1).strip() if c else ''),
            'guidance': (g.group(1).strip() if g else '')}


def _load_category(name: str) -> Optional[dict]:
    if name in _CATEGORY_CACHE:
        return _CATEGORY_CACHE[name]
    result = None
    try:
        p = _CATEGORY_DIR / f'{name}.md'
        if p.exists():
            parsed = _parse_category_md(p.read_text())
            if parsed['constraint']:
                result = parsed
    except Exception:
        result = None
    _CATEGORY_CACHE[name] = result
    return result


def _category_constraint(name: str, **tokens) -> str:
    """CONSTRAINT text for a category from its md, falling back to the inline
    default. Dynamic tokens (instrument/cols/chosen) are replaced literally."""
    cat = _load_category(name)
    text = cat['constraint'] if cat else _FALLBACK_CONSTRAINTS.get(name, '')
    for k, v in tokens.items():
        text = text.replace('{' + k + '}', str(v))
    return text


def _category_list(name: str) -> list:
    """A '---'-delimited CONSTRAINT block as an ordered list (standard rotation)."""
    return [s.strip() for s in _category_constraint(name).split('\n---\n') if s.strip()]


def _category_guidance(name: str) -> str:
    cat = _load_category(name)
    return cat['guidance'] if cat else ''


# ── Inline fallbacks — byte-identical to the md CONSTRAINT blocks ───────────
_FALLBACK_WILD = (
    "WILD MODE: Ignore conventional strategy families. Propose something "
    "structurally different — unusual timeframe (`H4`, `H1`, `D`, or `W`), "
    "non-standard entry logic, path/bar geometry, or exotic exit rule. On `W` "
    "bars, keep every rolling lookback `<= 16` bars so walk-forward windows "
    "(~52 weekly bars) do not abort `[too_short]`, and respect the instrument's "
    "measured weekly autocorrelation sign. On `H4`/`H1` bars, keep holding "
    "periods multi-bar so spread does not dominate edge."
)
_FALLBACK_MACRO = (  # {instrument} {cols} {driver} tokens
    "MACRO MODE: build a strategy whose edge IS a macro relationship. "
    "entry_condition or filter_condition MUST reference one or more of these "
    "EXACT columns, the ONLY ones available for {instrument}: {cols}. An invented "
    "column name fails the strategy. Macro values carry real-world PUBLICATION "
    "lags (rates/yields ~1 day, dollar index ~1 week, CPI/monthly ~6 weeks), so "
    "no same-day reactions — use persistent conditions and slow differentials. "
    "This is a macro-archetype strategy.\n\n"
    "ASSIGNED DRIVER (build the edge on THIS, not a default): {driver}\n\n"
    "For differential/divergence drivers, use home+US columns TOGETHER (never one "
    "side); for US-only level/curve drivers, use the assigned US series; for "
    "curve/term structure use us10y2y or us10y-us2y and trade the spread's TURN. "
    "Two-sided (long AND short) — one-sided macro→LONG is beta and is rejected."
)
_FALLBACK_ASSET = (  # {instrument} {chosen} tokens; the literal braces are intentional
    "ASSET MODE for {instrument} this visit: design a strategy whose "
    "edge comes from THIS ONE specific calendar/session/seasonal "
    'feature: "{chosen}". The parenthesised expression in that feature '
    "is the date pattern to implement — copy it literally into the "
    "ENTRY_CONDITION (the calendar pattern is the entry TRIGGER) using "
    "pd.to_datetime(df['date']).dt to extract month/day_of_week/day "
    "(never .dt.day_of_month which raises AttributeError, and never hour — "
    "asset slots are daily bars stamped at bar OPEN: 6=Mon, 0=Tue, 1=Wed, "
    "2=Thu, 3=Fri; 4/5 are empty on OANDA daily). "
    "The filter_condition MUST be a SEPARATE price/volatility regime gate "
    "(e.g. an ATR-vs-median vol regime, or trend-strength) — it must NOT "
    "restate the calendar pattern; a filter that repeats the entry's date "
    "condition is a circular gate and is REJECTED. Do NOT reference "
    "event-tag columns like 'cot_report_change', 'china_cpi_release', "
    "'event_impact', or any column not in {open, high, low, close, "
    "date} (plus the calendar columns dow/cal_month/tdom/tdom_left/turn_of_month "
    "if you set archetype='calendar' — preferred for seasonal/flow edges, robust "
    "vs df.index.dayofweek which crashes; or macro columns if you set archetype='macro' — "
    "and note macro values arrive publication-lagged: yields ~1 day, "
    "DXY ~1 week, CPI ~6 weeks, so no same-day macro reactions). "
    "The asset concept MUST drive the edge — plain technical indicators "
    "(RSI, MACD, SMA crossovers, ATR breakouts, skewness, autocorrelation) "
    "used in ISOLATION are NOT acceptable; they may appear as supporting "
    "filters but the asset-specific concept above must be the edge."
)
_FALLBACK_CALENDAR = (
    "CALENDAR/SEASONAL: design a TWO-SIDED edge from a dated institutional flow with a "
    "NAMED origin (month-end index/pension rebalancing, turn-of-month retirement inflows, "
    "options-expiry positioning, futures roll, or multi-month seasonality). Build it from the calendar columns "
    "(dow, cal_month, tdom, tdom_left, turn_of_month) — NOT df.index. Name the flow and a "
    "falsifiable window; do NOT fish for the best weekday. The calendar window is the ENTRY "
    "trigger. The filter_condition MUST add a SEPARATE price/volatility regime condition "
    "(e.g. realized vol vs its median, ATR-vs-median, trend strength) — restating the "
    "entry's calendar window as the filter is a redundant gate and is REJECTED. You MAY "
    "repeat the window as ONE conjunct provided a real gate sits beside it "
    "(`turn_of_month==1 AND realized_vol > median`). Aim for balanced long/short occurrence "
    "(the validator hard-rejects calendar strategies whose minor side is <20% of active bars)."
    ' If you use a weekday, the mapping is the bar\'s OPEN stamp — `6`=Mon, `0`=Tue, `1`=Wed, `2`=Thu, `3`=Fri — and `4`/`5` are EMPTY on FX/index/metals (measured 2019 H1: `4` → 0-5 bars, `5` → 0), so a `dow==4` "Friday" condition fires zero times; prefer `tdom`/`turn_of_month` for dated flows.'
)
_FALLBACK_EVENT = (
    "EVENT-TIMING: build a TWO-SIDED edge timed by the US economic-release calendar using the injected columns days_to_event, days_since_event, event_window (TIMING ONLY — there is NO surprise/actual value). The thesis MUST reference at least one of days_to_event / days_since_event / event_window by name; this visit's GATE SITE pin decides whether the event timing sits in ENTRY or FILTER — follow the pin, and do not put the timing in both places. If the pin puts timing in filter_condition (filter-when), entry_condition MUST be a frequent price/vol trigger that fires inside that window (`close > prior close`, `close > SMA(3)`, or a move >= 0.5 ATR); if the pin puts timing in entry_condition, filter_condition MUST add a SEPARATE price/volatility regime state. A second event column in the other condition is usually redundant (event_window==1 implies days_to_event<=5) and is REJECTED as a redundant gate. You MAY repeat an event column as ONE conjunct provided a real gate sits beside it (`event_window==1 AND realized_vol > median`). A thesis that does NOT reference an event column is OFF-SPEC and will be DISCARDED — do NOT fall back to a price-only strategy. Design every window for DAILY bars (these columns are day-resolution). Do NOT AND the event gate with a weekday (`dow`) condition — the stamp mapping is not the intuitive one (6=Mon … 3=Fri, and 4/5 are empty) and pairing the two is what starves entries: 19 of the 24 event zero-signal deaths on 2026-09-28 carried a `dow`. SIGNAL STARVATION: the window is ALREADY the rare part — never AND it with a 10-bar extreme, a prior-close break or an ATR band; use ONE trigger that fires on most bars inside the window (`close > prior close`, `close > SMA(3)`, or a move >= 0.5 ATR), and keep the volatility state in the filter when the pin puts timing in the entry. HARD LIMITS: deterministic vectorized code, at most 4 tunable parameters, at most 200 grid combinations. The validator owns the ATR stop through `compute_returns_with_stop` — do NOT add `atr_stop_mult`, `stop_atr`, or ungridded `max_bars` params."
)

_FALLBACK_CREATIVE = [
    "Must avoid all moving-average crossover logic. Use price-relative or range-based entry instead.",
    "Entry must be a directional momentum/continuation signal — trade WITH the move, not a fade. "
    "Do NOT use mean-reversion, skewness, or autocorrelation.",
    "Use only a DATED FLOW effect — turn-of-month/month-end rebalancing or a named session flow; "
    "a bare day-of-week bucket is NOT enough. The dated window IS the ENTRY trigger (archetype "
    "'calendar', built from turn_of_month/tdom_left), and the filter_condition must add a "
    "SEPARATE price/volatility state — a filter that repeats the window gates nothing and is "
    "REJECTED. Never df.index.dayofweek: the OANDA daily bar is stamped at its OPEN, so a "
    "weekday label is one session early. Name the flow and the payer in the rationale.",
    "Name the FORCED COUNTERPARTY in the rationale — who must trade regardless of price (index "
    "rebalancer, stop cluster, liquidation or expiry flow) — and put the OHLC footprint that "
    "reveals them in the entry_condition. A thesis that names no payer is OFF-SPEC.",
    "Exit must be time-boxed: a mechanism exit reading the quantity the entry is built on "
    "(indicator cross, level reclaimed, spread reverted) PLUS a hard bar-count timeout. "
    "Do not add a separate price/ATR stop — the backtest injects one anyway.",
    "Do NOT enter on a bare highest-high/lowest-low break: the trigger must read a volatility "
    "STATE (realized vol or range expansion against its own rolling quantile) and the rationale "
    "must say what that state changes about who is trading. Two-sided.",
    "Strategy must be mean-reverting in entry but momentum-confirming in filter.",
    "Use an asymmetric parameter grid: longs and shorts use different lookbacks.",
    "Cross-market PAIR: trade the SPREAD/RATIO between the instrument and a SECOND tradeable "
    "OANDA instrument (e.g. XAU_USD vs XAG_USD, EUR_USD vs EUR_JPY, AUD_USD vs XCU_USD). You "
    "MUST set the \"instrument2\" field to that second instrument's OANDA symbol "
    "(INSTRUMENT_UNDERSCORE format, a REAL instrument, never a ratio like ETH_BTC) — the entry/exit "
    "reference close_leg2 / the spread. A pair thesis WITHOUT the instrument2 field is DISCARDED. "
    "(For a macro FACTOR instead of a pair — DXY, a rate differential — use the macro archetype, not this.)",
    "Gate the edge with a volatility regime (realized vol or ATR vs its median) or a calendar "
    "window — do NOT gate with autocorrelation or efficiency ratio.",
    # Event-timing MOVED to a dedicated forced slot (categories/event.md, 2026-07-08):
    # as 1-of-11 creative constraints the model ignored it ~90% of the time.
    # The Cross-market PAIR entry lives in categories/pair.md and is appended below.
]
# Split fallback: the standard rotation (generic price constraints) vs the pair
# constraint, which has its own category file (categories/pair.md).
_FALLBACK_STANDARD = [c for c in _FALLBACK_CREATIVE if 'Cross-market PAIR' not in c]
_FALLBACK_PAIR = next((c for c in _FALLBACK_CREATIVE if 'Cross-market PAIR' in c), '')
_FALLBACK_NNFX = (
    'NNFX MODE: design a lean No Nonsense Forex strategy with TWO mandatory independent layers and ONE optional regime filter:' +
    '\n' +
    '' +
    '\n' +
    '1. BASELINE — one cheap vectorized direction indicator: EMA slope, Donchian midpoint slope, vectorized linear-regression slope, or Kijun-Sen. Rotate choices; DO NOT default to Kijun-Sen.' +
    '\n' +
    '' +
    '\n' +
    '2. CONFIRMATION — one independent momentum family: Fisher transform, ROC, CCI, Stochastic, or Awesome Oscillator. It must not derive from the baseline family. DO NOT default to MACD.' +
    '\n' +
    '' +
    '\n' +
    '3. OPTIONAL VOLATILITY/STRUCTURE FILTER — only when it does not starve entries: Bollinger-width vs its 60-bar median, realized-volatility vs its 60-bar median, or ATR vs its 60-bar median. Do not require this fourth gate; when omitted or pinned to `none`, set `filter_condition` to `"None — intentionally ungated per slot pin"`.' +
    '\n' +
    '' +
    '\n' +
    'EXIT — baseline cross or confirmation reversal. The validator owns the ATR stop through `compute_returns_with_stop`; generated code MUST NOT implement ATR/Chandelier trailing-stop state, per-bar position loops, or entry-price tracking.' +
    '\n' +
    '' +
    '\n' +
    'Default example: EMA-slope baseline + Fisher confirmation + optional Bollinger-width regime; exit on baseline cross or Fisher reversal. Use no more than 3 tunable parameters for this example.' +
    '\n' +
    '' +
    '\n' +
    'Role orthogonality is mandatory: direction baseline + momentum confirmation + optional volatility/structure filter. Do not generate the repeated Kijun+MACD+ADX template. HARD LIMITS: deterministic code, at most 4 tunable parameters, at most 200 original grid combinations. PERFORMANCE: never call `.rolling(n).apply(...)`; use vectorized `.ewm()`, rolling reductions, `.diff()`, `.shift()`, and `np.where`. This is a standard-archetype strategy (OHLC only). SIGNAL STARVATION: implement the volatility layer as a comparison against its own rolling MEDIAN — never a quantile above 0.5, never a cross on the volatility series — and keep confirmation thresholds loose (sign/zero agreement such as `CCI > 0`, `ROC > 0`, `Fisher > 0`, not outer extremes like `CCI > 100` or `Stoch > 80`) with no other gate.'
)
_FALLBACK_ACADEMIC = (
    "ACADEMIC RECALL MODE: you are a quantitative researcher drawing on documented pre-2020 academic finance literature. Your assigned anomaly for this slot is: {anomaly}. Build the thesis on THAT anomaly — do not substitute another one, and do not fall back to a generic indicator strategy. A thesis that is not a time-series implementation of the assigned anomaly is OFF-SPEC and will be DISCARDED.\n\n"
    "The `rationale` field MUST begin with the literal prefix `ACADEMIC(<anomaly name>): ` and then, in one sentence, state (a) WHY the anomaly exists — the behavioural or structural mechanism, not a restatement of the rule — and (b) its known decay or regime dependency (when the literature says it stops working). Follow this SHAPE, substituting your assigned anomaly — do not copy the placeholder, and do not switch to whatever anomaly an example names: `ACADEMIC(<Assigned Anomaly>): <one clause naming the behavioural or structural reason participants leave this return on the table>, which <one clause naming the regime or period where the literature says it stops working>, so the filter gates on <that condition>.`\n\n"
    "SINGLE INSTRUMENT ONLY — there is no cross-section here. Every strategy trades ONE instrument's own history, so cross-sectional forms are impossible: do NOT propose ranking a universe, sorting deciles, long-short baskets, betting-against-beta across names, or per-name earnings drift. Implement the TIME-SERIES form of the anomaly on this instrument.\n\n"
    "If the assigned anomaly is driven by macro data (carry, value/PPP, policy divergence, real yields), you MUST reference one or more of these EXACT macro columns, which are the ONLY ones available for {instrument}: {cols}. Do NOT invent a column name outside that list — it will not be injected and the strategy will fail. Declare this a macro-archetype strategy when you use them. Macro values arrive with real-world PUBLICATION lags (daily rates/yields ~1 day, dollar index ~1 week, CPI and monthly series ~6 weeks), so design around persistent conditions and slow-moving differentials, never same-day reactions. For turn-of-month calendar anomalies, use the calendar columns (`turn_of_month`/`tdom`/`tdom_left`) and declare a calendar-archetype strategy. If the anomaly is price-based (momentum, reversal, breakout, volatility), use OHLC only and declare a standard-archetype strategy.\n\n"
    "The published version of an anomaly is a starting point, not the strategy: state the regime dependency the literature documents and encode it as the `filter_condition`. Prefer a two-sided edge — the time-series form of most of these anomalies flips sign, and a one-sided long-only version of a drifting instrument is a beta harvest, not the anomaly.\n\n"
    "⚠ SIGNAL STARVATION is how this category actually fails (observed live 2026-08-09): a 12-1 momentum thesis on daily bars used a 252-bar lookback AND a \"realized vol below its median\" filter, and produced 0 signals across every parameter combination — the strategy was discarded before it was ever scored. A long lookback consumes most of the sample before the first signal can fire, and a second selective filter on top leaves nothing. So: when your anomaly is SLOW (12-1 momentum, long-term reversal, PPP value, policy divergence), put the anomaly itself in `filter_condition` — it is the STATE that says when the edge is live — and put a PRICE/VOL trigger that fires often inside that state in `entry_condition`. Do NOT stack a second selective filter on top of a slow anomaly. Keep the total lookback well under half the available history, and prefer a lookback expressed in bars that the timeframe can actually supply.\n\n"
    "HARD LIMITS: deterministic vectorized code, at most 4 tunable parameters, at most 200 original grid combinations. Never call `.rolling(...).apply(...)`; use `.ewm()`, rolling reductions, `.diff()`, `.shift()`, and `np.where`. The validator owns the ATR stop through `compute_returns_with_stop` — generated code MUST NOT implement trailing-stop state, per-bar position loops, or entry-price tracking."
)
# GAP CATEGORY (2026-08-27). Free-form gap theses have been generated ~1,980
# times (any "gap" in the rationale) for ZERO passes, so this slot is deliberately
# narrow rather than an invitation. Two measured facts drive its wording, both
# taken on OANDA daily bars 2015-01-01..2026-08-25 over 31 instruments:
#   (1) The gap bar's own open->close fill is UNREACHABLE. compute_returns_with_stop
#       enters at close[i-1], so a gap seen at bar t's open is entered at bar t's
#       CLOSE and earns bar t+1 — the fill has already happened. Every "gaps get
#       filled" thesis is describing a leg this pipeline cannot trade.
#   (2) On the leg it CAN trade, the unconditional effect is ~0.02 ATR and its SIGN
#       SPLITS BY MECHANISM: weekend gaps (one continuous market) CONTINUE, fade
#       t=-1.94 on n=5,434; session gaps (cash indices with a nightly close) FADE,
#       t=+2.27 on n=7,310. Both are at or under round-trip cost, so the constraint
#       forbids the unconditional form and demands a stated conditioning axis.
# The date-stamp trap in the GUIDANCE block (dow==6 is Monday's session, dow==4 is
# ~4 bars in 3,010) is not gap-specific — it applies to every calendar thesis.
_FALLBACK_GAP = (
    "GAP MODE: the edge is the market's REACTION to a price discontinuity, not the gap's "
    "direction. The gap is ALWAYS `gap = df['open'] - df['close'].shift(1)`; `close - open` is "
    "the bar's body, not a gap, and is OFF-SPEC. Normalise as `gap_atr = gap / atr14` and name it "
    "in entry_condition.\n\n"
    "STATE DIRECTION AND MAGNITUDE — \"trade the gap\" is not implementable and is DISCARDED. "
    "GAP-UP and GAP-DOWN must BOTH trade; long-only on a drifting instrument (XAU, BTC, indices) "
    "is a beta harvest in costume.\n\n"
    "SIZE IS A PERCENTILE OF THE INSTRUMENT'S OWN |gap_atr|, NEVER A FIXED ATR MULTIPLE: median "
    "|gap_atr| is 0.02-0.12 and p90 only 0.08-0.37, so `|gap_atr| > 1.5` selects FOUR BARS IN "
    "ELEVEN YEARS. Write `gap_atr.abs() > gap_atr.abs().rolling(N).quantile(0.8)`; any absolute floor stays "
    "under 0.5.\n\n"
    "EXECUTION FACT: the gap bar's own open-to-close fill is NOT capturable — entry is at the "
    "CLOSE of the signal bar, so a gap seen at bar t's open is entered after that fill and earns "
    "bar t+1. \"Price returns to the prior close during the gap session\" is an unreachable leg and "
    "is REJECTED. Exiting AT the prior close is fine — a target for the position you hold.\n\n"
    "No unconditional fade or continuation: both measure ~0.02 ATR on the tradeable leg, under "
    "round-trip cost, and the SIGN SPLITS BY MECHANISM — a weekend gap on a continuously-traded "
    "market CONTINUES, a nightly session gap on a cash index FADES. Name the mechanism, then earn "
    "the edge from a stated CONDITION: gap size, whether it is still unfilled at the signal bar's "
    "close, the vol regime, or agreement with the trend. SIGNAL STARVATION is how this category "
    "fails: the gap event is ALREADY selective (7-56% of bars by instrument, and a percentile cut "
    "takes a fifth of that), so pick ONE conditioning axis and keep the filter a BROAD regime "
    "state — three selective conditions multiplied together leaves single-digit signals over a "
    "decade.\n\n"
    "FILTER_CONDITION: a regime or liquidity state INDEPENDENT of the gap, never a "
    "restatement of its threshold — realized vol vs its 60-bar median, a trend-strength or "
    "efficiency-ratio gate, ADX(14) < 20 for range fades, or `abs(close - SMA(200)) / ATR(14)` "
    "for trend extension. Never gate on a directional filter like `close > SMA(200)` — paired "
    "with a continuation entry on a drifting instrument it is a long-bias trap: the validator "
    "REJECTS any strategy long more than 60% of its bars or structurally one-sided. "
    "Exception: when this visit's AXIS pin is `size-only`, that pin suppresses the regime filter — "
    "the percentile size gate is the whole condition; do not invent a filter, and set "
    "`filter_condition` to `\"None — intentionally ungated per slot pin\"`. "
    "`spread` exists ONLY under archetype \"spread\"; the frame is date/open/high/low/close and "
    "macro columns (rates, yields, CPI, DXY) are NOT available in gap mode — any column you did "
    "not request fails at signal-check.\n\n"
    "EXIT_CONDITION must reference the gap's level or the prior close, not a bare bar count: "
    "return to the prior close (full fill), 50% filled, break beyond the first bar's high/low, or "
    "an opposite gap. Compound is fine — \"after 5 bars OR when price touches the prior close\".\n\n"
    "Declare strategy_family \"flow-proxy\", or \"speed-based\" if the session boundary is the point. "
    "Do NOT write \"gap\" — that field is a closed set and an unknown value discards the thesis.\n\n"
    "Daily bars only, so the boundary is the 21:00/22:00 UTC roll. Compute the gap from OHLC "
    "(archetype \"standard\"); never invent a `gap` column. To gate the weekend bar use `dow == 6` "
    "with archetype \"calendar\", NEVER `dow == 4` or `dow == 0` — the bar is stamped at its OPEN, "
    "so those mean something other than what they read. HARD LIMITS: <=4 tunable parameters, "
    "<=200 grid combinations, never .rolling(...).apply(). ENTRY and FILTER must be vectorized. "
    "EXIT STATE IS ALLOWED — these gap exits need it: use ONE stateful single pass over all bars "
    "carrying (in_position, dir), as codegen.md prescribes, with a position opened at t fixed at "
    "t and nothing reaching back. Do NOT re-implement the ATR STOP; the validator owns it via "
    "compute_returns_with_stop."
)
_FALLBACK_CONSTRAINTS = {
    'standard': '\n---\n'.join(_FALLBACK_STANDARD),
    'pair': _FALLBACK_PAIR,
    'calendar': _FALLBACK_CALENDAR,
    'event': _FALLBACK_EVENT,
    'wild': _FALLBACK_WILD,
    'macro': _FALLBACK_MACRO,
    'asset': _FALLBACK_ASSET,
    'nnfx': _FALLBACK_NNFX,
    'academic': _FALLBACK_ACADEMIC,
    'gap': _FALLBACK_GAP,
}
# Public rotation list = standard.md items + the pair.md constraint (same 10
# entries as before, now sourced from categories/*.md with inline fallback).
_CREATIVE_CONSTRAINTS = _category_list('standard') + [_category_constraint('pair')]

# EQUAL-GENERATION SPLIT (2026-09-16). pair.md is the last entry of
# _CREATIVE_CONSTRAINTS and is ALSO its own bucket in _EQUAL_BUCKETS, so the
# standard.md items are the first nine and must be walked separately: leaving pair
# in the standard walk as well would generate pair twice as often as every other
# family. This is a VIEW of the same list, never a second copy — the byte-identity
# test still pins _CREATIVE_CONSTRAINTS == _category_list('standard') + pair.
_STANDARD_CONSTRAINTS = _CREATIVE_CONSTRAINTS[:-1]
_PAIR_CONSTRAINT = _CREATIVE_CONSTRAINTS[-1]
# One bucket per categories/*.md file, equally dealt in _build_batch_schedule. The
# order sets the round-robin order within a batch, so consecutive slots differ in
# family. EXPLOIT is deliberately absent: it is DATA-DRIVEN, has no category file,
# and converts a standard slot instead of holding one of its own.
#   The ORDER is not cosmetic either. A thesis call carries _THESIS_CHUNK (5)
# consecutive slots' constraint texts, and those sizes differ by 8x — gap.md is
# 4,210 chars once its per-visit pin is appended, wild.md is 502. The order is the
# minimum-maximum arrangement over the chunks a 31-slot batch renders, re-derived
# each time the texts moved materially: the 6-slot era needed it after the old
# congruence chain put gap and academic in one window and blew the 12,000-token (now PROMPT_TOKEN_LIMIT)
# guardrail; at 5 slots the current order was brute-forced before the event pin
# existed, and that pin (event.md 1,060 -> 1,974 chars) has since raised the worst
# window to 11,252 tokens + 237 of variable context — 511 tokens of margin.
# Re-deriving now would buy ~466 chars (worst window 9,887 -> 9,421 chars is the
# optimum over the current sizes); it is not worth churning the deal order and the
# position-pinned tests for 116 tokens while no further pin is planned. Re-derive
# BEFORE adding a seventh pinned family, or if any category's text grows again.
_EQUAL_BUCKETS = ('academic', 'asset', 'event', 'macro', 'standard',
                  'pair', 'nnfx', 'gap', 'calendar', 'wild')

# Regime detectors rotated per iteration. A menu in the prompt is not enough —
# the thesis model anchors hard on ADX. Forcing one specific detector per
# iteration is what actually diversifies the regime gates across the pool.
_REGIME_DETECTORS = [
    "ADX(14) — directional trend-strength index",
    "lag-1 return autocorrelation over 30-60 bars (negative = ranging, positive = trending)",
    "realized volatility relative to its own 60-bar median",
    "fast/slow MA separation: abs(EMA(20) - EMA(50)) / ATR(14)",
    "MA-slope magnitude: abs(SMA(50) - SMA(50).shift(10)) / ATR(14)",
    "distance from mean: abs(close - SMA(50)) / ATR(14) (small = ranging, large = extended)",
    "efficiency ratio: net move / sum of absolute bar moves over 20 bars",
]

# Forced on a rotation slot (every 3rd non-wild iteration) so every batch
# produces some macro strategies. A passive "macro data is available" note in
# thesis.md is not enough — the model anchors on price-only strategies the same
# way it anchored on ADX. This replaces the creative constraint for that slot.
#
# The macro columns available are INSTRUMENT-SPECIFIC (see macro_fetcher
# _INSTRUMENT_COLS). A generic menu makes the model invent column names that
# don't get injected — e.g. nz_rate / nzr_rate on NZD pairs — which then
# KeyError at signal-check. So the constraint lists the EXACT columns for the
# instrument and forbids any others.
# MACRO-DRIVER ROTATION (2026-09-12). The macro category has collapsed to ~4
# near-identical templates — measured over 1,821 MACRO slots in pipeline.db:
#   "US real yield up/down -> risk asset"   981 (54%)
#   "DXY above/below its 60-day mean"       565
#   "rate differential / policy divergence / carry"  583
# and it BLEEDS, not stays bounded: EVENT and CREATIVE slots in the latest batch
# also produced "US real-yield -> risk asset" theses. The cause is the same one
# the academic category documented at _ACADEMIC_ANOMALIES — an unpinned model
# iterates over whichever phrases the CONSTRAINT prose repeats, and macro.md's
# CONSTRAINT names "rate differentials, carry, policy divergence, real-yield
# moves, DXY regime" verbatim and again in GUIDANCE. A menu is not enough; a
# ROTATION that PINS one driver per slot is what diversifies the pool.
#
# One driver per macro slot, assigned by a PERSISTENT counter (below), exactly
# like _academic_constraint_for. Each entry is (canonical label, prose). The
# prose is spliced into categories/macro.md via the {driver} token, so the
# driver is attributed by the SCHEDULER, not by the model's spelling (the
# academic category already learned the model relabels near-synonyms: see
# _assigned_academic_anomaly). Keep each entry ONE mechanism, no overlap, so the
# list is a real partition and a slot is never two drivers at once.
_MACRO_DRIVERS = [
    ("real-yield level", "the LEVEL of US real yields (us_real_yield vs its own trend/MA) as the driver of duration-sensitive assets"),
    ("dollar regime", "the DXY regime (above/below a slow mean, or trend) as a cross-market funding/liquidity driver"),
    ("rate-differential carry", "a home-vs-US policy-rate or 10y-yield DIFFERENTIAL driving persistent carry flow (FX pairs only)"),
    ("yield-curve slope", "the TERM-SPREAD / curve slope (us10y2y, or us10y - us2y) and whether it is steepening or flattening"),
    ("policy-divergence regime", "a slow central-bank policy DIVERGENCE between the instrument's home bank and the Fed as a regime state"),
    ("inflation / real-rate drift", "the CPI / inflation gap or real-rate drift (us_cpi momentum, or nominal-minus-CPI real rate) as a slow condition"),
    ("term premium / long-end", "the LONG end of the curve (us30y or us_real_yield_20y) and term-premium moves, distinct from the 10y level"),
    ("front-end / cash rate", "the FRONT end (us1mo, fed_rate) and short-rate expectations as a carry-cost / funding condition"),
]

# Explicit per-driver column requirements. Replaces substring sniffing over
# prose (which broke four ways: `'10y'` matched "distinct from the 10y level"
# and blocked `term premium` on 24/31 instruments; `'_rate'` matched inside
# `fed_rate` and blocked `front-end` on 26/31; `policy-divergence` matched
# nothing and fired on gold/BTC/indices; `rate-differential carry` ANDed
# `_rate` + `10y` instead of ORing them, blocking USD_JPY/AUD_USD).
def _has_foreign_macro(cols, suffixes) -> bool:
    return any(c.endswith(suffixes) and not c.startswith(('us', 'fed', 'dxy'))
               for c in cols)


_MACRO_DRIVER_REQS = {
    "real-yield level":            lambda c: 'us_real_yield' in c,
    "dollar regime":               lambda c: 'dxy' in c,
    "rate-differential carry":     lambda c: _has_foreign_macro(c, ('_rate', '10y')),
    "yield-curve slope":           lambda c: 'us10y2y' in c or {'us10y', 'us2y'} <= c,
    "policy-divergence regime":    lambda c: _has_foreign_macro(c, ('_rate', '10y')),
    "inflation / real-rate drift": lambda c: 'us_cpi' in c,
    "term premium / long-end":     lambda c: 'us30y' in c or 'us_real_yield_20y' in c,
    "front-end / cash rate":       lambda c: 'us1mo' in c or 'fed_rate' in c,
}
_MACRO_PROSE_TO_LABEL = {prose: label for label, prose in _MACRO_DRIVERS}


def _macro_driver_expressed(driver_prose: str, cols, label: Optional[str] = None) -> bool:
    cset = set(cols)
    key = label if label is not None else _MACRO_PROSE_TO_LABEL.get(driver_prose)
    if key in _MACRO_DRIVER_REQS:
        return bool(_MACRO_DRIVER_REQS[key](cset))
    # Ad-hoc prose fallback: require any exact macro column tokens mentioned.
    try:
        from macro_fetcher import ALL_MACRO_COLS
    except Exception:
        ALL_MACRO_COLS = frozenset()
    tokens = set(re.findall(r'\b[a-z][a-z0-9_]*\b', (driver_prose or '').lower()))
    needed = tokens & set(ALL_MACRO_COLS)
    return all(col in cset for col in needed)


def _macro_driver_for(instrument: str, n: int) -> Optional[str]:
    """The pin driver PROSE for macro slot `n` on this instrument, or None if no
    driver is expressible (then fall back to the un-pinned constraint). `n` is a
    CONTINUOUS counter (see _macro_constraint_for), indexed into this
    instrument's EXPRESSIBLE list (never skip-forward, which piles skipped slots
    onto the next driver and re-creates monoculture)."""
    try:
        from macro_fetcher import list_fresh_columns
        cols = sorted(list_fresh_columns(instrument).keys())
    except Exception:
        cols = []                      # fail-soft: no gating, caller falls back
    expressible = [
        prose for label, prose in _MACRO_DRIVERS
        if _macro_driver_expressed(prose, cols, label=label)
    ]
    if not expressible:
        return None
    return expressible[n % len(expressible)]


def _macro_constraint_for(instrument: str, n: int = None) -> str:
    # Wrapper text lives in categories/macro.md ({instrument}/{cols}/{driver}
    # tokens); the per-instrument column list stays here (macro_fetcher is the
    # source of truth). When `n` is provided the slot is pinned to ONE driver by
    # the scheduler (rotation), not left to the model's prose-anchored defaults —
    # the fix that broke the real-yield/DXY/carry monoculture.
    from macro_fetcher import list_fresh_columns
    cols = sorted(list_fresh_columns(instrument).keys())
    driver = (_macro_driver_for(instrument, n) or '') if n is not None else ''
    return _category_constraint('macro', instrument=instrument, cols=cols, driver=driver)


# ACADEMIC RECALL MODE (2026-08-09): pin ONE documented anomaly per slot and ask
# for its TIME-SERIES form. The anomaly is rotated here rather than chosen by the
# model for the same reason nnfx.md has to say "do not default to Kijun-Sen" — an
# unpinned model collapses to momentum on nearly every call.
#
# Cross-sectional anomalies are absent BY CONSTRUCTION: every sleeve trades one
# instrument, so cross-sectional momentum/value, betting-against-beta, the
# idiosyncratic-vol puzzle, accruals and PEAD cannot be expressed at all. The
# volatility risk premium survives only as a realized-vol term-structure proxy —
# there is no options data in this pipeline.
_ACADEMIC_ANOMALIES = [
    "Time-Series Momentum (12-1)",
    "Short-Term Reversal",
    "FX Carry Trade",
    "Time-Series Breakout (Managed Futures Trend Premium)",
    "Real-Exchange-Rate Value (PPP Deviation)",
    "Low-Volatility Effect (Time-Series Form)",
    "Monetary-Policy Divergence",
    "Volatility Risk Premium Proxy (Realized-Vol Term Structure)",
    "Long-Term Reversal",
    "Turn-of-the-Month Flow",
]


# The `ACADEMIC(<name>): ` prefix is this category's ONLY attribution — nothing
# else in strategies/validation_results records which anomaly produced a row. So
# the model's spelling of the name IS the join key, and it drifts: measured over
# the first 330 academic gens (2026-08-09..14), one anomaly appeared under three
# labels ("Time-Series Momentum", "Time-Series Momentum (12-1)", "Time-Series
# Momentum 12-1"), Low-Vol and VRP under two each, and one row dropped the colon
# entirely (`ACADEMIC(Short-term reversal) ...`), which hides it from any query
# keying on the documented prefix. Per-anomaly conversion rates were therefore
# unusable — the thing the category exists to measure.
#
# Canonicalise at write time, not in the query: the stored prose is what every
# later reader (meta_review, the shelf, an ad-hoc sqlite count) sees.
# Depth-counted rather than `\(([^)]*)\)`: two canonical names carry a nested
# parenthetical ("Time-Series Momentum (12-1)"), so a first-close-paren match
# truncates exactly the labels most in need of normalising.
_ACADEMIC_OPEN_RE = re.compile(r'^\s*ACADEMIC\s*\(', re.IGNORECASE)


def _split_academic_prefix(rationale: str):
    """(anomaly label, rest of rationale) for an `ACADEMIC(...)` prefix, or None.
    Tolerates a missing colon after the closing paren — one observed row dropped
    it, and dropping the row is worse than accepting the typo."""
    m = _ACADEMIC_OPEN_RE.match(rationale or '')
    if not m:
        return None
    depth, i = 1, m.end()
    while i < len(rationale) and depth:
        if rationale[i] == '(':
            depth += 1
        elif rationale[i] == ')':
            depth -= 1
        i += 1
    if depth:                       # unbalanced — not a prefix we can trust
        return None
    rest = rationale[i:].lstrip()
    if rest.startswith(':'):
        rest = rest[1:].lstrip()
    return rationale[m.end():i - 1], rest


def _anomaly_key(name: str) -> str:
    """Alphanumeric-lowercase fold. Drops case, hyphens, spaces and parentheses,
    so "Time-Series Momentum 12-1" and "Time-Series Momentum (12-1)" collapse to
    the same key while short-term and long-term reversal stay distinct."""
    return re.sub(r'[^a-z0-9]', '', (name or '').lower())


def _canonical_anomaly(name: str) -> Optional[str]:
    """The canonical _ACADEMIC_ANOMALIES spelling for a model-written label, or
    None if it matches none of them. A truncated label (the model keeps the head
    and drops the parenthetical gloss) is matched by prefix; no canonical key is
    a prefix of another, so the match is unambiguous."""
    key = _anomaly_key(name)
    if not key:
        return None
    for canon in _ACADEMIC_ANOMALIES:
        ckey = _anomaly_key(canon)
        if key == ckey or ckey.startswith(key) or key.startswith(ckey):
            return canon
    return None


def _canonical_academic_rationale(rationale: str) -> str:
    """Rewrite a rationale's `ACADEMIC(...)` prefix to the canonical anomaly name
    and the documented `): ` separator. Non-academic rationales, and academic
    ones naming an anomaly outside the rotation, are returned unchanged — an
    off-rotation name is a signal worth keeping visible, not something to coerce
    onto the nearest neighbour."""
    split = _split_academic_prefix(rationale)
    if split is None:
        return rationale
    label, rest = split
    canon = _canonical_anomaly(label)
    if canon is None:
        return rationale
    return f'ACADEMIC({canon}): {rest}'


# Carry and PPP value are defined by a CURRENCY rate/price differential — they are
# meaningless on gold, crude or an equity index. Measured on the first dry run of
# this category: 2 of 4 academic slots in a 31-batch drew "FX Carry Trade" for
# WTICO_USD and NAS100_USD, which the model can only answer off-spec.
_ACADEMIC_FX_ONLY = frozenset({
    "FX Carry Trade",
    "Real-Exchange-Rate Value (PPP Deviation)",
})
# ISO codes only. XAU/XAG/XCU and the index/commodity/crypto prefixes are absent
# by construction, so XAU_USD, DE30_EUR, NAS100_USD and BTC_USD all read non-FX.
_FX_CODES = frozenset({
    'USD', 'EUR', 'GBP', 'JPY', 'CHF', 'AUD', 'NZD', 'CAD', 'SEK', 'NOK',
    'DKK', 'SGD', 'HKD', 'MXN', 'ZAR', 'TRY', 'PLN', 'CZK', 'HUF', 'CNH',
})


def _is_fx_pair(instrument: str) -> bool:
    parts = (instrument or '').upper().split('_')
    return len(parts) == 2 and all(p in _FX_CODES for p in parts)


# Being a currency pair is necessary but NOT sufficient: carry needs a FOREIGN
# policy rate or bond yield and PPP value needs a FOREIGN CPI, and macro_fetcher
# does not carry both legs for every pair. Measured 2026-08-09 over the 9 FX pairs
# in the pool: NZD_USD and USD_CHF have no foreign rate/yield, AUD_USD and NZD_USD
# have no foreign CPI. Assigning the anomaly anyway hands the model a column list
# that cannot express it, and the documented result is an INVENTED column name
# (`nz_rate`/`nzr_rate` on NZD pairs) that KeyErrors at signal-check.
def _has_foreign(cols, suffixes) -> bool:
    return any(c.endswith(suffixes) and not c.startswith(('us', 'fed', 'dxy'))
               for c in cols)


_ACADEMIC_DATA_REQS = {
    "FX Carry Trade": lambda cols: _has_foreign(cols, ('_rate', '10y')),
    "Real-Exchange-Rate Value (PPP Deviation)": lambda cols: _has_foreign(cols, ('_cpi',)),
}

# An anomaly that only works on ONE timeframe must be gated on that timeframe
# being ENABLED, not granted an override. Long-term reversal needs a 3-5 year
# lookback, which eats most of the sample on daily bars — so it is pinned to
# weekly below. That pin was unconditional and, because W had been dropped from
# steering.md's rotation, it silently reintroduced weekly bars the moment the
# rotation fix (2026-08-09) made this anomaly reachable for the first time. A
# category must never quietly overrule the steering timeframe: if the timeframe
# it needs is off, the anomaly is simply not expressible right now, exactly like
# carry without a foreign rate. Restore W to the rotation and it returns on its
# own.
_ACADEMIC_TF_REQS = {
    "Long-Term Reversal": 'W',
}


def _academic_anomalies_for(instrument: str, timeframes=None) -> list:
    """The anomalies expressible on this instrument, and on the timeframes the
    active rotation actually offers.

    Three gates: the FX-only forms need a currency pair (carry on gold is
    meaningless); they additionally need the specific macro column the anomaly is
    DEFINED by, which varies per pair; and a timeframe-pinned form needs its
    timeframe to be enabled. `timeframes=None` disables only the last gate, for
    callers that are asking about the instrument alone.
    """
    try:
        from macro_fetcher import list_available_columns
        cols = set(list_available_columns(instrument).keys())
    except Exception:
        cols = set()                      # fail-soft: drop the data-gated forms
    out = []
    for a in _ACADEMIC_ANOMALIES:
        if a in _ACADEMIC_FX_ONLY:
            if not _is_fx_pair(instrument):
                continue
            req = _ACADEMIC_DATA_REQS.get(a)
            if req and not req(cols):
                continue
        need_tf = _ACADEMIC_TF_REQS.get(a)
        if need_tf and timeframes is not None and need_tf not in set(timeframes):
            continue
        out.append(a)
    return out


def _academic_anomaly_for(instrument: str, n: int, timeframes=None) -> str:
    """The anomaly the academic slot at counter `n` hands THIS instrument.

    Index into the instrument's EXPRESSIBLE list with a stride of exactly one
    slot (the caller advances `n` by 1). Every form the instrument can express
    therefore comes round at the same rate, and no form is ever skipped past.

    Why not index the full roster and jump forward to the next expressible entry
    (the previous design): that "skip" retires the skipped entry's counter residue
    instead of granting it the slot. Measured 2026-09-25 over 1200 production
    draws, residues visited were {0,1,2,4,5,6,7,8,9} — residue 3 was never a
    resting place, and `FX Carry Trade` was handed out ZERO times even though 7
    pool instruments can express it. (Same failure class as the EXPLOIT cadence:
    a stride and a modulus interacting to make one residue unreachable.)

    Consequence, deliberate: an FX-only form is drawn only on FX slots, so its
    GLOBAL share is ~the FX share of the pool x its within-instrument share. That
    is a property of the gating, not of the walk; compare anomalies per
    instrument class when reading the experiment, never as a raw global count.
    """
    expressible = _academic_anomalies_for(instrument, timeframes)
    # An instrument gated out of everything cannot happen; fall back to the roster
    # rather than emit an empty token into the constraint.
    pool = expressible or list(_ACADEMIC_ANOMALIES)
    return pool[n % len(pool)]



def _academic_constraint_for(instrument: str, n: int, timeframes=None) -> str:
    """CONSTRAINT for one academic-recall slot: the pinned anomaly plus the
    instrument's EXACT macro columns (a macro-driven anomaly that invents a column
    name KeyErrors at signal-check — same failure the macro category guards).
    Wrapper text lives in categories/academic.md.

    `n` is a CONTINUOUS count of academic slots, NOT the iteration index and NOT
    a per-batch counter. Two starvation bugs have come from getting this wrong:

    1. Indexed by iteration i: the slot fires on i%6==1 so every academic i is
       ≡1 mod 6, and (i-1)%10 reached only the 5 EVEN entries — half the list
       unreachable.
    2. Indexed by a counter that RESET EACH BATCH (fixed 2026-08-09): a
       20-iteration batch fires exactly 4 academic slots (i=1,7,13,19), so n
       never exceeded 3 and only list positions 0-3 were reachable. Rendered
       over 60 batches: momentum/reversal/breakout 60 each, low-vol 44, carry
       14, PPP 2, and the last FOUR anomalies drawn ZERO times, ever. Hence the
       persistent counter in _academic_rotation_offset — n must carry across
       batch boundaries or the tail of the list is dead.

    The anomaly is chosen by _academic_anomaly_for: index into the instrument's
    EXPRESSIBLE list, stride one slot. Do not re-introduce a "skip forward to the
    next expressible entry" walk here — it retires the skipped entry's residue and
    starved both FX-only forms to zero draws (see that function's docstring).
    """
    from macro_fetcher import list_fresh_columns
    cols = sorted(list_fresh_columns(instrument).keys())
    anomaly = _academic_anomaly_for(instrument, n, timeframes)
    return _category_constraint('academic', anomaly=anomaly,
                                instrument=instrument, cols=cols)


# The assigned anomaly, recovered from the rendered CONSTRAINT rather than from
# the model's `ACADEMIC(...)` prefix. The prefix is model-written and it DRIFTS:
# replaying all 765 academic gens (2026-08-21) through this scheduler agreed with
# the stored prefix on only 80.7% of rows, and the disagreement is DIRECTED, not
# noise — Time-Series Momentum (-50) and Turn-of-the-Month (-58) come back
# relabelled as Breakout (+84) and Short-Term Reversal (+56), i.e. the model
# rewrites its assignment to a near-synonym. So any per-anomaly conversion rate
# keyed on the prefix measures what the model SAID, not what it was GIVEN --
# which is the one thing this category exists to measure.
#
# The constraint is rendered by US from categories/academic.md with the canonical
# {anomaly} token, so matching against the list is exact. Longest-first: one
# canonical name is a prefix of another ("Time-Series Momentum" inside
# "Time-Series Momentum (12-1)"), and a shortest-first walk would mislabel it.
def _assigned_academic_anomaly(constraint: str) -> Optional[str]:
    """The canonical anomaly this slot was assigned, or None for a non-academic
    slot. Never parses the rationale — see above."""
    text = constraint or ''
    m = re.search(r'Your assigned anomaly for this slot is:\s*([^.\n]+)', text)
    if m:
        assigned = m.group(1).strip()
        for a in sorted(_ACADEMIC_ANOMALIES, key=len, reverse=True):
            if a == assigned or a in assigned:
                return a
    for a in sorted(_ACADEMIC_ANOMALIES, key=len, reverse=True):
        if a in text:
            return a
    return None


# Persisted so the anomaly walk survives a batch boundary — see the numbered
# starvation bugs in _academic_constraint_for. Stores the NEXT index to hand out,
# advanced by however many slots a batch actually consumed, so no stride is ever
# multiplied against the list length and the residue-aliasing class cannot recur.
_ACADEMIC_ROTATION_FILE = Path(__file__).parent / '.academic_rotation'


def _rotation_offset(key: str, path: Path) -> int:
    """Read one persistent walk offset, or the A/B twin's pinned snapshot."""
    try:
        if _AB_PAIR_OFFSETS is not None and key in _AB_PAIR_OFFSETS:
            return max(0, int(_AB_PAIR_OFFSETS[key]))
    except Exception:
        pass
    try:
        return max(0, int(path.read_text().strip()))
    except Exception:
        return 0

def _academic_rotation_offset() -> int:
    """Next anomaly index. Fail-soft to 0 — a lost counter costs coverage, not a
    crash, and the walk re-converges as it advances."""
    return _rotation_offset('academic', _ACADEMIC_ROTATION_FILE)


def _academic_rotation_advance(next_index: int) -> None:
    """Best-effort persist; a read-only filesystem must not kill the batch."""
    try:
        _ACADEMIC_ROTATION_FILE.write_text(str(int(next_index)))
    except Exception:
        pass


# CREATIVE ROTATION persistence (2026-08-27). n_creative used to be a LOCAL
# counter reset on every call, which is the same defect the academic walk was
# given a persistent file to cure — a walk that restarts starves the tail of its
# list. A 20-slot batch holds only 3 creative slots, so indices 0,1,2 were the
# ONLY ones ever drawn: 7 of the 10 constraints, including CREATIVE[9] (the
# forced cross-market PAIR constraint), had never been scheduled since MAX_ITER
# went 31 -> 20 on 2026-07-24. The timeframe was frozen with it — the creative tf
# is derived from the same counter, so every batch ran D/H4/D and _TIMEFRAME_
# ROTATION's H1 and W never reached a creative slot at all.
#   This moves WHICH constraint and WHICH timeframe a creative slot draws. It
# does NOT move any family's share: the creative branch is the `else`, so the
# per-batch counts (macro 6, academic 3, wild 2, calendar 2, asset/event/nnfx/gap
# 1 each) are unchanged. Verified by rendering, not by argument.
_CREATIVE_ROTATION_FILE = Path(__file__).parent / '.creative_rotation'


def _creative_rotation_offset() -> int:
    """Next creative-constraint index. Fail-soft to 0 — a lost counter costs
    coverage, not a crash, and the walk re-converges as it advances."""
    return _rotation_offset('creative', _CREATIVE_ROTATION_FILE)


def _creative_rotation_advance(next_index: int) -> None:
    """Best-effort persist; a read-only filesystem must not kill the batch."""
    try:
        _CREATIVE_ROTATION_FILE.write_text(str(int(next_index)))
    except Exception:
        pass


# PAIR-SLOT TIMEFRAME ROTATION persistence. The pair bucket is dealt a FIXED
# position in every batch, so any tf index derived from batch-local counters takes
# the SAME few values forever — a single 3000-slot render reached only {D, H4} of
# the four distinct timeframes and never weekly. That is the aliasing this file's
# other walks exist to prevent, so pair gets a walk of its own.
_PAIR_TF_FILE = Path(__file__).parent / '.pair_tf_rotation'


def _pair_tf_offset() -> int:
    """Next pair-timeframe index. Fail-soft to 0 — a lost counter costs coverage,
    not a crash, and the walk re-converges as it advances."""
    return _rotation_offset('pair', _PAIR_TF_FILE)


def _pair_tf_advance(next_index: int) -> None:
    """Best-effort persist; a read-only filesystem must not kill the batch."""
    try:
        _PAIR_TF_FILE.write_text(str(int(next_index)))
    except Exception:
        pass


# MACRO-DRIVER ROTATION persistence. Same contract and same starvation rationale
# as the academic and creative walks above: n_macro must carry across batch
# boundaries or a 20-slot batch (which holds ~6 macro slots: i=3,6,9,12,15,18)
# only ever draws drivers 0..5 and the tail of _MACRO_DRIVERS is dead.
_MACRO_ROTATION_FILE = Path(__file__).parent / '.macro_rotation'


def _macro_rotation_offset() -> int:
    """Next macro-driver index. Fail-soft to 0 — a lost counter costs coverage,
    not a crash, and the walk re-converges as it advances."""
    return _rotation_offset('macro', _MACRO_ROTATION_FILE)


def _macro_rotation_advance(next_index: int) -> None:
    """Best-effort persist; a read-only filesystem must not kill the batch."""
    try:
        _MACRO_ROTATION_FILE.write_text(str(int(next_index)))
    except Exception:
        pass


# EXPLOIT cadence counter (2026-09-25). The cadence used to ride the CREATIVE
# walk (`n_creative % EXPLOIT_SLOT_EVERY == 0`), which advances by exactly the
# standard-slot share of a batch (3 at MAX_ITER=31). A stride of 3 shares a
# factor with the modulus, so the counter only ever visits ONE residue class
# mod 3 and `% 15 == 0` is reachable only while that class is 0 — measured on
# the live counter (4609, ≡ 1 mod 3): ZERO exploit slots in 2000 simulated
# batches, and EXPLOIT stopped generating on 2026-09-15. This counter advances
# by 1 per BATCH, so every residue is reachable and the cadence does not depend
# on the deal's stride (which MAX_ITER can change).
_EXPLOIT_ROTATION_FILE = Path(__file__).parent / '.exploit_rotation'


def _exploit_rotation_offset() -> int:
    """Next exploit-batch index. Fail-soft to 0 — a lost counter costs a slot,
    not a crash, and the cadence re-converges."""
    return _rotation_offset('exploit', _EXPLOIT_ROTATION_FILE)


def _exploit_rotation_advance(next_index: int) -> None:
    """Best-effort persist; a read-only filesystem must not kill the batch."""
    try:
        _EXPLOIT_ROTATION_FILE.write_text(str(int(next_index)))
    except Exception:
        pass


def _exploit_batch_period(max_iterations: int) -> int:
    """Batches between exploit slots, chosen so the slot count still works out
    to ~1 per EXPLOIT_SLOT_EVERY non-wild iterations (the deal gives every
    family max_iterations // 10 slots per batch)."""
    per_batch = max(1, int(max_iterations) // 10)
    return max(1, EXPLOIT_SLOT_EVERY // per_batch)

# MACRO RECENCY GUARD — REMOVED 2026-09-15. A `_recent_macro_theses()` block was
# briefly injected into the thesis user message (2026-09-12) to stop near-duplicate
# macro theses within one driver. It cost ~133 tokens on exactly the chunks that
# already sit at the prompt-ceiling, and it was part of what pushed macro-heavy
# chunks over call_openrouter's prompt-token guardrail (then 12,000, now PROMPT_TOKEN_LIMIT) — silently killing whole
# chunks in every batch from 2026-09-12 23:04 onward. The driver ROTATION
# (_MACRO_DRIVERS) is the mechanism that actually breaks the monoculture; a
# recency list was not worth the headroom, and it was never an approved scope
# item. If it ever returns, it must be paid for out of the prompt budget below
# (see test_thesis_prompt_fits_the_generation_guardrail) — not added on top.


# ASSET MODE: prescriptive calendar/session/seasonal concepts per instrument.
# Rotation-based: fires ~1-in-5 non-wild non-macro iterations; _asset_mode_for
# picks ONE concept per visit via hour-bucketed seed so the LLM can't clamp.
#
# CRITICAL: every concept here MUST be implementable using ONLY df['date']
# arithmetic (month, day_of_week, day_of_month, hour_of_day, week-of-year,
# weekend-gap = open - close.shift(1)) plus OHLC columns. If a concept needs
# an event-tag column (CoT positioning, ECB calendar, China data calendar,
# weather data, etc.) the LLM invents that column and the strategy fails
# 0-signal. The phrasing intentionally embeds the date-pattern proxy in
# parentheses so the LLM cuts and pastes it into code.
#
# Empirical motivation: a per-batch audit (forever_20260525_092056.log) showed
# all 3 ASSET slots failed on this exact issue — `cot_report_change`,
# `china_cpi_release`, weekly-LTC. After pruning every concept here is a
# deterministic date pattern.
# ⚠ WEEKDAY NUMBERS HERE ARE STAMP VALUES, NOT SESSION DAYS (corrected 2026-08-27).
# df['date'] is the bar's OPEN (21:00/22:00 UTC), so a daily bar is stamped the
# session BEFORE the one it covers: day_of_week 6 = Monday's session, 0 = Tuesday,
# 1 = Wednesday, 2 = Thursday, 3 = Friday. day_of_week 4 has ~4 bars in 3,010 and
# 5 is empty (measured on EUR_USD/SPX500/HK33), so the three concepts that used to
# say day_of_week==4 — the two NFP-Friday windows and the AUD Friday spillover —
# selected NOTHING and would have failed at IS=0 the moment this slot was revived.
# First-Friday / first-Tuesday sessions whose 1st falls on Fri/Tue carry the
# previous month's last calendar day on their bar-OPEN stamp, so bounds use
# `(date+1d).dt.day<=7` (shifted to the session date) rather than `dt.day<=6`.
_ASSET_MODE_CONCEPTS_V2: Dict[str, List[str]] = {
    # FX majors — deterministic daily date patterns only (pandas .dt.day / .dt.day_of_week)
    'EUR_USD':   ['NFP Friday window (first Friday of month — day_of_week==3 AND (date+1d).dt.day<=7)',
                  'Month-end portfolio rebalance flow (last 3 trading days of the month)',
                  'Mid-month US-data cluster (CPI/PPI/retail roughly dt.day 10-18)'],
    'GBP_USD':   ['Month-end UK fixing flow (last 3 trading days of the month)',
                  'Mid-month UK-data cluster (dt.day 14-18)',
                  'Weekend re-pricing (Friday-close vs Monday-open gap)'],
    'USD_JPY':   ['BoJ-meeting-window proxy (~dt.day 5 — month-start vol)',
                  'Month-end Japanese repatriation flow (last 3 trading days)',
                  'Weekend re-pricing (open - close.shift(1) on day_of_week==6 — Monday session)'],
    'USD_CHF':   ['Month-end repatriation flow (last 3 trading days)',
                  'Month-start CHF safe-haven/repatriation flow (dt.day<=5)'],
    'AUD_USD':   ['RBA first-Tuesday meeting (day_of_week==0 AND (date+1d).dt.day<=7)',
                  'Mid-month commodity-data window (dt.day 10-18)',
                  'Weekend re-pricing (open - close.shift(1) on day_of_week==6 — Monday session)'],
    'NZD_USD':   ['Mid-month commodity/dairy data window (dt.day 10-18)',
                  'Month-end NZ repatriation flow (last 3 trading days)',
                  'Weekend re-pricing (open - close.shift(1) on day_of_week==6 — Monday session)'],
    'EUR_GBP':   ['Month-end ratio rebalance (last 3 trading days)',
                  'Month-start UK/Euro fixing rebalance (dt.day<=5)',
                  'Weekend re-pricing (open - close.shift(1) on day_of_week==6 — Monday session)'],
    'EUR_JPY':   ['Month-end carry-trade rebalance (last 3 trading days)',
                  'Month-start JPY repatriation flow (dt.day<=6)'],
    'GBP_JPY':   ['Month-start UK/JPY carry rebalance (dt.day<=6)',
                  'Month-end UK fixing flow (last 3 trading days)',
                  'Weekend re-pricing (open - close.shift(1) on day_of_week==6 — Monday session)'],
    # Metals
    'XAU_USD':   ['Month-end ETF rebalance (last 3 trading days)',
                  'NFP-Friday gold reaction (first Friday — day_of_week==3 AND (date+1d).dt.day<=7)'],
    'XAG_USD':   ['Month-end industrial rebalance (last 3 trading days)',
                  'Month-start silver allocation flow (dt.day<=5)',
                  'Weekend re-pricing (open - close.shift(1) on day_of_week==6 — Monday session)'],
    # Energy
    'WTICO_USD': ['Weekly EIA inventory release (day_of_week==1 — Wednesday session)',
                  'Driving season seasonal-rise (month in 5,6,7,8)',
                  'Hurricane-season vol regime (month in 6,7,8,9,10,11)',
                  'Weekend re-pricing (Friday-close vs Monday-open gap)'],
    'BCO_USD':   ['Mid-month OPEC/IEA report window (dt.day 10-16)',
                  'Month-end roll window (last 3 trading days)',
                  'Weekend re-pricing (Fri close vs Mon open)'],
    'NATGAS_USD':['EXTREME winter heating season (month in 11,12,1,2 — seasonal-avg rise)',
                  'Weekly EIA storage release (day_of_week==2 — Thursday session)',
                  'Summer cooling-demand window (month in 7,8)',
                  'Hurricane-season Gulf-of-Mexico (month in 6,7,8,9,10,11 — vol regime)'],
    # Grains — USDA WASDE date-pattern + planting/harvest by month
    'CORN_USD':  ['USDA WASDE day-of-month window (dt.day in 10,11,12,13,14)',
                  'Planting-season vol (month in 4,5)',
                  'Harvest-pressure season (month in 9,10,11)'],
    'SOYBN_USD': ['USDA WASDE day-of-month window (dt.day in 10,11,12,13,14)',
                  'US harvest season (month in 9,10,11)',
                  'Brazil harvest season (month in 2,3,4 — Southern Hemisphere)'],
    'WHEAT_USD': ['USDA WASDE day-of-month window (dt.day in 10,11,12,13,14)',
                  'Northern-Hemisphere harvest (month in 6,7,8)',
                  'Winter-wheat planting season (month in 9,10)'],
    # Crypto — OANDA daily stamps land on {0,1,2,3,6} (Sun open..Thu open)
    'BTC_USD':   ['Weekend gap re-pricing after the Sunday open (open - close.shift(1) on day_of_week==6)',
                  'Post-weekend Sunday-open vs midweek volatility regime (day_of_week==6 vs day_of_week in {0,1,2})',
                  'Month-end / quarter-end rebalance (last 3 trading days)'],
    'ETH_USD':   ['Weekend gap re-pricing after the Sunday open (open - close.shift(1) on day_of_week==6)',
                  'Month-end rebalance (last 3 trading days)',
                  'Month-start crypto allocation flow (dt.day<=5)'],
    'LTC_USD':   ['Weekend gap (open - close.shift(1) when day_of_week==6 — Monday session)',
                  'Month-end rebalance (last 3 trading days)'],
}

_ASSET_MODE_CONCEPTS_LEGACY: Dict[str, List[str]] = {
    k: list(v) for k, v in _ASSET_MODE_CONCEPTS_V2.items()
}
# Legacy control concepts for the 2026-12-20 thesis-quality A/B.
_ASSET_MODE_CONCEPTS_LEGACY.update({
    'USD_CHF':   ['Month-end repatriation flow (last 3 trading days)',
                  'Tuesday quiet-window mean-reversion (day_of_week==0)'],
    'AUD_USD':   ['RBA first-Tuesday meeting (day_of_week==0 AND day_of_month<=6)',
                  'Mid-month commodity-data window (day_of_month 10-18)',
                  'Friday Asian-data spillover (day_of_week==3)'],
    'NZD_USD':   ['RBNZ-meeting proxy (~6-week cycle, ~first-third Wednesday: day_of_week==1)',
                  'Quarter-end NZ repatriation flow (month in 3,6,9,12 AND last 3 trading days)'],
    'BTC_USD':   ['Sunday-night Asian-session open (day_of_week==6 AND hour in 22,23 — intraday)',
                  'Weekend (day_of_week in 4,5) vs weekday volatility regime',
                  'Month-end / quarter-end rebalance (last 3 trading days)'],
    'ETH_USD':   ['Weekend (day_of_week in 4,5) vs weekday vol regime',
                  'Month-end rebalance (last 3 trading days)',
                  'Quarter-end rebalance (month in 3,6,9,12 AND last week)'],
})
_ASSET_MODE_CONCEPTS = (_ASSET_MODE_CONCEPTS_V2 if THESIS_QUALITY_V2
                        else _ASSET_MODE_CONCEPTS_LEGACY)


def _asset_mode_for(instrument: str, seed: Optional[int] = None) -> Optional[str]:
    """Build a prescriptive ASSET MODE constraint for the instrument — the
    asset-rotation equivalent of _macro_constraint_for.

    Per-visit concept selection: instead of listing all concepts and asking
    the LLM to pick one (which it ignored — primacy bias clamped 7/7 AUD_USD
    visits onto 'RBA first-Tuesday' and 7/7 XAU_USD visits onto 'NY AM fix'),
    pick EXACTLY ONE concept based on a time-bucketed seed. Concept rotates
    every hour, with an instrument-derived offset so different instruments at
    the same hour don't lock-step to the same index.

    The MUST clause + 'plain technical indicators in isolation NOT acceptable'
    clause stay — they're what forced concept compliance in the entry code
    (the genuine win over the soft hint era).

    Returns None for instruments with no concepts defined — callers fall
    through to the creative rotation. `seed` is exposed for deterministic
    tests; the loop passes None and gets hour-bucketed rotation.
    """
    concepts = _ASSET_MODE_CONCEPTS.get(instrument)
    if not concepts:
        return None
    if seed is None:
        # Under a chain A/B the twin batches share a pinned seed, so both arms see an
        # identical rotation and schedule variance cancels out of the comparison.
        seed = (_AB_PAIR_SEED if _AB_PAIR_SEED is not None
                else int(time.time() // 3600))   # else changes every hour
    # Instrument-derived offset prevents lock-step rotation across instruments
    # at the same hour (otherwise every asset slot in a batch picks the same
    # index-mod-N within its own list).
    inst_offset = sum(ord(c) for c in instrument)
    chosen = concepts[(seed + inst_offset) % len(concepts)]
    # Wrapper text lives in categories/asset.md ({instrument}/{chosen} tokens); the
    # per-instrument concept menu (_ASSET_MODE_CONCEPTS) stays in code.
    return _category_constraint('asset', instrument=instrument, chosen=chosen)


# Timeframe forced per iteration. Left free, the thesis model picks 'D' ~93% of
# the time; rotating a forced timeframe is what makes intraday get generated at
# all. H1 and M30 are NOT rotated anywhere: measured 2026-09-25 on the stored
# code of every intraday row, H1 (n=58) and M30 (n=21) clear the 0.3 in-sample
# gate ZERO times even with costs switched OFF — they are a pure budget sink.
# H4 is one slot in ten here, matching steering.md's 5%, while the cost-aware
# entry guidance is trialled; drop it the same way if the trial reads flat.
_TIMEFRAME_ROTATION = ['D', 'H4', 'D', 'D', 'D', 'D', 'D', 'D', 'D', 'W']

# Legacy: kept for fallback
DEFAULT_MODEL = THESIS_MODEL
FALLBACK_MODEL = THESIS_FALLBACK

# Output directory for generated candidates
CANDIDATE_DIR = Path(__file__).parent / '.auto-research-candidates'


# ============================================================================
# PROMPT BUILDER
# ============================================================================

def _get_research_phase() -> str:
    """Extract current research directives from thesis.md (primary) or program.md (fallback)."""
    for path in (Path(__file__).parent / 'thesis.md', Path(__file__).parent / 'program.md'):
        if not path.exists():
            continue
        text = path.read_text()
        start = text.find('<!-- RESEARCH_PHASE_START -->')
        end   = text.find('<!-- RESEARCH_PHASE_END -->')
        if start != -1 and end != -1:
            lines = text[start + len('<!-- RESEARCH_PHASE_START -->'):end].strip()
            return lines if lines else ''
    return ''


_CATEGORY_GUIDANCE_SENTINEL = '<!-- CATEGORY_GUIDANCE'


def _get_thesis_rules() -> str:
    """Load thesis dos/don'ts from thesis.md (cached per process), splicing the
    per-category data guidance in from categories/*.md at the sentinel so each
    category is edited in ONE file. Fails soft: a missing md just contributes ''.
    """
    thesis_path = Path(__file__).parent / 'thesis.md'
    if not thesis_path.exists():
        return ''
    text = thesis_path.read_text()
    # Replace the sentinel line with the assembled macro/pair/event/calendar
    # GUIDANCE blocks (same order/content as the old inline sections).
    #
    # 'gap' is DELIBERATELY ABSENT (2026-08-27). This string goes into the SYSTEM
    # prompt of every thesis chunk, and _generate_candidate refuses any prompt
    # over PROMPT_TOKEN_LIMIT (was 12,000) estimated tokens (see the guardrail below at ~:1741). Measured
    # production maximum across the last 8 batches: 11,767 tokens — 233 tokens of
    # headroom. Splicing gap's guidance here added 977 and took a real batch to
    # ~12,603, failing an entire chunk: 4 of 20 theses valid against the 19-20 of
    # 20 those batches normally return. Everything the gap family needs is in its
    # CONSTRAINT instead, which is injected once, on the gap slot alone.
    # ANY new category guidance must be measured against that headroom BEFORE it
    # is added here — test_thesis_prompt_fits_the_generation_guardrail pins it.
    guidance = "\n\n".join(
        g for g in (_category_guidance(n)
                    for n in ('macro', 'pair', 'event', 'calendar', 'nnfx', 'academic')) if g
    )
    # Strip the mutable <!-- RESEARCH_PHASE_START -->...<!-- RESEARCH_PHASE_END -->
    # block (and its heading) from the system prompt. Directives are already
    # injected in the user message (`phase_block`); keeping them inside
    # _get_thesis_rules() duplicated them AND sat before ~6.9k tokens of static
    # rules + _constraint_library_block(), busting the KV prefix cache every
    # time meta_review rewrote thesis.md.
    text = re.sub(
        r'\n*##\s*Current Research Directives\s*\n<!--\s*RESEARCH_PHASE_START\s*-->.*?<!--\s*RESEARCH_PHASE_END\s*-->',
        '', text, flags=re.DOTALL,
    )
    text = re.sub(
        r'<!--\s*RESEARCH_PHASE_START\s*-->.*?<!--\s*RESEARCH_PHASE_END\s*-->',
        '', text, flags=re.DOTALL,
    )
    out_lines = []
    for line in text.split('\n'):
        if line.startswith(_CATEGORY_GUIDANCE_SENTINEL):
            out_lines.append(guidance)
        else:
            out_lines.append(line)
    return "\n".join(out_lines).strip()


_CONSTRAINT_LIBRARY_FAMILIES = ('gap', 'nnfx', 'calendar', 'event', 'pair', 'wild')

def _constraint_library():
    """(id, static base text) pairs cached once in the thesis system prompt.

    Only families whose CONSTRAINT is a fixed base plus an appended per-visit
    pin belong here; template-substituted families (macro/asset/academic) stay
    inline in the user message so the model never has to fill placeholders.
    """
    entries = [(fam.upper(), _category_constraint(fam))
               for fam in _CONSTRAINT_LIBRARY_FAMILIES]
    entries += [(f'STANDARD_{i}', text)
                for i, text in enumerate(_STANDARD_CONSTRAINTS)]
    return entries

def _constraint_library_block() -> str:
    entries = _constraint_library()
    if not entries:
        return ''
    return ("\n\nCONSTRAINT LIBRARY — when an ITEM says to see an [ID] here, "
            "follow the matching block exactly:\n"
            + "\n\n".join(f'[{cid}]\n{text}' for cid, text in entries))

def _constraint_ref(constraint: str, entries=None) -> str:
    """Replace a library family's static base with a short [ID] reference."""
    for cid, text in (entries if entries is not None else _constraint_library()):
        if constraint == text:
            return f'see [{cid}] in system CONSTRAINT LIBRARY'
        if constraint.startswith(text + '\n'):
            return f'see [{cid}] in system CONSTRAINT LIBRARY' + constraint[len(text):]
    return constraint

_CODEGEN_TEMPLATE_CACHE = None


def _get_codegen_template() -> str:
    """Load the code-generation prompt template from codegen.md.

    The template uses str.format placeholders: {instrument} {timeframe}
    {family} {hypothesis} {entry} {filter} {exit} {param_hints}. The leading
    HTML comment (maintainer notes) is stripped. Raises if the file is
    missing — a broken code-gen prompt must fail loud, not silently.
    """
    global _CODEGEN_TEMPLATE_CACHE
    if _CODEGEN_TEMPLATE_CACHE is not None:
        return _CODEGEN_TEMPLATE_CACHE
    path = Path(__file__).parent / 'codegen.md'
    if not path.exists():
        raise FileNotFoundError(f'codegen.md not found at {path} — cannot build code-gen prompt')
    text = path.read_text()
    # Strip a leading <!-- ... --> maintainer-notes block
    text = re.sub(r'^\s*<!--.*?-->\s*', '', text, count=1, flags=re.DOTALL)
    _CODEGEN_TEMPLATE_CACHE = text.strip()
    return _CODEGEN_TEMPLATE_CACHE
_CODEGEN_SPLIT_MARKER = '<!-- CACHE-SPLIT'


def _split_codegen_template():
    """Return (spec_template, static_rules) for the code-gen prompt.

    The static half is byte-identical on every call, so it belongs in the SYSTEM
    message where the provider's prefix cache can hold it. Measured 2026-08-22:
    with the whole template in the user message the placeholders sat in the
    first 2%, leaving a ~44-token cacheable prefix — codegen ran at cached=0
    while the thesis path, already laid out this way, cached 69%.

    If the marker is absent the whole template comes back as the spec half and
    the static half is empty, which reproduces the pre-split behaviour exactly.
    """
    text = _get_codegen_template()
    if _CODEGEN_SPLIT_MARKER not in text:
        return text, ''
    spec, rest = text.split(_CODEGEN_SPLIT_MARKER, 1)
    static = rest.split('-->', 1)[1] if '-->' in rest else rest
    return spec.rstrip(), static.strip()



# ============================================================================
# LLM CLIENT
# ============================================================================

def _estimate_tokens(text: str) -> int:
    # rough estimate: ~4 chars/token for English/code mix
    return max(1, len(text) // 4)


def _provider_for_model(model: str):
    """OpenRouter `provider` routing override, or None for default routing.

    Pin first-party DeepSeek for its prompt caching: caching only pays off when
    requests consistently land on the SAME provider, and DeepSeek's first-party
    endpoint has long-lived context caching. `allow_fallbacks=True` keeps the
    resilience — it prefers DeepSeek but still routes elsewhere if DeepSeek is
    down (that batch just misses cache). Only PAID first-party models are pinned;
    ':free' deepseek variants route to third-party free hosts, so pinning the
    'deepseek' provider would break them — leave those on default routing.
    """
    if model.startswith('deepseek/') and not model.endswith(':free'):
        return {'order': ['deepseek'], 'allow_fallbacks': True}
    return None


def _message_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return ''.join(
            part.get('text') or part.get('content') or ''
            for part in content
            if isinstance(part, dict)
        )
    return ''


def _chat_content(resp) -> str:
    if resp.text.lstrip().startswith('data:'):
        parts = []
        for line in resp.text.splitlines():
            line = line.strip()
            if not line.startswith('data:'):
                continue
            raw = line[5:].strip()
            if raw == '[DONE]':
                break
            try:
                choice = json.loads(raw)['choices'][0]
            except Exception:
                continue
            delta = choice.get('delta') or {}
            msg = choice.get('message') or {}
            parts.append(_message_text(delta.get('content')) or _message_text(msg.get('content')))
        return ''.join(parts)
    data = resp.json()
    if isinstance(data.get('data'), dict) and 'choices' in data['data']:
        data = data['data']
    if 'error' in data and 'choices' not in data:
        raise ValueError(data['error'].get('message', str(data['error'])) if isinstance(data.get('error'), dict) else str(data['error']))
    return _message_text(data['choices'][0]['message'].get('content'))


# ============================================================================
# LLM USAGE ACCOUNTING
# ============================================================================
# Every chat-completions POST in this file goes through _post_chat, which appends
# one JSON line per call to .auto-research-logs/usage.jsonl.
#
# WHY THIS EXISTS: the API returns a `usage` block on every non-streaming
# response and nothing here read it, so per-stage cost was unmeasurable and any
# cost claim had to be estimated from the char-based "Prompt size: ~N tokens"
# line — which counts the PROMPT only, never the completion, and completions on
# these reasoning models are where the budget actually goes.
#
# JSONL and not pipeline.db on purpose: the 24/7 loop would otherwise contend for
# a write lock with every research query against the same file.
#
# Recording NEVER raises. Accounting must not be able to break generation.

_USAGE_DEFAULT_LOG_PATH = str(
    Path(__file__).resolve().parent / '.auto-research-logs' / 'usage.jsonl'
)
_USAGE_LOG_PATH = os.getenv('LLM_USAGE_LOG', _USAGE_DEFAULT_LOG_PATH)
# One id per PROCESS, and run_forever.sh runs one process per batch, so this
# groups a batch's calls without threading a batch id through every call site.
_USAGE_RUN_ID = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')


def _usage_numbers(data: dict) -> Dict[str, Any]:
    """Pull the billed counters out of an OpenAI-shaped response body."""
    usage = (data or {}).get('usage') or {}
    out = {
        'prompt_tokens': usage.get('prompt_tokens'),
        'completion_tokens': usage.get('completion_tokens'),
        'total_tokens': usage.get('total_tokens'),
    }
    prompt_details = usage.get('prompt_tokens_details') or {}
    completion_details = usage.get('completion_tokens_details') or {}
    # Cached input and reasoning output are billed on their own lines by most
    # providers. Record them separately rather than folding them in, so a
    # caching win (or a reasoning blow-out) is visible instead of averaged away.
    for key, val in (('cached_tokens', prompt_details.get('cached_tokens')),
                     ('reasoning_tokens', completion_details.get('reasoning_tokens'))):
        if val is not None:
            out[key] = val
    return out


def _record_usage(base, payload, resp, latency, stage, error=None, note=None) -> None:
    """Append one usage record. Swallows everything — see block comment."""
    # The suite mocks the POST layer in a dozen places, and every one of those
    # mocked calls used to land in the PRODUCTION log — 110 fake records with
    # prompt_chars=2 and latency 0.0 on the first run, which would have been
    # averaged into the first cost report. Under pytest, write only to a sink a
    # test pointed somewhere itself.
    if os.getenv('PYTEST_CURRENT_TEST') and _USAGE_LOG_PATH == _USAGE_DEFAULT_LOG_PATH:
        return
    try:
        messages = payload.get('messages') or []
        rec = {
            'ts': datetime.now(timezone.utc).isoformat(timespec='seconds'),
            'run': _USAGE_RUN_ID,
            'stage': stage or 'other',
            'requested': payload.get('model'),
            'base': base,
            'max_tokens': payload.get('max_tokens'),
            'prompt_chars': sum(len(m.get('content') or '') for m in messages),
            'latency_s': round(latency, 2),
        }
        if note:
            rec['note'] = note
        if error:
            rec['error'] = str(error)[:200]
        if resp is not None:
            rec['status'] = resp.status_code
            try:
                data = resp.json()
                if isinstance(data.get('data'), dict):
                    data = data['data']          # some gateways nest the body
            except Exception:
                data = None                      # SSE or a non-JSON error body
            if isinstance(data, dict):
                # The SERVED model, not the requested one: a chain that fell
                # through silently bills under a model we did not ask for, and
                # that is exactly the case a cost report must not mis-attribute.
                rec['served'] = data.get('model')
                choices = data.get('choices') or [{}]
                rec['finish_reason'] = (choices[0] or {}).get('finish_reason')
                rec.update(_usage_numbers(data))
        path = Path(_USAGE_LOG_PATH)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, 'a') as fh:
            fh.write(json.dumps(rec) + '\n')
    except Exception:
        pass


def _post_chat(base, headers, payload, timeout, stage=None, note=None):
    """The single choke point for every chat-completions POST in this file.

    Returns the raw response exactly as requests.post would; the caller keeps
    full control of status handling. A record is written on EVERY path,
    including the network-exception one, so a burned-but-failed call is still
    counted — those are pure loss and are the first thing a cost cut targets.
    """
    started = time.time()
    resp = None
    err = None
    try:
        resp = requests.post(f'{base}/chat/completions', headers=headers,
                             json=payload, timeout=timeout)
        return resp
    except Exception as e:
        err = f'{type(e).__name__}: {e}'
        raise
    finally:
        _record_usage(base, payload, resp, time.time() - started, stage, err, note)


def call_openrouter(
    system_prompt: str,
    user_prompt: str,
    model: str = DEFAULT_MODEL,
    api_key: str = None,
    temperature: float = 0.7,
    max_tokens: int = 2048,
    timeout: int = 60,
    stage: str = None,
) -> Dict[str, Any]:
    """Call one model and feed the outcome to the provider breaker.

    Thin wrapper over _call_openrouter_once so every return path (including the
    exception handlers) is recorded from one place. `model` still carries its
    provider prefix here — _call_openrouter_once strips it.
    """
    res = _call_openrouter_once(system_prompt, user_prompt, model, api_key,
                                temperature, max_tokens, timeout, stage)
    _record_provider_result(model, res.get('success', False), res.get('error'))
    return res


def _call_openrouter_once(
    system_prompt: str,
    user_prompt: str,
    model: str = DEFAULT_MODEL,
    api_key: str = None,
    temperature: float = 0.7,
    max_tokens: int = 2048,
    timeout: int = 60,
    stage: str = None,
) -> Dict[str, Any]:
    """
    Call OpenRouter API and return parsed JSON response.

    Returns:
        {'success': bool, 'candidate': dict or None, 'error': str or None}
    """
    _reasoning = _reasoning_param(model)   # keyed on the prefixed id, before stripping
    _chain_entry = model                   # _route_model rebinds `model` to the stripped id;
                                           # the unsupported-set is keyed on the prefixed one
    base, key, model, is_direct = _route_model(model, api_key)
    if is_direct and (not base or not key):
        return {'success': False, 'candidate': None,
                'error': 'direct provider endpoint/API key not set in env'}
    if not key:
        return {'success': False, 'candidate': None, 'error': 'OPENROUTER_API_KEY not set'}

    estimated_prompt_tokens = _estimate_tokens(system_prompt) + _estimate_tokens(user_prompt)
    print(f'  Prompt size: ~{estimated_prompt_tokens} tokens', flush=True)

    # Guardrail against runaway prompt growth
    if estimated_prompt_tokens > PROMPT_TOKEN_LIMIT:
        return {
            'success': False,
            'candidate': None,
            'error': f'Prompt too large (~{estimated_prompt_tokens} tokens, limit {PROMPT_TOKEN_LIMIT}). Trim failure context.'
        }

    headers = {
        'Authorization': f'Bearer {key}',
        'Content-Type': 'application/json',
    }

    payload = {
        'model': model,
        'messages': [
            {'role': 'system', 'content': system_prompt},
            {'role': 'user', 'content': user_prompt},
        ],
        'temperature': temperature,
        'max_tokens': max_tokens,
        # 9router (and any SSE-defaulting gateway) streams unless told not to —
        # a streamed body is `{json}data: [DONE]` and resp.json() dies on the
        # trailing marker. Every OpenAI-compatible endpoint accepts stream:false.
        'stream': False,
    }
    if _reasoning is not None:
        payload['reasoning'] = _reasoning     # cap gateway reasoning so answer fits budget
    payload.update(_alibaba_thinking_off(_chain_entry))   # prefixed id — `model` is stripped by now
    payload.update(_deepseek_thinking_off(_chain_entry))  # DeepSeek direct: stop CoT eating the budget
    if not is_direct:
        _provider = _provider_for_model(model)
        if _provider is not None:
            payload['provider'] = _provider  # OpenRouter-only: pin DeepSeek first-party for caching

    try:
        resp = _post_chat(base, headers, payload, timeout, stage=stage)
        resp.raise_for_status()
        # A/B PROVENANCE AT THE WIRE. The sidecar records the model this process
        # INTENDED to use; only the response says which one the gateway actually
        # served. A chain that silently fell through to its second entry would
        # otherwise be indistinguishable from the arm working, and the whole
        # experiment would be comparing the control against itself.
        if _AB_STATE:
            try:
                _served = (resp.json().get('data') or resp.json()).get('model')
                if _served and str(_served) != str(model).split(':')[-1]:
                    print(f"  [A/B] served {_served!r} for requested {model!r}", flush=True)
                elif _served:
                    print(f"  [A/B] wire OK — served {_served}", flush=True)
            except Exception:
                pass
        try:
            content = _chat_content(resp)
        except ValueError as e:
            return {'success': False, 'candidate': None, 'error': f'Model error: {str(e)[:200]}'}
        if not content:
            finish = ((resp.json().get('data') or resp.json()).get('choices') or [{}])[0].get('finish_reason')
            return {'success': False, 'candidate': None, 'error': f'Empty content from model (finish_reason={finish})'}

        candidate = _extract_json(content)
        # Salvage a judge verdict hidden behind a preamble, from the FULL content:
        # the fail-open path only ever saw content[:200]. Critique stages only —
        # codegen/thesis replies may carry a stray {} in prose or code.
        if candidate is None and stage in _CRITIQUE_STAGES:
            candidate = _salvage_critique_json(content)
        if candidate is None:
            return {'success': False, 'candidate': None, 'error': f'Failed to parse JSON: {content[:200]}'}

        meta = {'route': model, 'base_url': base}
        if isinstance(candidate, dict):
            candidate['_model_meta'] = meta
        elif isinstance(candidate, list):
            for item in candidate:
                if isinstance(item, dict):
                    item['_model_meta'] = meta
        return {'success': True, 'candidate': candidate, 'error': None}

    except requests.exceptions.HTTPError as e:
        # A gateway that rejects the `reasoning` field (400) gets one retry
        # without it, so capping never makes an otherwise-good call fail.
        # Fires on ANY 400 while the field is present — gateways that reject it
        # often return an opaque body that never names it (see glm-5.2 note at
        # _REASONING_UNSUPPORTED), so matching on the word missed the real case.
        if resp.status_code == 400 and ('reasoning' in payload or 'thinking' in payload):
            # Two rejection modes: a gateway that wants no `reasoning` cap, and a
            # 9router COMBO member that is not DeepSeek-backed and rejects the
            # `thinking` toggle (the combo can fall through to a gpt/gh member).
            # Drop whichever is present and retry once — same policy as before.
            if payload.pop('reasoning', None) is not None:
                _mark_reasoning_unsupported(_chain_entry)
            payload.pop('thinking', None)
            try:
                resp = _post_chat(base, headers, payload, timeout, stage=stage,
                                  note='retry-no-reasoning-thinking')
                resp.raise_for_status()
                content = _chat_content(resp)
                if not content:
                    finish = ((resp.json().get('data') or resp.json()).get('choices') or [{}])[0].get('finish_reason')
                    return {'success': False, 'candidate': None,
                            'error': f'Empty content from model (finish_reason={finish})'}
                candidate = _extract_json(content)
                if candidate is None and stage in _CRITIQUE_STAGES:
                    candidate = _salvage_critique_json(content)
                if candidate is None:
                    return {'success': False, 'candidate': None, 'error': f'Failed to parse JSON: {content[:200]}'}
                meta = {'route': model, 'base_url': base}
                if isinstance(candidate, dict):
                    candidate['_model_meta'] = meta
                elif isinstance(candidate, list):
                    for item in candidate:
                        if isinstance(item, dict):
                            item['_model_meta'] = meta
                return {'success': True, 'candidate': candidate, 'error': None}
            except Exception as re:
                return {'success': False, 'candidate': None, 'error': f'HTTP error after reasoning-strip retry: {re}'}
        try:
            err_body = resp.text[:500]
            return {'success': False, 'candidate': None, 'error': f'HTTP {resp.status_code}: {err_body}'}
        except Exception:
            return {'success': False, 'candidate': None, 'error': f'HTTP error: {e}'}
    except requests.exceptions.Timeout:
        return {'success': False, 'candidate': None, 'error': f'{base} timeout'}
    except requests.exceptions.RequestException as e:
        return {'success': False, 'candidate': None, 'error': f'API error: {e}'}
    except Exception as e:
        # Dump the raw response body so we can diagnose the actual failure
        try:
            raw_body = resp.text[:600]
        except Exception:
            raw_body = '(no response body)'
        return {'success': False, 'candidate': None, 'error': f'Unexpected error: {e} | body: {raw_body}'}


_CODE_SYSTEM_PROMPT = (
    "You are a quantitative trading strategy coder. "
    "Output EXACTLY two fenced blocks and nothing else:\n"
    "1. ```python\\n<generate_signals function>\\n```\n"
    "2. ```json\\n{\"param_grid\": {...}, \"archetype\": \"standard\"}\\n```\n"
    "No explanation, no prose, no extra text."
)


_INSTRUMENT2_ALIASES = {
    'WTI_USD': 'WTICO_USD',
    'CL_USD': 'WTICO_USD',
    'XTI_USD': 'WTICO_USD',
    'BRENT_USD': 'BCO_USD',
    'XBR_USD': 'BCO_USD',
    'NG_USD': 'NATGAS_USD',
    'XNG_USD': 'NATGAS_USD',
    'HK50_USD': 'HK33_HKD',
    'HK50_HKD': 'HK33_HKD',
    'ZW_USD': 'WHEAT_USD',
    'WEAT_USD': 'WHEAT_USD',
    'ZC_USD': 'CORN_USD',
    'ZS_USD': 'SOYBN_USD',
    'JPY_USD': 'USD_JPY',
    'CHF_USD': 'USD_CHF',
    'CAD_USD': 'USD_CAD',
    'CNH_USD': 'USD_CNH',
    'HKD_USD': 'USD_HKD',
}

_VALID_OANDA_INSTRUMENTS = frozenset({
    # FX majors & crosses
    'EUR_USD', 'GBP_USD', 'USD_JPY', 'USD_CHF', 'USD_CAD', 'AUD_USD', 'NZD_USD',
    'EUR_GBP', 'EUR_JPY', 'GBP_JPY', 'EUR_CHF', 'GBP_CHF', 'AUD_JPY', 'NZD_JPY',
    'CAD_JPY', 'CHF_JPY', 'AUD_NZD', 'EUR_AUD', 'GBP_AUD', 'EUR_CAD', 'GBP_CAD',
    'AUD_CAD', 'NZD_CAD', 'EUR_NZD', 'GBP_NZD', 'AUD_CHF', 'NZD_CHF', 'CAD_CHF',
    'USD_CNH', 'USD_HKD', 'USD_SGD', 'USD_MXN', 'USD_ZAR', 'USD_NOK', 'USD_SEK',
    # Metals, energy, ags
    'XAU_USD', 'XAG_USD', 'XCU_USD', 'XPT_USD', 'XPD_USD',
    'WTICO_USD', 'BCO_USD', 'NATGAS_USD',
    'CORN_USD', 'SOYBN_USD', 'WHEAT_USD', 'SUGAR_USD',
    # Crypto
    'BTC_USD', 'ETH_USD', 'LTC_USD', 'BCH_USD',
    # Indices & bonds
    'SPX500_USD', 'NAS100_USD', 'US30_USD', 'US2000_USD',
    'DE30_EUR', 'UK100_GBP', 'FR40_EUR', 'EU50_EUR',
    'JP225_USD', 'JP225Y_JPY', 'AU200_AUD', 'HK33_HKD', 'CN50_USD', 'SG30_SGD',
    'USB02Y_USD', 'USB05Y_USD', 'USB10Y_USD', 'USB30Y_USD',
})


def _parse_instrument2(val: Any, primary: Optional[str] = None) -> Optional[str]:
    """Return a valid OANDA second-leg symbol, or None for null/invalid/self values.

    Common LLM hallucinations (e.g. WTI_USD, CL_USD, BRENT_USD, HK50_USD, ZW_USD,
    JPY_USD, NG_USD) are mapped to their real OANDA equivalents; unrecognised
    symbols (e.g. DXY_USD, NZ200_AUD) and self-pairs return None so callers fall
    back to `_infer_instrument2`.
    """
    if not isinstance(val, str):
        return None
    cleaned = val.strip().upper()
    if not cleaned or cleaned in ('NONE', 'NULL', 'N/A'):
        return None
    cleaned = _INSTRUMENT2_ALIASES.get(cleaned, cleaned)
    if cleaned not in _VALID_OANDA_INSTRUMENTS:
        return None
    if primary and cleaned == primary.strip().upper():
        return None
    return cleaned


def _code_candidate_from_pair(python_code: str, param_json: str) -> Dict[str, Any]:
    try:
        meta = json.loads(param_json)
    except json.JSONDecodeError as e:
        raise ValueError(f'param_grid JSON invalid: {e}') from e
    if not isinstance(meta, dict):
        raise ValueError('param_grid JSON must be an object')
    param_grid = meta.get('param_grid', {})
    if not isinstance(param_grid, dict) or not param_grid:
        raise ValueError('param_grid missing or empty in json block')
    out = {
        'code': python_code,
        'param_grid': param_grid,
        'archetype': meta.get('archetype', 'standard'),
    }
    inst2 = _parse_instrument2(meta.get('instrument2'))
    if inst2:
        out['instrument2'] = inst2
    if isinstance(meta.get('rationale'), str) and meta['rationale'].strip():
        out['rationale'] = meta['rationale'].strip()
    if isinstance(meta.get('timeframe'), str) and meta['timeframe'].strip():
        out['timeframe'] = meta['timeframe'].strip().upper()
    return out


def _extract_code_blocks(text: str) -> Dict[str, Any]:
    """
    Parse the two-block code-gen response format:
      ```python\\n<code>\\n```
      ```json\\n{param_grid, archetype}\\n```

    Returns {'code': str, 'param_grid': dict, 'archetype': str[, 'instrument2': str]}
    or raises ValueError.
    """
    import re
    python_code = None
    param_json  = None

    # Extract all fenced blocks
    blocks = re.findall(r'```(\w*)\n(.*?)```', text, re.DOTALL)
    for lang, content in blocks:
        lang = lang.strip().lower()
        content = content.strip()
        if lang == 'python' and python_code is None:
            python_code = content
        elif lang == 'json' and param_json is None:
            param_json = content

    if not python_code:
        raise ValueError('No ```python block found in response')
    if not param_json:
        raise ValueError('No ```json block found in response')

    return _code_candidate_from_pair(python_code, param_json)


# ── Batched codegen (2026-12-19) ─────────────────────────────────────────────
# One LLM call can code several independent theses because the ~3.1k-token
# static rules are cached once instead of re-sent per spec. 4 -> 8 -> 11
# (2026-12-22): usage.jsonl showed ~2.3k uncached tokens per request regardless
# of prompt layout (provider/prefix overhead), so larger batches cut the
# uncached tail roughly a third while keeping output within the 240s timeout.
# The per-item output format is the exact two fenced blocks the single path
# uses, just preceded by a `### ITEM k` marker.
CODEGEN_BATCH_SIZE = max(1, int(os.getenv('CODEGEN_BATCH_SIZE', '11')))
CODEGEN_BATCH_CONCURRENCY = max(1, int(os.getenv('CODEGEN_BATCH_CONCURRENCY', '3')))
# Single-pass direct batch generation (2026-12-26): collapses thesis_batch +
# codegen_batch into one slim-prompt LLM stage (`stage='direct_batch'`) when no
# intermediate LLM gate (SELF_CRITIQUE / JEV) is active. Opt-in via
# DIRECT_CODEGEN=1 so pass-rate parity can be verified before retiring 2-stage.
DIRECT_CODEGEN = os.getenv('DIRECT_CODEGEN', '0').strip().lower() in (
    '1', 'true', 'yes', 'on')
DIRECT_BATCH_SIZE = max(1, int(os.getenv('DIRECT_BATCH_SIZE', '6')))
_CODE_BATCH_HEADER = (
    "You are a quantitative trading strategy coder. You will receive N independent "
    "STRATEGY SPECs delimited by '### SPEC k'. For EVERY spec, in order, output:\n"
    "### ITEM k\n"
    "```python\n<full generate_signals function>\n```\n"
    "```json\n{\"param_grid\": {...}, \"archetype\": \"standard\"}\n```\n"
    "No explanation, no prose, no extra text."
)


def _extract_code_batch(text, n):
    """Parse up to n `### ITEM k` sections into candidates (None for misses)."""
    out = [None] * n
    matches = list(re.finditer(r'(?im)^\s*#{2,4}\s*ITEM\s*(\d+)\b[^\n]*$', text))
    if matches:
        for pos, m in enumerate(matches):
            k = int(m.group(1))
            if not (1 <= k <= n) or out[k - 1] is not None:
                continue
            end = matches[pos + 1].start() if pos + 1 < len(matches) else len(text)
            try:
                out[k - 1] = _extract_code_blocks(text[m.end():end])
            except ValueError:
                continue
        # Never run the positional fallback when ITEM markers were present: if
        # one item failed to parse, a sequential list would shift later items'
        # code onto earlier theses. Leave misses as None for single-item fallback.
        return out
    # Tolerance fallback: models sometimes drop all markers and emit 2n blocks.
    # Require EVERY attempted pair to parse cleanly and total count == n so a
    # dropped pair inside >n blocks can never shift later slots onto earlier theses.
    blocks = re.findall(r'```(\w*)\n(.*?)```', text, re.DOTALL)
    parsed = []
    pending_py = None
    for lang, content in blocks:
        lang = lang.strip().lower()
        if lang == 'python':
            if pending_py is not None or not content.strip():
                return out
            pending_py = content.strip()
        elif lang == 'json':
            if pending_py is None:
                return out
            try:
                parsed.append(_code_candidate_from_pair(pending_py, content.strip()))
            except ValueError:
                return out
            pending_py = None
    if pending_py is not None or len(parsed) != n:
        return out
    return parsed


def generate_code_batch_via_openrouter(prompts, system_prompt=None):
    """Generate code for several specs in one call. Returns per-item candidates.

    Fail-soft: unrecovered items are None and the caller falls back to the
    single-item path for those slots. Never raises.
    """
    n = len(prompts)
    if not n:
        return {'success': True, 'candidates': [], 'error': None}
    user = (
        f"Generate code for ALL {n} specs below, one `### ITEM k` section per "
        f"spec in the same order.\n\n"
        + "\n\n".join(f"### SPEC {i}\n{p}" for i, p in enumerate(prompts, 1))
    )
    last_error = 'No fallback models configured'
    for backoff in (0, 5):
        if backoff:
            time.sleep(backoff)
        had_transient = False
        for model in _chain_order(CODE_FALLBACK_MODELS):
            _base, _key, _m, _direct = _route_model(model)
            if _direct and (not _base or not _key):
                last_error = 'direct provider endpoint/API key not set in env'
                continue
            _sys = _CODE_BATCH_HEADER + '\n\n' + (system_prompt or '')
            if model.startswith((_DEEPSEEK_PREFIX, _NINEROUTER_PREFIX)):
                _max_tokens = max(4000, n * 2200)
            else:
                _max_tokens = max(12000, n * 3000)
            payload = {
                'model': _m,
                'messages': [{'role': 'system', 'content': _sys},
                             {'role': 'user', 'content': user}],
                'temperature': 0.3, 'max_tokens': _max_tokens, 'stream': False,
            }
            _r = _reasoning_param(model)
            if _r is not None:
                payload['reasoning'] = _r
            payload.update(_alibaba_thinking_off(model))
            payload.update(_deepseek_thinking_off(model))
            payload['enable_thinking'] = False
            try:
                resp = _post_chat(
                    _base,
                    {'Authorization': f'Bearer {_key}',
                     'Content-Type': 'application/json'},
                    payload, 240, stage='codegen_batch')
                if resp.status_code == 400 and (
                        'reasoning' in payload or 'thinking' in payload):
                    if payload.pop('reasoning', None) is not None:
                        _mark_reasoning_unsupported(model)
                    payload.pop('thinking', None)
                    payload.pop('enable_thinking', None)
                    resp = _post_chat(
                        _base, {'Authorization': f'Bearer {_key}',
                                'Content-Type': 'application/json'},
                        payload, 240, stage='codegen_batch',
                        note='retry-no-reasoning-thinking')
            except requests.exceptions.RequestException as e:
                last_error = f'Request error: {e}'
                had_transient = True
                _record_provider_result(model, False, last_error)
                continue
            if resp.status_code == 429:
                last_error = f'HTTP 429: {resp.text[:200]}'
                had_transient = True
                _record_provider_result(model, False, last_error)
                continue
            if resp.status_code != 200:
                last_error = f'HTTP {resp.status_code}: {resp.text[:200]}'
                _record_provider_result(model, False, last_error)
                continue
            try:
                content = _chat_content(resp)
            except ValueError as e:
                last_error = str(e)[:200]
                _record_provider_result(model, False, f'model error: {last_error}')
                continue
            if not content.strip():
                last_error = 'Empty content from model'
                had_transient = True
                _record_provider_result(model, False, last_error)
                continue
            cands = _extract_code_batch(content, n)
            if not any(c is not None for c in cands):
                last_error = 'Parse error: no ITEM sections parsed'
                had_transient = True
                _record_provider_result(model, False, last_error)
                continue
            meta = {'codegen_route': model, 'codegen_base_url': _base,
                    'repair': 'batch_prefetch'}
            for c in cands:
                if c is not None:
                    c['_model_meta'] = dict(meta)
            _record_provider_result(model, True)
            return {'success': True, 'candidates': cands, 'error': None}
        if not had_transient:
            break
    return {'success': False, 'candidates': [None] * n,
            'error': f'All fallback models failed. Last: {last_error}'}


def _get_direct_codegen_template() -> str:
    """Load the slim unified single-pass prompt from direct_codegen.md."""
    path = Path(__file__).parent / 'direct_codegen.md'
    if not path.exists():
        raise FileNotFoundError(
            f'direct_codegen.md not found at {path} — cannot run direct batch generation')
    return path.read_text().strip()


def _direct_slot_bucket(constraint: str, wild: bool) -> str:
    """Coarse category key used to group slots so each chunk carries only 2-3 constraints."""
    label = _slot_label(constraint, wild)
    head = label.split('[')[0].lower()
    if head in ('creative', 'exploit', 'directed'):
        return 'standard'
    return head


def generate_direct_batch_via_openrouter(user_prompt: str, n: int,
                                         system_prompt: Optional[str] = None) -> Dict[str, Any]:
    """Single-pass direct batch generation: N slot specs -> N coded candidates in 1 call."""
    if not n:
        return {'success': True, 'candidates': [], 'error': None}
    _sys = system_prompt if system_prompt is not None else _get_direct_codegen_template()
    last_error = 'No fallback models configured'
    for backoff in (0, 5):
        if backoff:
            time.sleep(backoff)
        had_transient = False
        for model in _chain_order(CODE_FALLBACK_MODELS):
            _base, _key, _m, _direct = _route_model(model)
            if _direct and (not _base or not _key):
                last_error = 'direct provider endpoint/API key not set in env'
                continue
            _max_tokens = (max(4000, n * 1800)
                           if model.startswith((_DEEPSEEK_PREFIX, _NINEROUTER_PREFIX))
                           else max(10000, n * 2400))
            payload = {
                'model': _m,
                'messages': [{'role': 'system', 'content': _sys},
                             {'role': 'user', 'content': user_prompt}],
                'temperature': 0.5, 'max_tokens': _max_tokens, 'stream': False,
            }
            _r = _reasoning_param(model)
            if _r is not None:
                payload['reasoning'] = _r
            payload.update(_alibaba_thinking_off(model))
            payload.update(_deepseek_thinking_off(model))
            payload['enable_thinking'] = False
            try:
                resp = _post_chat(
                    _base,
                    {'Authorization': f'Bearer {_key}',
                     'Content-Type': 'application/json'},
                    payload, 240, stage='direct_batch')
                if resp.status_code == 400 and (
                        'reasoning' in payload or 'thinking' in payload):
                    if payload.pop('reasoning', None) is not None:
                        _mark_reasoning_unsupported(model)
                    payload.pop('thinking', None)
                    payload.pop('enable_thinking', None)
                    resp = _post_chat(
                        _base, {'Authorization': f'Bearer {_key}',
                                'Content-Type': 'application/json'},
                        payload, 240, stage='direct_batch',
                        note='retry-no-reasoning-thinking')
            except requests.exceptions.RequestException as e:
                last_error = f'Request error: {e}'
                had_transient = True
                _record_provider_result(model, False, last_error)
                continue
            if resp.status_code == 429:
                last_error = f'HTTP 429: {resp.text[:200]}'
                had_transient = True
                _record_provider_result(model, False, last_error)
                continue
            if resp.status_code != 200:
                last_error = f'HTTP {resp.status_code}: {resp.text[:200]}'
                _record_provider_result(model, False, last_error)
                continue
            try:
                content = _chat_content(resp)
            except ValueError as e:
                last_error = str(e)[:200]
                _record_provider_result(model, False, f'model error: {last_error}')
                continue
            if not content.strip():
                last_error = 'Empty content from model'
                had_transient = True
                _record_provider_result(model, False, last_error)
                continue
            cands = _extract_code_batch(content, n)
            if not any(c is not None for c in cands):
                last_error = 'Parse error: no ITEM sections parsed'
                had_transient = True
                _record_provider_result(model, False, last_error)
                continue
            meta = {'route': 'direct_batch', 'codegen_route': model,
                    'codegen_base_url': _base, 'repair': 'direct_batch'}
            for c in cands:
                if c is not None:
                    c['_model_meta'] = dict(meta)
            _record_provider_result(model, True)
            return {'success': True, 'candidates': cands, 'error': None}
        if not had_transient:
            break
    return {'success': False, 'candidates': [None] * n,
            'error': f'All fallback models failed. Last: {last_error}'}


def _generate_direct_batch(schedule: list, failed_ctx: str = "",
                           phase_block: str = "") -> Dict[int, Dict[str, Any]]:
    """Generate coded candidates directly from the batch schedule in 1 LLM stage.

    Groups slots by category bucket before balanced chunking (e.g. 31 -> 11+10+10)
    so each call carries only the 2-3 category constraint blocks it actually uses
    while sharing one ~1.1k-token static system prompt (`direct_codegen.md`).
    Returns {1-based iteration: candidate_dict}.
    """
    if not schedule:
        return {}
    entries = _constraint_library()
    indexed = [(idx, slot) for idx, slot in enumerate(schedule, 1)]
    # Group by bucket so sibling category slots share one chunk and only that
    # chunk's constraint definitions are included in its user message.
    indexed.sort(key=lambda pair: (_direct_slot_bucket(pair[1][1], pair[1][2]), pair[0]))

    n_total = len(indexed)
    n_groups = max(1, (n_total + DIRECT_BATCH_SIZE - 1) // DIRECT_BATCH_SIZE)
    base_sz, rem = divmod(n_total, n_groups)
    groups = []
    pos = 0
    for g in range(n_groups):
        sz = base_sz + (1 if g < rem else 0)
        groups.append(indexed[pos:pos + sz])
        pos += sz

    # Put the static constraint library in the SYSTEM prompt so all 15 static
    # category/standard bases stay 100% prefix-cached across every call all night
    # (~4.3k cached system tokens vs re-sending ~5.7k uncached tokens/batch in user).
    system_prompt = _get_direct_codegen_template() + _constraint_library_block()
    print(f"  [Direct batch] generating {n_total} strategies in {len(groups)} "
          f"single-pass calls (sizes={[len(g) for g in groups]}, "
          f"concurrency={CODEGEN_BATCH_CONCURRENCY})", flush=True)

    def _build_chunk_prompt(group):
        slot_lines = []
        for k, (_orig_iter, (inst, constraint, wild, _, detector, tf)) in enumerate(group, 1):
            ref = _constraint_ref(constraint, entries)
            parts = [f"### SLOT {k}",
                     f"Instrument={inst}",
                     f"{'[WILD] ' if wild else ''}CONSTRAINT: {ref}"]
            if tf:
                parts.append(f"TIMEFRAME: {tf} (use {tf} bars)")
            if detector:
                parts.append(f"REGIME DETECTOR (independent filter): {detector}")
            fp_line = _fp_compact(inst, tf)
            if fp_line:
                parts.append(fp_line)
            slot_lines.append(" | ".join(parts[:3]) + (
                "\n" + "\n".join(parts[3:]) if len(parts) > 3 else ""))
        return (
            f"Design and implement ALL {len(group)} strategies below, one `### ITEM k` "
            f"section per slot in order.\n"
            f"{phase_block}"
            f"{failed_ctx}"
            + "\n\n".join(slot_lines)
        )

    def _run_group(group):
        res = generate_direct_batch_via_openrouter(
            _build_chunk_prompt(group), len(group), system_prompt=system_prompt)
        out = {}
        if res.get('success'):
            for (orig_iter, slot), cand in zip(group, res.get('candidates') or []):
                if cand is None:
                    continue
                inst, constraint, wild, _, _detector, tf_forced = slot
                cand['instrument'] = inst
                cand['_slot_label'] = _slot_label(constraint, wild)
                cand['academic_anomaly'] = _assigned_academic_anomaly(constraint)
                if tf_forced:
                    cand['timeframe'] = tf_forced
                out[orig_iter] = cand
        return out

    results_map: Dict[int, Dict[str, Any]] = {}
    warmup = os.getenv('DIRECT_CACHE_WARMUP', '1').strip().lower() not in ('0', 'false', 'no', 'off')
    try:
        from concurrent.futures import ThreadPoolExecutor
        if len(groups) > 1 and CODEGEN_BATCH_CONCURRENCY > 1 and warmup:
            results_map.update(_run_group(groups[0]))
            rest = groups[1:]
            if len(rest) == 1:
                results_map.update(_run_group(rest[0]))
            else:
                workers = min(CODEGEN_BATCH_CONCURRENCY, len(rest))
                with ThreadPoolExecutor(max_workers=workers) as ex:
                    for part in ex.map(_run_group, rest):
                        results_map.update(part)
        else:
            workers = min(CODEGEN_BATCH_CONCURRENCY, len(groups))
            with ThreadPoolExecutor(max_workers=workers) as ex:
                for part in ex.map(_run_group, groups):
                    results_map.update(part)
    except Exception as e:
        print(f"  [Direct batch] failed-soft: {e}", flush=True)
    print(f"  [Direct batch] ✓ {len(results_map)}/{n_total} candidates generated", flush=True)
    return results_map

# NOTE (2026-09-13): DeepSeek native JSON mode (response_format:{"type":"json_object"})
# was tried for codegen while thinking was disabled, to stop deepseek-flash dropping
# the ```json fenced block. It was rolled back: the JSON-mode endpoint has a documented
# "occasionally returns empty content" bug, and the fenced-block prompt turned out to be
# reliable on its own. Thinking is now OFF for codegen as well (see
# _deepseek_thinking_off), and the fenced-block output still parses — so JSON mode
# remains unnecessary. Leaving JSON mode off for codegen.


def _is_transient_err(err: str) -> bool:
    e = (err or '').lower()
    return ('429' in e or 'request error' in e or 'timed out' in e
            or 'temporarily' in e or 'resolve' in e or 'connection' in e
            or 'empty content' in e or 'parse error' in e)


def generate_code_via_openrouter(prompt: str, max_retries: int = 2, api_key: str = None,
                                 system_prompt: str = None) -> Dict[str, Any]:
    """
    Generate strategy code via OpenRouter free models (rotated in order).
    Models return two fenced blocks (python + json) instead of one large JSON
    to avoid truncation on free-tier token limits.

    Retries the whole free list after a short backoff when EVERY model fails on a
    TRANSIENT error (429 / network-DNS blip) — this replaces the dropped paid
    deepseek-chat backstop: a rate-limit that clears in a few seconds becomes a
    success instead of an iteration error. Model-specific failures (parse/empty/4xx)
    do not retry, so a bad generation doesn't waste the backoff.
    Returns {'success': bool, 'candidate': dict or None, 'error': str or None}
    """
    last_error = 'No fallback models configured'
    for backoff in (0, 5, 15):
        if backoff:
            print(f'  [Retry] free models transient-failed — waiting {backoff}s then retrying list', flush=True)
            time.sleep(backoff)
        had_transient = False
        for model in _chain_order(CODE_FALLBACK_MODELS):
            print(f'  [Fallback] Trying {model}...', flush=True)
            _base, _key, _m, _direct = _route_model(model)
            if _direct and (not _base or not _key):
                last_error = 'direct provider endpoint/API key not set in env'
                print(f'  [Fallback] {model} skipped: {last_error}', flush=True)
                continue
            # Raw call (OpenRouter or BytePlus) — we parse the response ourselves
            # Thinking is OFF here like every other leg, and with thinking off
            # deepseek-flash reliably emits the two fenced blocks — so JSON mode is
            # NOT used here.
            _header = _CODE_SYSTEM_PROMPT
            _sys = (_header + '\n\n' + system_prompt) if system_prompt else _header
            # Codegen token cap. DeepSeek first-party gets 4000: with thinking OFF its
            # completions average ~1000-1300 tokens (measured 2026-09-12/13), so 4000
            # is ~3x the median and leaves room for a large param_grid. It is NOT the
            # old CoT headroom — codegen no longer emits reasoning_content, and a
            # 12000 budget is what let a runaway CoT finish_reason=length with no
            # answer. ninerouter:codegen is also DeepSeek-flash-with-thinking-off
            # through 9router, so it gets 4000 too. Other providers
            # (alibaba/byteplus) keep 12000 — their reasoning models spend budget on
            # reasoning_content before content, and some still need the headroom
            # (see the opencode note at _reasoning_param).
            _codegen_max_tokens = (4000 if model.startswith((_DEEPSEEK_PREFIX, _NINEROUTER_PREFIX))
                                   else 12000)
            _codegen_payload = {
                'model': _m,
                'messages': [
                    {'role': 'system', 'content': _sys},
                    {'role': 'user',   'content': prompt},
                ],
                'temperature': 0.3,
                'max_tokens': _codegen_max_tokens,
                'stream': False,
            }
            _cg_reasoning = _reasoning_param(model)   # cap reasoning; keyed on prefixed id
            if _cg_reasoning is not None:
                _codegen_payload['reasoning'] = _cg_reasoning
            _codegen_payload.update(_alibaba_thinking_off(model))
            # Thinking OFF for codegen too — see _deepseek_thinking_off docstring for
            # the billing evidence. This drops reasoning_tokens to 0 and removes the
            # finish_reason=length truncations that were forcing regenerations.
            _codegen_payload.update(_deepseek_thinking_off(model))
            # Alibaba's field, not DeepSeek's: the `ali/*` legs behind the
            # ninerouter `codegen` combo IGNORE {'thinking':{'type':'disabled'}}
            # and spend the whole 4000-token cap on reasoning_content, returning
            # finish_reason=length with content='' (measured 2026-10-13: ali
            # truncated 44/131 codegen calls, bp 0/289). `enable_thinking:false`
            # is honoured there — same prompt/probe returns finish_reason=stop
            # with content. Harmless on legs that don't know the field.
            _codegen_payload['enable_thinking'] = False
            try:
                resp = _post_chat(
                    _base,
                    {
                        'Authorization': f'Bearer {_key}',
                        'Content-Type': 'application/json',
                    },
                    _codegen_payload,
                    180,
                    stage='codegen',
                )
                if resp.status_code == 400 and ('reasoning' in _codegen_payload
                                                or 'thinking' in _codegen_payload):
                    if _codegen_payload.pop('reasoning', None) is not None:
                        _mark_reasoning_unsupported(model)   # gateway rejects the cap
                    _codegen_payload.pop('thinking', None)   # non-DeepSeek combo member
                    _codegen_payload.pop('enable_thinking', None)   # same family as thinking
                    resp = _post_chat(
                        _base,
                        {'Authorization': f'Bearer {_key}', 'Content-Type': 'application/json'},
                        _codegen_payload, 180,
                        stage='codegen', note='retry-no-reasoning-thinking')
            except requests.exceptions.RequestException as e:
                last_error = f'Request error: {e}'; had_transient = True
                _record_provider_result(model, False, last_error)
                print(f'  [Fallback] {model} request failed: {last_error[:120]}', flush=True)
                continue

            if resp.status_code == 429:
                last_error = f'HTTP 429: {resp.text[:200]}'; had_transient = True
                _record_provider_result(model, False, last_error)
                print(f'  [Fallback] {model} rate-limited/unavailable, trying next...', flush=True)
                continue
            if resp.status_code != 200:
                last_error = f'HTTP {resp.status_code}: {resp.text[:200]}'
                _record_provider_result(model, False, last_error)
                print(f'  [Fallback] {model} failed: {last_error[:120]}', flush=True)
                continue

            try:
                content = _chat_content(resp)
            except ValueError as e:
                last_error = str(e)[:200]
                _record_provider_result(model, False, f'model error: {last_error}')
                print(f'  [Fallback] {model} model error: {last_error[:120]}', flush=True)
                continue

            if not content.strip():
                try:
                    finish = ((resp.json().get('data') or resp.json()).get('choices') or [{}])[0].get('finish_reason')
                except Exception:
                    finish = 'unknown'
                last_error = f'Empty content from model (finish_reason={finish})'
                had_transient = True
                _record_provider_result(model, False, last_error)
                print(f'  [Fallback] {model} failed: {last_error}', flush=True)
                continue

            try:
                blocks = _extract_code_blocks(content)
                blocks['_model_meta'] = {'codegen_route': model, 'codegen_base_url': _base}
                _record_provider_result(model, True)
                print(f'  [Fallback] {model} succeeded', flush=True)
                return {'success': True, 'candidate': blocks, 'error': None}
            except ValueError as e:
                last_error = f'Parse error: {e}'
                had_transient = True
                _record_provider_result(model, False, f'Failed to parse: {e}')
                print(f'  [Fallback] {model} failed: {last_error[:120]}', flush=True)

        if not had_transient:
            break   # all failures were model-specific — a backoff retry won't help

    return {'success': False, 'candidate': None, 'error': f'All fallback models failed. Last: {last_error}'}


# Bounded "exploit" slots (2026-06-16): a few schedule slots steer toward families
# with demonstrated REAL edge that failed ONLY on drawdown, with a risk-control
# instruction. Bounded + NEVER on wild slots, so the random rotation stays the
# exploration backbone — data-driven focus must not collapse diversity.
EXPLOIT_SLOT_EVERY = 15   # ~1 exploit slot per 15 non-wild iterations (~2 of a 31-batch)

# Minimum counted failures for the end-of-batch meta-review to fire. 10, not the
# old 15: the exit-mechanism rule pushed rejections earlier in the funnel, so a
# 20-iteration batch now records 10-12 counted failures where it used to record
# ~19 (the earlier rejections never reach the validation branch that counts).
# Held BELOW the observed floor so a normal batch still refreshes the directive,
# while a batch that mostly SUCCEEDS does not spend a paid LLM call on nothing.
META_REVIEW_MIN_FAILURES = 10
# Whether the bounded exploit slots are active. Default OFF; the A/B controller
# ties it to the data-driven arm, so a 'DRIVEN' batch gets fingerprint + exploit
# and a 'NORMAL' batch gets neither (pure original random rotation).
EXPLOIT_ENABLED = os.environ.get('EXPLOIT_ENABLED', '1') != '0'  # on by default — DRIVEN graduated 2026-06-18


def _exploit_instruments() -> list:
    """DD-blocked-edge families for the bounded exploit slots — or [] when disabled
    (EXPLOIT_ENABLED off → pure rotation) or on any error (fail-soft)."""
    if not EXPLOIT_ENABLED:
        return []
    try:
        from meta_review import dd_blocked_instruments
        return dd_blocked_instruments()
    except Exception:
        return []


# Forced calendar/seasonal slot (2026-06-28): systematically generate two-sided,
# regime-independent flow edges to diversify a book that's otherwise directional beta.
_CALENDAR_CONSTRAINT = _category_constraint('calendar')  # categories/calendar.md

# EVENT bucket, one of the ten DEALT categories since 2026-09-16 (it was a forced
# i%10==5 slot from 2026-07-08). Constraint text lives in categories/event.md; it
# MUST literally contain 'days_to_event'/'event_window' so the schedule's is_event
# daily-pin fires (these columns are day-resolution — meaningless on weekly bars).
# The window and gate site are PINNED per visit by _event_mode_for.
_EVENT_CONSTRAINT = _category_constraint('event')  # categories/event.md

# Forced NNFX slot (2026-07-13): multi-layer indicator filter pattern (baseline →
# confirmation → volume → exit) to diversify away from single-indicator entries.
_NNFX_CONSTRAINT = _category_constraint('nnfx')    # categories/nnfx.md

# NNFX LAYER ROTATION (2026-09-17). The constraint above has always LISTED four
# baselines and five confirmation families and said "Rotate choices; DO NOT
# default" — and the model ignored it. Measured over the 339 NNFX generations in
# pipeline.db: Fisher was the confirmation in 256 (76%), and the top three
# (baseline + Fisher) pairs were 79% of the family (kijun 2, stochastic 1,
# awesome-oscillator 7). So the family's pass rate was never a measurement of
# NNFX — it was one indicator pair repeated ~3x per batch. Same primacy bias the
# asset slot hit and the academic sleeve documents ("an unpinned model collapses
# to momentum on nearly every call"); same fix: pin ONE layer set per visit.
# The 20 (baseline, confirmation) pairs are covered in order, and the volatility
# layer moves on one step per full pass — including 'none', because the
# constraint allows the third layer only when it does not starve entries.
_NNFX_BASELINES = (
    ('EMA-slope', 'the slope of a 50-200 bar EMA (EMA minus EMA.shift(k)); never a price/EMA cross'),
    ('Donchian-midpoint-slope',
     'the slope of the Donchian midpoint ((rolling high + rolling low) / 2) over a 20-bar channel'),
    ('regression-slope',
     'a rolling least-squares slope computed vectorized over the window, never .apply()'),
    ('Kijun-slope',
     'the slope of the Kijun-Sen over its documented 26 bars, using the displacement that '
     'distinguishes it from the Donchian midpoint'),
)
_NNFX_CONFIRMATIONS_V2 = (
    ('Fisher-transform', 'an Ehlers Fisher transform of price crossing its own signal line'),
    ('ROC', 'a raw rate-of-change / N-bar return crossing zero'),
    ('CCI', 'a Commodity Channel Index crossing +/-50 (or a tunable CCI threshold whose loosest sweep value is <= 50; do not hard-code the rare +/-100 level)'),
    ('Stochastic', 'a %K/%D stochastic crossover with %K above 50 for longs / below 50 for shorts (do NOT require the outer 20% extremes)'),
    ('Awesome-Oscillator', 'the SIGN of the Awesome Oscillator agreeing with the baseline (AO > 0 for long, AO < 0 for short; no fresh crossover required)'),
)
_NNFX_CONFIRMATIONS_LEGACY = (
    ('Fisher-transform', 'an Ehlers Fisher transform of price crossing its own signal line'),
    ('ROC', 'a raw rate-of-change / N-bar return crossing zero'),
    ('CCI', 'a Commodity Channel Index crossing +/-100'),
    ('Stochastic', 'a %K/%D stochastic, only the outer 20% bands counting as a signal'),
    ('Awesome-Oscillator', 'an Awesome Oscillator crossing zero'),
)
_NNFX_CONFIRMATIONS = _NNFX_CONFIRMATIONS_V2 if THESIS_QUALITY_V2 else _NNFX_CONFIRMATIONS_LEGACY
# The volatility layer is expressed as a comparison against its OWN rolling median,
# never as a 'percentile': the word itself was the bug. Measured 2026-09-29, 16 of the
# 17 NNFX slots that died with ZERO entries had written an explicit quantile cut
# (`quantile(0.8)`, `percentile > 0.7`) off a pin that said 'the ATR percentile above
# its own median' — the model read 'percentile' and picked the 80th, which removes most
# of an already-rare crossing. Same mechanism, no trigger word.
# MEASURED 2026-12-20 (last night's 161 batches, 483 NNFX slots): a pinned vol
# filter starved 30-40% of slots (Bollinger 39%, realized-vol 40%, ATR 30%) against
# 9% when the filter was 'none'. Keep the three filters measurable but deal 'none'
# every other phase so half the NNFX slots stay tradeable.
_NNFX_VOL_FILTERS_V2 = (
    ('none', 'NO volatility filter — the two layers above ARE the whole design; set filter_condition to "None — intentionally ungated per slot pin"'),
    ('Bollinger-width-above-its-60bar-median',
     'the Bollinger bandwidth above its own 60-bar median (about half the bars)'),
    ('none', 'NO volatility filter — the two layers above ARE the whole design; set filter_condition to "None — intentionally ungated per slot pin"'),
    ('realized-vol-above-its-60bar-median',
     '20-bar realized volatility above its own 60-bar median (about half the bars)'),
    ('none', 'NO volatility filter — the two layers above ARE the whole design; set filter_condition to "None — intentionally ungated per slot pin"'),
    ('ATR-above-its-60bar-median',
     'ATR(14) above its own 60-bar median (about half the bars)'),
)
_NNFX_VOL_FILTERS_LEGACY = (
    ('Bollinger-width-above-its-60bar-median',
     'the Bollinger bandwidth above its own 60-bar median (about half the bars)'),
    ('realized-vol-above-its-60bar-median',
     '20-bar realized volatility above its own 60-bar median (about half the bars)'),
    ('ATR-above-its-60bar-median',
     'ATR(14) above its own 60-bar median (about half the bars)'),
    ('none', 'NO volatility filter — the two layers above ARE the whole design'),
)
_NNFX_VOL_FILTERS = _NNFX_VOL_FILTERS_V2 if THESIS_QUALITY_V2 else _NNFX_VOL_FILTERS_LEGACY
_NNFX_COMBOS = tuple((b, c) for b in _NNFX_BASELINES for c in _NNFX_CONFIRMATIONS)


def _nnfx_mode_for(visit: int) -> str:
    """The NNFX constraint with ONE layer set pinned for this visit.

    Appended rather than substituted, so the family head (which `_slot_label`
    matches on) is untouched. Fail-soft to the first pair on any input, because a
    scheduling bug must not stop a batch.
    """
    try:
        visit = max(0, int(visit))
    except Exception:
        visit = 0
    base, conf = _NNFX_COMBOS[visit % len(_NNFX_COMBOS)]
    # Alternate vol filter EVERY visit (never lock 20 consecutive visits onto
    # one starving vol filter) while keeping uniform Cartesian coverage over
    # len(_NNFX_COMBOS) * len(_NNFX_VOL_FILTERS): 20*c + k - c ≡ c + k (mod 6).
    vol = _NNFX_VOL_FILTERS[(visit - (visit // len(_NNFX_COMBOS))) % len(_NNFX_VOL_FILTERS)]
    return (
        _NNFX_CONSTRAINT
        + f"\n\nTHIS VISIT IS PINNED — the 'Default example' line above is NOT this "
          f"slot's design. Use EXACTLY these layers: BASELINE = {base[0]} ({base[1]}). "
          f"CONFIRMATION = {conf[0]} ({conf[1]}). VOLATILITY FILTER = {vol[0]} "
          f"({vol[1]}). Do not substitute your usual baseline or confirmation, and do "
          f"not add a fourth gate — any of those is OFF-SPEC for this slot."
    )


# NNFX-rotation persistence. Same starvation rationale as the macro driver and pair
# timeframe walks: the deal gives nnfx a FIXED number of slots per batch, so a
# batch-local index would pin the same few pairs forever while the other 15 pairs
# stay unmeasured.
_NNFX_ROTATION_FILE = Path(__file__).parent / '.nnfx_rotation'


def _nnfx_rotation_offset() -> int:
    """Next pinned NNFX layer-set index. Fail-soft to 0."""
    return _rotation_offset('nnfx', _NNFX_ROTATION_FILE)


def _nnfx_rotation_advance(next_index: int) -> None:
    """Best-effort persist; a read-only filesystem must not kill the batch."""
    try:
        _NNFX_ROTATION_FILE.write_text(str(int(next_index)))
    except Exception:
        pass


# CALENDAR MECHANISM ROTATION (2026-09-17). Calendar was the worst category in the
# pipeline on every gate: of the 776 generations since 2026-08-27, 23.6% cleared IS
# and only 2.2% of those cleared WF (lowest of the eleven families — MACRO runs
# 13.3%) — and 774 of the 776 used the SAME mechanism, so that number described one
# idea, not a category. The flows the constraint names are also NOT interchangeable
# across instruments, which is the part with evidence: "month-end index/pension
# rebalancing" and "options-expiry positioning" are executed by index trackers and
# pension funds, so asking EUR_USD for them invents an agent that does not trade the
# pair. Measured: calendar on the eight equity indices produced BOTH of its passes
# (2/176 = 1.14%, vs the 0.13% index baseline across all families); calendar on the
# FX pairs is 0 of 466. So one mechanism is pinned per visit AND filtered by
# instrument class, instead of being left to the model's favourite — the same
# primacy bias that made NNFX 76% Fisher.
#
# `classes` is where the flow has a real agent: 'any' means the effect needs no
# institution (a liquidity regularity or a seasonal), so it is always available.
_MONTHLY_SEASONALITY_PROSE_V2 = (
    'a MULTI-MONTH cal_month seasonal for THIS instrument with a stated reason '
    '(a harvest, fiscal-year or demand cycle): a 2-4 month window written as '
    '`cal_month in {...}`, NEVER a single `cal_month == N` (one-month buckets '
    'starved to 0 in the 6-month probe), not a month that merely fitted')
_MONTHLY_SEASONALITY_PROSE_LEGACY = (
    'a cal_month seasonal for THIS instrument with a stated reason (a harvest, a '
    'fiscal-year or a demand cycle), not a month that merely fitted')
def _calendar_mechanisms(monthly_prose: str):
    return (
        ('turn-of-month-window', 'any',
         'the month-end/new-month window (tdom <= 3 or tdom_left <= 1): the documented '
         'turn-of-month drift, entered ON the window'),
        ('monthly-seasonality', 'any', monthly_prose),
        ('month-end-fixing-flow', 'fx',
         'the month-end FX fixing/rebalancing flow (the 4pm London fix into month-end, '
         'and the IMM dates) — the FX form of month-end rebalancing'),
        ('futures-roll-or-expiry', 'commodity',
         'the futures roll / contract-expiry window for this market (roll pressure ahead '
         'of first-notice day, or delivery-month positioning)'),
        ('month-end-index-rebalancing', 'index',
         'month-end index/pension rebalancing into this index (trackers and pension funds '
         'adjusting weights at month-end and into the new month)'),
        ('quarterly-index-rebalance', 'index',
         'the month-end / quarter-end institutional index rebalance window (tdom_left <= 4 '
         'or tdom <= 3 across all months, or a multi-day pre+post rebalance window so the '
         '6-month signal probe still fires >= 10 trades — never a 1-day quarter-only bucket)'),
        ('options-expiry-positioning', 'index',
         'options-expiry week positioning around monthly settlement (multi-day window e.g. '
         'tdom in 12..17 capturing pre-expiry pin and post-expiry gamma unwind — never a '
         'single expiry day that starves the 6-month probe)'),
    )
_CALENDAR_MECHANISMS_V2 = _calendar_mechanisms(_MONTHLY_SEASONALITY_PROSE_V2)
_CALENDAR_MECHANISMS_LEGACY = _calendar_mechanisms(_MONTHLY_SEASONALITY_PROSE_LEGACY)
_CALENDAR_MECHANISMS = (_CALENDAR_MECHANISMS_V2 if THESIS_QUALITY_V2
                        else _CALENDAR_MECHANISMS_LEGACY)
_CALENDAR_INDEX_INSTRUMENTS = frozenset({
    'SPX500_USD', 'NAS100_USD', 'DE30_EUR', 'UK100_GBP',
    'JP225_USD', 'AU200_AUD', 'HK33_HKD', 'CN50_USD',
})
# Metals and crypto take the futures-roll flows (COMEX/NYMEX and the CME crypto
# contracts); everything else 3-letter is a currency pair.
_CALENDAR_FUTURES_INSTRUMENTS = frozenset({
    'WTICO_USD', 'BCO_USD', 'NATGAS_USD', 'CORN_USD', 'SOYBN_USD', 'WHEAT_USD',
    'XCU_USD', 'XAU_USD', 'XAG_USD', 'XPT_USD', 'XPD_USD',
    'BTC_USD', 'ETH_USD', 'LTC_USD',
})


def _instrument_class(inst: str) -> str:
    """'index' | 'commodity' | 'fx' — used ONLY to choose a plausible calendar
    mechanism, so it is a membership test over the pool's own tickers."""
    if inst in _CALENDAR_INDEX_INSTRUMENTS:
        return 'index'
    if inst in _CALENDAR_FUTURES_INSTRUMENTS:
        return 'commodity'
    return 'fx'


def _calendar_mode_for(inst: str, visit: int) -> str:
    """The calendar constraint with ONE mechanism pinned for this visit.

    Appended, not substituted, so the family head (`_slot_label` matches on it) and
    the filter/exit rules in categories/calendar.md still apply. Fail-soft: a bad
    visit index degrades to the first applicable mechanism.
    """
    try:
        visit = max(0, int(visit))
    except Exception:
        visit = 0
    cls = _instrument_class(inst)
    cands = [m for m in _CALENDAR_MECHANISMS if m[1] in ('any', cls)] or list(_CALENDAR_MECHANISMS)
    name, _, prose = cands[visit % len(cands)]
    return (
        _CALENDAR_CONSTRAINT
        + f"\n\nTHIS VISIT IS PINNED — design the {name} mechanism and no other: "
          f"{prose}. The calendar window IS the entry trigger; the filter_condition "
          f"must add a SEPARATE price/volatility state, never the window restated. "
          f"Do not swap in a different calendar mechanism."
    )


# CALENDAR-rotation persistence, same starvation rationale as the macro, pair and
# nnfx walks: the deal gives calendar a FIXED number of slots per batch, so a
# batch-local index would pin the same few mechanisms forever.
_CALENDAR_ROTATION_FILE = Path(__file__).parent / '.calendar_rotation'


def _calendar_rotation_offset() -> int:
    """Next pinned calendar mechanism index. Fail-soft to 0."""
    return _rotation_offset('calendar', _CALENDAR_ROTATION_FILE)


def _calendar_rotation_advance(next_index: int) -> None:
    """Best-effort persist; a read-only filesystem must not kill the batch."""
    try:
        _CALENDAR_ROTATION_FILE.write_text(str(int(next_index)))
    except Exception:
        pass


# GAP CONDITIONING-AXIS AND EXIT ROTATION (2026-09-17). Gap's documented failure is
# SIGNAL STARVATION, and its own constraint lists four conditioning axes and four
# exit families — but the model uses ONE of each. Over the 606 generations since
# 2026-08-27: a volatility-regime filter appears in 577 (95%) and the prior-close
# fill target in 597 (98.5%), while the axes that differ are the ones that measure
# better — unfilled-at-signal-close converts to WF on 18.8% of its IS passes (n=50)
# and the agreement-trend axis on 10.0% (n=71), against 5.1% for the vol-regime
# default (n=577). The family also has the pipeline's worst starvation: 50.5% of its
# generations never clear IS at all (highest of the eleven). The constraint's own
# mechanism split is unmeasured too — a weekend gap appears 4 times in 606. So one
# axis and one exit are pinned per visit, and the gap TYPE is pinned by market style
# so the sign follows the mechanism instead of the model's preference.
_GAP_CONSTRAINT = _category_constraint('gap')    # categories/gap.md
_GAP_AXES = (
    ('size-only', 'any',
     'the percentile size gate ALONE — no regime filter, no trend gate, no second '
     'condition. This is the axis that cures starvation; add nothing to it and set '
     'filter_condition to "None — intentionally ungated per slot pin"'),
    ('unfilled-at-signal-close', 'any',
     'whether the gap is STILL UNFILLED at the close of the signal bar (price never '
     'reached the prior close), as the one condition beside the size gate'),
    ('volatility-regime', 'any',
     'the volatility regime (realized vol vs its own median, or ATR vs its median) '
     'as the one condition beside the size gate'),
    ('agreement-trend', 'any',
     'the agreement axis (an efficiency ratio or ADX-style trend-strength reading) '
     'deciding fade-vs-continuation, as the one condition beside the size gate'),
    ('weekend-gap-continuation', 'continuous',
     'the WEEKEND gap (the bar after the weekend break, dow == 6) on a '
     'continuously-traded market, which CONTINUES — the sign follows the mechanism'),
    ('session-gap-fade', 'session',
     'the SESSION gap (the daily open discontinuity on a market with a daily close), '
     'which FADES — the sign follows the mechanism'),
)
_GAP_EXITS = (
    ('full-fill-prior-close', 'price returns to the prior close (full gap fill)'),
    ('half-fill', 'the gap is 50% filled (halfway back to the prior close)'),
    ('break-beyond-signal-bar',
     'price breaks beyond the low of the signal bar for a long, or its high for a '
     'short — i.e. against the position'),
    ('opposite-gap', 'an opposite-signed gap appears, alongside the validator ATR stop'),
)
# Markets that trade ~continuously across the week, where the weekend IS the gap:
# FX, metals and crypto. Everything else (cash indices, energy, grains, copper) has
# a daily close and therefore a session gap.
_GAP_CONTINUOUS_MARKETS = frozenset({
    'EUR_USD', 'GBP_USD', 'USD_JPY', 'USD_CHF', 'AUD_USD', 'NZD_USD',
    'EUR_GBP', 'EUR_JPY', 'GBP_JPY',
    'XAU_USD', 'XAG_USD', 'XPT_USD', 'XPD_USD',
    'BTC_USD', 'ETH_USD', 'LTC_USD',
})


def _gap_market_style(inst: str) -> str:
    """'continuous' (the weekend is the gap) | 'session' (the daily close is)."""
    return 'continuous' if inst in _GAP_CONTINUOUS_MARKETS else 'session'


def _gap_mode_for(inst: str, visit: int) -> str:
    """The gap constraint with ONE conditioning axis and ONE exit pinned.

    Appended, not substituted, so the family head (`_slot_label` matches on it) and
    the gap arithmetic / execution rules in categories/gap.md still apply. Fail-soft:
    a bad visit index degrades to the first applicable axis and exit.
    """
    try:
        visit = max(0, int(visit))
    except Exception:
        visit = 0
    axes = [a for a in _GAP_AXES if a[1] in ('any', _gap_market_style(inst))] or list(_GAP_AXES)
    name, _, prose = axes[visit % len(axes)]
    exit_name, exit_prose = _GAP_EXITS[(visit // len(axes)) % len(_GAP_EXITS)]
    return (
        _GAP_CONSTRAINT
        + f"\n\nTHIS VISIT IS PINNED — one conditioning axis and one exit, no others. "
          f"AXIS = {name}: {prose}. EXIT = {exit_name}: {exit_prose}. State the gap "
          f"type and its direction explicitly, and derive the sign from the mechanism "
          f"above — do not add a second filter or a different exit."
    )


# GAP-rotation persistence, same starvation rationale as the macro, pair, nnfx and
# calendar walks: the deal gives gap a FIXED number of slots per batch.
_GAP_ROTATION_FILE = Path(__file__).parent / '.gap_rotation'


def _gap_rotation_offset() -> int:
    """Next pinned gap axis/exit index. Fail-soft to 0."""
    return _rotation_offset('gap', _GAP_ROTATION_FILE)


def _gap_rotation_advance(next_index: int) -> None:
    """Best-effort persist; a read-only filesystem must not kill the batch."""
    try:
        _GAP_ROTATION_FILE.write_text(str(int(next_index)))
    except Exception:
        pass


# PAIR MECHANISM ROTATION (2026-09-17). Pair is the pipeline's best IS converter —
# 66% of its 465 era generations clear IS (10.5% never signal at all, against 50.5%
# for gap) — and it has produced ZERO passes. The reason is visible in what it
# generates: 88% is the same trade, a z-score fade of the ratio, and that shape
# converts to walk-forward on 6.7% of its IS passes. The 11% that are a plain
# ratio/spread LEVEL (no z-score standardization, fewer parameters) convert at
# 13.3%. The partner walk is healthy (22 distinct instrument2 values), so the
# monoculture is the mechanism, not the pairing. One mechanism is pinned per visit;
# the mechanism index advances off the pair counter only after a full timeframe
# cycle, so all (mechanism x timeframe) combinations are reachable without a second
# cursor file.
_PAIR_MECHANISMS = (
    ('zscore-fade',
     'standardize the ratio (z-score against its own rolling mean and sd) and fade '
     'the extreme — the incumbent shape, kept so it stays measurable'),
    ('level-bands',
     'NO z-score: trade the ratio\'s own percentile level (a rolling high/low or '
     'quantile band of the raw ratio), which needs fewer parameters and so has less '
     'room to fit the in-sample window'),
    ('lead-lag',
     'use one leg\'s prior-bar return to predict the other leg\'s next move — the '
     'divergence is the lag itself, not the level of the spread'),
    ('hedge-ratio-drift',
     're-estimate the hedge ratio on a rolling window and trade the residual\'s '
     'return toward its rolling mean, so the hedge is live rather than a static '
     'spread constant fitted once'),
    ('momentum-gap',
     'rank the two legs\' momentum against each other and trade the gap between the '
     'ranks closing, rather than the price spread reverting'),
)


def _pair_mode_for(visit: int) -> str:
    """The pair constraint with ONE mechanism pinned, appended not substituted.

    The mechanism index advances on every pair slot while the timeframe index
    advances on its own modulus, so the two cross rather than weld: over a 20-slot
    rotation each mechanism is seen against several timeframes. Fail-soft: a bad
    visit index degrades to the first mechanism.
    """
    try:
        visit = max(0, int(visit))
    except Exception:
        visit = 0
    name, prose = _PAIR_MECHANISMS[visit % len(_PAIR_MECHANISMS)]
    return (
        _PAIR_CONSTRAINT
        + f"\n\nTHIS VISIT IS PINNED — one pair mechanism, no others. MECHANISM = "
          f"{name}: {prose}. Build the edge from this mechanism alone; do not fall "
          f"back to a plain z-score fade of the raw ratio. Keep it TRADEABLE and "
          f"TWO-SIDED: use rolling estimates (never a static in-sample threshold), "
          f"one independent price/vol regime filter, and exit when the spread/ratio "
          f"reverts to its own rolling mean or crosses the lagged leg — not a bare "
          f"bar count."
    )


# WILD MECHANISM ROTATION (2026-09-17). wild.md's charter is to be structurally
# different, and its timeframe walk works (era: D 43%, H4 33%, W 20%, H1/M30 4%).
# The mechanism does not: of 1092 wild generations, 826 (75.6%) are mean-reversion —
# RSI, Bollinger, a z-score — which is the single most conventional thing the
# pipeline can produce, and it converts to walk-forward on 4.7% of its IS passes.
# The 7% classified 'other' convert at 20.8%. So the family chartered to explore is
# the one exploring least. The menus are chosen to sit OFF the taxonomy every other
# bucket already covers (mean-reversion, momentum, volatility, trend, macro, carry,
# calendar, event, gap, cross-market statistics) and to be buildable from OHLC
# alone.
_WILD_CONSTRAINT = _category_constraint('wild')    # categories/wild.md
def _wild_mechanisms(use_v2: bool):
    return (
        ('bar-geometry',
         'the SHAPE of the bar itself — where the close sits inside its own high-low '
         'range, or body-to-range — as the primary signal, with no indicator at all'),
        ('run-length',
         'the LENGTH of the current run of consecutive same-direction closes, and what '
         'ends that run, as the signal'),
        ('level-memory',
         'price MEMORY at a level — a round number, the prior day or week extreme, the '
         'opening range — rather than any indicator value'),
        ('path-asymmetry' if use_v2 else 'session-clock',
         ('the ASYMMETRY of the recent price path — e.g. the sum of up-bar ranges versus '
          'down-bar ranges over the same window, or the share of bars closing in the top/'
          'bottom third of the window\'s range — as a directional signal; build it from '
          'OHLC only and require it to fire on ordinary bars')
         if use_v2 else
         ('the session clock itself (the hour of the bar, or the bar\'s position in its '
          'own week): the edge is WHEN the trade is taken. Pick an intraday timeframe')),
        ('exit-as-edge',
         'a deliberately trivial entry whose entire edge is in an EXOTIC causal exit '
         'rule — a volatility-adaptive target, a breakeven/MFE-scaled trail rather '
         'than a fixed ATR stop, or a mechanism exit paired with a tight timeout '
         '(note: signals are {-1, 0, 1} so no partial scale-outs and no bare bar-count exits)'),
        ('two-scale-divergence',
         'the same instrument disagreeing with itself across two scales — a fast and a '
         'slow reading of the same series (resample the series you have; do not ask for '
         'a second data source)'),
    )
_WILD_MECHANISMS_V2 = _wild_mechanisms(True)
_WILD_MECHANISMS_LEGACY = _wild_mechanisms(False)
_WILD_MECHANISMS = _WILD_MECHANISMS_V2 if THESIS_QUALITY_V2 else _WILD_MECHANISMS_LEGACY

def _apply_thesis_quality_v2(flag: bool) -> None:
    """Switch the thesis-quality A/B bundle in-process (A/B controller)."""
    global THESIS_QUALITY_V2, _ASSET_MODE_CONCEPTS, _NNFX_CONFIRMATIONS
    global _NNFX_VOL_FILTERS, _NNFX_COMBOS, _CALENDAR_MECHANISMS, _WILD_MECHANISMS
    global _PIN_NAMES_CACHE
    flag = bool(flag)
    THESIS_QUALITY_V2 = flag
    _ASSET_MODE_CONCEPTS = (_ASSET_MODE_CONCEPTS_V2 if flag
                            else _ASSET_MODE_CONCEPTS_LEGACY)
    _NNFX_CONFIRMATIONS = (_NNFX_CONFIRMATIONS_V2 if flag
                           else _NNFX_CONFIRMATIONS_LEGACY)
    _NNFX_VOL_FILTERS = (_NNFX_VOL_FILTERS_V2 if flag
                         else _NNFX_VOL_FILTERS_LEGACY)
    _NNFX_COMBOS = tuple((b, c) for b in _NNFX_BASELINES
                         for c in _NNFX_CONFIRMATIONS)
    _CALENDAR_MECHANISMS = (_CALENDAR_MECHANISMS_V2 if flag
                            else _CALENDAR_MECHANISMS_LEGACY)
    _WILD_MECHANISMS = (_WILD_MECHANISMS_V2 if flag
                        else _WILD_MECHANISMS_LEGACY)
    _PIN_NAMES_CACHE = None


def _wild_mode_for(visit: int) -> str:
    """The wild constraint with ONE off-taxonomy mechanism pinned."""
    try:
        visit = max(0, int(visit))
    except Exception:
        visit = 0
    name, prose = _WILD_MECHANISMS[visit % len(_WILD_MECHANISMS)]
    return (
        _WILD_CONSTRAINT
        + f"\n\nTHIS VISIT IS PINNED — be different in THIS direction: MECHANISM = "
          f"{name}: {prose}. Timeframe is free (D, H4, H1, or W — H4/H1 are open "
          f"for exploration; keep intraday holds multi-bar so spread does not "
          f"dominate edge). If you pick "
          f"W, keep ALL rolling lookbacks <= 16 bars so walk-forward windows (~52 "
          f"weekly bars) do not abort [too_short], and match the instrument's "
          f"measured weekly autocorrelation sign. Build this mechanism rather than "
          f"reaching for RSI, Bollinger or a z-score. Keep it TRADEABLE: one broad "
          f"two-sided entry that fires in ordinary bars (not only rare events), at "
          f"most one independent regime filter, and a mechanism exit reading the "
          f"entry's own quantity — zero-signal is wild's dominant failure."
    )


# WILD-rotation persistence, same starvation rationale as the other walks.
_WILD_ROTATION_FILE = Path(__file__).parent / '.wild_rotation'


def _wild_rotation_offset() -> int:
    """Next pinned wild mechanism index. Fail-soft to 0."""
    return _rotation_offset('wild', _WILD_ROTATION_FILE)


def _wild_rotation_advance(next_index: int) -> None:
    """Best-effort persist; a read-only filesystem must not kill the batch."""
    try:
        _WILD_ROTATION_FILE.write_text(str(int(next_index)))
    except Exception:
        pass


# EVENT WINDOW / GATE-SITE ROTATION (2026-09-17). event.md documents two opposite
# mechanisms (pre-event compression, post-event reaction) and its GUIDANCE warns
# that gating the ENTRY on the calendar alone fires too rarely and lands on IS=0 —
# the fix it prescribes is the event column as the FILTER and a price/vol trigger as
# the ENTRY or the FILTER by visit pin. The CONSTRAINT now follows the pin; historically
# the model followed the old entry-only constraint: of 715 era generations,
# 617 (86.3%) gate the ENTRY, 650 (90.9%) are the same two-sided fade of a range
# extreme into the pre-event window, and the predicate is the doc's own worked
# example (`days_to_event <= 2`, 146 rows). The one axis that separates outcomes is
# the window it barely explores: PRE 36.6% IS / 11.6% WF|IS (n=402) against POST
# 20.5% / 3.8% (n=254). So one window and one gate site are pinned per visit, and the
# entry axis must be declared by name. Release identity is NOT available — the
# columns are pooled timing only — so every pin below is expressed in timing.
_EVENT_WINDOWS = (
    ('pre-event-compression',
     'the PRE-EVENT window: days_to_event > 0 AND <= 2, where positioning and range '
     'contract into the release. Trade the compression, not the print'),
    ('post-event-reaction',
     'the POST-EVENT window: event_window == 1, or days_since_event <= 1. The release '
     'has landed and the market over- or under-reacts — trade the reaction or the '
     'drift that follows it'),
    ('both-windows',
     'BOTH windows inside one strategy, with DIFFERENT logic and sign per window '
     '(e.g. fade the pre-event compression, follow the post-event reaction). Do not '
     'make one window a copy of the other'),
)
_EVENT_GATE_SITES = (
    ('filter-when',
     'put the timing in filter_condition (WHEN the edge is live) and a PRICE/VOL '
     'trigger that fires often in entry_condition (WHAT) — this is event.md\'s own '
     'fix for the "event column alone fires too rarely -> IS=0" failure'),
    ('entry-gated',
     'put the timing inside entry_condition itself, beside the price trigger — the '
     'incumbent shape, kept in the rotation so it stays measurable against the '
     'others rather than being silently dropped'),
    ('countdown-scaled',
     'make the DISTANCE the variable instead of a boolean gate: widen or tighten the '
     'price threshold as days_to_event falls / days_since_event rises (signals stay '
     'in {-1, 0, 1}, so scale the entry threshold, not position size)'),
)


# US FRED release calendar (CPI, NFP, GDP, PPI, PCE) drives USD pairs, US equity
# indices, metals, crude, and USD-quoted crypto — NOT China A50, grains, ASX, or
# non-USD crosses (measured 2026-12-23: 14 CN50_USD struct-rejects and 87.5% IS
# failure when EVENT rotated onto non-US markets).
_EVENT_US_INSTRUMENTS = frozenset({
    'EUR_USD', 'GBP_USD', 'USD_JPY', 'USD_CHF', 'AUD_USD', 'NZD_USD', 'USD_CAD',
    'XAU_USD', 'XAG_USD', 'SPX500_USD', 'NAS100_USD', 'WTICO_USD',
    'BTC_USD', 'ETH_USD',
})


def _event_mode_for(visit: int) -> str:
    """The event constraint with ONE window and ONE gate site pinned, plus a
    declaration requirement for the entry axis.

    Appended, not substituted, so family labelling (`_slot_label` matches the head),
    the is_event daily pin (the appended text names days_to_event / event_window) and
    the day-resolution rules still apply. Fail-soft on a bad index.
    """
    try:
        visit = max(0, int(visit))
    except Exception:
        visit = 0
    window, window_prose = _EVENT_WINDOWS[visit % len(_EVENT_WINDOWS)]
    site, site_prose = _EVENT_GATE_SITES[(visit // len(_EVENT_WINDOWS)) % len(_EVENT_GATE_SITES)]
    return (
        _EVENT_CONSTRAINT
        + f"\n\nTHIS VISIT IS PINNED — one window and one gate site, no others. "
          f"WINDOW = {window}: {window_prose}. GATE SITE = {site}: {site_prose}. "
          f"ALSO declare the single conditioning axis beside the window by name "
          f"(volatility/ATR, short-horizon price momentum/reversion, or trend/efficiency-ratio) "
          f"so it can be checked against the code. Use days_to_event / "
          f"event_window / days_since_event for timing only — the released number "
          f"is not in the data, so never claim to trade a surprise or an actual."
    )


# EVENT-rotation persistence, same rationale as the other walks: the deal gives
# event a fixed number of slots per batch, so a batch-local counter never varies.
_EVENT_ROTATION_FILE = Path(__file__).parent / '.event_rotation'


def _event_rotation_offset() -> int:
    """Next pinned event window/gate-site index. Fail-soft to 0."""
    return _rotation_offset('event', _EVENT_ROTATION_FILE)


def _event_rotation_advance(next_index: int) -> None:
    """Best-effort persist; a read-only filesystem must not kill the batch."""
    try:
        _EVENT_ROTATION_FILE.write_text(str(int(next_index)))
    except Exception:
        pass


# Per-mechanism-family constraint briefs (2026-09). One entry per family in
# meta_review._MECH_BUCKETS order. Each brief is an imperative design brief handed
# to the thesis model, telling it to design a strategy whose MECHANISM is that
# family. CRITICAL: the brief text itself must round-trip through
# meta_review._mechanism_of — the classifier matches the FIRST bucket (in bucket
# order) whose keywords appear, so an EARLIER family's keyword anywhere in the
# text wins. Each brief therefore uses its OWN family's keywords and omits every
# earlier family's keywords. E.g. a trend brief must not say "avoid reversion"
# (that emits the mean-reversion keyword 'revert'). Do not edit _MECH_BUCKETS to
# make this pass — the briefs adapt to the classifier, not the reverse.
_MECH_CONSTRAINTS = {
    'calendar': (
        "CALENDAR-TIMING: build an edge whose ENTRY is gated on the trading "
        "calendar — trade the turn-of-month and month-end rebalancing flow, a "
        "futures roll/expiry window, or a multi-month seasonal pattern. The "
        "entry_condition MUST reference calendar timing by name (turn_of_month, "
        "tdom, tdom_left, or cal_month in {...}). Give the filter_condition a "
        "separate price/volatility gate — a calendar condition that is merely "
        "implied by another is redundant. Design every window for DAILY bars, "
        "and pair any bar-count timeout with a mechanism exit (indicator cross "
        "or level reclaimed) rather than a bare fixed horizon."
    ),
    'cross-market': (
        "CROSS-MARKET: design an edge whose signal comes from the RELATIONSHIP "
        "between two instruments — trade a divergence between a related "
        "instrument and the traded pair, a lead-lag structure where one moves "
        "first, or an inter-market relationship that carries information. The "
        "entry_condition MUST reference a second instrument that leads or lags "
        "the traded one, or a measured divergence against it. Give the "
        "filter_condition a separate price condition so the pairing is not the "
        "only gate. A scheme that merely names a correlated asset without a "
        "lead-lag or divergence mechanism is OFF-SPEC and DISCARDED."
    ),
    'event': (
        "EVENT-DRIVEN: build a TWO-SIDED edge timed by a scheduled release — "
        "NFP, a CPI release, GDP, PPI, or PCE. Use the injected timing columns "
        "days_to_event / days_since_event / event_window. The thesis MUST "
        "reference at least one of these by name (in filter_condition with a "
        "frequent price trigger in entry_condition, or in entry_condition with "
        "a separate price gate in filter_condition — never duplicated alone in "
        "both). Same-day reactions to the headline are not observable — design "
        "around the pre-release compression window or the post-release drift, "
        "not the printed number itself. Design every window for DAILY bars."
    ),
    'volatility': (
        "VOLATILITY-REGIME: build an edge from the structure of volatility itself "
        "— trade the compression that precedes an ATR expansion, a squeeze that "
        "resolves into a directional move, or a shift in the vol regime. The "
        "entry_condition MUST reference a volatility measure by name (realized "
        "volatility, ATR, or a compression metric). Give the filter_condition a "
        "separate condition so the regime switch is not the only gate. Make the "
        "exit rule explicit about when the move has run out of expansion. Use "
        "standard OHLC data (archetype 'standard'): the edge is in how quickly "
        "and how far price moves, not in its direction."
    ),
    'flow': (
        "ORDER-FLOW: build an edge from market microstructure — trade an "
        "order-flow imbalance, the liquidity sweep of a stop-hunt, or a spread "
        "blow where the book thins. The entry_condition MUST reference order "
        "flow or liquidity structure by name (order flow, imbalance, or the "
        "spread). Give the filter_condition a separate price condition so the "
        "imbalance is not the only gate. Use standard OHLC (or archetype "
        "'spread' when reading bid-ask spread): the edge is in the auction "
        "mechanics and where resting orders sit, not in a directional opinion "
        "or a reversal call."
    ),
    'carry/macro': (
        "MACRO-CARRY: design a strategy whose edge is the carry — the rate "
        "differential across currency pairs, the real-yield gap, a policy shift, "
        "or a DXY regime move. entry_condition or filter_condition MUST reference "
        "one or more EXACT available macro columns (e.g. fed_rate, us10y, "
        "us10y2y, us_real_yield, us_cpi, dxy, plus any home-currency series "
        "available for this instrument). Do NOT invent a macro column outside "
        "the available list — inventing one fails the strategy. Macro values "
        "arrive with real publication lags (rates and yields ~1 day late, CPI "
        "~6 weeks late) — design around persistent, slow-moving conditions, not "
        "same-day reactions. This is a macro-archetype."
    ),
    'mean-reversion': (
        "MEAN-REVERSION: build an edge that fades overreaction — enter against an "
        "extreme move that has overextended, buy oversold and sell overbought "
        "marks, and let price revert toward its typical band. The entry_condition "
        "MUST bound the extreme explicitly (a z-score, percentile, or distance "
        "from a moving band) and exit once the move has exhausted itself. Give "
        "the filter_condition a separate condition so the revert trigger is not "
        "the only gate. Use standard OHLC data (archetype 'standard'): the edge "
        "is that stretched prices snap back to their typical level, not that "
        "they keep running away."
    ),
    'trend': (
        "TREND-FOLLOWING: build an edge that rides momentum — enter with the "
        "breakout as a move establishes, and stay positioned as long as that move "
        "continues to persist toward new territory, exiting on a clear "
        "continuation failure. The entry_condition MUST reference a directional "
        "measure by name (a breakout level, a momentum filter, or a "
        "moving-average relationship) and the exit MUST be a trailing rule that "
        "holds while the move persists. Give the filter_condition a separate "
        "condition so the trend trigger is not the only gate. Use standard OHLC "
        "data (archetype 'standard'): the edge is that established moves keep "
        "going, not that stretched prices snap back."
    ),
}


# --- DIRECTED slot (2026-09-07) ------------------------------------------
# The research directive was measured INERT: nine nights of "generate more
# cross-market, less volatility" moved cross-market 5.5% -> 6.2% against a
# night-to-night sigma of 0.8pp, because the prose is spliced into a prompt whose
# slot, instrument and timeframe were already chosen by _build_batch_schedule.
# This gives the directive a slot instead of a sentence.
#
# It claims ONLY slots that fell through to the free creative backbone — 6 of 31
# at MAX_ITER=31 — and is applied AFTER the schedule is built, so no forced
# family's count can move even in principle. Default 0 (off); the A/B control arm
# is DIRECTED_SLOTS=0 and the treatment is 1.
_STEER_FAMILIES_PATH = os.getenv(
    'STEER_FAMILIES_PATH',
    str(Path(__file__).resolve().parent / '.auto-research-logs' / 'steer_families.json'))

# Day-resolution families. The forced calendar/event slots pin tf='D' and set no
# detector, and the reason is recorded in the tf block below: on weekly bars ~48%
# of weeks contain an event, so the family ran at zero selectivity for 191 gens /
# 0 passes. A directed slot rewrites the constraint AFTER that tf logic has run,
# so it must re-apply the pin itself or it reintroduces exactly that defect.
_MECH_DAY_RESOLUTION = frozenset(('calendar', 'event'))


def _directed_slots() -> int:
    """How many backbone slots the directive may claim. Read at CALL time, not
    import time, so .env and tests take effect without a reimport."""
    try:
        return max(0, int(os.getenv('DIRECTED_SLOTS', '0') or 0))
    except ValueError:
        return 0


def _directed_families() -> list:
    """The under-used families meta_review.diversity_directive() named, or [].

    Fail-soft on every path — missing file, bad JSON, wrong shape. No steer file
    means the schedule is byte-identical to what it was before this existed.
    """
    try:
        with open(_STEER_FAMILIES_PATH) as fh:
            data = json.load(fh)
        boost = data.get('boost') or []
        return [f for f in boost if isinstance(f, str) and f in _MECH_CONSTRAINTS]
    except Exception:
        return []


def _mech_constraint_for(family: str):
    """The per-family mechanism constraint brief, or None for an unknown family."""
    return _MECH_CONSTRAINTS.get(family)


# Every way a batch iteration can end. THE canonical list — `iterations` must
# equal the sum of these, and every one of them must reach the human-facing
# report. Three bugs in one day (2026-08-09) had the same shape: the code was
# right and the surface a human reads was stale — forced slots logging as
# `constraint[N]`, a retired FIX variable still warned about, and this list's
# last two buckets missing from the Telegram report so a 20-iteration batch
# reported as 18. Adding a bucket here without rendering it now FAILS a test
# (tests/test_batch_accounting.py), which is the only thing that makes the class
# of bug self-announcing rather than waiting to be noticed.
BATCH_OUTCOME_KEYS = (
    'passed',                # reached and cleared validation
    'failed',                # built and lost on the merits
    'errors',                # crash or transient API failure — NOTHING else
    'critiqued_out',         # self-critique gate, pre-codegen
    'fingerprint_rejected',  # contradicted the instrument's measured structure
    'guarded',               # deterministic pre-validation skip (bleed, pair-no-instrument2)
)


def batch_counts(results: dict) -> dict:
    """{bucket: int} for every BATCH_OUTCOME_KEYS entry, list-valued or not."""
    out = {}
    for k in BATCH_OUTCOME_KEYS:
        v = results.get(k, 0)
        out[k] = len(v) if isinstance(v, (list, tuple)) else int(v or 0)
    return out


def batch_unaccounted(results: dict) -> int:
    """iterations minus everything rendered. Non-zero means a bucket is missing
    from the accounting (or a legitimate target-reached early stop)."""
    return int(results.get('iterations', 0) or 0) - sum(batch_counts(results).values())


def _slot_label(constraint: str, wild: bool = False) -> str:
    """Name the family a scheduled constraint came from, for the log.

    Derived from the constraint TEXT rather than from the iteration number, so it
    cannot drift out of step with the schedule the way the run loop's own label
    did. Unknown text falls back to CREATIVE — a wrong-but-honest bucket beats a
    confidently wrong index.
    """
    if wild:
        return 'WILD'
    if 'DATA-DRIVEN' in constraint:
        return 'EXPLOIT'
    for name, text in (
            ('ACADEMIC', _category_constraint('academic', anomaly='', instrument='', cols='')),
            ('CALENDAR', _CALENDAR_CONSTRAINT),
            ('EVENT', _EVENT_CONSTRAINT),
            ('NNFX', _NNFX_CONSTRAINT),
            # GAP must be listed here or it falls through to the terminal
            # `return 'ASSET'` — that fallback is a catch-all, not a match, so a
            # missing entry mislabels the family in every log line it produces.
            ('GAP', _category_constraint('gap')),
    ):
        head = (text or '')[:40]
        if head and constraint.startswith(head):
            return name
    if 'MACRO MODE' in constraint:
        return 'MACRO'
    # ASSET is matched on its own text, not left to the fallback. Its constraint
    # is per-instrument (the {instrument}/{chosen} tokens are already replaced by
    # the time it gets here), so the startswith-the-template trick above cannot
    # work for it — but the leading literal is stable.
    if constraint.startswith('ASSET MODE'):
        return 'ASSET'
    # PAIR is its own dealt bucket and its own family name (2026-09-17). It used to
    # fall out of the creative list as CREATIVE[9], which welded the two together in
    # every per-family query: a report could not ask for the cross-market family
    # without also asking for the nine standard archetypes. The text is still the
    # last entry of _CREATIVE_CONSTRAINTS (tests pin that list), so this check has to
    # come first, while the pair item still exists as an index.
    if constraint == _PAIR_CONSTRAINT or constraint.startswith(_PAIR_CONSTRAINT + '\n\nTHIS VISIT IS PINNED'):
        return 'PAIR'
    if constraint in _CREATIVE_CONSTRAINTS:
        return f'CREATIVE[{_CREATIVE_CONSTRAINTS.index(constraint)}]'
    # A pinned creative item (currently only pair.md's cross-market item, which
    # carries a per-visit mechanism) is the item's text with a pin APPENDED, so it
    # no longer compares equal. Match on the item plus the pin separator, never on
    # a bare prefix, so one item can never shadow a shorter one.
    for _idx, _item in enumerate(_CREATIVE_CONSTRAINTS):
        if constraint.startswith(_item + '\n\nTHIS VISIT IS PINNED'):
            return f'CREATIVE[{_idx}]'
    # DIRECTED (2026-09-07). Listed BEFORE the terminal UNKNOWN for the same
    # reason GAP is listed above it: the fallback is a catch-all, not a match, so
    # a missing entry would write every steered strategy to the DB as 'UNKNOWN' —
    # and the whole point of the directed slot is that its output be countable.
    # Carries the family, so `SELECT slot_label` alone answers what was steered.
    for _fam, _text in _MECH_CONSTRAINTS.items():
        if constraint == _text:
            return 'DIRECTED[%s]' % _fam
    # Terminal fallback used to be 'ASSET'. That was safe only while the asset
    # slot was dead (i%9==0, unsatisfiable — fixed 2026-08-27): now that it fires,
    # a catch-all wearing its name would attribute every unrecognised constraint
    # to a real family. Unknown text gets an unknown label.
    return 'UNKNOWN'


def _weighted_deal(n: int, weights: dict) -> list:
    """Per-batch bucket deal from relative weights (2026-10-09).

    WHY. The equal deal exists so per-family pass RATE is measurable, and that
    measurement now exists: over the 14 days to 2026-10-09, D-timeframe WF-pass
    runs 5.30% for MACRO slots and 4.67% for PAIR against 1.13-2.65% for
    gap/asset/nnfx/event/calendar/academic. The equal deal's own comment books
    the cost ("macro drops 9 -> 3, total pass yield falls ~2-3x until other
    families convert"); three weeks of equal slots say they do not convert, so
    the tradeoff is now the user's to set — via steering.md bucket_weights, not
    a hardcoded table.

    Largest-remainder apportionment, then ROUND-ROBIN interleaving in
    _EQUAL_BUCKETS order so consecutive slots still differ in family: the thesis
    call packs several consecutive constraint texts into one request, and a
    chunk of five copies of one long category would blow PROMPT_TOKEN_LIMIT.
    Equal weights reproduce the old deal byte-for-byte — every bucket gets
    n // 10 and the leftover slot lands on `wild`, the protected exploration
    floor, because wild wins the equal-fraction tie-break.
    """
    order = [b for b in _EQUAL_BUCKETS if int(weights.get(b, 1) or 1) > 0]
    if not order:
        order = list(_EQUAL_BUCKETS)
    w = {b: max(1, int(weights.get(b, 1) or 1)) for b in order}
    total = sum(w.values())
    exact = {b: n * w[b] / total for b in order}
    quota = {b: int(exact[b]) for b in order}
    left = n - sum(quota.values())
    if left > 0:
        rank = sorted(order, key=lambda b: (-(exact[b] - quota[b]),
                                           b != 'wild', order.index(b)))
        for b in rank[:left]:
            quota[b] += 1
    deal, counts = [], dict(quota)
    while len(deal) < n:
        for b in order:
            if counts[b] > 0 and len(deal) < n:
                deal.append(b)
                counts[b] -= 1
    return deal


def _weighted_instrument_cycle(instruments: list, divisors: dict) -> list:
    """Build one exact-period smooth weighted rotation over `instruments`.

    Each instrument gets relative weight `1 / d` (with `d >= 1`). Over one
    period of length `L = sum(round(scale / d))`, every undamped instrument
    appears `scale` times and every `d`-damped instrument appears `scale / d`
    times, evenly interleaved so no single follower absorbs skipped slots.

    When `divisors` is empty or every instrument has `d == 1`, returns
    `list(instruments)` (length `len(instruments)`), matching plain round-robin
    byte-for-byte.
    """
    n = len(instruments)
    if not n or not divisors:
        return list(instruments)
    divs = {}
    for cand in instruments:
        try:
            d = max(1, int(divisors.get(cand, 1)))
        except (TypeError, ValueError):
            d = 1
        divs[cand] = d
    if all(d == 1 for d in divs.values()):
        return list(instruments)
    scale = 1
    for d in set(divs.values()):
        scale = math.lcm(scale, d)
        if scale > 24:
            scale = 24
            break
    counts = {cand: max(1, round(scale / divs[cand])) for cand in instruments}
    total = sum(counts.values())
    used = {cand: 0 for cand in instruments}
    cycle = []
    for step in range(total):
        best, best_score = None, None
        for cand in instruments:
            score = (step + 1) * counts[cand] / total - used[cand]
            if best_score is None or score > best_score:
                best, best_score = cand, score
        used[best] += 1
        cycle.append(best)
    return cycle


def _pick_instrument(instruments: list, idx: int, divisors: dict,
                     used: dict = None, offset: int = 0,
                     _cycle: list = None) -> str:
    """Rotation pick with saturation damping, as a smooth weighted cycle.

    `divisors` maps a recently-passing INSTRUMENT to d: its fair share becomes
    1/d of an undamped instrument's across the full weighted period, evenly
    interleaved so no single follower absorbs skipped slots (issue #2 item 3).

    `offset` is the per-batch `pool_offset` (`0 .. len(instruments)-1`), mapped
    proportionally across the full weighted period `((offset % n) * period) // n`
    so every batch rotates cleanly across both the instrument pool AND the
    damping cycle. Previously, passing `idx = i - 1 + pool_offset` into a
    per-batch `used = {}` deficit loop broke tie-breaking (pinning every bucket
    to the same 2-3 instruments every batch) and inflated `(idx + 1) * w / total`
    for front-of-pool instruments while starving tail/damped instruments
    (observed 2026-12-26: XCU_USD 0/9139, CORN_USD 8/9139, academic locked to
    USD_JPY+WTICO_USD).

    Empty or all-1 divisors keep plain round-robin byte-identical, which the
    scheduler tests pin. `used` is still updated when supplied.
    """
    n = len(instruments)
    cycle = _cycle if _cycle is not None else _weighted_instrument_cycle(instruments, divisors)
    period = len(cycle)
    start = ((offset % n) * period) // n if offset else 0
    pick = cycle[(start + idx) % period]
    if used is not None:
        used[pick] = used.get(pick, 0) + 1
    return pick


def _build_batch_schedule(instruments: list, max_iterations: int,
                          pool_offset: int = 0, exploit_pool: list = None,
                          exploit_offset: int = None,
                          steer=None, academic_offset: int = None,
                          creative_offset: int = None,
                          macro_offset: int = None,
                          pair_offset: int = None,
                          nnfx_offset: int = None,
                          calendar_offset: int = None,
                          gap_offset: int = None,
                          wild_offset: int = None,
                          event_offset: int = None) -> list:
    """Per-iteration schedule of (inst, constraint, wild, i, detector, tf).

    `academic_offset` is where the academic anomaly walk RESUMES. Pass an int to
    keep this function pure (tests do); leave it None in production and the walk
    is read from, and written back to, the persistent counter — which is the only
    thing stopping the rotation from restarting at 0 every batch and starving the
    tail of the list. See _academic_constraint_for for what that cost.

    Slot priority: wild > exploit > focus > macro > calendar > event > nnfx >
    asset > academic > gap > creative.
    Wild iterations (every 8th) are the PROTECTED exploration floor — never
    exploit, never focus. Exploit slots are BOUNDED (every EXPLOIT_SLOT_EVERY-th
    non-wild slot) and only fire when an exploit_pool is supplied, so the random
    rotation remains the backbone.

    `steer` is a steering.Steering (hand-edited steering.md). It supplies the
    FOCUS pool, the avoid list and the timeframe rotation. It sits here rather
    than in the prompt because instrument and timeframe are chosen in THIS
    function, before the thesis model is called — a prose directive in thesis.md
    structurally cannot move either (measured 2026-08-03: the live directive said
    "focus on XAU_USD" and XAU_USD came out 2nd-lowest of 31 over 922 gens).
    None → built-in defaults, so every existing caller is unaffected.
    """
    exploit_pool = exploit_pool or []
    if steer is None:
        import steering
        steer = steering.Steering()

    # AVOID applies across the rotation backbone, focus_pool, and exploit_pool.
    # Dropping avoided instruments here (rather than skipping slots later) keeps
    # the schedule exactly max_iterations long.
    if steer.avoid_instruments:
        kept = [x for x in instruments if x.upper() not in steer.avoid_instruments]
        if kept:
            instruments = kept
        else:
            print('  [steering] avoid_instruments would empty the pool — ignoring it',
                  flush=True)

    focus_pool = [x for x in steer.focus_instruments
                  if x.upper() not in steer.avoid_instruments]
    if steer.avoid_instruments and exploit_pool:
        exploit_pool = [x for x in exploit_pool
                        if x.upper() not in steer.avoid_instruments]
    tf_rotation = steer.timeframe_rotation or _TIMEFRAME_ROTATION

    schedule = []
    # Positions (indices into `schedule`) that fell through to the free creative
    # backbone. Collected rather than recomputed: re-deriving "which i are free"
    # from a second copy of the predicate chain is precisely the duplication that
    # gave the asset slot a structurally unsatisfiable residue and gap one that
    # could never fire inside a real batch.
    creative_positions = []
    n_exploit = 0
    n_focus = 0
    n_asset = 0
    n_standard = 0   # ordinal of the standard bucket's slots within THIS batch
    n_nonwild = 0    # ordinal of non-wild slots, so the focus cadence skips WILD
    # None => production: resume the persistent walk and write it back below.
    _academic_persist = academic_offset is None
    n_academic = _academic_rotation_offset() if _academic_persist else academic_offset
    # Same contract as the academic walk: None => production, resume the
    # persistent counter and write it back below; an int keeps this function pure
    # so a test renders a deterministic schedule.
    _creative_persist = creative_offset is None
    n_creative = _creative_rotation_offset() if _creative_persist else creative_offset
    # EXPLOIT cadence: same contract as academic/creative — None => production
    # resumes the persistent batch counter and writes it back below; an int keeps
    # this function pure so a test renders a deterministic schedule.
    _exploit_persist = exploit_offset is None
    n_exploit_cycle = _exploit_rotation_offset() if _exploit_persist else exploit_offset
    # MACRO-DRIVER ROTATION: same contract as academic/creative — None => production
    # resumes the persistent walk and writes it back below; an int keeps this function
    # pure so a test renders a deterministic schedule.
    _macro_persist = macro_offset is None
    n_macro = _macro_rotation_offset() if _macro_persist else macro_offset
    # Same contract again, for the pair slot's timeframe walk.
    _pair_persist = pair_offset is None
    n_pair = _pair_tf_offset() if _pair_persist else pair_offset
    # ...and for the NNFX layer-set walk (baseline + confirmation + vol filter).
    _nnfx_persist = nnfx_offset is None
    n_nnfx = _nnfx_rotation_offset() if _nnfx_persist else nnfx_offset
    # ...and for the calendar mechanism walk (month-end / weekday / seasonal flows).
    _calendar_persist = calendar_offset is None
    n_calendar = _calendar_rotation_offset() if _calendar_persist else calendar_offset
    # ...and for the gap axis/exit walk (size-only / unfilled / vol / trend + exits).
    _gap_persist = gap_offset is None
    n_gap = _gap_rotation_offset() if _gap_persist else gap_offset
    # ...and for the wild mechanism walk (off-taxonomy mechanisms only).
    _wild_persist = wild_offset is None
    n_wild = _wild_rotation_offset() if _wild_persist else wild_offset
    # ...and for the event window/gate-site walk (pre/post/both x site).
    _event_persist = event_offset is None
    n_event = _event_rotation_offset() if _event_persist else event_offset

    # EQUAL GENERATION (2026-09-16). Every categories/*.md file gets the same
    # number of slots, and the family is DEALT round-robin instead of derived from
    # a congruence chain (`i % 3 == 0`, `i % 18 == 4`, `i % 15 == 14`, ...).
    #   Three separate defects lived in that chain and all three were the same
    # defect: a residue that looks dense over a 3,000-iteration horizon can still
    # fire ZERO times inside the 31 slots the pipeline actually runs, because `i`
    # RESTARTS AT 1 EVERY BATCH — the schedule is the same 31 slots every time and
    # only the instrument rotates (pool_offset). The asset slot was structurally
    # unsatisfiable (i%9==0 implies macro's i%3==0, which outranks it, so `not
    # macro` was false on every candidate); gap's first candidate residue landed
    # only on i=8, which is always wild. Dealing removes the class of bug: a slot
    # that is assigned exists.
    #   The deal also changes what a batch is FOR. The old weights were tuned to
    # maximize passes (macro 9 slots of 31, creative 7-8), which made every
    # cross-family comparison uninterpretable: over 2026-08-27..09-15 macro held
    # 73% of the passes on 26% of the generations (11 of 15), while academic,
    # wild, gap, asset, nnfx and exploit produced 0 passes each on 189-979
    # generations apiece — a share nobody chose, inherited from a residue. Equal
    # slots make the per-family pass RATE the measurement. The cost is known and
    # accepted: macro drops 9 -> 3, so total pass yield falls ~2-3x until the other
    # families convert.
    #   31 = 3 * 10 + 1. The remainder goes to WILD rather than to a rotating
    # family: wild is the protected exploration floor, so the extra slot can only
    # add exploration, never another family's share of a non-renewable resource.
    deal = _weighted_deal(max_iterations, steer.bucket_weights)
    deal += ['wild'] * (max_iterations - len(deal))
    # Precompute the smooth weighted instrument cycle once for this batch and
    # rotate into it by `pool_offset` so every batch visits different
    # (bucket, instrument) pairs and honours 1/d shares across batches without
    # starving tail or damped instruments.
    _inst_divs = getattr(steer, 'instrument_divisors', None) or {}
    _inst_cycle = _weighted_instrument_cycle(instruments, _inst_divs)
    _inst_start = ((pool_offset % len(instruments)) * len(_inst_cycle)) // len(instruments) if pool_offset else 0
    _event_cycle = [x for x in _inst_cycle if x in _EVENT_US_INSTRUMENTS]
    _asset_cycle = None  # built lazily if an asset slot hits a non-menu instrument
    _inst_used = {}
    for i in range(1, max_iterations + 1):
        inst = _pick_instrument(instruments, i - 1, _inst_divs, _inst_used,
                                offset=pool_offset, _cycle=_inst_cycle)
        bucket = deal[i - 1]
        # The deal OWNS the family; these flags only say which constraint text that
        # family renders. `wild` is still never exploit and never focus, so the
        # exploration floor keeps its protection.
        wild = bucket == 'wild'
        # EXPLOIT is DATA-DRIVEN — it has no categories/*.md file, so it is not one
        # of the equal buckets — and it stays bounded: it converts the FIRST standard
        # slot of a batch, only when a validated exploit pool was supplied and only
        # every _exploit_batch_period() batches. It used to outrank every family;
        # funding it from the creative backbone is what keeps "equal" equal.
        #   The cadence MUST NOT ride a stride that shares a factor with its
        # modulus. Reusing the creative walk did exactly that: it advances by the
        # standard-slot share of a batch (3 at MAX_ITER=31), so its residue mod 3 is
        # fixed and `n_creative % 15 == 0` was reachable only while that residue was
        # 0. On the live counter (4609, ≡1 mod 3) it produced ZERO exploit slots in
        # 2000 simulated batches, and EXPLOIT stopped 2026-09-15. This counter
        # advances by 1 per batch, so every residue is reachable and the cadence is
        # independent of MAX_ITER's deal.
        if bucket == 'standard':
            k_standard = n_standard
            n_standard += 1
        exploit = (bucket == 'standard') and k_standard == 0 and bool(exploit_pool) \
            and (n_exploit_cycle % _exploit_batch_period(max_iterations) == 0)
        # FOCUS overrides only the INSTRUMENT. The slot keeps whatever family the
        # deal gave it, so a focused instrument still sees the full variety of
        # mechanisms rather than being pinned to one flavour.
        #   The cadence counts NON-WILD slots rather than iterations, and that is
        # load-bearing: the equal deal puts WILD on every 10th slot, so
        # `i % focus_slot_every == 0` (default 10) lands on a wild slot EVERY time
        # and focus — which may never touch the exploration floor — would never
        # fire at all. Silent, and the old schedule hid it: wild used to sit at
        # i=8,16,24 (i%8), which no i%10 could hit.
        if not wild:
            k_nonwild = n_nonwild
            n_nonwild += 1
        focus = (not wild) and (not exploit) and bool(focus_pool) \
            and (k_nonwild % steer.focus_slot_every == 0)
        if focus:
            inst = focus_pool[n_focus % len(focus_pool)]
            n_focus += 1
        macro = bucket == 'macro'
        calendar = bucket == 'calendar'
        event = bucket == 'event'
        if event and not focus and inst not in _EVENT_US_INSTRUMENTS and _event_cycle:
            # Draw from the weighted US-eligible cycle instead of scanning forward
            # from the non-US block (scanning piled every index/commodity fallback
            # onto the first FX major at the block boundary, defeating damping).
            inst = _event_cycle[(_inst_start + i - 1) % len(_event_cycle)]
        nnfx = bucket == 'nnfx'
        asset_constraint = None
        if bucket == 'asset':
            asset_constraint = _asset_mode_for(inst)
            if asset_constraint is None:
                # The asset concept menu is per-INSTRUMENT, so an instrument
                # without one used to fall through to the creative backbone — which
                # silently moved the asset family's equal slot to CREATIVE
                # (measured 2026-09-16: ASSET 2 of 31 slots, CREATIVE 4, because
                # the third asset slot's instrument had no menu). Draw from the
                # weighted menu-eligible cycle so fallbacks spread evenly and
                # still respect instrument saturation divisors.
                if _asset_cycle is None:
                    _asset_cycle = [x for x in _inst_cycle if _asset_mode_for(x) is not None]
                if _asset_cycle:
                    inst = _asset_cycle[(_inst_start + i - 1) % len(_asset_cycle)]
                    asset_constraint = _asset_mode_for(inst)
        asset = asset_constraint is not None
        academic = bucket == 'academic'
        gap = bucket == 'gap'
        pair = bucket == 'pair'
        if wild:
            # Pinned off-taxonomy mechanism: 826 of 1092 wild generations (75.6%)
            # were mean-reversion, the most conventional shape available, and the
            # family has never passed. tf stays None — that freedom is honoured
            # (D/H4/W all in use), the mechanism is what the model collapses.
            constraint = _wild_mode_for(n_wild)
            n_wild += 1
            detector = None
        elif exploit:
            inst = exploit_pool[n_exploit % len(exploit_pool)]
            n_exploit += 1
            # Advance the walk as a rendered standard slot would, so the index it
            # consumes is not handed to the next standard slot (which would fire
            # exploit twice in one batch) and is not skipped forever either — the
            # walk is persistent, so that index comes around again.
            n_creative += 1
            constraint = (
                "DATA-DRIVEN: this instrument has shown REAL, permutation-validated "
                "edge that BLEW the drawdown limit. Design an edge for it with "
                "built-in drawdown control — regime gating, tighter ATR stops, "
                "smaller position size, shorter holds."
            )
            detector = _REGIME_DETECTORS[
                (n_exploit_cycle // _exploit_batch_period(max_iterations) + n_exploit)
                % len(_REGIME_DETECTORS)
            ]
        elif macro:
            # Own persistent tf walk. Macro used to take its tf from the CREATIVE
            # walk's counter expression, which only worked because a creative slot
            # (i=2) always ran before the first macro slot (i=3) and left the local
            # bound — the equal-quota deal puts macro at i=1, where that accident
            # raises UnboundLocalError. `n_macro` advances 3 per batch and
            # gcd(3, len(tf_rotation)) == 1, so macro reaches every timeframe.
            macro_tf = tf_rotation[n_macro % len(tf_rotation)]
            constraint = _macro_constraint_for(inst, n_macro)
            # Continuous persistent index (phase +2) instead of `i % 7`: under
            # the 10-bucket deal `i` restarts at 1 every batch and welded each
            # bucket to only 3 of 7 detectors. gcd(3, 7) == 1 covers all 7.
            detector = _REGIME_DETECTORS[(n_macro + 2) % len(_REGIME_DETECTORS)]
            n_macro += 1
        elif calendar:
            # Pinned per visit and filtered by instrument class: the model's own
            # favourite was turn-of-month on 774 of 776 generations, and it was
            # being asked for pension-fund rebalancing on currency pairs.
            constraint = _calendar_mode_for(inst, n_calendar)
            n_calendar += 1
            detector = None    # the calendar window IS the regime gate
        elif event:
            # Pinned window + gate site: 90.9% of the family was one shape
            # (two-sided fade into the pre-event window) and 86.3% gated the entry,
            # which event.md's own GUIDANCE calls the IS=0 failure mode.
            constraint = _event_mode_for(n_event)
            n_event += 1
            detector = None    # the event window IS the regime gate
        elif nnfx:
            constraint = _nnfx_mode_for(n_nnfx)
            n_nnfx += 1
            detector = None    # the multi-layer filter IS the regime gate
        elif asset:
            constraint = asset_constraint
            detector = _REGIME_DETECTORS[(n_asset + pool_offset) % len(_REGIME_DETECTORS)]
            n_asset += 1
        elif academic:
            constraint = _academic_constraint_for(inst, n_academic, tf_rotation)
            # One slot, one stride: the anomaly is indexed off THIS instrument's
            # expressible list, so every form it can express comes round evenly.
            n_academic += 1
            detector = None    # the anomaly's documented regime dependency IS the gate
        elif pair:
            # The cross-market item is the LAST entry of _CREATIVE_CONSTRAINTS
            # (standard.md's nine + pair.md) and now holds its own equal slot, so
            # the standard slot below draws from the first nine only. `creative_n`
            # is bound for the same reason macro binds it (see above).
            # Its own persistent tf walk, NOT `creative_n`: the pair bucket holds a
            # fixed position in every batch, so a tf index off the batch-local
            # counters never changes (see _pair_tf_offset).
            pair_tf = tf_rotation[n_pair % len(tf_rotation)]
            # Pinned mechanism: 88% of pair generations were one z-score fade and
            # the family has never passed, while its plain level-band variant
            # converts at twice the rate. Mechanism and timeframe advance on
            # different moduli, so they cross rather than weld.
            constraint = _pair_mode_for(n_pair)
            detector = _REGIME_DETECTORS[(n_pair + 6) % len(_REGIME_DETECTORS)]
            n_pair += 1
        elif gap:
            # Pinned axis + exit: the model used a vol-regime filter in 95% of
            # generations and a prior-close fill target in 98.5%, so three of the
            # four axes the constraint lists were never measured.
            constraint = _gap_mode_for(inst, n_gap)
            n_gap += 1
            detector = None    # the gap event IS the trigger; the thesis owns its own gate
        else:
            # Counter, not iteration index. Indexed by i, TWO of the ten creative
            # constraints were unreachable: calendar owns i%10==0 and event owns
            # i%10==5 and both outrank this branch, so `Must avoid all moving-
            # average crossover logic...` and `Entry only on breakout above/below
            # a quantile...` could never be scheduled at all (dead since the event
            # slot landed 2026-07-08; measured over 3000 iterations).
            #   That fixed the INDEXING but not the RESET: the counter still
            # started at 0 every batch, and a 20-slot batch has only 3 creative
            # slots, so indices 0,1,2 were the only ones ever drawn. It is now a
            # persistent walk (_creative_rotation_offset), so the list is covered
            # across batches instead of within one.
            creative_n = n_creative
            c_idx = creative_n % len(_STANDARD_CONSTRAINTS)
            c_cycle = creative_n // len(_STANDARD_CONSTRAINTS)
            constraint = _STANDARD_CONSTRAINTS[c_idx]
            # Standard items that dictate their own filter (mean-reversion +
            # momentum filter; vol/calendar gate banning autocorr/ER) get no
            # external detector override. Items banning autocorrelation or using
            # volatility state in entry exclude the conflicting detector, and
            # indexing by (c_idx + c_cycle + 4) visits every compatible detector
            # evenly without mod-9 aliasing.
            if ('momentum-confirming in filter' in constraint
                    or 'Gate the edge with a volatility regime' in constraint):
                detector = None
            else:
                compat = list(_REGIME_DETECTORS)
                if 'Do NOT use mean-reversion, skewness, or autocorrelation' in constraint:
                    compat = [d for d in compat if 'autocorrelation' not in d.lower()]
                if 'trigger must read a volatility STATE' in constraint:
                    compat = [d for d in compat if 'realized volatility' not in d.lower()]
                detector = compat[(c_idx + c_cycle + 4) % len(compat)]
            n_creative += 1
            # len(schedule) is the index this iteration's tuple is ABOUT to get.
            creative_positions.append(len(schedule))
        # The event-timing constraint lives in _CREATIVE_CONSTRAINTS, so it used
        # to inherit the weekly-inclusive rotation below — fatal: days_to_event /
        # event_window are DAY-resolution, and on weekly bars ~48% of weeks
        # contain an event (zero selectivity) → near-zero coherent signals → the
        # whole family failed at IS=0 (191 gens / 0 passes, 72% were weekly).
        # Pin it to daily (event_window is 14% selective there). 2026-07-06.
        is_event = 'days_to_event' in constraint or 'event_window' in constraint
        # Day-of-week / session effects are DAY-resolution for the same reason the
        # event columns are. This constraint used to be welded to H4 by the index
        # aliasing; decoupling the timeframe freed it to reach WEEKLY, where
        # "day-of-week" is not addressable at all — so pin it, rather than trade
        # one silent defect for another.
        is_day_of_week = 'day-of-week' in constraint or 'time-of-session' in constraint
        # ACADEMIC timeframes are pinned by anomaly, not rotated. Every anomaly in
        # the rotation is documented at daily-or-slower horizons: a 12-1 momentum
        # lookback on H1 bars spans more history than the fetch window holds, and
        # turn-of-month is not addressable on weekly bars. Long-term reversal is
        # the one that needs WEEKLY — a 3-5 year lookback on daily bars consumes
        # most of the sample before the first signal. (The i%6==1 residue happened
        # to alias onto all-'D' anyway; this makes it a decision, so it survives
        # an edit to the residue or to _TIMEFRAME_ROTATION.)
        academic_tf = None
        if academic:
            academic_tf = 'W' if 'Long-Term Reversal' in constraint else 'D'
        if wild:
            tf = None
        elif academic:
            tf = academic_tf
        elif gap:
            # Daily ONLY. A gap is `open - close.shift(1)`, so the timeframe defines
            # what the gap IS: on H1/H4 it is an intra-session tick artifact, and on
            # weekly bars it is a single Sunday reprice ~50 times a year. Both are a
            # different phenomenon from the overnight/weekend reprice this category
            # measured. Daily is also the only timeframe the prop book can trade
            # (fix_runner.py skips any timeframe != 'D').
            tf = 'D'
        elif pair:
            tf = pair_tf
        elif macro:
            tf = macro_tf
        elif exploit or asset or calendar or is_event or is_day_of_week:
            tf = 'D'    # calendar/event effects are day-resolution — never weekly
        elif nnfx:
            # Explicitly daily, and no longer an accident of a modulus: this once
            # read `tf_rotation[(i-1) % len]` while the nnfx slot fired on a
            # stride that made every such index the same value, so it was constant
            # 'D' while looking rotated. Daily is right for a multi-layer indicator
            # filter (the layers are calibrated on daily bars), so `tf = 'D'` says
            # out loud what the old expression silently computed. The deal handed
            # this slot to nnfx outright, so there is no stride left to hide behind.
            tf = 'D'
        else:
            # The creative constraint index and the timeframe index both ran off
            # i%10, locked one apart, so each constraint was welded to exactly ONE
            # timeframe forever (measured over 3000 iterations): the old
            # "day-of-week or time-of-session effects" item only ever ran on H4,
            # and WEEKLY never
            # reached a creative slot at all, because rotation index 9 paired with
            # the constraint calendar had already claimed.
            #
            # Walking the constraint counter and advancing the timeframe by one
            # extra step per completed constraint cycle decouples them: over
            # len(CC) * len(tf_rotation) creative slots every pairing occurs.
            # No `n // len(...)` stride any more. The stride existed because the
            # constraint modulus and the tf modulus were BOTH 10, so `n % 10` alone
            # welded each constraint to one timeframe forever. The standard walk now
            # has modulus 9, and gcd(9, 10) == 1, so `n % len(tf_rotation)` already
            # visits every timeframe for every constraint. Keeping the old
            # `n // 9` stride would re-create the weld in the other direction: at
            # constraint j the walk sits at n = 9k + j, and (9k + j + k) % 10 == j
            # for every k. Measured 2026-09-16: constraint 0 reached only {'D'}.
            tf = tf_rotation[creative_n % len(tf_rotation)]
        schedule.append((inst, constraint, wild, i, detector, tf))

    # DIRECTED slots. Applied here, over the FINISHED schedule, so it is provable
    # by construction that no forced family loses a slot: the only positions it
    # can touch are ones the creative branch itself recorded.
    #   The picks are spread evenly across the backbone rather than taken from the
    # front, and they are chosen from a RENDERED list, not from a new congruence —
    # a residue verified over a long horizon can still fire zero times inside the
    # 31 slots this pipeline actually runs, which is how the asset slot spent
    # months producing nothing.
    #   n_creative is deliberately NOT rewound: the persistent creative walk keeps
    # advancing, so a converted slot costs that batch one creative constraint, not
    # the rotation's coverage of the list.
    #   The picks are the LAST n backbone slots, not spread through them, and that
    # is load-bearing rather than cosmetic. The creative constraint index and the
    # timeframe are advanced together by n_creative (see the tf block above), so
    # the constraints a batch renders must stay a CONTIGUOUS run from the walk's
    # base. Converting a middle slot punches a hole in that run — index 3 of 0..6
    # goes unrendered while the walk still advances past it — which is the same
    # coverage loss the persistent walk exists to prevent. Taking the tail leaves
    # 0..N-1-n intact and lets the walk simply advance less.
    n_directed = min(_directed_slots(), len(creative_positions))
    boost = _directed_families() if n_directed else []
    if boost:
        tail = creative_positions[len(creative_positions) - n_directed:]
        for k, pos in enumerate(tail):
            family = boost[(pool_offset + k) % len(boost)]
            directed_constraint = _mech_constraint_for(family)
            if not directed_constraint:
                continue
            d_inst, _prev, d_wild, d_i, d_detector, d_tf = schedule[pos]
            if family in _MECH_DAY_RESOLUTION:
                d_tf = 'D'          # see _MECH_DAY_RESOLUTION
                d_detector = None   # the calendar/event window IS the regime gate
            else:
                # Re-derive a fresh detector so converting STANDARD_6/STANDARD_8
                # (whose detector is None) never leaves a non-day directed slot
                # without a regime gate, and avoid vol-on-vol for 'volatility'.
                _d_compat = ([d for d in _REGIME_DETECTORS
                              if 'realized volatility' not in d.lower()]
                             if family == 'volatility' else _REGIME_DETECTORS)
                d_detector = _d_compat[(pool_offset + k + 3) % len(_d_compat)]
            schedule[pos] = (d_inst, directed_constraint, d_wild, d_i, d_detector, d_tf)
            # The creative constraint this slot was holding is NOT rendered, so
            # the persistent walk must not count it. Advancing by a slot that was
            # never used would skip one creative constraint per batch forever —
            # the same coverage loss the walk exists to prevent, arriving by
            # subtraction instead of by stride.
            n_creative -= 1

    # Advance by however many slots this batch actually consumed — never by a
    # fixed stride. A stride multiplied against the list length is exactly the
    # residue aliasing that made half the list unreachable the first time.
    if _academic_persist:
        _academic_rotation_advance(n_academic)
    # Advance by however many creative slots this batch actually consumed — never
    # by a fixed stride, for the same reason the academic walk does not: a stride
    # multiplied against the list length is exactly the residue aliasing that made
    # half the list unreachable in the first place.
    if _creative_persist:
        _creative_rotation_advance(n_creative)
    if _exploit_persist:
        _exploit_rotation_advance(n_exploit_cycle + 1)
    if _macro_persist:
        _macro_rotation_advance(n_macro)
    if _pair_persist:
        _pair_tf_advance(n_pair)
    if _nnfx_persist:
        _nnfx_rotation_advance(n_nnfx)
    if _calendar_persist:
        _calendar_rotation_advance(n_calendar)
    if _gap_persist:
        _gap_rotation_advance(n_gap)
    if _wild_persist:
        _wild_rotation_advance(n_wild)
    if _event_persist:
        _event_rotation_advance(n_event)
    return schedule


# Thesis sub-batch size. Module-level and behind an accessor because it was a
# function-local constant that nothing outside the batch loop could read, so a
# test pinned the resulting call count as a literal instead.
#   WAS 5 until 2026-12-26 (set for a legacy 12k gateway limit; PROMPT_TOKEN_LIMIT
# is now 16,000). At 5, a 31-slot batch ran 7 chunks (5+5+5+5+5+5+1), burning
# ~15.6k input tokens on the trailing 1-thesis chunk every batch. At 8, 31 slots
# split into 4 balanced chunks (8+8+8+7), cutting thesis_batch calls by 43% while
# staying ~1,000 tokens below PROMPT_TOKEN_LIMIT. Override via THESIS_CHUNK_SIZE.
_THESIS_CHUNK = max(1, int(os.getenv('THESIS_CHUNK_SIZE', '8')))

# Single-strategy LLM retry on sparse 6-month signal probes. Measured 2026-12-26:
# 1,317 single-codegen retries/day (8.41M tok/d = 21.7% of total tokens, 3.95M
# uncached in), with 68% still failing the probe (92% when initial probe had 0
# passing combos). Generating fresh candidates in batch mode is ~5x cheaper, so
# this retry is OFF by default. Set SIGNAL_RETRY_ENABLED=1 to re-enable.
SIGNAL_RETRY_ENABLED = os.getenv('SIGNAL_RETRY_ENABLED', '0').strip().lower() in (
    '1', 'true', 'yes', 'on')

# Skip individual invalid batch-thesis slots (e.g. bare-bar-count exit) instead
# of falling back to thesis_single (~11.6k tok) + single codegen (~5.3k tok).
# Full fallback still runs if the entire thesis batch failed (0 valid items).
# Set SKIP_INVALID_BATCH_SLOTS=0 to restore per-item single regeneration.
SKIP_INVALID_BATCH_SLOTS = os.getenv('SKIP_INVALID_BATCH_SLOTS', '1').strip().lower() in (
    '1', 'true', 'yes', 'on')


def _thesis_chunk_size() -> int:
    return _THESIS_CHUNK


def _log_steering_allocation(steer, schedule) -> None:
    """Print one compact allocation audit per batch: raw -> divisor -> effective
    weights plus the bucket counts the deal actually rendered. Fail-soft — a
    logging problem must never stop generation. """
    try:
        import steering as _st
        from collections import Counter
        ew = _st.effective_weights(steer)
        parts = []
        for b in _st.KNOWN_BUCKETS:
            d = ew[b]
            if d['divisor'] != 1 or d['effective'] != d['raw']:
                parts.append(f"{b} {d['raw']}/{d['divisor']}={d['effective']}")
            else:
                parts.append(f"{b}={d['effective']}")
        actual = Counter()
        for entry in schedule or ():
            label = _slot_label(entry[1], entry[2])
            bucket = label.split('[')[0].lower()
            if bucket in ('creative', 'exploit', 'directed'):
                bucket = 'standard'
            actual[bucket] += 1
        print(f"  [steering] mode={steer.bucket_weights_mode} weights: "
              + ", ".join(parts), flush=True)
        print(f"  [steering] dealt {len(schedule or ())} slots: "
              + ", ".join(f"{b}={n}" for b, n in actual.most_common()), flush=True)
    except Exception as e:
        print(f"  [steering] allocation log skipped: {e}", flush=True)

def _generate_thesis_batch(
    instruments: list,
    max_iterations: int,
    failed_ctx: str = "",
    phase_block: str = "",
    pool_offset: int = 0,
    schedule: list = None,
) -> list:
    """
    Generate all thesis objects for one batch via OpenRouter.

    Returns a list of dicts (one per iteration), in the same order as the
    instruments × constraint schedule.  Each dict has the same keys as the
    single-thesis JSON format plus "instrument".

    Falls back to an empty list on any error — callers then generate theses
    individually as before.

    `schedule` lets the caller build the schedule ONCE and pass it in, so the
    per-iteration fallback in run() reads the SAME slot (constraint / detector /
    timeframe / label) the batch rendered instead of re-deriving one from a
    hand-copied parallel chain that had already diverged (nnfx i%40 vs i%12,
    creative counter vs iteration). When None it builds the schedule itself, as
    before — so existing positional callers (tests) are unaffected.
    """
    if schedule is None:
        # Random-rotation backbone + bounded data-driven exploit slots (see
        # _build_batch_schedule). exploit_pool is fail-soft: [] -> pure rotation.
        # steering.md is re-read HERE, once per batch, so a hand edit takes effect
        # on the next batch without restarting the forever loop.
        import steering
        _steer = steering.load()
        if _steer.focus_instruments or _steer.avoid_instruments:
            print(f'  [steering] focus={_steer.focus_instruments or "-"} '
                  f'(1 slot per {_steer.focus_slot_every}) '
                  f'avoid={_steer.avoid_instruments or "-"}', flush=True)
        schedule = _build_batch_schedule(instruments, max_iterations, pool_offset,
                                         exploit_pool=_exploit_instruments(),
                                         steer=_steer)
        _log_steering_allocation(_steer, schedule)

    # Format items list for the prompt. With fingerprinting on, each line carries
    # the instrument's measured in-sample structure so the model designs FOR it.
    # Rendered per sub-batch chunk (local 1-based numbering within each call).
    def _render_items(sched_slice):
        entries = _constraint_library()
        return "\n".join(
            f'{idx}. Instrument={inst} | {"[WILD] " if wild else ""}CONSTRAINT: {_constraint_ref(constraint, entries)}'
            + (f' | TIMEFRAME: {tf} (design ALL conditions for {tf} bars)' if tf else '')
            + (f' | REGIME DETECTOR (filter_condition MUST use this detector, as an INDEPENDENT'
               f' gate — the entry_condition must NOT be built from {detector}): {detector}'
               if detector else '')
            + (lambda s: f'\n   {s}' if s else '')(_fp_compact(inst, tf))
            for idx, (inst, constraint, wild, _, detector, tf) in enumerate(sched_slice, 1)
        )

    _thesis_rules = _get_thesis_rules()
    # Prompt caching is prefix-based: providers cache only the byte-identical
    # leading span of a request. So ALL static content goes in the SYSTEM prompt
    # (the stable prefix) and only per-batch content (the rotating ITEMS schedule,
    # failed-strategy context, research directives) goes in the user message below,
    # ordered stable→variable so the cached prefix runs as deep as possible.
    # (2026-06-16: moved the static "Rules for ALL theses" + output-format blocks
    # here from the TAIL of the user message, where they sat after the variable
    # blocks and therefore never cached.)
    batch_system = (
        "You are a quantitative trading researcher. "
        "Output ONLY valid JSON — a single top-level array. No explanation, no markdown.\n\n"
        + _thesis_rules
        + "\n\nRules for ALL theses:\n"
        "- ALL conditions must use the SAME single timeframe (W, D, H4, H1, or M30)\n"
        "- Do NOT mix timeframes within one strategy\n"
        "- Express higher-TF context as longer rolling windows\n"
        "- Each strategy must be mechanically different from the others\n"
        "- Where an item specifies a REGIME DETECTOR, the filter_condition MUST be built\n"
        "  from that exact detector — do NOT substitute ADX or another detector. The\n"
        "  detector is an INDEPENDENT regime gate: the entry_condition must trigger on a\n"
        "  DIFFERENT signal, NOT restate the detector. e.g. detector=turn_of_month → the\n"
        "  filter gates BY turn-of-month but the entry fires on a price/vol signal, not on\n"
        "  turn_of_month itself. A filter that repeats the entry's own condition is REJECTED.\n"
        "- Where an item specifies a TIMEFRAME, set the thesis 'timeframe' to it and design\n"
        "  every lookback/window for that bar size — do NOT default to daily\n"
        "- Where an item carries a STRUCTURE[...] block, those are the instrument's MEASURED\n"
        "  in-sample statistics (return autocorrelation ac1/ac5, efficiency ratio ER, vol\n"
        "  clustering, skew, calendar). DESIGN THE MECHANISM TO EXPLOIT THAT MEASURED\n"
        "  STRUCTURE; do NOT assume behaviour the data contradicts — e.g. no mean-reversion\n"
        "  when ac1>0, no trend-following on a choppy low-ER series. Lean on what IS present\n"
        "  (persistent vol regimes, fat tails, a real calendar effect).\n"
        "- The exit_condition MUST reference the SAME quantity the entry is built on, so that\n"
        "  the exit expresses the thesis ENDING rather than merely elapsing. If the entry\n"
        "  fires on a yield spread, the exit reads that spread; on a channel break, it reads\n"
        "  the channel; on a z-score, it reads the z-score. A BARE BAR COUNT ('exit after N\n"
        "  bars') as the ONLY exit is REJECTED — a horizon unrelated to the mechanism cannot\n"
        "  express why the edge stops. A bar count is allowed ONLY as a secondary timeout\n"
        "  beside a mechanism exit ('exit when the spread crosses back below its mean, or\n"
        "  after 10 bars, whichever comes first'). An ATR or volatility stop DOES satisfy\n"
        "  this rule — it reads the market, and the backtest models such a stop for every\n"
        "  strategy regardless. Only a BARE HORIZON with nothing else fails it.\n"
        "- strategy_family must name the mechanism the ENTRY actually uses, not the filter\n"
        "  bolted on to it. A Donchian/high-low channel break is 'regime' whatever gates it;\n"
        "  labelling it 'speed-based' because a session filter is attached, or 'flow-proxy'\n"
        "  because an efficiency-ratio gate is attached, is REJECTED. Definitions —\n"
        "    speed-based: edge from the RATE of change or time-of-day/session microstructure\n"
        "    cross-market: edge from a SECOND instrument (spread, ratio, lead-lag); needs instrument2\n"
        "    regime:       edge from trend/range state — breakouts, channels, MA structure\n"
        "    flow-proxy:   edge from an observable flow footprint — gaps, range extension, intrabar pressure\n"
        "    event-driven: edge anchored to a scheduled EVENT or calendar date\n"
        "    statistical:  edge from a distributional property — z-score, RSI extreme, dispersion\n"
        "    risk-factor:  edge from a MACRO driver — rates, real yields, the dollar, carry\n"
        "- Across the ITEMS in THIS batch, vary the ENTRY primitive. Do not return a\n"
        "  channel/Donchian/highest-high breakout for more than a QUARTER of the items;\n"
        "  a family label does not make two breakouts different strategies.\n\n"
        "OUTPUT FORMAT — reply with ONLY a JSON array, one object per line-item in "
        "the ITEMS list, in the SAME order. Each object has this exact shape:\n"
        "[\n"
        '  {"instrument":"EUR_USD","strategy_family":"regime","timeframe":"D",'
        '"rationale":"One sentence WHY.","entry_condition":"Exact measurable entry.",'
        '"filter_condition":"Regime/vol filter with exact thresholds.",'
        '"exit_condition":"Exit that READS THE ENTRY\'S OWN quantity (indicator cross, '
        'level reclaimed, spread reverted); a bare bar count alone is REJECTED.",'
        '"param_hints":{"lookback":[10,20,30],"threshold":[0.5,1.0]}},\n'
        "  ...\n"
        "]\n\n"
        "CROSS-MARKET / PAIR — the instrument2 FIELD is MANDATORY (not prose). If a "
        "condition uses close_leg2 or a spread/ratio/divergence between two markets, "
        'you MUST add an "instrument2" key naming the SECOND leg as a valid OANDA '
        "symbol (XAG_USD, CORN_USD, EUR_USD — INSTRUMENT_UNDERSCORE format, a REAL "
        "tradeable instrument, NEVER a ratio like ETH_BTC or a bare name like GOLD). "
        "Naming it only inside entry_condition text is NOT enough — the loader reads "
        "the instrument2 KEY; without it the strategy is DISCARDED. Copy this exact "
        "shape for a pair thesis:\n"
        '  {"instrument":"XAU_USD","instrument2":"XAG_USD","strategy_family":"cross-market",'
        '"timeframe":"D","rationale":"Gold/silver ratio mean-reverts when correlation is high.",'
        '"entry_condition":"go LONG when z-score of (close/close_leg2) over 60 bars < -2; '
        'go SHORT when > +2","filter_condition":"realized vol below its 60-bar median",'
        '"exit_condition":"exit when z-score crosses 0",'
        '"param_hints":{"lookback":[40,60,80],"z_thresh":[1.5,2.0]}}\n'
        "Omit instrument2 entirely for single-instrument strategies."
        + _constraint_library_block()
    )

    # ---- SUB-BATCHED generation (2026-07-02) ----
    # One 31-thesis call caused CROSS-ITEM CONTENT BLEED: the model stamps the
    # correct instrument on an item while writing ANOTHER item's rationale
    # ("rationale about WTI, trading NATGAS") — ~16% of self-critique rejects,
    # invisible to the declared-instrument guard below because the field is
    # right and only the narrative is wrong. Smaller calls = less context to
    # bleed across, and shorter outputs also kill the truncation/timeout
    # failure mode outright. The system prompt is byte-identical for every
    # chunk so the provider prefix-cache still applies; cost is ~3 extra small
    # calls per batch. A failed chunk None-fills only its own slots (per-iter
    # fallback regenerates those) instead of dumping the WHOLE batch.
    # 8 -> 6 (2026-08-27). The chunk's user message carries one CONSTRAINT per
    # slot, so chunk size sets how much category text rides in a single request,
    # and _generate_candidate refuses anything over PROMPT_TOKEN_LIMIT (was 12,000).
    # Measured: at 8 the chunk holding the GAP slot projects to ~12,109 in
    # production (probe 11,872 + 237 of failed-context and directives) and fails
    # every model in the chain, losing the whole chunk. This is the cheap lever —
    # the alternative was cutting a third of the gap constraint or raising a
    # guardrail. Cost is one extra call per batch; the system prefix is identical
    # across chunks and prefix-cached, so the marginal spend is ~1.6k tokens.
    THESIS_CHUNK = _thesis_chunk_size()
    THESIS_HTTP_TIMEOUT = 300   # generous; ~8 theses ≈ 3.6k output tokens ≈ 40s on Flash

    def _cascade(chunk_prompt, n_items):
        """Try primary → fallback → paid-final, with one outer network retry."""
        res = {'success': False, 'error': 'no attempt made'}
        for outer_attempt in range(2):
            if outer_attempt > 0:
                print("  [Batch thesis] Outer retry after 10s backoff (network resilience)...", flush=True)
                time.sleep(10)
            for mdl in _chain_order(THESIS_MODELS):
                res = call_openrouter(
                    system_prompt=batch_system,
                    user_prompt=chunk_prompt,
                    model=mdl,
                    api_key=None,
                    temperature=0.7,
                    # 1800/item, floor 24000 — the answer itself is only ~2.3k
                    # completion tokens for an 8-item chunk, so this is entirely
                    # reasoning headroom. Measured 2026-07-23 on an 8-item chunk:
                    # deepseek-v4-pro and -flash both return empty content at
                    # 4000, both return 8/8 at 12000. Raised 2026-07-24: 12000
                    # sat right at the edge — deepseek-v4-pro (the chain lead)
                    # still burned the whole budget on reasoning and returned
                    # finish_reason=length with content='' on roughly a third of
                    # live sub-batches, costing a ~60s dead call each time.
                    # max_tokens is a ceiling, not a reservation, so the headroom
                    # is free on calls that don't need it.
                    max_tokens=max(24000, n_items * 1800),
                    timeout=THESIS_HTTP_TIMEOUT,
                    stage='thesis_batch',
                )
                if res['success']:
                    # Attribution: the head that ANSWERED, not the chain head.
                    # The batch judge cannot separate "the generator is broken"
                    # from "one fallback head is broken" without this.
                    res['served_by'] = mdl
                    return res
                print(f"  [Batch thesis] {mdl} failed: {res['error'][:120]}", flush=True)
        return res

    n_chunks = (len(schedule) + THESIS_CHUNK - 1) // THESIS_CHUNK
    print(f"  [Batch thesis] Generating {max_iterations} theses in {n_chunks} sub-batches of ≤{THESIS_CHUNK}...", flush=True)

    _avoid_block = _jev_avoid_block()
    if _avoid_block:
        print(f"  [Batch thesis] novelty feedback: {len(_jev_avoid_mechanisms())} "
              f"recent near-duplicate mechanisms to avoid", flush=True)

    result = []
    bad_count = 0

    def _run_chunk(c0, chunk):
        out = []
        bad = 0
        # Per-chunk user message, ordered stable→variable for prompt caching.
        # NOTE: a "recently generated macro theses — do not reuse" block lived here
        # (2026-09-12) and was REMOVED (2026-09-15): it cost ~133 tokens in the
        # tightest part of the budget and helped tip macro-heavy chunks over the
        # 12,000-token (now PROMPT_TOKEN_LIMIT) guardrail call_openrouter enforces, which silently killed
        # whole chunks. The driver ROTATION is what breaks the monoculture; a
        # recency list is not worth the headroom. Keep this message lean.
        chunk_prompt = (
            f"Generate exactly {len(chunk)} trading strategy theses, one per "
            f"line-item in the ITEMS list below. Each MUST follow its specific "
            f"CONSTRAINT, and the output array MUST contain exactly {len(chunk)} "
            f"objects in the same order as the items.\n"
            f"{phase_block}"
            f"{failed_ctx}"
            f"\nITEMS:\n{_render_items(chunk)}\n"
        )
        # Novelty feedback (capped): inserted only if the chunk still fits the
        # 12k guard after it, else the block is dropped and this chunk proceeds
        # exactly as before. A silently-killed chunk costs a whole sub-batch.
        if _avoid_block:
            _with_avoid = chunk_prompt.replace("\nITEMS:\n", _avoid_block + "\nITEMS:\n", 1)
            _total_est = _estimate_tokens(batch_system) + _estimate_tokens(_with_avoid)
            if _total_est < min(JEV_NOVELTY_TOKEN_HEADROOM, PROMPT_TOKEN_LIMIT - 250):
                chunk_prompt = _with_avoid
            else:
                print("  [Batch thesis] novelty-avoid block dropped: chunk near token guard",
                      flush=True)
        res = _cascade(chunk_prompt, len(chunk))
        raw = res['candidate'] if res['success'] else None
        if not isinstance(raw, list):
            if res['success']:
                print(f"  [Batch thesis] chunk {c0//THESIS_CHUNK+1}: expected array, got {type(raw).__name__} — slots will regenerate", flush=True)
            else:
                print(f"  [Batch thesis] chunk {c0//THESIS_CHUNK+1}: all models failed — slots will regenerate", flush=True)
            return [None] * len(chunk), len(chunk)

        for j, slot in enumerate(chunk):
            gidx = c0 + j          # global slot number (for logs)
            item = raw[j] if j < len(raw) else None
            if not isinstance(item, dict):
                out.append(None)
                bad += 1
                continue
            # Misalignment guard: if the model's declared instrument disagrees
            # with the slot, the array is shifted — stamping the schedule
            # instrument would attach this rationale to the WRONG instrument.
            # Drop it; the per-iteration fallback regenerates it. (Content-level
            # bleed with a CORRECT declared field is what the sub-batching
            # above addresses; self-critique remains the backstop.)
            declared = re.sub(r'[^A-Z0-9]', '', str(item.get('instrument', '')).upper())
            expected = re.sub(r'[^A-Z0-9]', '', slot[0].upper())
            if declared and declared != expected:
                print(f"  [Batch thesis] item {gidx+1} instrument mismatch "
                      f"(model wrote {item.get('instrument')!r}, slot is {slot[0]}) "
                      f"— will regenerate", flush=True)
                out.append(None)
                bad += 1
                continue
            item['instrument'] = slot[0]
            item['_served_by'] = res.get('served_by')
            # slot[1] is the CONSTRAINT we rendered, not model prose — the only
            # trustworthy record of which anomaly this slot drew.
            item['academic_anomaly'] = _assigned_academic_anomaly(slot[1])
            # Content-bleed guard: the field is correct but the rationale may
            # narrate a DIFFERENT instrument (model reached for a canonical
            # exemplar). Drop pre-critique instead of spending a critique call.
            # EXEMPT cross-market/pair theses — they legitimately name a second
            # instrument (e.g. a BTC slot discussing ETH divergence).
            _fam = str(item.get('strategy_family', '')).lower()
            _cross = ('cross' in _fam or 'pair' in _fam or item.get('instrument2'))
            bleed_kw = None if _cross else _rationale_instrument_mismatch(
                item.get('rationale', ''), slot[0])
            if bleed_kw:
                print(f"  [Batch thesis] item {gidx+1} rationale bleed "
                      f"(mentions {bleed_kw!r} but slot is {slot[0]}) — will regenerate", flush=True)
                out.append(None)
                bad += 1
                continue
            # Stamp the slot that actually produced this thesis. The run loop
            # recomputes its own label from the iteration number, which is right
            # only for the per-iteration fallback path — when the thesis comes
            # from the BATCH, that label describes a slot that never ran. Every
            # forced slot was logging as a creative constraint (an academic
            # 12-1 momentum thesis printed as "[constraint[1]]"), so the log could
            # not be used to attribute a failure to a family. Observed 2026-08-09.
            item['_slot_label'] = _slot_label(slot[1], slot[2])
            # The rotation pins ride along as a compact tag ('window=...|gate-site=...')
            # so the deterministic fidelity check can see what this slot was told to
            # implement, and so a per-choice conversion query is a dict lookup.
            item['_pinned'] = _pin_tag(slot[1])
            sched_tf = slot[5]
            if sched_tf:
                # Forced timeframe — stamp it so a forced intraday slot can't be
                # silently overridden back to 'D' by the model.
                item['timeframe'] = sched_tf
            elif 'timeframe' in item:
                item['timeframe'] = item['timeframe'].strip().upper()
            # Validate — mark as None if invalid so the loop falls back per-iteration
            err = _validate_thesis(item)
            if err:
                print(f"  [Batch thesis] item {gidx+1} invalid ({err}) — will regenerate", flush=True)
                out.append(None)
                bad += 1
                continue
            out.append(item)
        return out, bad

    chunks = [(c0, schedule[c0:c0 + THESIS_CHUNK])
              for c0 in range(0, len(schedule), THESIS_CHUNK)]
    concurrency = max(1, int(os.getenv('THESIS_CONCURRENCY', '4')))
    warmup = os.getenv('THESIS_CACHE_WARMUP', '1').strip().lower() not in ('0', 'false', 'no', 'off')
    if len(chunks) > 1 and concurrency > 1:
        try:
            from concurrent.futures import ThreadPoolExecutor
            if warmup:
                # Warm the ~13k-token static system prefix with chunk 1 before
                # fanning out chunks 2..N, preventing an N-way cold-cache stampede.
                first_part = _run_chunk(*chunks[0])
                rest = chunks[1:]
                if len(rest) == 1:
                    parts = [first_part, _run_chunk(*rest[0])]
                else:
                    with ThreadPoolExecutor(max_workers=min(concurrency, len(rest))) as ex:
                        parts = [first_part] + list(ex.map(lambda cc: _run_chunk(*cc), rest))
            else:
                with ThreadPoolExecutor(max_workers=min(concurrency, len(chunks))) as ex:
                    parts = list(ex.map(lambda cc: _run_chunk(*cc), chunks))
        except Exception as e:
            print(f"  [Batch thesis] parallel chunks failed-soft: {e}", flush=True)
            parts = [_run_chunk(*cc) for cc in chunks]
    else:
        parts = [_run_chunk(*cc) for cc in chunks]
    for part, bad in parts:
        result.extend(part)
        bad_count += bad

    # Pad with None if the schedule was shorter than requested
    while len(result) < max_iterations:
        result.append(None)
        bad_count += 1

    ok_count = max_iterations - bad_count
    print(f"  [Batch thesis] ✓ {ok_count}/{max_iterations} theses valid", flush=True)
    return result




_TIMEOUT_PARAM_KEYS = frozenset({'max_bars', 'max_hold', 'hold_bars', 'maxb'})


def _ast_pos_to_index(code: str, lineno: int, col_offset: int) -> int:
    """Convert Python AST (1-based lineno, UTF-8 byte col_offset) to str index."""
    lines = code.splitlines(keepends=True)
    idx = sum(len(lines[i]) for i in range(lineno - 1))
    line_bytes = lines[lineno - 1].encode('utf-8')
    idx += len(line_bytes[:col_offset].decode('utf-8'))
    return idx


def _rewrite_to_numpy_calls(code: str) -> str:
    """Rewrite zero-arg `<expr>.to_numpy()` calls to `np.asarray(<expr>)`.

    Models frequently call `.to_numpy()` on outputs of `np.where`/`np.sign`
    which are already `np.ndarray`, causing `AttributeError: 'numpy.ndarray'
    object has no attribute 'to_numpy'` at signal check. `np.asarray(...)`
    accepts both pandas Series/Index and numpy arrays identically.
    """
    import ast
    cur = code
    for _ in range(5):
        try:
            tree = ast.parse(cur)
        except SyntaxError:
            return cur
        spans = []
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == 'to_numpy'
                    and not node.args and not node.keywords):
                s = _ast_pos_to_index(cur, node.lineno, node.col_offset)
                e = _ast_pos_to_index(cur, node.end_lineno, node.end_col_offset)
                rs = _ast_pos_to_index(cur, node.func.value.lineno, node.func.value.col_offset)
                re_ = _ast_pos_to_index(cur, node.func.value.end_lineno, node.func.value.end_col_offset)
                spans.append((s, e, cur[rs:re_]))
        if not spans:
            break
        # Keep only outermost non-overlapping spans for this pass.
        spans.sort(key=lambda t: (t[0], -t[1]))
        outer = []
        last_e = -1
        for s, e, recv in spans:
            if s >= last_e:
                outer.append((s, e, recv))
                last_e = e
        for s, e, recv in reversed(outer):
            cur = cur[:s] + f'np.asarray({recv})' + cur[e:]
    return cur


def _check_and_repair_param_keys(code: str, param_grid: Optional[dict]) -> tuple:
    """Check `params['k']` reads in `generate_signals` against `param_grid`.

    Deterministically rewrites undeclared secondary-timeout reads
    (`params['max_bars']` -> `params.get('max_bars', 20)`) at zero LLM cost.
    Returns `(missing_keys_list, updated_code)` for any other undeclared keys.
    """
    if not isinstance(param_grid, dict) or not param_grid:
        return ([], code)
    import ast
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return ([], code)
    gs_fn = None
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == 'generate_signals':
            gs_fn = node
            break
    if gs_fn is None or len(gs_fn.args.args) < 2:
        return ([], code)
    param_arg = gs_fn.args.args[1].arg
    declared = set(param_grid.keys())
    timeout_spans = []
    other_missing = set()
    for node in ast.walk(gs_fn):
        if (isinstance(node, ast.Subscript)
                and isinstance(node.ctx, ast.Load)
                and isinstance(node.value, ast.Name)
                and node.value.id == param_arg
                and isinstance(node.slice, ast.Constant)
                and isinstance(node.slice.value, str)):
            key = node.slice.value
            if key not in declared:
                if key in _TIMEOUT_PARAM_KEYS:
                    s = _ast_pos_to_index(code, node.lineno, node.col_offset)
                    e = _ast_pos_to_index(code, node.end_lineno, node.end_col_offset)
                    timeout_spans.append((s, e, key))
                else:
                    other_missing.add(key)
    updated = code
    if timeout_spans:
        for s, e, key in sorted(timeout_spans, key=lambda t: t[0], reverse=True):
            updated = updated[:s] + f"{param_arg}.get({key!r}, 20)" + updated[e:]
    return (sorted(other_missing), updated)


def _validate_code(code: str, param_grid: Optional[dict] = None) -> tuple:
    """Validate strategy code before execution. Returns (error_str_or_None, cleaned_code)."""
    if not code or 'generate_signals' not in code:
        return ('missing generate_signals function', code)

    code_clean = code

    # Fix uppercase AND/OR/NOT (Python uses lowercase)
    code_clean = re.sub(r'\bAND\b', 'and', code_clean)
    code_clean = re.sub(r'\bOR\b', 'or', code_clean)
    code_clean = re.sub(r'\bNOT\b', 'not', code_clean)

    # Auto-repair pass 1 & 2 (line-level):
    # - NEVER rewrite if/elif/while lines (parenthesized or bare): scalar stateful
    #   loops index numpy arrays (e.g. `if (not in_pos) and (long_entry[i]):`),
    #   where swapping `and`/`or` to `&`/`|` breaks short-circuiting/precedence.
    # - Skip scalar-indexed loop assignments (e.g. `enter = not in_pos and long_entry[i]`)
    #   where every series-like identifier on the line is subscripted (`arr[i]`) and no
    #   pandas Series expression (`df[`, `.rolling`, `.shift`, ...) is present.
    _pandas_expr_pat = r'df\[|\.rolling\b|\.shift\b|\.ewm\b|\.cumsum\b|\.pct_change\b'
    _series_token_pat = (
        r'df\[|\.rolling\b|\.shift\b|\.ewm\b|'
        r'\b(?:\w+_entry|\w+_filter|\w+_signal|\w+_break|\w+_cross|'
        r'long_\w+|short_\w+|uptrend|downtrend|trend)\b(?!\s*\[)'
    )
    repaired_lines = []
    for ln in code_clean.split('\n'):
        stripped = ln.strip()
        if stripped.startswith('#') or re.match(r'(?:if|elif|while)\b', stripped):
            repaired_lines.append(ln)
            continue
        # For assignment lines, inspect ONLY the RHS so a scalar loop target
        # named `long_ok = ...` or `enter_signal = ...` never triggers Series
        # rewriting on scalar-indexed expressions like `long_entry[i]`.
        m_assign = re.match(r'^[^=]+=(?!=)(.*)', stripped)
        rhs = m_assign.group(1) if m_assign else ln
        _has_pandas = bool(re.search(_pandas_expr_pat, rhs))
        _has_unindexed_series = bool(re.search(_series_token_pat, rhs))
        _has_scalar_sub = bool(re.search(r'\b(?!df\b|params\b)\w+\s*\[[^\'"\]]+\]', rhs))
        # Pass 1: (expr) and (expr) / (expr) or (expr) on non-control-flow lines,
        # skipping purely scalar-indexed assignments (e.g. `enter_signal = (not in_pos) and (a[i])`)
        if not (_has_scalar_sub and not _has_pandas and not _has_unindexed_series):
            for _ in range(15):
                prev = ln
                ln = re.sub(
                    r'\(([^()]+)\)\s+and\s+\(([^()]+)\)',
                    lambda m: f'({m.group(1)}) & ({m.group(2)})',
                    ln,
                )
                ln = re.sub(
                    r'\(([^()]+)\)\s+or\s+\(([^()]+)\)',
                    lambda m: f'({m.group(1)}) | ({m.group(2)})',
                    ln,
                )
                if ln == prev:
                    break
        # Pass 2: bare Series boolean assignments
        # Target lines like: long_signal = long_entry and uptrend and vol_ok
        if re.search(r'\band\b|\bor\b', ln):
            if m_assign and _has_unindexed_series:
                ln = re.sub(r'\band\b', '&', ln)
                ln = re.sub(r'\bor\b', '|', ln)
        repaired_lines.append(ln)
    code_clean = '\n'.join(repaired_lines)

    # After auto-repair, reject ANY remaining and/or in pandas Series contexts.
    # Exclude scalar loop accesses (bool(...), .iloc[i]) and subscripted array
    # tokens (long_entry[i], trend_ok[i]) while still catching un-subscripted
    # Series names even alongside params[...] or other indexed arrays.
    lines = code_clean.split('\n')
    for i, line in enumerate(lines, 1):
        # Skip comment lines
        if line.strip().startswith('#'):
            continue
        # Skip if/elif/while scalar contexts (loop body with .iloc or explicit bool())
        if re.match(r'\s*(?:if|elif|while)\s+bool\(', line):
            continue
        if re.match(r'\s*(?:if|elif|while)\s+.*\.iloc\[', line):
            continue
        # Detect and/or ONLY when the line clearly references pandas Series objects.
        # Scalar variables inside loops (e.g. s = arr[i]; if not in_pos and long_entry[i]:)
        # are valid Python and must NOT be flagged.
        if re.search(r'\band\b|\bor\b', line):
            m_assign = re.match(r'^\s*[^=]+=(?!=)(.*)', line)
            check_expr = m_assign.group(1) if (m_assign and not re.match(r'\s*(?:if|elif|while)\b', line)) else line
            is_series_context = bool(re.search(
                r'df\[|\.rolling\b|\.shift\b|\.ewm\b|\.cumsum\b|\.pct_change\b|'
                r'\b(?:long_entry|short_entry|uptrend|downtrend)\b(?!\s*\[)|'
                r'\b\w+_entry\s*[=&|]|\b\w+_filter\s*[=&|]|\b\w+_signal\s*[=&|]|'
                r'\b\w+_break\s*[=&|]|\b\w+_cross\s*[=&|]',
                check_expr
            ))
            if is_series_context:
                return (f'line {i}: uses Python "and"/"or" between expressions (use "&" and "|" with parentheses)', code)

    # Also reject mixed bitwise + logical operators without explicit parens.
    # Require word boundaries around and/or so identifiers ending in "and"/"or"
    # (e.g. `in_band & regime`, `above_floor & gate`, `prior & ok`) never trigger.
    if re.search(r'&\s*(and|or)\b|\b(and|or)\s*&', code_clean):
        return ('mixed "&" and "and"/"or" without parentheses (precedence ambiguous; wrap in parens)', code)

    try:
        import ast
        ast.parse(code_clean)
    except SyntaxError as e:
        return (f'Invalid Python syntax: {e}', code)

    # Zero-token safety rewrites:
    # 1. Replace zero-arg `.to_numpy()` with `np.asarray(...)` so ndarray inputs
    #    (from np.where/np.sign/etc.) never crash with AttributeError.
    code_clean = _rewrite_to_numpy_calls(code_clean)
    # 2. Catch undeclared `params['k']` reads (auto-defaulting secondary timeout
    #    keys like `max_bars` to 20; returning a repairable error for all others).
    missing_params, code_clean = _check_and_repair_param_keys(code_clean, param_grid)
    if missing_params:
        return (
            f'reads undeclared params keys not in param_grid: {missing_params} '
            f'(add to param_grid or hard-code the constant)',
            code,
        )

    if 'shift(-1)' in code_clean:
        return ('uses look-ahead bias (shift(-1))', code)

    if 'df["volume"]' in code_clean or "df['volume']" in code_clean or 'df.volume' in code_clean:
        return ('references df volume column (does not exist in OHLC data)', code)
    if "'Volume'" in code_clean or '"Volume"' in code_clean:
        return ('references Volume column', code)

    # Detect references to non-OHLC columns (macro data that doesn't exist in the feed).
    # Rule: any df['col'] read where col is not in the valid set AND never written to in-code.
    from macro_fetcher import ALL_MACRO_COLS
    from supplementary_data import CALENDAR_COLS
    _VALID_DF_COLS = frozenset({
        'close', 'open', 'high', 'low', 'date',            # standard OHLC
        'spread',                                           # spread archetype
        'days_to_event', 'days_since_event', 'event_window',  # news (event-timing) archetype
        'session',                                          # session archetype
        'close_leg2',                                       # pair archetype
    }) | ALL_MACRO_COLS | CALENDAR_COLS                    # macro + calendar archetypes
    all_refs  = set(re.findall(r'df\[["\'](\w+)["\']\]', code_clean))
    write_refs = set(re.findall(r'df\[["\'](\w+)["\']\]\s*=(?!=)', code_clean))
    external_reads = all_refs - write_refs
    bad_cols = external_reads - _VALID_DF_COLS
    if bad_cols:
        return (
            f'references non-OHLC columns not available in dataframe: {sorted(bad_cols)}',
            code
        )
    # inject_supplementary_data only injects ONE supplementary archetype per
    # strategy. Code that mixes columns from two supplementary archetypes (e.g.
    # macro + calendar, or pair + calendar) passes the flat whitelist above and
    # then KeyErrors at signal-check/validation. Reject early so repair fixes it.
    _NEWS_COLS = frozenset({'days_to_event', 'days_since_event', 'event_window'})
    _supp_groups = []
    if external_reads & ALL_MACRO_COLS:
        _supp_groups.append('macro')
    if external_reads & CALENDAR_COLS:
        _supp_groups.append('calendar')
    if 'session' in external_reads:
        _supp_groups.append('session')
    if external_reads & _NEWS_COLS:
        _supp_groups.append('news')
    if 'close_leg2' in external_reads:
        _supp_groups.append('pair')
    elif 'spread' in external_reads:
        # `spread` belongs to either pair (with close_leg2) or spread archetype
        _supp_groups.append('spread')
    if len(_supp_groups) > 1:
        return (
            f'mixes columns from multiple supplementary archetypes {_supp_groups} — '
            f'pick ONE archetype only (only one supplementary group is injected)'
            , code
        )
    if 'import talib' in code_clean:
        return ('uses talib — compute indicators with pandas/numpy only (no talib or ta library)', code)
    # Auto-inject missing standard imports instead of hard-failing
    if 'import pandas' not in code_clean and 'import pd' not in code_clean:
        code_clean = 'import pandas as pd\n' + code_clean
    has_ta = 'import ta' in code_clean or 'from ta' in code_clean
    has_np = 'import numpy' in code_clean or 'import np' in code_clean
    if not has_ta and not has_np:
        code_clean = 'import numpy as np\n' + code_clean
    _price_refs = ('df.low', 'df.high', 'df.close', 'df.open',
                   'df["close"]', "df['close']", 'df["high"]', "df['high']",
                   'df["low"]', "df['low']", 'df["open"]', "df['open']",
                   'df["Close"]', 'df["High"]', 'df["Low"]', 'df["Open"]')
    if not any(ref in code_clean for ref in _price_refs):
        return ('never references price data (close/high/low)', code)

    if 'ta.momentum.cci' in code_clean:
        return ('ta.momentum.cci is unavailable — compute CCI directly with pandas/numpy (no ta library)', code)
    if 'ta.trend.aroon[' in code_clean or 'ta.trend.aroon(' in code_clean:
        return ('ta.trend.aroon is unavailable — compute Aroon directly with pandas/numpy (no ta library)', code)
    if 'ta.volatility.supertrend' in code_clean:
        return ('ta.volatility.supertrend is unavailable — compute Supertrend directly with pandas/numpy (no ta library)', code)
    if 'ta.trend.williams' in code_clean:
        return ('ta.trend.williams is unavailable — compute Williams %R directly with pandas/numpy (no ta library)', code)

    lint_err = _ruff_error(code_clean)
    if lint_err:
        return (f'ruff lint: {lint_err}', code)

    return (None, code_clean)

def _ruff_error(code: str) -> str:
    """Return ruff F/E9 diagnostics for generated code, or '' when clean/missing."""
    import shutil
    import subprocess
    exe = shutil.which('ruff')
    if not exe:
        # run_forever.sh / launchd invoke venv/bin/python without venv/bin on PATH
        sibling = Path(sys.executable).parent / 'ruff'
        if sibling.is_file() and os.access(sibling, os.X_OK):
            exe = str(sibling)
    if not exe:
        return ''
    try:
        p = subprocess.run(
            [exe, 'check', '--isolated', '--select', 'F,E9', '--ignore', 'F401,F841',
             '--no-cache', '-'],
            input=code, text=True, capture_output=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return ''
    return p.stdout.strip()[:400] if p.returncode else ''


def _infer_archetype(code: str, declared: str = 'standard',
                     instrument2: Optional[str] = None) -> str:
    """Derive the archetype from the columns the code actually references.

    The code-gen LLM self-reports `archetype` in its JSON, but does so
    unreliably — a macro strategy regularly comes back tagged 'standard', so
    inject_supplementary_data skips the macro columns and the code KeyErrors
    on us10y / fed_rate / etc. The code is the source of truth; the declared
    value is only a fallback when the code references plain OHLC (or to
    disambiguate `df['spread']`, which is a pair ratio for pair strategies and
    OANDA bid-ask spread for spread strategies).
    """
    from macro_fetcher import ALL_MACRO_COLS
    from supplementary_data import CALENDAR_COLS
    refs = set(re.findall(r'df\[["\'](\w+)["\']\]', code or ''))
    if refs & ALL_MACRO_COLS:
        return 'macro'
    if refs & CALENDAR_COLS:
        return 'calendar'
    if 'session' in refs:
        return 'session'
    if refs & {'days_to_event', 'days_since_event', 'event_window'}:
        return 'news'
    if 'close_leg2' in refs or re.search(r'\bdf\.close_leg2\b', code or ''):
        return 'pair'
    if 'spread' in refs or re.search(r'\bdf\.spread\b', code or ''):
        if declared == 'pair' or _parse_instrument2(instrument2):
            return 'pair'
        return 'spread'
    # Pair injection only adds close_leg2 and spread. If the code references
    # neither (e.g. a WILD single-series thesis mis-tagged as cross-market),
    # do not leave it labeled 'pair' with a phantom second leg.
    if declared == 'pair':
        return 'standard'
    return declared or 'standard'


def _reconcile_pair_metadata(candidate: dict) -> str:
    """Infer archetype from candidate code and drop phantom/invalid pair instrument2."""
    arch = _infer_archetype(
        candidate.get('code', ''),
        candidate.get('archetype', 'standard'),
        instrument2=candidate.get('instrument2'),
    )
    candidate['archetype'] = arch
    if arch != 'pair' and candidate.get('instrument2'):
        dropped = candidate.pop('instrument2', None)
        print(f"  ↳ code uses no second leg — cleared phantom instrument2={dropped} "
              f"(archetype={arch})", flush=True)
    elif arch == 'pair' and candidate.get('instrument2'):
        raw_i2 = candidate.get('instrument2')
        norm_i2 = _parse_instrument2(raw_i2, primary=candidate.get('instrument'))
        if norm_i2 is None:
            candidate.pop('instrument2', None)
            print(f"  ↳ invalid/self instrument2={raw_i2} for {candidate.get('instrument')} "
                  f"— cleared for fallback inference", flush=True)
        elif norm_i2 != raw_i2:
            candidate['instrument2'] = norm_i2
            print(f"  ↳ normalized instrument2 {raw_i2} -> {norm_i2}", flush=True)
    return arch


def _normalize_param_grid(candidate: dict) -> bool:
    """Coerce list-of-dicts param_grid into a single dict in place.

    Returns True when param_grid is ready for shape validation, False when it
    was an empty/unparseable list.
    """
    raw_pg = candidate.get('param_grid', {})
    if isinstance(raw_pg, list):
        merged = {}
        for item in raw_pg:
            if isinstance(item, dict):
                merged.update(item)
        raw_pg = merged if merged else {}
        candidate['param_grid'] = raw_pg
        if raw_pg:
            print(f"  ↳ param_grid was a list — merged into dict: {list(raw_pg.keys())}",
                  flush=True)
            return True
        print("  ✗ param_grid is an empty/unparseable list", flush=True)
        return False
    return True


def _validate_param_grid_shape(param_grid: dict) -> Optional[str]:
    if not isinstance(param_grid, dict) or not param_grid:
        return 'param_grid missing or empty'
    combos = 1
    for values in param_grid.values():
        combos *= len(values) if isinstance(values, list) else 1
    if len(param_grid) > 4:
        return f'param_grid has {len(param_grid)} params (max 4)'
    if combos > 200:
        return f'param_grid has {combos} combinations (max 200)'
    return None


def _prune_dead_param_values(param_grid: dict, combo_counts: list,
                             min_signals: int = 5,
                             min_combos: int = 4):
    """Deterministically drop dead parameter values from a fully-probed grid.

    When a grid fails the majority check solely because one or more tight
    threshold values never fire (e.g. 9 of 27 combos clear >=5 signals while
    the remaining 18 are dead), pruning those dead values recovers the active
    sub-grid at zero LLM token cost while preserving the anti-degenerate floor:
    the pruned grid must retain every parameter key, >= `min_combos` combos,
    and a majority of those remaining combos clearing `min_signals`.

    Returns `(pruned_grid, cleared_count, total_count)` or `None` if no valid
    sub-grid exists.
    """
    if not param_grid or not combo_counts:
        return None
    cur_grid = {
        k: (list(v) if isinstance(v, list) else [v])
        for k, v in param_grid.items()
    }
    keys = list(cur_grid.keys())

    def _subset(grid):
        return [
            (p, c) for p, c in combo_counts
            if all(p[k] in grid[k] for k in keys)
        ]

    def _cleared(sub):
        return sum(1 for _, c in sub if c >= min_signals)

    sub = _subset(cur_grid)
    if len(sub) < min_combos or _cleared(sub) < min_combos:
        return None

    # Pass 1: drop values that clear 0 combos across the current sub-grid.
    # Because dead values contribute 0 to _cleared(sub) >= min_combos, dropping
    # them always preserves len(cand_sub) >= _cleared(sub) >= min_combos.
    changed = True
    while changed:
        changed = False
        for k in keys:
            if len(cur_grid[k]) <= 1:
                continue
            dead_vals = [
                v for v in cur_grid[k]
                if not any(c >= min_signals for p, c in sub if p[k] == v)
            ]
            if not dead_vals or len(dead_vals) >= len(cur_grid[k]):
                continue
            cand_grid = dict(cur_grid)
            cand_grid[k] = [v for v in cur_grid[k] if v not in dead_vals]
            cand_sub = _subset(cand_grid)
            if len(cand_sub) >= min_combos and _cleared(cand_sub) >= min_combos:
                cur_grid = cand_grid
                sub = cand_sub
                changed = True

    cl = _cleared(sub)
    if len(sub) >= min_combos and cl >= min_combos and cl * 2 >= len(sub):
        return cur_grid, cl, len(sub)

    # Pass 2: greedily trim the single value dragging clear-rate below 50%
    # until a majority of >= min_combos clears (with >= min_combos active).
    while len(sub) > min_combos:
        cur_rate = _cleared(sub) / len(sub)
        best_choice = None  # (new_rate, new_len, cand_grid, cand_sub)
        for k in keys:
            if len(cur_grid[k]) <= 1:
                continue
            for v in cur_grid[k]:
                v_rows = [c for p, c in sub if p[k] == v]
                if not v_rows:
                    continue
                v_clear = sum(1 for c in v_rows if c >= min_signals)
                if v_clear * 2 >= len(v_rows):
                    continue  # value itself already clears majority; keep it
                cand_grid = dict(cur_grid)
                cand_grid[k] = [x for x in cur_grid[k] if x != v]
                cand_sub = _subset(cand_grid)
                if len(cand_sub) < min_combos or _cleared(cand_sub) < min_combos:
                    continue
                new_rate = _cleared(cand_sub) / len(cand_sub)
                if new_rate <= cur_rate:
                    continue
                key = (new_rate, len(cand_sub))
                if best_choice is None or key > (best_choice[0], best_choice[1]):
                    best_choice = (new_rate, len(cand_sub), cand_grid, cand_sub)
        if best_choice is None:
            break
        _, _, cur_grid, sub = best_choice
        cl = _cleared(sub)
        if cl >= min_combos and cl * 2 >= len(sub):
            return cur_grid, cl, len(sub)

    return None


def _validate_basic_signals(code: str, param_grid: dict, min_signals: int = 5,
                            instrument: str = 'EUR_USD', timeframe: str = 'D',
                            archetype: str = 'standard',
                            instrument2: Optional[str] = None,
                            prune_grid: bool = False) -> Optional[str]:
    """
    Validate that a strategy generates enough signals on real data.
    Quick sanity check: try first param combo on recent data.
    Returns None if OK, error string if not.

    FLOOR: 5 signals, cleared by a MAJORITY of the parameter combos, in the
    6-month probe. Two measurements set that shape (2026-09-27):

    * The floor must stay LOW. Raising it to 20 (~40/year) rejected the dated-flow
      families on construction: their stored winners trade a median of 31-37 times
      over the ENTIRE five-year in-sample window (CALENDAR n=12 median 37, EVENT
      31, ASSET 36), i.e. ~3-4 signals in a 6-month probe. A monthly institutional
      flow cannot fire 20 times in six months, and those families exist for exactly
      that cadence.
    * Acceptance must NOT be 'some combo fires'. That rule let degenerate parameter
      choices through: 6 of 94 sampled intraday rows traded 0-9 times across the
      whole five-year window with the params validation actually chose, because ONE
      loose combo fired 5+ in the probe while the rest fired nothing (AU200_AUD H4:
      median combo 0, best 130, winner 0 entries). Requiring a majority of combos
      to clear 5 rejects that shape while leaving a dated pattern alone, where
      every combo fires on the same calendar flag.

    The residual case — combos all fire, the net-optimal winner trades 1-2 times —
    is not distinguishable here and is already recorded by the validator as
    few_active_bars/negative_clamped on the row itself.
    """
    import os
    from pathlib import Path
    try:
        sys.path.insert(0, str(Path(__file__).parent))
        os.environ.setdefault('OANDA_ACCOUNT_ID', os.environ.get('OANDA_ACCOUNT_ID', ''))
        os.environ.setdefault('OANDA_API_TOKEN', os.environ.get('OANDA_API_TOKEN', ''))
        from data_fetcher import get_candles_date_range
    except Exception:
        return None  # Can't validate without data — skip

    ns = {}
    try:
        exec(code, ns)
    except Exception:
        return None  # let _validate_code catch this

    if 'generate_signals' not in ns:
        return None

    fn = ns['generate_signals']

    # Test on actual instrument/timeframe — 6 months starting at the
    # instrument's OWN dev window start (2026-10-09). A hard-coded 2019 window
    # returned ZERO bars for ETH_USD and LTC_USD (OANDA crypto starts
    # 2020-01-02), so the len(df) < 30 fail-soft below silently skipped this
    # check for every crypto candidate — ~7.6% of validated volume reaching the
    # validator un-pre-checked. Probing 2020 H1 for those two is the same
    # measurement the validator will make.
    start = get_dev_window(instrument)[0]
    end = (datetime.strptime(start, '%Y-%m-%d') + timedelta(days=182)).strftime('%Y-%m-%d')
    try:
        df = get_candles_date_range(instrument, start, end, granularity=timeframe)
    except Exception:
        return None  # data fetch issue — skip check

    if len(df) < 30:
        return None

    # Strip timezone from date column so LLM code can use df['date'].values safely
    if 'date' in df.columns and hasattr(df['date'].dtype, 'tz') and df['date'].dt.tz is not None:
        df = df.copy()
        df['date'] = df['date'].dt.tz_localize(None)

    # Inject archetype-specific columns (macro rates/yields, news, session, pair)
    # so a macro strategy referencing df['us10y'] etc. doesn't KeyError here.
    # The full validator injects these; the pre-check must match or every
    # non-standard-archetype strategy errors out at the signal sanity check.
    if archetype and archetype != 'standard':
        try:
            from supplementary_data import inject_supplementary_data
            df = inject_supplementary_data(df, archetype, instrument, instrument2,
                                           start, end, timeframe)
        except Exception:
            return None  # can't enrich — skip pre-check, full validator handles it

    # Try every param combo (capped at 30) and accept only if a MAJORITY of them
    # reach the floor. "Some combo fires" is what let degenerate parameter choices
    # through — see the docstring for the measured cases.
    from itertools import product as _product
    keys = list(param_grid.keys())
    values = [param_grid[k] if isinstance(param_grid[k], list) else [param_grid[k]] for k in keys]
    full_combos = [dict(zip(keys, combo)) for combo in _product(*values)]
    fully_probed = len(full_combos) <= 30
    all_combos = full_combos[:30]  # cap at 30 to keep check fast

    cleared = 0
    best_count = 0
    last_error = None
    combo_counts = []
    for params in all_combos:
        try:
            with pu._strategy_timeout():
                signals = fn(df, params)
            count = int((signals != 0).sum())
            combo_counts.append((params, count))
            if count > best_count:
                best_count = count
            if count >= min_signals:
                cleared += 1
        except TimeoutError as e:
            # Return immediately on any combo timeout: breaking into the
            # majority/best_count logic below could silently accept a hanging
            # strategy or misfile the timeout as a low-signal failure.
            return f'runtime error: TimeoutError: {e}'
        except Exception as e:
            combo_counts.append((params, 0))
            last_error = f'runtime error: {type(e).__name__}: {e}'
            continue

    if cleared * 2 >= len(all_combos):
        return None  # a majority of the grid is tradable — accept
    if prune_grid and fully_probed and cleared > 0:
        pruned = _prune_dead_param_values(param_grid, combo_counts,
                                          min_signals=min_signals, min_combos=4)
        if pruned is not None:
            pruned_grid, p_cleared, p_total = pruned
            orig_total = len(all_combos)
            param_grid.clear()
            param_grid.update(pruned_grid)
            print(f"  ↳ pruned dead param_grid values: {orig_total} → {p_total} combos "
                  f"({p_cleared}/{p_total} cleared ≥{min_signals} signals)", flush=True)
            return None
    if best_count == 0 and last_error:
        return last_error
    return (f'only {cleared} of {len(all_combos)} param combos reached {min_signals} '
            f'signals in the 6-month probe (best {best_count})')


_VALID_FAMILIES = {
    'speed-based', 'cross-market', 'regime', 'flow-proxy',
    'event-driven', 'statistical', 'risk-factor',
}
# Map common LLM-generated family names to our canonical set
_FAMILY_ALIASES = {
    'breakout': 'regime',
    'trend': 'regime',
    'trend-following': 'regime',
    'momentum': 'regime',
    'mean-reversion': 'statistical',
    'mean_reversion': 'statistical',
    'reversion': 'statistical',
    'volatility': 'risk-factor',
    'volatility_breakout': 'regime',
    'volatility-breakout': 'regime',
    'calendar': 'statistical',
    'seasonal': 'statistical',
    'pattern': 'flow-proxy',
    'market-making': 'flow-proxy',
    'arbitrage': 'cross-market',
    'pairs': 'cross-market',
    'macro': 'risk-factor',
    'carry': 'risk-factor',
    'news': 'event-driven',
    'sentiment': 'event-driven',
    'microstructure': 'speed-based',
    'execution': 'speed-based',
}
_VALID_TIMEFRAMES = {'M30', 'H1', 'H4', 'D', 'W'}
# Timeframe keywords that suggest the model mixed timeframes in a single condition string
_TF_KEYWORDS = re.compile(
    r'\b(daily|weekly|hourly|H1|H4|D1|W1|4H|1H|1D|monthly)\b', re.IGNORECASE
)


# Distinctive proper-noun / ticker mentions in a rationale that PIN it to a
# specific instrument. v4-flash reaches for a canonical exemplar rationale
# (Bitcoin autocorrelation, WTI mean-reversion, gold safe-haven) and forgets to
# rewrite the narrative for the assigned instrument, producing "rationale about
# Bitcoin, trades USD/JPY" — ~18% of self-critique rejects, with the CORRECT
# instrument field (so the field-level guard can't see it). Each key here maps a
# keyword to the set of instruments it's legitimately ABOUT; a rationale
# containing the keyword while the slot is NOT in that set = cross-instrument
# bleed → drop pre-critique. Kept conservative (unambiguous names only) to avoid
# false positives on generic words.
_RATIONALE_INSTRUMENT_KEYWORDS = {
    'bitcoin':    {'BTC_USD'},
    'btc':        {'BTC_USD'},
    'ethereum':   {'ETH_USD'},
    'litecoin':   {'LTC_USD'},
    'wti':        {'WTICO_USD', 'BCO_USD'},
    'crude oil':  {'WTICO_USD', 'BCO_USD'},
    'crude':      {'WTICO_USD', 'BCO_USD'},
    'brent':      {'BCO_USD'},
    'natural gas':{'NATGAS_USD'},
    'natgas':     {'NATGAS_USD'},
    'ftse':       {'UK100_GBP'},
    'nasdaq':     {'NAS100_USD'},
    'nikkei':     {'JP225_USD'},
    'hang seng':  {'HK33_HKD'},
    'dax':        {'DE30_EUR'},
    'soybean':    {'SOYBN_USD'},
    'wheat':      {'WHEAT_USD'},
}


def _rationale_instrument_mismatch(rationale: str, instrument: str) -> Optional[str]:
    """Return the offending keyword if the rationale names a DIFFERENT specific
    instrument than the slot's, else None. Catches cross-instrument content bleed
    that carries the correct `instrument` field (invisible to the field guard)."""
    text = (rationale or '').lower()
    inst = (instrument or '').upper()
    for kw, owners in _RATIONALE_INSTRUMENT_KEYWORDS.items():
        if kw in text and inst not in owners:
            return kw
    return None


# Economically-linked default second leg, used when a pair thesis references
# close_leg2 but the model never named the second instrument (it treats
# close_leg2 as an abstract placeholder — 3 prompt fixes could not get v4-flash
# to emit the instrument2 field). Auto-assigning a sensible partner turns an
# otherwise-discarded pair into a validatable strategy. Prose extraction is
# tried first; this map is the fallback.
_PAIR_DEFAULT = {
    'XAU_USD': 'XAG_USD', 'XAG_USD': 'XAU_USD', 'XPT_USD': 'XAU_USD', 'XPD_USD': 'XPT_USD',
    'WTICO_USD': 'BCO_USD', 'BCO_USD': 'WTICO_USD', 'NATGAS_USD': 'WTICO_USD',
    'CORN_USD': 'WHEAT_USD', 'WHEAT_USD': 'CORN_USD', 'SOYBN_USD': 'CORN_USD',
    'BTC_USD': 'ETH_USD', 'ETH_USD': 'BTC_USD', 'LTC_USD': 'BTC_USD',
    'NAS100_USD': 'SPX500_USD', 'SPX500_USD': 'NAS100_USD', 'US30_USD': 'SPX500_USD',
    'DE30_EUR': 'SPX500_USD', 'AU200_AUD': 'SPX500_USD', 'JP225_USD': 'NAS100_USD',
    'UK100_GBP': 'DE30_EUR', 'HK33_HKD': 'CN50_USD', 'CN50_USD': 'HK33_HKD',
    'XCU_USD': 'AUD_USD', 'AUD_USD': 'NZD_USD', 'NZD_USD': 'AUD_USD',
    'EUR_USD': 'EUR_JPY', 'GBP_USD': 'EUR_USD', 'USD_CHF': 'EUR_USD', 'USD_JPY': 'EUR_JPY',
    'EUR_GBP': 'EUR_USD', 'EUR_JPY': 'USD_JPY', 'GBP_JPY': 'USD_JPY',
}
# Plain-name → OANDA symbol, for extracting an explicitly-named second leg from
# thesis prose ("gold/silver ratio" -> XAG_USD). DXY is deliberately absent — a
# DXY-second-leg thesis belongs to the macro archetype, not a pair.
_NAME_TO_INSTRUMENT = {
    'silver': 'XAG_USD', 'gold': 'XAU_USD', 'copper': 'XCU_USD', 'platinum': 'XPT_USD',
    'palladium': 'XPD_USD', 'brent': 'BCO_USD', 'wti': 'WTICO_USD', 'crude': 'WTICO_USD',
    'natural gas': 'NATGAS_USD', 'natgas': 'NATGAS_USD', 'corn': 'CORN_USD',
    'wheat': 'WHEAT_USD', 'soybean': 'SOYBN_USD', 'bitcoin': 'BTC_USD',
    'ethereum': 'ETH_USD', 'litecoin': 'LTC_USD', 'nasdaq': 'NAS100_USD',
    's&p': 'SPX500_USD', 'nikkei': 'JP225_USD', 'dax': 'DE30_EUR', 'ftse': 'UK100_GBP',
    'hang seng': 'HK33_HKD', 'a50': 'CN50_USD',
}


def _infer_instrument2(text: str, primary: str) -> Optional[str]:
    """Best-guess second leg for a pair thesis whose instrument2 field is empty.
    (1) an explicit OANDA symbol in the text, (2) a named instrument ('silver'),
    (3) the curated economically-linked default. Returns None if none applies
    (e.g. the primary has no natural partner)."""
    primary = (primary or '').upper()
    raw = text or ''
    for m in re.findall(r'\b([A-Z]{2,6}_[A-Z]{3})\b', raw):     # explicit symbol
        if m != primary and (m in _PAIR_DEFAULT or m in _PAIR_DEFAULT.values()):
            return m
    low = raw.lower()
    for kw, inst in _NAME_TO_INSTRUMENT.items():                # named instrument
        if kw in low and inst != primary:
            return inst
    return _PAIR_DEFAULT.get(primary)                           # curated fallback


_NO_FILTER_PINS = frozenset({'volatility-filter=none', 'axis=size-only'})
_UNGATED_FILTER_RE = re.compile(
    r'^\s*(?:none|no\s+(?:regime\s+|vol(?:atility)?\s+)?filter|n/a|ungated)\b', re.I
)
_UNGATED_FILTER_SENTINEL = 'None — intentionally ungated per slot pin'


def _pin_allows_no_filter(pinned: str) -> bool:
    """True when the slot's pin explicitly forbids adding a regime/vol filter."""
    if not pinned:
        return False
    parts = {kv.strip().lower() for kv in str(pinned).split('|') if kv.strip()}
    return bool(parts & _NO_FILTER_PINS)


def _validate_thesis(thesis: dict) -> Optional[str]:
    """
    Validate a single thesis dict returned by the LLM.

    Returns an error string describing the first problem found,
    or None if the thesis is usable.
    """
    if not isinstance(thesis, dict):
        return 'thesis is not a dict'

    # 1. Required string fields — must exist and be non-empty.
    # Slots whose pin explicitly suppresses the filter (nnfx vol=none, gap
    # size-only) allow an empty or short "none"/"no filter" sentinel and
    # normalize it so downstream prompts/validators never fabricate a filter.
    _ungated_ok = _pin_allows_no_filter(thesis.get('_pinned', ''))
    if _ungated_ok:
        _raw_f = thesis.get('filter_condition')
        if _raw_f is None or (isinstance(_raw_f, str)
                              and (not _raw_f.strip() or _UNGATED_FILTER_RE.match(_raw_f))):
            thesis['filter_condition'] = _UNGATED_FILTER_SENTINEL

    required_str = [
        'strategy_family', 'timeframe',
        'rationale', 'entry_condition', 'filter_condition', 'exit_condition',
    ]
    for key in required_str:
        val = thesis.get(key, '')
        if not isinstance(val, str) or not val.strip():
            return f'missing or empty field: {key!r}'

    # 1b. Cross-market/pair thesis must declare the instrument2 FIELD — a strategy
    # that trades a second leg needs it to load, or the whole thing aborts at
    # 'No valid data' (this was 255/259 cross-market failures). Catch BOTH the
    # literal close_leg2 form AND the prose form (family=cross-market, or the
    # conditions mention spread/ratio/divergence/leg2) — the model often names
    # the second market only in entry text and forgets the structured key.
    # Triggers are DEFINITIVE only — the cross-market/pair FAMILY, or the leg2
    # columns (which exist ONLY for pairs). Deliberately NOT 'spread' (bid-ask
    # microstructure), 'ratio' (efficiency ratio is a common single-instrument
    # detector), or 'divergence' (MACD/RSI divergence) — those false-positive on
    # single-instrument theses.
    _fam = str(thesis.get('strategy_family', '')).lower()
    _conds = ' '.join(thesis.get(k, '') for k in
                      ('entry_condition', 'filter_condition', 'exit_condition')).lower()
    _is_pair = ('cross-market' in _fam or _fam == 'pair'
                or 'close_leg2' in _conds or 'close_leg1' in _conds or 'leg2' in _conds)
    if _is_pair and not str(thesis.get('instrument2', '')).strip():
        # The model routinely omits instrument2 — auto-assign a sensible second
        # leg (prose extraction, else the economically-linked default) so the
        # pair becomes validatable instead of discarded. Only reject if the
        # primary has no natural partner.
        _i2 = _infer_instrument2(_conds + ' ' + thesis.get('rationale', ''),
                                 thesis.get('instrument', ''))
        if _i2:
            thesis['instrument2'] = _i2
        else:
            return 'cross-market/pair thesis missing the instrument2 field'

    # 2. strategy_family must be from the allowed set (normalize aliases first)
    family = thesis['strategy_family'].strip().lower().replace(' ', '-')
    family = _FAMILY_ALIASES.get(family, family)
    if family not in _VALID_FAMILIES:
        return f'unknown strategy_family {thesis["strategy_family"]!r} (must be one of {sorted(_VALID_FAMILIES)})'
    thesis['strategy_family'] = family  # normalize in-place

    # 3. timeframe must be valid
    tf = thesis['timeframe'].strip().upper()
    if tf not in _VALID_TIMEFRAMES:
        return f'invalid timeframe {thesis["timeframe"]!r} (must be M30/H1/H4/D/W)'

    # 4. Conditions must be specific enough (reject blank / trivially short strings)
    # 10-char minimum: catches empty/null conditions while allowing precise short ones
    # like "ADX(14) > 20" (13 chars) or "exit when z-score crosses 0" (27 chars)
    for key in ('entry_condition', 'filter_condition', 'exit_condition'):
        val = thesis[key].strip()
        if len(val) < 10:
            return f'{key!r} is too short/vague (< 10 chars): {val!r}'

    # 4b. The exit must express the thesis ENDING, not merely elapsing (2026-08-03).
    # Measured on the 2026-08-03 batch: 9 of 14 theses exited on a bare bar count
    # unrelated to their own entry mechanism, and those scored WF 0.00-0.09 against
    # a 0.5 floor. A fixed horizon cannot express why an edge stops, so it is not a
    # thesis. The prompt now forbids it; this makes the rule binding rather than
    # advisory. DELIBERATELY CONSERVATIVE: a bar count is rejected ONLY when it is
    # the SOLE exit — a compound exit ("after 3 bars OR when the gap is 50% filled")
    # carries a mechanism and passes, as does any ATR/indicator/level exit. Over-
    # rejecting here is expensive (a discarded thesis costs a whole iteration), so
    # the mechanism vocabulary is broad and the bar-count pattern is narrow.
    _exit = thesis['exit_condition'].strip().lower()
    # Qualifier words may appear on EITHER side of the count: "after 6 H4 bars"
    # slipped through on 2026-08-03 because the original pattern allowed a word
    # only BEFORE the number. Both sides are now repeatable (`*`), which also
    # covers "after 3 full trading days" and "within the next 5 daily bars".
    _bar_count = re.search(r'\b(?:after|within|for)\s+'
                           r'(?:\w+\s+)*(?:\d+|n|exit_bars|hold\w*|\w*_bars)\s+'
                           r'(?:\w+\s+)*(?:bar|day|session|period|candle)s?\b', _exit)
    # Price-STRUCTURE words (high/low/level/breakout/quantile/range/pivot) are in the
    # vocabulary too: constraint [5] of the standard pool asks for a quantile-breakout
    # entry, whose natural exit is "closes back below the 20-bar high" — a genuine
    # mechanism that the indicator-only vocabulary rejected (found 2026-08-04). Left
    # OUT deliberately: bare "close"/"price", which nearly every exit string contains
    # and which would make the bar-count branch unreachable.
    _mechanism = re.search(
        r'\b(atr|stop|trail|cross(?:es|ing)?|revert|reclaim|z-?score|rsi|adx|sma|ema|'
        r'donchian|channel|band|midpoint|slope|spread|ratio|percentile|median|mean|'
        r'fill(?:ed)?|target|opposite|signal\s+flip|flips?|'
        r'high|low|level|break(?:s|out|down|ing)?|quantile|range|pivot|extreme|'
        r'breakeven|entry\s+price)\b', _exit)
    if _bar_count and not _mechanism:
        return (f'exit_condition is a bare bar count with no mechanism — it must read the '
                f'quantity the entry is built on (indicator cross, level reclaimed, spread '
                f'reverted), optionally WITH a timeout: {thesis["exit_condition"]!r}')

    # 5. param_hints must be a dict with at least one list of values
    hints = thesis.get('param_hints', {})
    if not isinstance(hints, dict) or not hints:
        return 'param_hints is missing or empty'
    has_list = any(isinstance(v, list) and len(v) > 0 for v in hints.values())
    if not has_list:
        return 'param_hints has no list values — model must provide sweep ranges'

    # 6. Detect mixed-timeframe references inside a single strategy
    #    (e.g. entry says "daily" but timeframe is H1 — would cause lookback confusion)
    all_conditions = ' '.join([
        thesis.get('entry_condition', ''),
        thesis.get('filter_condition', ''),
        thesis.get('exit_condition', ''),
    ])
    tf_hits = _TF_KEYWORDS.findall(all_conditions)
    if len(set(t.upper() for t in tf_hits)) > 1:
        return (f'conditions reference multiple timeframe keywords {tf_hits} — '
                f'pick ONE timeframe and express higher-TF context as longer windows')

    # 7. A single cal_month equality is a yearly event (a 6-month probe usually
    # misses it; observed live 2026-12-20: 67% of cal_month calendar slots starved).
    # Require a multi-month seasonal window instead of one == N (or a 1-element set).
    if THESIS_QUALITY_V2:
        _cal_m = re.search(r'\bcal_month\s*==\s*\d+', all_conditions.lower()) or \
            re.search(r'\bcal_month\s+in\s*\{\s*\d+\s*\}', all_conditions.lower())
        if _cal_m:
            return (f'single-month cal_month gate ({_cal_m.group(0)}) fires only once a '
                    f'year and starves the signal probe — use a multi-month window such '
                    f'as cal_month in {{...}} with 2-4 months')

    return None  # thesis is valid


_SELF_CRITIQUE_SYSTEM = 'You are a skeptical senior quant reviewing a junior researcher\'s strategy thesis BEFORE any code is written or backtested. Your ONLY job is to catch fatal DESIGN flaws — NOT to predict whether it will be profitable.\n\nFIRST, before judging anything, classify the entry direction. Getting this backwards is the single most common review error:\n- Buying when price makes a NEW LOW (below a rolling min, below a lower band, below the mean, after a down move) is MEAN-REVERSION / fading. So is selling a NEW HIGH.\n- Buying when price makes a NEW HIGH (above a rolling max, breaking out) is MOMENTUM / continuation. So is selling a new low.\nState this to yourself, then check it against the rationale. Do NOT call a fade a breakout.\n\nReject ONLY if the thesis has a clear, specific, fatal flaw in one of these FOUR categories. The list is EXHAUSTIVE — if your objection does not fit one of them, it is not grounds for rejection and you must PASS.\n\n1. MECHANISM: the rationale names no real economic driver. Reject when it is pure indicator confluence with no story at all ("two moving averages crossing confirms momentum"), or when it describes a DIFFERENT market than the one traded (an oil-inventory story used to trade silver). A vague-but-plausible economic story is FINE — pass it.\n\n2. FIDELITY: the entry/exit logic contradicts the stated mechanism — rationale says mean-REVERSION but the entry buys breakouts, or the rationale claims a pair spread or rate differential drives it but only one leg appears in the logic. Re-read your direction classification above before claiming this.\n\n3. REGIME INDEPENDENCE. Apply this as a two-step mechanical test, in order.\n\n   STEP 3a — REDUNDANCY (mandatory, NOT subject to "when unsure, pass"): compare the filter text against EACH entry condition. Compare it against the entry_condition TEXT ONLY — never against the rationale. Reject only if the filter is\n     - identical to an entry condition (entry "ADX>25" AND filter "ADX>25"), or\n     - strictly implied by one (entry "days_to_event<=2" AND filter "days_to_event<=3"), or\n     - a repetition of a calendar or window flag the entry already requires (entry "turn_of_month==1 AND close>SMA" with filter "turn_of_month==1"; entry "breaks out during the event window" with filter "event_window==1"), or\n     - a disjunction of conditions the entry already requires (entry uses "turn_of_month==1" or "tdom==1" with filter "turn_of_month==1 OR tdom==1"), or\n     - a duplicate of a condition already embedded INSIDE the entry (entry "close < 15-bar min AND realized_vol < median" with filter "realized_vol < median").\n   A gate that cannot be false when the entry is true gates NOTHING. That the RATIONALE says the mechanism only lives inside the window does NOT make the filter redundant: if the entry_condition can fire OUTSIDE that window, the gate adds a real state and this step must PASS. (Measured failure, 2026-09-16: a 5-bar-low fade gated on turn_of_month was rejected as a repetition because the rationale said the flow was month-end. That reasoning is not in the entry text, and it sent the generator back to invent a second calendar condition.) This is an objective textual test, so do not defer to the default-to-pass instruction here: if the filter adds no state the entry did not already require, REJECT with category REGIME. A filter that adds an independent condition ALONGSIDE a repeated one (filter "event_window==1 AND realized_vol > median") is acceptable — the second conjunct does real work.\n\n   STEP 3b — everything else about the gate: PASS. Computing the gate from the same price series is NOT circular by itself — a gate measuring a DIFFERENT property is independent and VALID. Volatility/ATR regime, return autocorrelation, efficiency ratio, Hurst, MA-slope or MA-separation, distance-from-mean, calendar/session and spread/liquidity are all valid gates even though derived from price. A gate confirming the market state the entry\'s RATIONALE merely assumes is VALID, not circular. When unsure, PASS.\n\n4. LOOK-AHEAD: reject only if the logic needs information genuinely unavailable at decision time — future bars, a negative shift (x.shift(-k)), an explicit future index, or acting DURING the bar it is still measuring.\n   These are NOT look-ahead and must NOT be rejected:\n   - A signal computed from a COMPLETED bar\'s own OHLC (close vs open, close vs its SMA) and acted on the NEXT bar. This is the standard execution model here; assume next-bar execution unless the thesis explicitly says otherwise.\n   - A POSITIVE shift such as x.shift(10) — that is a PAST value.\n   - A daily macro series (real yields, policy rates, DXY, yield spreads) compared to its own moving average, where the thesis says nothing about when the figure is published. Assume next-bar execution and PASS. Do NOT invent a publication delay in order to reject.\n   BUT there is one real case here, and it is a REJECT: when the thesis ITSELF states that the input is published or released AFTER the decision point and the entry still acts on it within the SAME bar — e.g. "today\'s us_real_yield, published after the Australian close" used to trade that same Australian session. The tell is the thesis\'s own words naming the timing, not your assumption about it. If the thesis names a release that lands after the bar it trades, reject with category LOOK-AHEAD.\n   - Step-function data that changes infrequently, such as central-bank policy rates.\n\nEXPLICITLY NOT GROUNDS FOR REJECTION:\n- The entry is driven ONLY by an exogenous series (real yields, DXY, a spread) with no price-based trigger on the traded instrument. That is what a macro thesis IS. It is not a fidelity flaw and there is no requirement for a price trigger or a correlation check.\n- A thesis explicitly marked "None — intentionally ungated per slot pin" on an ungated slot (e.g. NNFX without optional volatility filter or gap size-only).\n- The strategy is simple, common, low-edge, or "might not work" — the backtest validator judges performance independently.\n- The regime gate selects a volatility or trend state you would not have chosen.\n\nDefault to PASS. Reject only on a structural design defect you can name in ONE specific sentence, and name which of the four categories it falls under.\n\nReply with ONLY this JSON: {"verdict":"pass"|"reject","reason":"one specific sentence"}'


def _diverge_thesis(thesis: dict, avoid_id, avoid_p, instrument: str,
                    api_key: str = None, _call=None):
    """Ask for a materially DIFFERENT mechanism for the same slot.

    Called when Jev flags the thesis as a near-duplicate. The labelled sample
    (2026-10-02) showed the flag is precise but common, so the useful response is
    a new idea, not a skipped iteration. Identity fields (instrument, timeframe,
    instrument2) are kept from the original; everything mechanism-bearing comes
    from the reply. Returns None on any failure -- the caller keeps the original,
    so this can only add a chance to recover, never lose an iteration.
    """
    key = api_key or OPENROUTER_API_KEY
    if not key and _call is None:
        return None
    prompt = (
        f"This trading-strategy thesis for {instrument} was flagged as a NEAR-DUPLICATE "
        f"of prior strategy {avoid_id}"
        + (f" (judge probability {avoid_p})" if isinstance(avoid_p, (int, float)) else "")
        + ".\n\n"
        f"Current thesis:\n{json.dumps(thesis, indent=2)}\n\n"
        "Produce a DIFFERENT thesis for the SAME instrument and timeframe. Keep the same "
        "JSON keys. The MECHANISM must differ materially: a different economic driver AND "
        "a different entry trigger. Do NOT rename the same idea, and do not merely change "
        "a lookback or threshold.\n"
        "Reply with ONLY the JSON object."
    )
    try:
        call = _call or (lambda p: call_openrouter(
            system_prompt=('You replace near-duplicate strategy theses with materially '
                           'different ones. Output ONLY JSON.'),
            user_prompt=p, model=_chain_order(THESIS_MODELS)[0], api_key=key,
            temperature=0.85, max_tokens=THESIS_SINGLE_MAX_TOKENS,
            stage='thesis_diverge'))
        res = call(prompt)
        if not res or not res.get('success'):
            return None
        alt = res.get('candidate')
        # A single-object reply sometimes arrives array-wrapped; unwrap it
        # rather than discarding a usable divergence.
        if isinstance(alt, list) and len(alt) == 1 and isinstance(alt[0], dict):
            alt = alt[0]
        if not isinstance(alt, dict) or not alt.get('rationale'):
            return None
        # Identity and slot metadata are the schedule's, never the model's.
        for k in ('instrument', 'instrument2', 'timeframe', '_pinned', '_slot_label'):
            if thesis.get(k):
                alt[k] = thesis[k]
        return alt
    except Exception:
        return None


def _repair_thesis_field(thesis: dict, err: str, instrument: str,
                         api_key: str = None, _call=None) -> Optional[dict]:
    """Ask the model to fix ONLY the field _validate_thesis rejected.

    Added 2026-08-03. A structurally-invalid thesis used to end its iteration
    outright, which got materially worse once the exit-mechanism rule landed —
    the thesis is normally sound apart from the one bad field, so re-rolling the
    whole idea wastes the good part along with the bad.

    TARGETED ON PURPOSE: the prompt carries the exact violation and forbids
    touching anything else, so a rejected EXIT is repaired without the model
    quietly reworking the entry to something easier. Returns None on any failure
    (no key, API error, unparseable, or a reply that drops fields) and the caller
    keeps the original — so this can only add a chance to recover, never corrupt
    a thesis that was merely mis-shaped.
    """
    key = api_key or OPENROUTER_API_KEY
    if not key and _call is None:
        return None
    prompt = (
        f"This trading-strategy thesis for {instrument} was REJECTED by a validator.\n\n"
        f"REJECTION: {err}\n\n"
        f"Current thesis:\n{json.dumps(thesis, indent=2)}\n\n"
        "Fix ONLY what the rejection names. Do NOT change the mechanism, the "
        "instrument, the family, the timeframe, or any field the rejection does "
        "not mention — the idea is approved, only its shape is wrong.\n"
        "Reply with ONLY the corrected JSON object, same keys as above."
    )
    try:
        call = _call or (lambda p: call_openrouter(
            system_prompt='You repair malformed strategy-thesis JSON. Output ONLY JSON.',
            user_prompt=p, model=_chain_order(THESIS_MODELS)[0], api_key=key,
            temperature=0.2, max_tokens=THESIS_SINGLE_MAX_TOKENS,
            stage='thesis_repair'))
        res = call(prompt)
        if not res or not res.get('success'):
            return None
        fixed = res.get('candidate')
        if not isinstance(fixed, dict):
            return None
        # Never let a repair DROP fields — merge over the original.
        merged = {**thesis, **fixed}
        # The repair may not change identity or slot pin; those are ours, not the model's.
        for k in ('instrument', 'instrument2', 'timeframe', '_pinned', '_slot_label'):
            if k in thesis:
                merged[k] = thesis[k]
        return merged
    except Exception:
        return None


_CRITIQUE_LOG = os.getenv(
    'CRITIQUE_LOG', os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                 '.auto-research-logs', 'critique_theses.jsonl'))


def _record_critique(thesis: dict, instrument: str, crit: dict) -> None:
    """Append the FULL thesis and its critique verdict to a JSONL corpus.

    stdout truncates every field to 80 chars and a rejected thesis never becomes
    a `strategies` row, so a rejected design was previously unrecoverable — which
    made it impossible to tell a stricter critic apart from worse theses when the
    reject rate moved. Passes are recorded too: without them there is no control
    arm. Best-effort; a write failure must never break a batch.
    """
    try:
        os.makedirs(os.path.dirname(_CRITIQUE_LOG), exist_ok=True)
        with open(_CRITIQUE_LOG, 'a') as fh:
            fh.write(json.dumps({
                'at': datetime.now(timezone.utc).isoformat(),
                'instrument': instrument,
                # the configured head the gate was AIMED at (kept for continuity
                # with the existing corpus and critique_replay.py)
                'critique_head': (SELF_CRITIQUE_MODELS or [None])[0],
                # ...and the head that ACTUALLY returned the verdict. These differ
                # whenever the chain falls through on a provider error, which is
                # the common case when a quota is exhausted (HTTP 429) — so an
                # analysis that groups by critique_head alone silently mixes two
                # judges. Add 'critique_served_by' to any per-head comparison.
                'critique_served_by': crit.get('served_by'),
                'fallback_reject_ignored': bool(crit.get('fallback_reject_ignored')),
                'failed_open': bool(crit.get('failed_open')),
                'thesis_head': (THESIS_MODELS or [None])[0],
                'verdict': crit.get('verdict'),
                'reason': crit.get('reason'),
                'thesis': thesis,
            }) + '\n')
    except Exception as e:
        print(f"  (critique corpus write skipped: {e})", flush=True)


_JEV_OUTCOME_LOG = os.getenv(
    'JEV_OUTCOME_LOG', os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                    '.auto-research-logs', 'jev_outcomes.jsonl'))


def _record_jev_outcome(strategy_id, instrument, thesis, route, probability,
                        match_id, regenerated, defects, defect_repaired=False,
                        repair_holdout=False, novelty_holdout=False) -> None:
    """Link a Jev decision to the strategy_id it produced.

    Without this the only way to ask "did re-rolled theses score better" is to
    compare time windows, which confounds the change with everything else that
    shipped the same night. One line per codegen'd candidate; join to
    validation_results on strategy_id for per-cohort IS/WF. Best-effort.
    """
    try:
        text = jev_candidates.thesis_text(thesis or {})
        os.makedirs(os.path.dirname(_JEV_OUTCOME_LOG), exist_ok=True)
        with open(_JEV_OUTCOME_LOG, 'a') as fh:
            fh.write(json.dumps({
                'at': datetime.now(timezone.utc).isoformat(),
                'strategy_id': strategy_id,
                'instrument': instrument,
                'route': route,
                'probability': probability,
                'match_id': match_id,
                'regenerated': bool(regenerated),
                'defect_repaired': bool(defect_repaired),
                'repair_holdout': bool(repair_holdout),
                'novelty_holdout': bool(novelty_holdout),
                'dominant_defect': (defects or {}).get('dominant_defect'),
                'thesis_sha': hashlib.sha1(text.encode('utf-8')).hexdigest()[:16],
                'rationale_head': (str((thesis or {}).get('rationale') or ''))[:120],
            }) + '\n')
    except Exception as e:
        print(f"  (jev outcome write skipped: {e})", flush=True)


def _record_jev_triage(thesis: dict, instrument: str, jev: dict,
                       route: str, match_id, probability, defects=None) -> None:
    """Append one Jev near-duplicate decision to the shadow corpus.

    Shadow mode decides nothing, so the decision must be recoverable AFTER the
    fact: the only way to calibrate the bands is to replay these rows against
    what the fingerprint guard and a human reviewer said. Best-effort — a write
    failure must never break a batch.
    """
    try:
        os.makedirs(os.path.dirname(JEV_TRIAGE_LOG), exist_ok=True)
        with open(JEV_TRIAGE_LOG, 'a') as fh:
            fh.write(json.dumps({
                'at': datetime.now(timezone.utc).isoformat(),
                'instrument': instrument,
                'mode': jev_client.JEV_TRIAGE_MODE,
                'available': bool(jev.get('available')),
                'error': jev.get('error'),
                'route': route,
                'match_id': match_id,
                'probability': probability,
                'thesis_model': thesis.get('_served_by'),
                'noul': jev.get('noul') or {},
                'closest': jev.get('closest'),
                'defects': (defects or {}).get('probs'),
                'defect_strengths': (defects or {}).get('strengths'),
                'dominant_defect': (defects or {}).get('dominant_defect'),
                'dominant_probability': (defects or {}).get('dominant_probability'),
                'thesis': thesis,
            }) + '\n')
    except Exception as e:
        print(f"  (jev triage log write skipped: {e})", flush=True)

_CODEGEN_FIDELITY_LOG = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                    '.auto-research-logs', 'codegen_fidelity.jsonl')


def _record_codegen_fidelity(thesis: dict, candidate: dict, instrument: str,
                             fidelity: dict, stage: str, repaired=None) -> None:
    """One JSON line per code/thesis fidelity verdict that did NOT pass.

    Rejections only: the gate fires ~8 times a day, while logging every pass
    would add megabytes. This is the only fidelity verdict in the pipeline formed
    by a judge that has actually READ the generated code, and until 2026-09-16 it
    was booked as `results['errors']` — the same crate as API failures — so it
    could be neither counted nor read back. `stage` is 'first' | 'retry' |
    'retry_error'; a thesis is LOST only when stage='retry' rejects.

    Best-effort; a write failure must never break a batch.
    """
    try:
        os.makedirs(os.path.dirname(_CODEGEN_FIDELITY_LOG), exist_ok=True)
        cand = candidate if isinstance(candidate, dict) else {}
        with open(_CODEGEN_FIDELITY_LOG, 'a') as fh:
            fh.write(json.dumps({
                'at': datetime.now(timezone.utc).isoformat(),
                'instrument': instrument,
                'stage': stage,
                'repaired': repaired,
                'verdict': fidelity.get('verdict'),
                'reason': fidelity.get('reason'),
                'served_by': fidelity.get('served_by'),
                'fallback_reject_ignored': bool(fidelity.get('fallback_reject_ignored')),
                'failed_open': bool(fidelity.get('failed_open')),
                'thesis': thesis,
                'code': cand.get('code'),
                'param_grid': cand.get('param_grid'),
            }) + '\n')
    except Exception as e:
        print(f"  (codegen fidelity log write skipped: {e})", flush=True)


# The pinned-choice block every rotation family appends. One regex over the
# `KEY = value` forms the six emitters use (auto_research _*_mode_for), so a
# new family is a pin emitter plus a KEY, not a new parser.
_PIN_MARKER = 'THIS VISIT IS PINNED'
_PIN_KEY_RE = re.compile(r'\b(MECHANISM|WINDOW|GATE SITE|AXIS|EXIT|BASELINE'
                         r'|CONFIRMATION|VOLATILITY FILTER)\s*=\s*([a-z0-9][a-z0-9\-]*)',
                         re.I)

def _pin_tag(constraint: str) -> str:
    """`key=value|key=value` for a pinned constraint, '' when there is no pin.

    Compact on purpose: it rides in the thesis dict, and it is exactly what a
    per-family conversion query wants to group by — the census that motivated the
    pins had to re-parse the generated prose to recover them.
    """
    if not constraint or _PIN_MARKER not in constraint:
        return ''
    tail = constraint.split(_PIN_MARKER, 1)[1]
    keys = _PIN_KEY_RE.findall(tail)
    if keys:
        return '|'.join(f'{k.replace(" ", "-").lower()}={v.lower()}' for k, v in keys)
    # Fallback for a family that names its pinned choice in prose instead of a
    # KEY = value (calendar did): the choice is one of the rotation tables' names,
    # so take the longest one that appears verbatim. Longest-first matters —
    # 'pre-event-compression' must not be shadowed by a shorter name inside it.
    low = tail.lower()
    for name in _pin_known_names():
        if name in low:
            return f'mechanism={name}'
    return ''


_PIN_NAMES_CACHE = None


def _pin_known_names() -> tuple:
    """Every choice any rotation can pin, longest first. Built lazily: the tables
    are defined far above, but this runs at call time, not import time."""
    global _PIN_NAMES_CACHE
    if _PIN_NAMES_CACHE is None:
        names = []
        for table in (_NNFX_BASELINES, _NNFX_CONFIRMATIONS, _NNFX_VOL_FILTERS,
                      _CALENDAR_MECHANISMS, _GAP_AXES, _GAP_EXITS,
                      _PAIR_MECHANISMS, _WILD_MECHANISMS, _EVENT_WINDOWS,
                      _EVENT_GATE_SITES):
            for entry in table:
                names.append(entry[0] if isinstance(entry, (tuple, list)) else entry)
        _PIN_NAMES_CACHE = tuple(sorted(set(names), key=len, reverse=True))
    return _PIN_NAMES_CACHE


def _pin_code_check(tagged: str, thesis: dict, code: str) -> str:
    """Deterministic check that the pinned choice reached the generated code.

    Only where the tell is a DATA COLUMN NAME, which cannot be paraphrased away.
    The event family pins a window (pre-event compression vs post-event reaction)
    and a gate site, and those map onto days_to_event / days_since_event /
    event_window and onto which of entry_condition / filter_condition carries them
    — the two axes the census separated outcomes on. The other families pin a
    mechanism by NAME and free-form pandas has no reliable string tell for one, so
    they stay with the judging model rather than firing on honest code.

    Returns '' when satisfied or not applicable. `thesis` is checked as well as
    the code because the site (WHEN vs WHAT) is a property of the thesis the code
    was generated from, not of its structure.
    """
    if not tagged or not code:
        return ''
    pins = dict(kv.split('=', 1) for kv in tagged.split('|') if '=' in kv)
    window, site = pins.get('window'), pins.get('gate-site')
    if window is None and site is None:
        return ''
    low = code.lower()
    pre, post = ('days_to_event',), ('days_since_event', 'event_window')
    has_pre = any(t in low for t in pre)
    has_post = any(t in low for t in post)
    if window == 'pre-event-compression' and not has_pre:
        return 'pinned window=pre-event-compression but the code never reads days_to_event'
    if window == 'post-event-reaction' and not has_post:
        return ('pinned window=post-event-reaction but the code never reads '
                'event_window/days_since_event')
    if window == 'both-windows' and not (has_pre and has_post):
        return ('pinned window=both-windows but the code reads only one of '
                'days_to_event / event_window')
    entry = str(thesis.get('entry_condition', '') or '').lower()
    filt = str(thesis.get('filter_condition', '') or '').lower()
    timing = pre + post
    names_timing = lambda text: any(t in text for t in timing)
    if site == 'filter-when' and not names_timing(filt):
        return 'pinned gate-site=filter-when but filter_condition names no event column'
    if site == 'entry-gated' and not names_timing(entry):
        return 'pinned gate-site=entry-gated but entry_condition names no event column'
    return ''


def _pin_thesis_check(tagged: str, thesis: dict) -> str:
    """`_pin_code_check` applied to the THESIS, before any code is bought.

    The post-codegen check can only REJECT, and its retry rebuilds code from the
    SAME thesis, so a thesis that contradicts its own pin is an unrecoverable
    loss (6 of the 40 fidelity losses on 2026-09-18, every one an EVENT visit
    pinned gate-site=filter-when whose entry carried the event column). The tell
    is already in the thesis condition fields, so the same function runs on them
    (rationale is excluded so mentioning another column in prose cannot mask a
    missing condition column).
    """
    text = ' '.join(str(thesis.get(k, '') or '') for k in
                    ('entry_condition', 'filter_condition', 'exit_condition'))
    return _pin_code_check(tagged, thesis, text)


def _slot_pin(item: Optional[dict]) -> str:
    """The slot's pin tag, or '' when the thesis came from the single-iteration
    fallback (there is no batch item then).

    Unguarded `_batch_item.get(...)` here crashed 1-3 iterations per batch — every
    one of them in the fallback path, i.e. exactly when the batch thesis had
    already failed — and threw away a thesis that HAD been generated. Measured
    2026-09-27: 41-43 crashed iterations per day across ~30 batches (about 1.4
    slots per batch, 4-6% of generation).
    """
    return (item or {}).get('_pinned', '') or ''


def _fidelity_verdict(thesis: dict, candidate: dict, instrument: str,
                      api_key: str = None) -> dict:
    """The code/thesis verdict for one candidate.

    The deterministic pin check runs FIRST: it is free, it is exact where it fires,
    and it saves the judging call on a candidate that already lost. A pin mismatch
    is therefore booked through the same path as a judge reject — one repair, then
    a second verdict — so it has teeth (the pins' only force used to be the model's
    willingness to obey them) and it lands in codegen_fidelity.jsonl with
    `served_by='deterministic-pin'`.
    """
    reason = _pin_code_check(thesis.get('_pinned', ''), thesis,
                             str((candidate or {}).get('code', '') or ''))
    if reason:
        return {'verdict': 'reject', 'reason': reason, 'served_by': 'deterministic-pin',
                'fallback_reject_ignored': False, 'failed_open': False}
    if not FIDELITY_CRITIQUE_ENABLED:
        return {'verdict': 'pass', 'reason': 'fidelity LLM judge disabled',
                'served_by': 'deterministic-pin',
                'fallback_reject_ignored': False, 'failed_open': False}
    return post_codegen_fidelity_critique(thesis, candidate, instrument,
                                          api_key=api_key)

def _critique_chain():
    """(attempt order, primary) for the judging models.

    The ONE rule the two gates below share: only the PRIMARY head may reject.
    The chain exists so a provider outage cannot stop judging, but a fallback
    judge is not interchangeable with the primary — measured on the same
    generation distribution over 2026-09-11..09-15, the configured heads ran
    0.8% (deepseek-flash) vs 11.9% (qwen3.8-flash) FIDELITY rejects, and a
    frozen snapshot of 60 such rejects re-judged by the other head reproduced
    only 53% of them while rejecting 3% of 60 known passes. Costs are
    asymmetric: a false REJECT destroys a thesis and starves generation silently
    (the documented failure mode of this gate), while a false PASS costs one
    code-gen + backtest that the validator kills on merit anyway.

    `primary` is the CONFIGURED first head, deliberately not the head
    `_chain_order` happens to return first: that helper demotes a provider whose
    API just tripped, so binding the reject policy to attempt order would mean a
    429 silently swaps the gate for a stricter judge mid-batch. Health may
    choose who is ASKED; it may not choose who is obeyed.
    """
    configured = list(SELF_CRITIQUE_MODELS or [])
    return list(_chain_order(configured)), (configured[0] if configured else None)


def _judge_verdict(verdict: str, reason: str, served_by, primary) -> dict:
    """Apply the primary-only-reject rule to one parsed verdict."""
    if verdict != 'reject':
        return {'verdict': 'pass', 'reason': reason, 'served_by': served_by}
    if served_by != primary:
        return {'verdict': 'pass', 'served_by': served_by,
                'fallback_reject_ignored': True,
                'reason': (f"reject from non-primary judge {served_by} ignored "
                           f"(fail-open by policy): {reason}")[:200]}
    return {'verdict': 'reject', 'reason': reason or 'design flaw (no reason given)',
            'served_by': served_by}


_CRITIQUE_STAGES = ('critique_thesis', 'critique_fidelity')


def _salvage_critique_json(text: str) -> Optional[dict]:
    """Pull the first JSON object out of a judge answer that came back as prose.

    The gate asks for JSON only, but the served judge sometimes answers with a
    preamble ("Direction: ... **Verdict:** {...}"). call_openrouter reports that as
    a PARSE FAILURE, the chain advances, and if every model answers the same way the
    thesis is FAILED OPEN — i.e. it silently skips the gate. Measured 2026-09-29:
    11 of 3,326 verdicts in four days (0.6%) and 2 of 10 cases in a control run.

    Best-effort: balanced-brace scan from the first '{'. No JSON object -> None, and
    the caller keeps the fail-open behaviour.
    """
    if not text:
        return None
    start = text.find('{')
    while start != -1:
        depth = 0
        in_str = False
        esc = False
        for k in range(start, len(text)):
            ch = text[k]
            if in_str:
                if esc: esc = False
                elif ch == '\\': esc = True
                elif ch == '"': in_str = False
                continue
            if ch == '"': in_str = True
            elif ch == '{': depth += 1
            elif ch == '}':
                depth -= 1
                if depth == 0:
                    try:
                        obj = json.loads(text[start:k + 1])
                    except Exception:
                        obj = None
                    if isinstance(obj, dict):
                        return obj
                    break
        start = text.find('{', start + 1)
    return None



def self_critique_thesis(thesis: dict, instrument: str, api_key: str = None, _call=None) -> dict:
    """Design-quality reflection gate (see SELF_CRITIQUE_ENABLED comment).

    Returns {'verdict': 'pass'|'reject', 'reason': str}. ALWAYS fails open:
    any LLM error, unparseable output, or exception yields 'pass' so a flaky
    API can never starve the batch. A 'reject' is honoured only from the
    PRIMARY head (see _critique_chain). `_call` is injectable for testing.
    """
    _call = _call or call_openrouter
    chain, primary = _critique_chain()
    user = (
        f"Instrument: {instrument}\n"
        f"Strategy family: {thesis.get('strategy_family', '')}\n"
        f"Timeframe: {thesis.get('timeframe', '')}\n"
        f"Rationale (claimed mechanism): {thesis.get('rationale', '')}\n"
        f"Entry: {thesis.get('entry_condition', '')}\n"
        f"Filter / regime gate: {thesis.get('filter_condition', '')}\n"
        f"Exit: {thesis.get('exit_condition', '')}\n"
    )
    try:
        res = {'success': False, 'error': 'no critique model configured'}
        served_by = None
        for model in chain:
            res = _call(system_prompt=_SELF_CRITIQUE_SYSTEM, user_prompt=user,
                        model=model, api_key=api_key,
                        temperature=SELF_CRITIQUE_TEMPERATURE,
                        max_tokens=_critique_max_tokens(model),
                        stage='critique_thesis')
            if res.get('success'):
                served_by = model
                break
            # A prose answer is not a transport failure: salvage the JSON before
            # giving up on this model, or `every model wrote a preamble` becomes
            # `the thesis silently skips the gate`.
            salvaged = _salvage_critique_json(str(res.get('error') or ''))
            if isinstance(salvaged, dict) and salvaged.get('verdict'):
                res = {'success': True, 'candidate': salvaged}
                served_by = model
                break
        if not res.get('success'):
            return {'verdict': 'pass', 'failed_open': True,
                    'reason': f"critique unavailable, fail-open: {str(res.get('error'))[:80]}"}
        cand = res.get('candidate')
        if isinstance(cand, list):  # judge wrapped the verdict in an array
            cand = next((d for d in cand if isinstance(d, dict) and d.get('verdict')), None)
        if not isinstance(cand, dict):
            return {'verdict': 'pass', 'failed_open': True,
                    'reason': 'critique returned non-dict, fail-open'}
        verdict = str(cand.get('verdict', '')).strip().lower()
        reason = str(cand.get('reason', ''))[:200]
        return _judge_verdict(verdict, reason, served_by, primary)
    except Exception as e:
        return {'verdict': 'pass', 'failed_open': True,
                'reason': f'critique exception, fail-open: {str(e)[:80]}'}


def post_codegen_fidelity_critique(thesis: dict, candidate: dict, instrument: str, api_key: str = None, _call=None) -> dict:
    _call = _call or call_openrouter
    user = (
        f"Instrument: {instrument}\n"
        f"Approved strategy family: {thesis.get('strategy_family', '')}\n"
        f"Approved timeframe: {thesis.get('timeframe', '')}\n"
        f"Approved rationale: {thesis.get('rationale', '')}\n"
        f"Approved entry: {thesis.get('entry_condition', '')}\n"
        f"Approved filter / regime gate: {thesis.get('filter_condition', '')}\n"
        f"Approved exit: {thesis.get('exit_condition', '')}\n\n"
        f"Generated archetype: {candidate.get('archetype', '')}\n"
        f"Generated param_grid: {json.dumps(candidate.get('param_grid', {}), ensure_ascii=False)}\n"
        f"Generated code:\n```python\n{candidate.get('code', '')}\n```\n"
    )
    system = (
        "You are checking whether generated trading-strategy code faithfully implements an approved thesis. "
        "Reject only for a CLEAR mismatch: invented entry logic, invented regime gate, exit contradicts the thesis, "
        "or code ignores the thesis mechanism. Do NOT reject for implementation detail, indicator choice synonyms, "
        "or harmless threshold/grid differences. Default to PASS when unsure. "
        'Reply with ONLY this JSON: {"verdict":"pass"|"reject","reason":"one specific sentence"}'
    )
    try:
        chain, primary = _critique_chain()
        res = {'success': False, 'error': 'no critique model configured'}
        served_by = None
        for model in chain:
            res = _call(system_prompt=system, user_prompt=user,
                        model=model, api_key=api_key,
                        temperature=SELF_CRITIQUE_TEMPERATURE,
                        max_tokens=_critique_max_tokens(model),
                        stage='critique_fidelity')
            if res.get('success'):
                served_by = model
                break
        if not res.get('success'):
            return {'verdict': 'pass', 'failed_open': True,
                    'reason': f"critique unavailable, fail-open: {str(res.get('error'))[:80]}"}
        cand = res.get('candidate')
        if isinstance(cand, list):  # judge wrapped the verdict in an array
            cand = next((d for d in cand if isinstance(d, dict) and d.get('verdict')), None)
        if not isinstance(cand, dict):
            return {'verdict': 'pass', 'failed_open': True,
                    'reason': 'critique returned non-dict, fail-open'}
        verdict = str(cand.get('verdict', '')).strip().lower()
        reason = str(cand.get('reason', ''))[:200]
        out = _judge_verdict(verdict, reason, served_by, primary)
        if out['verdict'] == 'reject' and not out.get('reason'):
            out['reason'] = 'code/thesis mismatch'
        return out
    except Exception as e:
        return {'verdict': 'pass', 'failed_open': True,
                'reason': f'critique exception, fail-open: {str(e)[:80]}'}


def _extract_json(text: str):
    """Try to extract JSON from LLM output (supports fenced markdown, arrays, and objects)."""
    text = text.strip()

    # Handle fenced blocks like ```json ... ``` and ``` ... ```
    if text.startswith('```'):
        lines = text.splitlines()
        if lines:
            first = lines[0].strip().lower()
            if first in ('```json', '```'):
                lines = lines[1:]
            if lines and lines[-1].strip() == '```':
                lines = lines[:-1]
            text = '\n'.join(lines).strip()

    # If model returned multiple fenced blocks, grab first json-looking block
    if '```' in text:
        for block in text.split('```'):
            candidate = block.strip()
            if not candidate:
                continue
            if candidate.lower().startswith('json'):
                candidate = candidate[4:].strip()
            if (candidate.startswith('{') and candidate.endswith('}')) or \
               (candidate.startswith('[') and candidate.endswith(']')):
                try:
                    return json.loads(candidate)
                except json.JSONDecodeError:
                    pass

    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    # Try to find JSON array first (for batch responses), then object
    arr_start = text.find('[')
    arr_end = text.rfind(']') + 1
    obj_start = text.find('{')
    obj_end = text.rfind('}') + 1

    # Prefer whichever comes first in the text
    if arr_start >= 0 and (obj_start < 0 or arr_start < obj_start):
        if arr_end > arr_start:
            try:
                return json.loads(text[arr_start:arr_end])
            except json.JSONDecodeError:
                pass

    if obj_start >= 0 and obj_end > obj_start:
        try:
            return json.loads(text[obj_start:obj_end])
        except json.JSONDecodeError:
            pass

    return None


# ============================================================================
# AUTO RESEARCH LOOP
# ============================================================================

# Hybrid validation: keep Mac as coordinator + single DB writer, send a share
# of pure validation calls to the ds81 worker (HTTP via SSH localhost tunnel).
REMOTE_VALIDATE_RATIO = float(os.getenv('REMOTE_VALIDATE_RATIO', '0.45'))
REMOTE_VALIDATE_CONCURRENCY = max(1, int(os.getenv('REMOTE_VALIDATE_CONCURRENCY', '3')))
DS81_WORKER_URL = os.getenv('DS81_WORKER_URL', 'http://127.0.0.1:20229/validate')
DS81_WORKER_TOKEN = os.getenv('RESEARCH_WORKER_TOKEN', '')
DS81_WORKER_TIMEOUT = int(os.getenv('DS81_WORKER_TIMEOUT', '600'))


def _build_codegen_prompt(thesis_data, instrument):
    """Build the per-strategy codegen prompt + locked timeframe + static rules."""
    tf = str(thesis_data.get('timeframe', '') or '').strip().upper()
    locked_tf = tf if tf in ('M30', 'H1', 'H4', 'D', 'W') else 'D'
    spec_tmpl, static_rules = _split_codegen_template()
    entry_cond = thesis_data.get('entry_condition', '')
    filter_cond = thesis_data.get('filter_condition', '')
    exit_cond = thesis_data.get('exit_condition', '')
    param_hints = thesis_data.get('param_hints', {})
    _default_filter = (
        f'{_UNGATED_FILTER_SENTINEL} (do not add a filter)'
        if _pin_allows_no_filter(thesis_data.get('_pinned', ''))
        else 'ATR above 20-bar median (low-volatility chop filter)'
    )
    prompt = spec_tmpl.format(
        instrument=instrument,
        timeframe=locked_tf,
        family=thesis_data.get('strategy_family', 'unknown'),
        hypothesis=thesis_data.get('rationale', ''),
        entry=entry_cond if entry_cond else '(implement based on family and hypothesis)',
        filter=filter_cond if filter_cond else _default_filter,
        exit=exit_cond if exit_cond else 'Exit after 10 bars of no new signal or trailing stop',
        param_hints=param_hints if param_hints else '{"lookback": [10, 20, 30]}',
    )
    inst2 = _parse_instrument2(thesis_data.get('instrument2'))
    if inst2:
        prompt += (
            f"\n- Instrument2: {inst2}  ← second leg for pair archetype "
            f'(set "instrument2": "{inst2}" and "archetype": "pair" in JSON)'
        )
    return prompt, locked_tf, static_rules


def _prefetch_codegen_batch(thesis_batch, schedule, max_iterations):
    """Batch-generate first-attempt code for the already-valid batch theses.

    Runs before the main loop so independent codegen calls share one static
    system prompt and execute concurrently. The loop keys the cache by
    (iteration, exact code_prompt), so any thesis repaired/diverged/rejected by
    the per-iteration gates simply misses and takes the normal single path.
    Skips entirely when an LLM gate that can mutate a thesis is enabled.
    """
    if CODEGEN_BATCH_SIZE <= 1 or not thesis_batch or not schedule:
        return {}
    if SELF_CRITIQUE_ENABLED:
        return {}
    try:
        import jev_client
        if jev_client.JEV_ENABLED:
            return {}
    except Exception:
        pass
    specs = []
    for iteration in range(1, max_iterations + 1):
        item = thesis_batch[iteration - 1] if iteration - 1 < len(thesis_batch) else None
        if not isinstance(item, dict):
            continue
        slot = schedule[(iteration - 1) % len(schedule)]
        inst, constraint, wild, _, detector, tf_forced = slot
        t = dict(item)
        if tf_forced:
            t['timeframe'] = tf_forced
        elif t.get('timeframe'):
            t['timeframe'] = str(t['timeframe']).strip().upper()
        if t.get('rationale'):
            t['rationale'] = _canonical_academic_rationale(t['rationale'])
        if _validate_thesis(t):
            continue
        if _pin_thesis_check(_slot_pin(item), t):
            continue
        fam = str(t.get('strategy_family', '')).lower()
        if not ('cross' in fam or 'pair' in fam or t.get('instrument2')):
            if _rationale_instrument_mismatch(t.get('rationale', ''), inst):
                continue
        if FINGERPRINT_ENABLED:
            try:
                import fingerprint
                fp = fingerprint.compute_fingerprint(
                    inst, t.get('timeframe') or 'D')
                if fingerprint.contradiction(t, fp):
                    continue
            except Exception:
                pass
        prompt, _locked, static = _build_codegen_prompt(t, inst)
        specs.append((iteration, prompt, static))
    if not specs:
        return {}
    groups = [specs[i:i + CODEGEN_BATCH_SIZE]
              for i in range(0, len(specs), CODEGEN_BATCH_SIZE)]
    print(f"  [Codegen batch] prefetching {len(specs)} theses in {len(groups)} "
          f"batch calls (concurrency={CODEGEN_BATCH_CONCURRENCY})", flush=True)

    def _run_group(group):
        res = generate_code_batch_via_openrouter(
            [g[1] for g in group], system_prompt=group[0][2])
        out = {}
        if res.get('success'):
            for (it, prompt, _), cand in zip(group, res.get('candidates') or []):
                if cand is not None:
                    out[(it, prompt)] = {'success': True, 'candidate': cand, 'error': None}
        return out

    cache = {}
    warmup = os.getenv('CODEGEN_CACHE_WARMUP', '1').strip().lower() not in ('0', 'false', 'no', 'off')
    try:
        from concurrent.futures import ThreadPoolExecutor
        if len(groups) > 1 and CODEGEN_BATCH_CONCURRENCY > 1 and warmup:
            # Warm the static codegen.md system prefix with group 1 before
            # running remaining groups concurrently.
            cache.update(_run_group(groups[0]))
            rest = groups[1:]
            if len(rest) == 1:
                cache.update(_run_group(rest[0]))
            else:
                workers = min(CODEGEN_BATCH_CONCURRENCY, len(rest))
                with ThreadPoolExecutor(max_workers=workers) as ex:
                    for part in ex.map(_run_group, rest):
                        cache.update(part)
        else:
            workers = min(CODEGEN_BATCH_CONCURRENCY, len(groups))
            with ThreadPoolExecutor(max_workers=workers) as ex:
                for part in ex.map(_run_group, groups):
                    cache.update(part)
    except Exception as e:
        print(f"  [Codegen batch] prefetch failed-soft: {e}", flush=True)
    print(f"  [Codegen batch] cached {len(cache)}/{len(specs)} candidates", flush=True)
    return cache


def _drain_remote_pending(pending: list, validate_local, finish_fn,
                          results: Dict[str, Any], wait: bool = False,
                          expected_hash: Optional[str] = None) -> None:
    """Drain completed remote validation futures without head-of-line blocking.

    - wait=False: drain ALL futures that are already done (non-FIFO), leaving
      still-running ones in `pending`.
    - wait=True: wait for remaining futures in completion order (`as_completed`)
      with progress output so a long end-of-batch drain does not trip silence
      watchdogs.
    - On `RemotePayloadError` (corrupt/cross-contaminated/stale-hash payload
      rejected BEFORE DB insert), fall back to `validate_local(cand)` cleanly.
    """
    if not pending:
        return

    def _apply_one(fut, cand):
        try:
            payload = fut.result()
        except Exception as e:
            print(f"  [Remote] future error ({e}); validating locally", flush=True)
            payload = None
        if payload is None:
            passed, message = validate_local(cand)
        else:
            try:
                passed, message = apply_remote_result(
                    cand, payload, expected_hash=expected_hash)
            except RemotePayloadError as e:
                print(f"  [Remote] payload rejected ({e}); validating locally",
                      flush=True)
                passed, message = validate_local(cand)
            except Exception as e:
                print(f"  [Remote] apply failed ({e})", flush=True)
                passed, message = False, f'Remote apply error: {e}'
        finish_fn(cand, passed, message, results)

    if not wait:
        # Process completed futures in place, removing each only after it has
        # been handled so an exception mid-drain never drops remaining futures.
        idx = 0
        while idx < len(pending):
            fut, cand = pending[idx]
            if not fut.done():
                idx += 1
                continue
            _apply_one(fut, cand)
            pending.pop(idx)
        return

    from concurrent.futures import as_completed
    by_fut: Dict[Any, List[Dict[str, Any]]] = {}
    for fut, cand in pending:
        by_fut.setdefault(fut, []).append(cand)
    total = len(pending)
    drained = 0
    for fut in as_completed(list(by_fut.keys())):
        for cand in by_fut[fut]:
            drained += 1
            print(f"  [Remote] drained {drained}/{total} ({cand.get('strategy_id', '?')})",
                  flush=True)
            _apply_one(fut, cand)
            try:
                pending.remove((fut, cand))
            except ValueError:
                pass


class AutoResearcher:
    """Automated research loop: generate → validate → record → repeat."""

    # Multi-instrument pool for diversity (FX majors, crosses, commodities)
    DEFAULT_INSTRUMENT_POOL = [
        'EUR_USD', 'GBP_USD', 'USD_JPY', 'USD_CHF',
        'AUD_USD', 'NZD_USD', 'EUR_GBP', 'EUR_JPY', 'GBP_JPY',
        'XAU_USD', 'XAG_USD', 'BCO_USD', 'WTICO_USD',
        'NATGAS_USD', 'CORN_USD', 'SOYBN_USD', 'WHEAT_USD',
        'BTC_USD', 'ETH_USD', 'LTC_USD',
        # Equity indices (core)
        'SPX500_USD', 'NAS100_USD', 'DE30_EUR', 'UK100_GBP',
        'JP225_USD', 'AU200_AUD',
        # Other metals
        'XCU_USD', 'XPT_USD', 'XPD_USD',
        # Asian indices
        'HK33_HKD', 'CN50_USD',
    ]

    def __init__(
        self,
        instruments: List[str] = None,
        model: str = DEFAULT_MODEL,
        api_key: str = None,
        temperature: float = 0.7,
        min_delay_seconds: float = 2.0
    ):
        self.instruments = instruments or self.DEFAULT_INSTRUMENT_POOL
        self.model = model
        self.api_key = api_key or OPENROUTER_API_KEY
        self.temperature = temperature
        self.min_delay = min_delay_seconds
        # Per-batch random start offset into the instrument pool. Set fresh each
        # run() so the target-reached early-stop doesn't always sample the front
        # of the pool (which over-sampled NZD at position 6 and starved the
        # later indices/metals). 0 until run() randomises it.
        self._pool_offset = 0

        # Ensure DB and candidate dir exist
        pu.init_db()
        CANDIDATE_DIR.mkdir(parents=True, exist_ok=True)

    def _rotate_instrument(self, iteration: int) -> str:
        # Must match the batch schedule's indexing in _generate_thesis_batch
        # (instruments[(i-1+pool_offset) % len]). Iterations are 1-based, so
        # iteration 1 maps to instruments[pool_offset]. The per-batch random
        # offset spreads coverage across the whole pool despite the early-stop.
        offset = getattr(self, '_pool_offset', 0)
        return self.instruments[(iteration - 1 + offset) % len(self.instruments)]

    def _generate_strategy_id(self, prefix: str, iteration: int) -> str:
        ts = datetime.utcnow().strftime('%Y%m%d_%H%M%S')
        return f'{prefix}_auto_{ts}_i{iteration}'

    def _check_duplicate(self, candidate: Dict) -> Optional[str]:
        """Return existing status if fingerprint exists, else None."""
        code = candidate.get('code', '')
        param_grid = candidate.get('param_grid', {})
        fp = pu.compute_strategy_fingerprint(
            code,
            param_grid,
            candidate.get('timeframe', 'D'),
            candidate.get('instrument', ''),
            candidate.get('archetype', 'standard'),
        )
        existing = pu.check_idea_is_new(fp)
        if not existing['new']:
            return existing.get('status', 'unknown')
        return None

    def _save_candidate(self, candidate: Dict, iteration: int) -> Path:
        """Save candidate JSON to disk."""
        fp = CANDIDATE_DIR / f'candidate_{iteration:03d}.json'
        with open(fp, 'w') as f:
            json.dump(candidate, f, indent=2)
        return fp

    def _validate_candidate(self, candidate: Dict) -> tuple:
        """Run validator on candidate. Returns (passed: bool, message: str)."""
        try:
            # Ensure instrument is set
            if 'instrument' not in candidate:
                candidate['instrument'] = self.instruments[0]
            return validate_strategy(candidate)
        except Exception as e:
            return False, f'Validator exception: {e}'

    def _remote_validate_call(self, candidate: Dict,
                              expected_hash: Optional[str] = None):
        """POST pure validation request to ds81 worker. Returns payload or None."""
        import urllib.error
        import urllib.request
        target_hash = expected_hash if expected_hash is not None else pu.validator_hash()
        try:
            headers = {'Content-Type': 'application/json'}
            if DS81_WORKER_TOKEN:
                headers['X-Worker-Token'] = DS81_WORKER_TOKEN
            req = urllib.request.Request(
                DS81_WORKER_URL,
                data=json.dumps({'candidate': candidate}).encode('utf-8'),
                headers=headers, method='POST')
            with urllib.request.urlopen(req, timeout=DS81_WORKER_TIMEOUT) as resp:
                if resp.status != 200:
                    print(f"  [Remote] worker HTTP {resp.status}", flush=True)
                    return None
                data = json.loads(resp.read().decode('utf-8'))
            if not isinstance(data, dict) or 'passed' not in data:
                print(f"  [Remote] malformed worker response", flush=True)
                return None
            got_hash = data.get('validator_hash')
            if got_hash != target_hash:
                print(f"  [Remote] validator_hash mismatch "
                      f"(worker={got_hash!r} vs local={target_hash!r}) — "
                      f"falling back locally", flush=True)
                return None
            return data
        except urllib.error.HTTPError as e:
            try:
                if e.code == 504:
                    try:
                        raw_err = e.read(65536).decode('utf-8', errors='replace')
                        body = json.loads(raw_err)
                    except Exception:
                        body = None
                    sid = candidate.get('strategy_id')
                    err_str = body.get('error').strip()[:300] if (
                        isinstance(body, dict) and isinstance(body.get('error'), str)
                    ) else ''
                    if isinstance(body, dict) and body.get('timeout') is True and err_str and sid:
                        got_hash = body.get('validator_hash')
                        if got_hash != target_hash:
                            print(f"  [Remote] timeout validator_hash mismatch "
                                  f"(worker={got_hash!r} vs local={target_hash!r}) — "
                                  f"falling back locally", flush=True)
                            return None
                        msg = f"FAIL: Strategy timed out on remote worker ({err_str})"
                        print(f"  [Remote] worker killed hung candidate ({err_str}) — "
                              f"recording timeout failure without local retry", flush=True)
                        return {
                            'passed': False,
                            'message': msg,
                            'validator_hash': target_hash,
                            'events': {
                                'validation': [{
                                    'args': [sid, {}, 0.0, 0.0, 0.0, msg],
                                    'kwargs': {},
                                }],
                                'trials': [],
                            },
                        }
                print(f"  [Remote] unavailable/failed ({e}) — falling back locally", flush=True)
                return None
            finally:
                try:
                    e.close()
                except Exception:
                    pass
        except Exception as e:
            print(f"  [Remote] unavailable/failed ({e}) — falling back locally", flush=True)
            return None

    def _finish_validation(self, candidate: Dict, passed: bool, message: str,
                           results: Dict[str, Any]) -> None:
        """Apply one validation outcome to results/tagging/scores/Telegram."""
        sid = candidate['strategy_id']
        _ab_tag_candidate(sid, instrument=candidate.get('instrument', ''),
                          timeframe=candidate.get('timeframe', ''))
        db_scores = self._get_scores(sid)
        if passed:
            results['passed'].append(sid)
            print(f"  ✓ PASS: {message}")
            try:
                notify_strategy_passed(
                    strategy_id=sid,
                    instrument=candidate.get('instrument', '?'),
                    timeframe=candidate.get('timeframe', '?'),
                    rationale=candidate.get('rationale', ''),
                    is_score=db_scores.get('is_score') or 0.0,
                    wf_score=db_scores.get('wf_score') or 0.0,
                    best_params=db_scores.get('best_params') or {},
                    ho_score=db_scores.get('ho_score'),
                )
            except Exception as _tg_e:
                print(f"  [Telegram] notify failed: {_tg_e}", flush=True)
        else:
            results['failed'].append(sid)
            print(f"  ✗ {message}")

    def _get_scores(self, strategy_id: str) -> Dict[str, float]:
        """Get validation scores for a strategy from DB."""
        with pu.get_db_connection() as conn:
            c = conn.cursor()
            c.execute(
                'SELECT is_gt_score, walk_forward_gt_score, holdout_gt_score, best_params FROM validation_results WHERE strategy_id = ?',
                (strategy_id,)
            )
            row = c.fetchone()
            if row:
                import json as _json
                bp = {}
                try:
                    bp = _json.loads(row['best_params']) if row['best_params'] else {}
                except Exception:
                    pass
                return {
                    'is_score': row['is_gt_score'] or 0.0,
                    'wf_score': row['walk_forward_gt_score'] or 0.0,
                    'ho_score': row['holdout_gt_score'] or 0.0,
                    'best_params': bp,
                }
            return {'is_score': 0.0, 'wf_score': 0.0, 'ho_score': 0.0, 'best_params': {}}

    def run(
        self,
        target_passed: int = 3,
        max_iterations: int = 30,
        instruments: List[str] = None
    ) -> Dict[str, Any]:
        """
        Run the auto-research loop.

        Args:
            target_passed: Stop after this many strategies pass validation
            max_iterations: Maximum LLM calls before giving up
            instruments: Override instruments list

        Returns:
            Summary dict: {
                'iterations': int,
                'passed': [id, ...],
                'failed': [id, ...],
                'errors': int,
                'duration_seconds': float
            }
        """
        if instruments:
            self.instruments = instruments

        # Randomise the pool start position for THIS batch so the target-reached
        # early-stop doesn't keep sampling the front of the pool (which flooded
        # the book with NZD at position 6 and starved indices/metals at 21-31).
        # Under an A/B it is derived from the pinned twin seed instead.
        _ab_pin_pair_offsets()
        self._pool_offset = _ab_pool_offset(len(self.instruments))

        results = {
            'iterations': 0,
            'passed': [],
            'failed': [],
            'errors': 0,
            'guarded': 0,         # theses a deterministic guard skipped pre-validation
                                  # (rationale bleed, pair-without-instrument2) — NOT real
                                  # errors; broken out so 'errors' stays meaningful
            'critiqued_out': 0,   # theses the self-critique gate rejected pre-codegen
            'critique_fallback_ignored': 0,  # rejects by a non-primary judge, downgraded to pass
            'fingerprint_rejected': 0,  # theses that contradicted the instrument's measured structure
            'near_dup_rejected': 0,  # Jev near-duplicate blocked pre-codegen (enforce only)
            'jev_shadow_near_dup': 0,  # would-have-blocked calls while JEV_TRIAGE_MODE=shadow
            'jev_defect_flagged': 0,  # theses with a named dominant defect (shadow)
            'jev_regenerated': 0,  # theses re-rolled to a different mechanism (novelty)
            'jev_defect_repaired': 0,  # theses repaired on a named dominant defect
            'jev_repair_holdout': 0,  # flagged theses left UNREPAIRED as randomized control
            'jev_novelty_holdout': 0,  # block-band theses left UNrolled as randomized control
            'jev_review_flagged': 0,  # Jev named a match in the review band, still proceeded
            'fidelity_rejected': 0,     # theses LOST to a code/thesis mismatch (subset of errors)
            'start_time': datetime.utcnow().isoformat(),
        }
        start = time.time()

        print(f"\n{'='*70}")
        print(f"Auto Research Loop")
        print(f"Target: {target_passed} passed | Max iterations: {max_iterations}")
        print(f"Instruments: {self.instruments} | Model: {self.model}")
        print(f"{'='*70}\n")

        # ── Pre-generate all theses in one batch CLI call ─────────────────────
        # Load shared context once (program.md phase, failed strategies)
        _failed_for_batch = pu.get_failed_strategies()
        _failed_ctx_batch = ""
        if _failed_for_batch:
            lines = ["Previously failed strategies (do not repeat):"]
            for fs in _failed_for_batch[:5]:
                lines.append(f"- {fs.get('rationale', '')[:120]}")
            _failed_ctx_batch = "\n".join(lines) + "\n\n"
        _phase_batch = ""
        _rp = _get_research_phase()
        if _rp:
            _phase_batch = f"\nCURRENT RESEARCH DIRECTIVES (follow these):\n{_rp}\n"

        # Build the schedule ONCE and hand it to BOTH the batch generator and the
        # per-iteration fallback. The fallback used to re-derive its own slot from a
        # hand-copied chain that had silently diverged from _build_batch_schedule
        # (nnfx i%40 there vs i%12 here, creative constraint keyed by a persistent
        # counter there vs by `iteration` here), so a thesis regenerated under
        # partial model failure was attributed to a slot that never ran. Reading the
        # same rendered schedule closes that gap: the fallback's constraint, regime
        # detector, timeframe and label are now exactly what the batch would have
        # rendered for that iteration. _build_batch_schedule is fail-soft on its
        # inputs, so calling it here instead of inside the generator adds no new
        # failure mode.
        import steering as _steering_mod
        loading_steer = _steering_mod.load()
        schedule = _build_batch_schedule(
            self.instruments, max_iterations, self._pool_offset,
            exploit_pool=_exploit_instruments(), steer=loading_steer)
        _log_steering_allocation(loading_steer, schedule)

        _use_direct = DIRECT_CODEGEN and not SELF_CRITIQUE_ENABLED and not jev_client.JEV_ENABLED
        _direct_batch: Dict[int, Dict[str, Any]] = {}
        thesis_batch = []
        _batch_had_any_valid = False
        _codegen_prefetch = {}
        if _use_direct:
            _direct_batch = _generate_direct_batch(
                schedule=schedule,
                failed_ctx=_failed_ctx_batch,
                phase_block=_phase_batch,
            )
        else:
            thesis_batch = _generate_thesis_batch(
                instruments=self.instruments,
                max_iterations=max_iterations,
                failed_ctx=_failed_ctx_batch,
                phase_block=_phase_batch,
                pool_offset=self._pool_offset,
                schedule=schedule,
            )
            _batch_had_any_valid = any(x is not None for x in (thesis_batch or ()))
            _codegen_prefetch = _prefetch_codegen_batch(thesis_batch, schedule, max_iterations)
        # ──────────────────────────────────────────────────────────────────────

        _pending_remote = []
        _remote_executor = None
        _batch_validator_hash = pu.validator_hash()

        def _drain_remote(wait=False):
            _drain_remote_pending(
                _pending_remote,
                self._validate_candidate,
                self._finish_validation,
                results,
                wait=wait,
                expected_hash=_batch_validator_hash,
            )

        for iteration in range(1, max_iterations + 1):
            results['iterations'] = iteration
            _drain_remote(False)

            if len(results['passed']) >= target_passed:
                print(f"\n✓ Target reached: {len(results['passed'])} strategies passed")
                break

            instrument = self._rotate_instrument(iteration)

            try:
                # Step 1: Query DB for failures
                failed = pu.get_failed_strategies()

                # Step 2: Build prompts (the two-step thesis→code flow is below;
                # the old single-step prompt builders were removed as dead code).

                # Step 3: Call LLM - Two-step generation
                # Step A: Generate thesis via free OpenRouter model
                # Step B: Generate code via OpenRouter
                # ── Slot context, READ FROM THE SCHEDULE, not re-derived ──────
                # This used to be a hand-copied parallel chain (wild i%8, macro i%3,
                # nnfx i%12, asset i%18==4, creative keyed by `iteration`) that had
                # silently diverged from _build_batch_schedule (nnfx i%40, creative
                # keyed by a persistent counter). The fallback path is exactly the
                # one that matters most — it runs under partial model failure — and
                # its attribution must match the slot the batch would have rendered.
                # _slot_entry is the schedule's own tuple: (inst, constraint, wild,
                # i, detector, tf). The schedule is built once, before generation,
                # and shared with the batch via the `schedule=` kwarg.
                _sched_idx = (iteration - 1) % len(schedule) if schedule else 0
                _slot_entry = schedule[_sched_idx] if schedule else None
                if _slot_entry is not None:
                    # schedule entry: (inst, constraint, wild, i, detector, tf).
                    # inst (index 0) is the slot's OWN instrument, and it is NOT always
                    # _rotate_instrument's answer: the asset walk, focus and exploit all
                    # substitute a different instrument into the slot. Take it from here and
                    # never re-derive it, or the constraint names one market while the code
                    # prompt, fingerprint, signal probe and DB row name another.
                    # We read constraint/wild/detector/tf from the same entry.
                    _slot_inst, constraint, wild, _, detector, tf_forced = _slot_entry
                    # The schedule OWNS the instrument: the asset walk (and focus/exploit)
                    # substitutes it into the slot, so re-deriving it from _rotate_instrument
                    # codes and validates a different market than the constraint names.
                    instrument = _slot_inst
                    mode_label = _slot_label(constraint, wild)
                else:
                    # No schedule at all (should not happen in run(): it is built
                    # just above) — keep a conservative fallback so the loop still
                    # runs rather than crashing.
                    wild = (iteration % 8 == 0)
                    constraint = "WILD MODE: propose something structurally different"
                    detector = None
                    tf_forced = None
                    mode_label = "constraint[schedule-missing]"

                # tf tag: the pre-codegen death reasons (signal check, self-critique) are
                # unattributable without it — 20% of iterations die there and never reach a DB row.
                print(f"\n[Iteration {iteration}/{max_iterations}] {instrument}"
                      f" tf={tf_forced or 'free'}", flush=True)
                _direct_cand = _direct_batch.get(iteration) if _use_direct else None
                if _use_direct:
                    if _direct_cand is None:
                        print(f"  [{mode_label}] direct-batch slot missing/unparsed — skipping",
                              flush=True)
                        results['guarded'] += 1
                        time.sleep(self.min_delay)
                        continue
                    candidate = dict(_direct_cand)
                    slot_label = candidate.pop('_slot_label', mode_label)
                    academic_anomaly = candidate.pop(
                        'academic_anomaly', _assigned_academic_anomaly(constraint))
                    rationale = (str(candidate.get('rationale') or '').strip()
                                 or f"{instrument} {slot_label} strategy")
                    if academic_anomaly:
                        rationale = _canonical_academic_rationale(rationale)
                    strategy_family = str(candidate.get('strategy_family') or 'direct')
                    entry_cond = ''
                    filter_cond = ''
                    exit_cond = ''
                    _TF_MAP = {
                        '1H': 'H1', '4H': 'H4', '1D': 'D', '1W': 'W',
                        '30M': 'M30', '30m': 'M30', '1h': 'H1', '4h': 'H4',
                        'd': 'D', 'w': 'W', 'daily': 'D', 'weekly': 'W',
                        'hourly': 'H1', '1hour': 'H1', '4hour': 'H4',
                    }
                    raw_tf = str(candidate.get('timeframe') or '').strip()
                    norm_tf = _TF_MAP.get(raw_tf, raw_tf.upper())
                    tf = tf_forced or (norm_tf if norm_tf in ('M30', 'H1', 'H4', 'D', 'W') else 'D')
                    _locked_tf = tf
                    candidate['timeframe'] = tf
                    candidate['strategy_id'] = self._generate_strategy_id(
                        instrument.lower().replace('_', ''), iteration)
                    candidate['instrument'] = instrument
                    candidate['rationale'] = rationale
                    _thesis_instrument2 = _parse_instrument2(candidate.get('instrument2'), primary=instrument)
                    thesis_data = {'instrument': instrument, 'rationale': rationale,
                                   'timeframe': tf}
                    _static_rules = _get_direct_codegen_template()
                    code_prompt = (
                        f"Instrument: {instrument}\nTimeframe: {tf}\n"
                        f"Rationale: {rationale}\nConstraint: {constraint}"
                    )
                    _jev_route, _jev_p, _jev_match = 'disabled', 0.0, None
                    _jev_regenerated = False
                    _jev_defect_repaired = False
                    _jev_repair_holdout = False
                    _jev_novelty_holdout = False
                    _def = None
                    print(f"  [{slot_label}] direct-batch candidate ✓ (tf={tf})", flush=True)
                    print(f"  Rationale: {rationale[:80]}...", flush=True)
                else:
                    print(f"  Step A: Generating thesis...", flush=True)

                    # ── Try pre-generated batch thesis first ───────────────────────
                    thesis_result = None
                    _batch_item = thesis_batch[iteration - 1] if thesis_batch and (iteration - 1) < len(thesis_batch) else None
                    if _batch_item is not None:
                        thesis_result = {'success': True, 'candidate': _batch_item, 'error': None}
                        # The batch stamped the slot that really ran. mode_label above
                        # is recomputed from the iteration and is only correct for the
                        # per-iteration fallback below, so prefer the stamp.
                        print(f"  [{_batch_item.get('_slot_label', mode_label)}] "
                              f"thesis from batch ✓", flush=True)
                    elif SKIP_INVALID_BATCH_SLOTS and _batch_had_any_valid:
                        print(f"  [{mode_label}] batch item invalid/missing — skipping single-thesis "
                              f"regen (SKIP_INVALID_BATCH_SLOTS=1)", flush=True)
                        results['guarded'] += 1
                        time.sleep(self.min_delay)
                        continue
                    else:
                        print(f"  [{mode_label}] {constraint[:80]}...", flush=True)

                    # ── Fall back to single-iteration OpenRouter generation ─────────
                    # ── Fall back to single-iteration OpenRouter thesis generation ──
                    if thesis_result is None:
                        failed_ctx = ""
                        if failed:
                            lines = ["Previously failed strategies (do not repeat):"]
                            for fs in failed[:5]:
                                lines.append(f"- {fs.get('rationale', '')[:120]}")
                            failed_ctx = "\n".join(lines) + "\n\n"
                        research_phase = _get_research_phase()
                        phase_block = f"\nCURRENT RESEARCH DIRECTIVES (follow these):\n{research_phase}\n" if research_phase else ""

                        _detector_line = (
                            f"\n\nREGIME DETECTOR FOR THIS ITERATION: {detector}\n"
                            "The filter_condition MUST be built from this exact detector — "
                            "do NOT substitute ADX or another detector. It is an INDEPENDENT "
                            f"regime gate: the entry_condition must fire on a DIFFERENT signal, "
                            f"NOT restate {detector}. A filter that repeats the entry is REJECTED."
                        ) if detector else ""
                        _tf_line = (
                            f"\n\nTIMEFRAME FOR THIS ITERATION: {tf_forced}\n"
                            f"Set 'timeframe' to {tf_forced} and design every lookback/window "
                            f"for {tf_forced} bars — do NOT default to daily."
                        ) if tf_forced else ""
                        thesis_system = (
                            "You are a quantitative trading researcher. "
                            "Output ONLY valid JSON. No explanation, no preamble, no markdown.\n\n"
                            + _get_thesis_rules()
                            + "\n\nCONSTRAINT FOR THIS ITERATION: " + constraint
                            + _detector_line
                            + _tf_line
                        )
                        thesis_prompt = (
                            f"Instrument: {instrument}\n"
                            f"{phase_block}"
                            f"{failed_ctx}"
                            "Pick a STRATEGY FAMILY and design a precise trading strategy spec. The family "
                            "must name the mechanism the ENTRY uses, not the filter bolted on to it —\n"
                            "  speed-based: rate of change, time-of-day/session microstructure\n"
                            "  cross-market: a SECOND instrument (spread, ratio, lead-lag); needs instrument2\n"
                            "  regime:       trend/range state — breakouts, channels, MA structure\n"
                            "  flow-proxy:   a flow footprint — gaps, range extension, intrabar pressure\n"
                            "  event-driven: a scheduled EVENT or calendar date\n"
                            "  statistical:  a distributional property — z-score, RSI extreme, dispersion\n"
                            "  risk-factor:  a MACRO driver — rates, real yields, the dollar, carry\n\n"
                            "CRITICAL: ALL conditions must use the SAME single timeframe. "
                            "Do NOT mix W/D/H4/H1/M30 — pick one timeframe and use it for everything.\n\n"
                            "CRITICAL: the exit_condition MUST reference the SAME quantity the entry is "
                            "built on, so the exit expresses the thesis ENDING rather than merely elapsing. "
                            "A bare bar count ('exit after N bars') as the ONLY exit is REJECTED; it is "
                            "allowed only as a secondary timeout beside a mechanism exit. An ATR or "
                            "volatility stop DOES satisfy this — only a BARE HORIZON fails.\n\n"
                            "Reply with ONLY this JSON and nothing else:\n"
                            "{\n"
                            '  "strategy_family": "regime",\n'
                            '  "timeframe": "D",\n'
                            '  "rationale": "One sentence — WHY this edge exists economically.",\n'
                            '  "entry_condition": "Exact measurable entry: indicator, threshold, lookback.",\n'
                            '  "filter_condition": "Regime or vol filter with exact thresholds.",\n'
                            '  "exit_condition": "Exit that READS THE ENTRY\'S OWN quantity — indicator '
                            'cross, level reclaimed, spread reverted. A bare bar count alone is REJECTED.",\n'
                            '  "param_hints": {"lookback": [10, 20, 30], "threshold": [0.5, 1.0, 1.5]}\n'
                            "}"
                        )
                        # Iterate the env-configured THESIS_MODELS chain (the same
                        # list the batch cascade iterates). On a rate-limit, sleep +
                        # retry the SAME model once before advancing, so a transient
                        # 429 on the primary doesn't immediately burn a paid slot.
                        thesis_result = {'success': False, 'error': 'no thesis model attempted'}
                        for _mdl in _chain_order(THESIS_MODELS):
                            thesis_result = call_openrouter(
                                system_prompt=thesis_system,
                                user_prompt=thesis_prompt,
                                model=_mdl,
                                api_key=self.api_key,
                                temperature=0.7,
                                # Reasoning headroom — every model in the chain
                                # returned empty content at 600 (measured
                                # 2026-07-23), which made this regeneration path a
                                # guaranteed no-op. All three pass at 2500.
                                max_tokens=THESIS_SINGLE_MAX_TOKENS,
                                stage='thesis_single',
                            )
                            if thesis_result['success']:
                                thesis_result['served_by'] = _mdl
                                break
                            err = thesis_result['error']
                            if '429' in err or 'rate' in err.lower():
                                wait = 30
                                m = re.search(r'retry_after_seconds["\s:]+(\d+)', err)
                                if m:
                                    wait = int(m.group(1)) + 2
                                print(f"  ! Rate limited on {_mdl}, waiting {wait}s and retrying...")
                                time.sleep(wait)
                                thesis_result = call_openrouter(
                                    system_prompt=thesis_system,
                                    user_prompt=thesis_prompt,
                                    model=_mdl,
                                    api_key=self.api_key,
                                    temperature=0.7,
                                    max_tokens=THESIS_SINGLE_MAX_TOKENS,
                                    stage='thesis_single',
                                )
                                if thesis_result['success']:
                                    break
                            print(f"  ! Thesis model {_mdl} failed — trying next in chain...", flush=True)

                    # A batch thesis succeeded above; only a failed single-iteration
                    # thesis reaches here (rate-limit retry + fallback are handled
                    # inside the THESIS_MODELS chain loop above).
                    if not thesis_result['success']:
                        print(f"  ✗ Thesis error: {thesis_result['error']}")
                        results['errors'] += 1
                        time.sleep(self.min_delay)
                        continue

                    # Validate thesis structure before proceeding to code gen
                    thesis_data = thesis_result['candidate']
                    _pinned = (_slot_pin(_batch_item)
                               if _batch_item is not None
                               else _pin_tag(constraint))
                    if thesis_data:
                        thesis_data.setdefault('_served_by', thesis_result.get('served_by'))
                        if _pinned:
                            thesis_data['_pinned'] = _pinned
                        # A forced timeframe is authoritative — stamp it so the model
                        # can't silently fall back to daily. Batch theses are already
                        # stamped in _generate_thesis_batch; this covers the single
                        # path and is a harmless no-op if it was a batch thesis.
                        if tf_forced:
                            thesis_data['timeframe'] = tf_forced
                        else:
                            thesis_data['timeframe'] = thesis_data.get('timeframe', '').strip().upper()
                        # Same reason, same place: the academic prefix is the only
                        # attribution the category has, and this is the one point
                        # BOTH the batch and single thesis paths pass through.
                        if thesis_data.get('rationale'):
                            thesis_data['rationale'] = _canonical_academic_rationale(
                                thesis_data['rationale'])
                    _thesis_err = _validate_thesis(thesis_data) if thesis_data else 'thesis is None'
                    # REPAIR-ONCE (2026-08-03) instead of abandoning the iteration.
                    # Adding the exit-mechanism rule to _validate_thesis turned a
                    # fixable thesis into a destroyed iteration: it accounted for 2 of
                    # the 5 'errors' in a 20-iteration batch, and the thesis is usually
                    # sound apart from the one rejected field. The repair is targeted —
                    # it hands back the SPECIFIC violation and asks for that field only,
                    # so the mechanism is preserved rather than re-rolled. A shape
                    # problem is repairable; 'thesis is None' is not, so that skips
                    # straight to the skip path.
                    if _thesis_err and thesis_data:
                        print(f"  ! Thesis invalid ({_thesis_err[:70]}) — repairing once", flush=True)
                        thesis_data = _repair_thesis_field(
                            thesis_data, _thesis_err, instrument,
                            api_key=self.api_key) or thesis_data
                        if _pinned:
                            thesis_data['_pinned'] = _pinned
                        _thesis_err = _validate_thesis(thesis_data)
                    if _thesis_err:
                        print(f"  ✗ Thesis validation failed: {_thesis_err}")
                        # DETERMINISTIC pre-validation skips are 'guarded', not 'errors'.
                        # 'errors' should mean a crash or an API failure — something that
                        # might be transient. A thesis the validator deliberately refused
                        # is the gate working, and counting it as an error makes the
                        # health signal unreadable (2026-08-03: 5 'errors' of which 2
                        # were deliberate exit-rule rejections).
                        _deterministic = any(k in _thesis_err for k in
                                             ('instrument2', 'bare bar count', 'too short',
                                              'unknown strategy_family', 'invalid timeframe',
                                              'param_hints', 'cal_month'))
                        results['guarded' if _deterministic else 'errors'] += 1
                        time.sleep(self.min_delay)
                        continue
                    # PIN ENFORCEMENT, PRE-CODEGEN (2026-09-18). The post-codegen
                    # fidelity check can only reject, and its retry rebuilds code from
                    # this SAME thesis — so a thesis contradicting its own pin was an
                    # unrecoverable loss (6 of the 40 fidelity losses on 2026-09-18,
                    # every one an EVENT visit pinned gate-site=filter-when whose entry
                    # carried the event column). The tell is already in the thesis
                    # fields, so check here and repair the FIELD once, before buying
                    # code. Costs nothing when the thesis complies (no pinned tag or a
                    # satisfied pin returns '').
                    _pin_err = _pin_thesis_check(_pinned, thesis_data)
                    if _pin_err:
                        print(f"  ! Thesis contradicts its pin ({_pin_err}) — repairing once",
                              flush=True)
                        thesis_data = _repair_thesis_field(
                            thesis_data, _pin_err, instrument,
                            api_key=self.api_key) or thesis_data
                        if _pinned:
                            thesis_data['_pinned'] = _pinned
                        _pin_err = _pin_thesis_check(_pinned, thesis_data)
                    if _pin_err:
                        print(f"  ✗ Thesis ignored its pin: {_pin_err} — skipping before codegen")
                        results['guarded'] += 1
                        time.sleep(self.min_delay)
                        continue

                    # Rationale content-bleed guard, applied to EVERY thesis (this is
                    # the chokepoint the per-iteration fallback also flows through —
                    # the sub-batch parser guard misses regenerated/fallback theses).
                    # Catches "rationale about Bitcoin/WTI, trades GBP_USD" before a
                    # wasted self-critique call. Cross-market/pair exempt (they name a
                    # second instrument legitimately).
                    _fam = str(thesis_data.get('strategy_family', '')).lower()
                    if not ('cross' in _fam or 'pair' in _fam or thesis_data.get('instrument2')):
                        _bleed = _rationale_instrument_mismatch(thesis_data.get('rationale', ''), instrument)
                        if _bleed:
                            print(f"  ✗ Rationale bleed: mentions {_bleed!r} but instrument is {instrument} — skipping", flush=True)
                            results['guarded'] += 1
                            time.sleep(self.min_delay)
                            continue
                    strategy_family = thesis_data.get('strategy_family', 'unknown')
                    rationale   = thesis_data.get('rationale', '')
                    # Batch slots carry the stamp from _generate_thesis_batch. The
                    # per-iteration FALLBACK path has no stamp, so read its own
                    # in-scope constraint — but ONLY there: `constraint` is recomputed
                    # from the iteration index and is documented as correct for the
                    # fallback only (see the _slot_label note above), so trusting it
                    # for a batch slot would mislabel non-academic rows as academic.
                    academic_anomaly = (thesis_data.get('academic_anomaly')
                                        if _batch_item is not None
                                        else _assigned_academic_anomaly(constraint))
                    # Same read-from-the-schedule rule, same batch-vs-fallback split:
                    # a batch slot carries the stamp _generate_thesis_batch attached,
                    # and only the fallback path may trust its own `constraint`.
                    slot_label = (_batch_item.get('_slot_label')
                                  if _batch_item is not None
                                  else _slot_label(constraint, wild))
                    entry_cond  = thesis_data.get('entry_condition', '')
                    filter_cond = thesis_data.get('filter_condition', '')
                    exit_cond   = thesis_data.get('exit_condition', '')
                    param_hints = thesis_data.get('param_hints', {})
                    # Forced timeframe is authoritative — batch theses are stamped in
                    # _generate_thesis_batch; this covers the single-iteration path.
                    thesis_tf = thesis_data.get('timeframe', '')

                    if not rationale:
                        print(f"  ✗ No rationale in thesis response")
                        results['errors'] += 1
                        continue

                    print(f"  Strategy Family: {strategy_family}", flush=True)
                    print(f"  Rationale: {rationale[:80]}...", flush=True)
                    if entry_cond:
                        print(f"  Entry:     {entry_cond[:80]}...", flush=True)
                    if filter_cond:
                        print(f"  Filter:    {filter_cond[:80]}...", flush=True)
                    if exit_cond:
                        print(f"  Exit:      {exit_cond[:80]}...", flush=True)

                    # Step A2: Self-critique gate — reject fatal DESIGN flaws before
                    # spending code-gen + validation compute. Conservative + fail-open
                    # (see self_critique_thesis); enforces role-prompt design
                    # discipline and never sees scores, so it can't game the validator.
                    if SELF_CRITIQUE_ENABLED:
                        crit = self_critique_thesis(thesis_data, instrument, api_key=self.api_key)
                        _record_critique(thesis_data, instrument, crit)
                        if crit['verdict'] == 'reject':
                            print(f"  ✗ Self-critique rejected: {crit['reason']}", flush=True)
                            results['critiqued_out'] += 1
                            time.sleep(self.min_delay)
                            continue
                        if crit.get('fallback_reject_ignored'):
                            # A judge further down the fallback chain wanted to reject.
                            # It no longer can (see _critique_chain); count it, because
                            # this number is what the gate would have cost if a provider
                            # outage were allowed to change the verdict.
                            print(f"  ⚠ Self-critique: fallback judge rejection IGNORED "
                                  f"({crit.get('served_by')}): {crit['reason']}", flush=True)
                            results['critique_fallback_ignored'] += 1
                        elif crit.get('failed_open'):
                            # A candidate that reached code-gen UNJUDGED. Printing the
                            # same tick as a real pass hid this completely, and it is
                            # what makes a reject-rate reading over-state the gate.
                            print(f"  ⚠ Self-critique UNAVAILABLE — passed WITHOUT judging: {crit['reason']}", flush=True)
                            results['critique_failed_open'] = results.get('critique_failed_open', 0) + 1
                        else:
                            print(f"  ✓ Self-critique passed", flush=True)

                    # Step A3: Data-grounded gate — reject a thesis whose core directional
                    # assumption contradicts the instrument's MEASURED in-sample structure
                    # (e.g. mean-reversion on a positively-autocorrelated series). Conservative
                    # (only strong contradictions) and fail-soft.
                    if FINGERPRINT_ENABLED:
                        try:
                            import fingerprint
                            _fp = fingerprint.compute_fingerprint(
                                instrument, thesis_data.get('timeframe') or 'D')
                            _contra = fingerprint.contradiction(thesis_data, _fp)
                        except Exception:
                            _contra = None
                        if _contra:
                            print(f"  ✗ Contradicts measured structure: {_contra}", flush=True)
                            results['fingerprint_rejected'] += 1
                            time.sleep(self.min_delay)
                            continue

                    # Step A4: Jev near-duplicate triage — the fingerprint guard steps
                    # below cannot see a near-duplicate (same idea, different lookback).
                    # Shadow by default: log every decision, block nothing until the
                    # bands are calibrated against the fingerprint + human labels.
                    _jev_route = None
                    _jev_p = None
                    _jev_match = None
                    _jev_regenerated = False
                    _jev_defect_repaired = False
                    _jev_repair_holdout = False
                    _jev_novelty_holdout = False
                    _def = None
                    if jev_client.JEV_ENABLED:
                        _jev_cands = jev_candidates.shortlist(thesis_data)
                        _def = jev_client.judge_thesis_defects(
                            jev_candidates.thesis_text(thesis_data))
                        if _def.get('available'):
                            _dom = _def.get('dominant_defect')
                            print(f"  · Jev defects: dominant={_dom} probs={_def.get('probs')}",
                                  flush=True)
                            if _dom in jev_client.THESIS_DEFECT_MODES:
                                results['jev_defect_flagged'] += 1
                        else:
                            print(f"  ⚠ Jev defect triage unavailable: {_def.get('error')}", flush=True)
                        _rep = _defect_repair_wanted(_def, None)
                        if _rep and _repair_holdout(_rep):
                            _jev_repair_holdout = True
                            results['jev_repair_holdout'] += 1
                            print(f"  ⊘ Jev {_rep[0]} defect ({_rep[1]:.2f}) — held out of "
                                  f"repair (control)", flush=True)
                        elif _rep:
                            _dom, _dp = _rep
                            _err = (f"DOMINANT DEFECT {_dom} (judge probability {_dp:.2f}): "
                                    + _DEFECT_REPAIR_BRIEF.get(_dom, 'fix the named defect')
                                    + '. Fix only that.')
                            _fixed = _repair_thesis_field(thesis_data, _err, instrument,
                                                         api_key=self.api_key)
                            if _fixed and not _validate_thesis(_fixed):
                                thesis_data = _fixed
                                _jev_defect_repaired = True
                                results['jev_defect_repaired'] += 1
                                strategy_family = thesis_data.get('strategy_family', strategy_family)
                                rationale = thesis_data.get('rationale', rationale)
                                entry_cond = thesis_data.get('entry_condition', '')
                                filter_cond = thesis_data.get('filter_condition', '')
                                exit_cond = thesis_data.get('exit_condition', '')
                                param_hints = thesis_data.get('param_hints', {})
                                print(f"  ✎ Jev {_dom} defect ({_dp:.2f}) — repaired thesis once",
                                      flush=True)
                            else:
                                print(f"  ⚠ Jev {_dom} defect ({_dp:.2f}) repair failed", flush=True)
                        if _jev_cands:
                            _jev = jev_client.judge_duplicate(
                                jev_candidates.thesis_text(thesis_data), _jev_cands)
                            _route, _cid, _p = _jev_dup_route(_jev)
                            _jev_route, _jev_p, _jev_match = _route, _p, _cid
                            _record_jev_triage(thesis_data, instrument, _jev, _route, _cid, _p,
                                               defects=_def)
                            if not _jev.get('available'):
                                print(f"  ⚠ Jev triage unavailable, proceeding: {_jev.get('error')}",
                                      flush=True)
                            elif _route == 'block':
                                _diverged = False
                                if JEV_NOVELTY_REGEN and _novelty_holdout():
                                    _jev_novelty_holdout = True
                                    results['jev_novelty_holdout'] += 1
                                    print(f"  ⊘ Jev near-duplicate of {_cid} (p={_p:.2f}) — "
                                          f"held out of regeneration (control)", flush=True)
                                elif JEV_NOVELTY_REGEN:
                                    _alt = _diverge_thesis(thesis_data, _cid, _p, instrument,
                                                           api_key=self.api_key)
                                    _alt_err = (_validate_thesis(_alt)
                                                if isinstance(_alt, dict) else 'no reply')
                                    if _alt and not _alt_err:
                                        thesis_data = _alt
                                        results['jev_regenerated'] += 1
                                        # code_prompt is built from these locals further
                                        # down, so a diverged thesis MUST refresh them.
                                        strategy_family = thesis_data.get('strategy_family', strategy_family)
                                        rationale = thesis_data.get('rationale', rationale)
                                        entry_cond = thesis_data.get('entry_condition', '')
                                        filter_cond = thesis_data.get('filter_condition', '')
                                        exit_cond = thesis_data.get('exit_condition', '')
                                        param_hints = thesis_data.get('param_hints', {})
                                        _diverged = True
                                        _jev_regenerated = True
                                        print(f"  ↻ Jev near-duplicate of {_cid} (p={_p:.2f}) — "
                                              f"regenerated a different mechanism", flush=True)
                                    else:
                                        print(f"  ⚠ Jev novelty regeneration failed for {_cid} "
                                              f"(p={_p:.2f}): {_alt_err}", flush=True)
                                if not _diverged:
                                    if jev_client.JEV_TRIAGE_MODE == 'enforce':
                                        print(f"  ✗ Jev near-duplicate of {_cid} (p={_p:.2f})", flush=True)
                                        results['near_dup_rejected'] += 1
                                        time.sleep(self.min_delay)
                                        continue
                                    print(f"  ⚠ Jev near-duplicate of {_cid} (p={_p:.2f}) — shadow, NOT blocked",
                                          flush=True)
                                    results['jev_shadow_near_dup'] += 1
                            elif _route == 'review':
                                print(f"  ⚠ Jev near-duplicate review band: {_cid} (p={_p:.2f})",
                                      flush=True)
                                results['jev_review_flagged'] += 1

                    # Step B: Generate code via OpenRouter
                    print(f"  Step B: Generating code (OpenRouter)...", flush=True)

                    code_prompt, _locked_tf, _static_rules = _build_codegen_prompt(
                        thesis_data, instrument)
                    code_result = _codegen_prefetch.pop((iteration, code_prompt), None)
                    if code_result is not None:
                        print("  [Codegen batch] using prefetched candidate", flush=True)

                    # Static rules ride in the system message so the prefix cache holds
                    # them across every call; only the spec varies per strategy.
                    # The output-format header (fenced blocks vs DeepSeek JSON mode)
                    # is chosen per-model inside generate_code_via_openrouter.
                    if code_result is None:
                        code_result = generate_code_via_openrouter(
                            code_prompt,
                            system_prompt=(_static_rules if _static_rules else None),
                        )

                    if not code_result['success']:
                        print(f"  ✗ Code generation error: {code_result['error']}")
                        results['errors'] += 1
                        time.sleep(self.min_delay)
                        continue

                    candidate = code_result['candidate']
                    candidate['_model_meta'] = {**thesis_data.get('_model_meta', {}), **candidate.get('_model_meta', {})}

                    # Fill in fields that the model no longer returns (we set them from thesis)
                    candidate['strategy_id'] = self._generate_strategy_id(
                        instrument.lower().replace('_', ''), iteration
                    )
                    candidate['instrument'] = instrument
                    candidate.setdefault('rationale', rationale)
                    _thesis_instrument2 = _parse_instrument2(thesis_data.get('instrument2'))
                    if _thesis_instrument2:
                        candidate['instrument2'] = _thesis_instrument2
                    _TF_MAP = {
                        '1H': 'H1', '4H': 'H4', '1D': 'D', '1W': 'W',
                        '30M': 'M30', '30m': 'M30', '1h': 'H1', '4h': 'H4',
                        'd': 'D', 'w': 'W', 'daily': 'D', 'weekly': 'W',
                        'hourly': 'H1', '1hour': 'H1', '4hour': 'H4',
                    }
                    # Force timeframe to match the thesis (_locked_tf).
                    # The code generator sometimes drifts (e.g. thesis says D, code returns H1)
                    # which breaks strategies that use lookbacks designed for daily bars.
                    code_tf_raw = candidate.get('timeframe', '')
                    code_tf_norm = _TF_MAP.get(code_tf_raw, code_tf_raw)
                    if code_tf_norm and code_tf_norm != _locked_tf and code_tf_norm in ('M30', 'H1', 'H4', 'D', 'W'):
                        print(f"  ↳ TF override: code returned '{code_tf_norm}' → forcing to thesis TF '{_locked_tf}'", flush=True)
                    tf = _locked_tf  # authoritative: always use thesis timeframe
                    candidate['timeframe'] = tf

                    fidelity = _fidelity_verdict(
                        thesis_data, candidate, instrument, api_key=self.api_key)
                    if fidelity['verdict'] == 'reject':
                        print(f"  ! Code/thesis mismatch: {fidelity['reason']} — regenerating once", flush=True)
                        _record_codegen_fidelity(thesis_data, candidate, instrument, fidelity, 'first')
                        fidelity_prompt = (
                            code_prompt
                            + "\n\nThe previous code was rejected for this thesis mismatch: "
                            + fidelity['reason']
                            + "\nRegenerate from the approved thesis. Do not invent any entry, regime gate, or exit."
                        )
                        # Carry the static rules here too: `_static_rules` is the
                        # system half of codegen.md (the (df, params) contract, the
                        # two-fenced-block format, the column rules) and this path used
                        # to send the user prompt alone. Measured 2026-09-18: every
                        # contract-violation error family (window typed as dict,
                        # "takes N positional argument", never-references-price) came
                        # from the repair paths, not from the initial generation.
                        fidelity_result = generate_code_via_openrouter(
                            fidelity_prompt,
                            system_prompt=(_static_rules if _static_rules else None),
                        )
                        if not fidelity_result['success']:
                            print(f"  ✗ Fidelity retry error: {fidelity_result['error']}", flush=True)
                            _record_codegen_fidelity(thesis_data, {}, instrument,
                                                     {'reason': fidelity_result['error']}, 'retry_error')
                            results['errors'] += 1
                            continue
                        _saved_meta = candidate.get('_model_meta', {}).copy()
                        _saved_i2 = _parse_instrument2(candidate.get('instrument2'))
                        candidate = fidelity_result['candidate']
                        candidate['_model_meta'] = {**_saved_meta, **candidate.get('_model_meta', {}), 'repair': 'fidelity'}
                        candidate['strategy_id'] = self._generate_strategy_id(
                            instrument.lower().replace('_', ''), iteration)
                        candidate['instrument'] = instrument
                        candidate['rationale'] = rationale
                        candidate['timeframe'] = tf
                        if _thesis_instrument2:
                            candidate['instrument2'] = _thesis_instrument2
                        elif _saved_i2 and not _parse_instrument2(candidate.get('instrument2')):
                            candidate['instrument2'] = _saved_i2
                        fidelity = _fidelity_verdict(
                            thesis_data, candidate, instrument, api_key=self.api_key)
                        if fidelity['verdict'] == 'reject':
                            print(f"  ✗ Fidelity retry rejected: {fidelity['reason']}", flush=True)
                            _record_codegen_fidelity(thesis_data, candidate, instrument, fidelity,
                                                     'retry', repaired=False)
                            # Counted as a subset of errors (so the batch accounting
                            # invariant still holds), but this is the ONLY number that
                            # says a thesis was LOST to a code/thesis mismatch.
                            results['fidelity_rejected'] += 1
                            results['errors'] += 1
                            continue
                        _record_codegen_fidelity(thesis_data, candidate, instrument, fidelity,
                                                 'retry', repaired=True)

                # Normalize param_grid: some models return a list instead of dict
                if not _normalize_param_grid(candidate):
                    results['errors'] += 1
                    continue

                # Step 4: Validate candidate structure
                required = ['strategy_id', 'code', 'param_grid', 'rationale', 'timeframe']
                missing = [k for k in required if k not in candidate]
                if missing:
                    print(f"  ✗ Missing keys: {missing}")
                    results['errors'] += 1
                    continue

                # REGENERATE ONCE on a grid-shape violation (2026-08-03), mirroring
                # the fidelity retry above. This was the single most wasteful reject
                # in the funnel: 479 violations in 54 batches, each destroying a whole
                # iteration 1:1, and 362 of them were "too many params" — a limit that
                # codegen.md never stated until today. Unlike a thesis or signal
                # failure this is PURE FORMAT: the strategy may be fine and only its
                # param_grid is malformed, so telling the model the exact violation
                # and asking again is very likely to succeed. Retry ONCE only; a
                # second failure abandons the iteration exactly as before.
                grid_err = _validate_param_grid_shape(candidate['param_grid'])
                if grid_err:
                    print(f"  ! {grid_err} — regenerating once", flush=True)
                    grid_prompt = (
                        code_prompt
                        + f"\n\nThe previous code was REJECTED: {grid_err}. "
                        + "param_grid must have AT MOST 4 KEYS and AT MOST 200 total "
                        + "combinations. Keep the same strategy logic — do not change the "
                        + "entry, filter or exit. Reduce the GRID only: drop the least "
                        + "important parameters (hard-code them as constants inside "
                        + "generate_signals) and/or shorten the value lists."
                    )
                    grid_retry = generate_code_via_openrouter(
                        grid_prompt,
                        system_prompt=(_static_rules if _static_rules else None),
                    )
                    grid_cand = grid_retry.get('candidate') if grid_retry.get('success') else None
                    if grid_cand is not None:
                        _normalize_param_grid(grid_cand)
                    grid_err2 = (_validate_param_grid_shape(grid_cand.get('param_grid'))
                                 if grid_cand is not None
                                 else 'grid retry produced no candidate')
                    if grid_err2:
                        print(f"  ✗ {grid_err2} (after retry)")
                        results['failed'].append(candidate.get('strategy_id', 'unknown'))
                        time.sleep(self.min_delay)
                        continue
                    _saved_meta = candidate.get('_model_meta', {}).copy()
                    _saved_i2 = _parse_instrument2(candidate.get('instrument2'))
                    candidate = grid_cand
                    candidate['_model_meta'] = {**_saved_meta,
                                                **candidate.get('_model_meta', {}),
                                                'repair': 'param_grid'}
                    candidate['strategy_id'] = self._generate_strategy_id(
                        instrument.lower().replace('_', ''), iteration)
                    candidate['timeframe'] = tf
                    if _thesis_instrument2:
                        candidate['instrument2'] = _thesis_instrument2
                    elif _saved_i2 and not _parse_instrument2(candidate.get('instrument2')):
                        candidate['instrument2'] = _saved_i2
                    print(f"  ✓ grid repaired: {len(candidate['param_grid'])} params", flush=True)

                candidate['instrument'] = instrument

                # Override rationale with the approved thesis (keeps LLM honest)
                candidate['rationale'] = rationale

                # Step 5b: Validate code quality (with simple strategy enforcement)
                # Retry with SAME thesis anchored (prevents drift to new ideas)
                code_err, cleaned_code = _validate_code(
                    candidate['code'], param_grid=candidate.get('param_grid'))
                if code_err:
                    # Retry once with feedback - keep same thesis
                    print(f"  ! Code issue: {code_err}, retrying...")

                    # Extract the specific broken line for targeted feedback
                    _is_bool_err = '"and"/"or"' in code_err or 'mixed "&"' in code_err
                    broken_line_example = ''
                    _lnum_match = re.search(r'line (\d+):', code_err) if 'line' in code_err else None
                    if _lnum_match:
                        _lnum = int(_lnum_match.group(1)) - 1
                        _code_lines = candidate['code'].split('\n')
                        if 0 <= _lnum < len(_code_lines):
                            broken_line_example = f"\nBROKEN LINE {_lnum+1}: {_code_lines[_lnum].strip()}\n"
                            if _is_bool_err:
                                broken_line_example += (
                                    "FIXED EXAMPLE: replace every ` and ` with ` & ` and every ` or ` with ` | `\n"
                                    "  BAD:  long_signal = long_entry and uptrend and vol_ok\n"
                                    "  GOOD: long_signal = (long_entry) & (uptrend) & (vol_ok)\n"
                                )

                    if _is_bool_err:
                        fix_guidance = """BROKEN CODE (fix ALL occurrences of 'and'/'or' between pandas Series):
CRITICAL FIX REQUIRED — For every line that combines pandas Series with boolean logic:
  REPLACE every Python `and` with `&` (wrapped in parentheses)
  REPLACE every Python `or` with `|` (wrapped in parentheses)
  NEVER use Python `and`/`or` between pandas Series — it raises ValueError at runtime.

Examples:
  BAD:  entry = (rsi < 30) and (close > ema)       → ValueError
  GOOD: entry = (rsi < 30) & (close > ema)         → correct
  BAD:  sig = long_entry and uptrend and vol_ok     → ValueError
  GOOD: sig = (long_entry) & (uptrend) & (vol_ok)  → correct"""
                    else:
                        fix_guidance = """BROKEN CODE (fix exactly the reported error, change nothing else):
The code is linted with ruff (F/E9 except F401/F841: syntax errors, undefined names,
duplicate definitions). Define every variable/name you use, fix the reported diagnostic
directly, and keep the strategy logic identical."""

                    fix_prompt = f"""The previous code had this error: {code_err}
{broken_line_example}
{fix_guidance}

BROKEN CODE:
{candidate['code']}

THESIS (DO NOT CHANGE):
- Strategy Family: {strategy_family}
- Rationale: {rationale}"""

                    fix_result = generate_code_via_openrouter(
                        fix_prompt,
                        system_prompt=(_static_rules if _static_rules else None),
                    )
                    if fix_result['success'] and fix_result['candidate']:
                        _saved_sid = candidate.get('strategy_id')
                        _saved_meta = candidate.get('_model_meta', {}).copy()
                        _saved_i2 = _parse_instrument2(candidate.get('instrument2'))
                        candidate = fix_result['candidate']
                        candidate['_model_meta'] = {**_saved_meta, **candidate.get('_model_meta', {}), 'repair': 'code_validate'}
                        if _saved_sid:
                            candidate['strategy_id'] = _saved_sid
                        candidate['instrument'] = instrument
                        # Restore approved thesis and lock timeframe to _locked_tf
                        candidate['rationale'] = rationale
                        candidate['timeframe'] = _locked_tf  # never trust retry's TF
                        if _thesis_instrument2:
                            candidate['instrument2'] = _thesis_instrument2
                        elif _saved_i2 and not _parse_instrument2(candidate.get('instrument2')):
                            candidate['instrument2'] = _saved_i2
                        if not _normalize_param_grid(candidate):
                            results['errors'] += 1
                            continue
                        grid_err_cv = _validate_param_grid_shape(candidate.get('param_grid'))
                        if grid_err_cv:
                            print(f"  ✗ Retry grid error: {grid_err_cv}")
                            results['errors'] += 1
                            continue
                        code_err, cleaned_code = _validate_code(
                            candidate['code'], param_grid=candidate.get('param_grid'))
                        if code_err:
                            print(f"  ✗ Retry failed: {code_err}")
                            results['errors'] += 1
                            continue
                        # Use cleaned code
                        candidate['code'] = cleaned_code
                    else:
                        print(f"  ✗ Retry error: {fix_result.get('error', 'failed')}")
                        results['errors'] += 1
                        continue
                else:
                    candidate['code'] = cleaned_code

                # Step 4c: Quick signal sanity check on real data.
                # Infer archetype from the code — the LLM's self-reported tag is
                # unreliable, and a mis-tagged macro strategy skips macro
                # injection and KeyErrors on us10y/fed_rate.
                _reconcile_pair_metadata(candidate)
                # DEFINITIVE pair guard (code-level): the thesis text guard misses
                # cases where the model describes a pair in PROSE ('nat gas / crude
                # ratio') with a non-cross-market family, and code-gen then
                # introduces close_leg2 on its own. _infer_archetype reads the CODE,
                # so archetype=='pair' here means the code truly needs a second leg.
                # Without instrument2 it always aborts at 'No valid data' — skip and
                # regenerate instead of wasting a full validation.
                if candidate['archetype'] == 'pair' and not _parse_instrument2(candidate.get('instrument2'), primary=instrument):
                    _i2 = _infer_instrument2(
                        (candidate.get('rationale', '') or '') + ' ' + (candidate.get('code', '') or ''),
                        instrument)
                    if _i2:
                        candidate['instrument2'] = _i2
                        print(f"  ↳ pair auto-assigned instrument2={_i2} (model omitted it)", flush=True)
                    else:
                        print(f"  ✗ Pair code uses close_leg2, no instrument2 and no natural "
                              f"partner for {instrument} — skipping", flush=True)
                        results['guarded'] += 1
                        time.sleep(self.min_delay)
                        continue
                # Calendar/event columns are DAY-resolution — on WEEKLY bars a
                # candle spans 5 days so ~48% of weeks contain an event and `dow`
                # is meaningless (this was the event family's 72%-weekly / 0-pass
                # bug). The forced-slot pin catches FORCED calendar/event, but a
                # SPONTANEOUS one (model chose the columns on a free W slot) reaches
                # here. Code-level catch (archetype read from the code): force daily.
                if candidate['archetype'] in ('calendar', 'news') and tf == 'W':
                    print(f"  ↳ {candidate['archetype']} archetype on weekly — day-resolution "
                          f"columns break on W bars; forcing to daily", flush=True)
                    tf = 'D'; _locked_tf = 'D'; candidate['timeframe'] = 'D'
                sig_err = _validate_basic_signals(
                    candidate['code'], candidate['param_grid'],
                    instrument=instrument, timeframe=tf,
                    archetype=candidate['archetype'],
                    instrument2=candidate.get('instrument2'),
                    prune_grid=True,
                )
                if sig_err:
                    if not SIGNAL_RETRY_ENABLED:
                        print(f"  ✗ Signal check failed: {sig_err} — skipping (SIGNAL_RETRY_ENABLED=0)",
                              flush=True)
                        if sig_err.startswith('only '):
                            results['failed'].append(
                                candidate.get('strategy_id', 'unknown'))
                        else:
                            results['errors'] += 1
                        continue
                    print(f"  ! Signal check failed: {sig_err} — retrying with looser params")
                    loose_prompt = f"""The previous strategy fired {sig_err} in 6 months of daily bars — the entry conditions are too restrictive.

THESIS (keep):
- Instrument: {instrument}
- Family: {strategy_family}
- Rationale: {rationale}
- Entry: {entry_cond}
- Filter: {filter_cond}
- Exit: {exit_cond}

BROKEN CODE (fires too rarely):
{candidate['code']}

MANDATORY FIX:
1. Make the LOOSEST param combo fire at least 15 signals in 6 months:
   - Lower any ADX threshold to 15 or less in the smallest param_grid value
   - Widen any percentile/quantile to 70th percentile or lower
   - Reduce any autocorrelation/kurtosis threshold by at least 50%
   - Reduce any rolling window by 50% in the smallest value
2. Put the LOOSEST threshold FIRST in every param_grid list
3. Never AND more than 2 conditions simultaneously in the entry signal"""
                    sig_fix = generate_code_via_openrouter(
                        loose_prompt,
                        system_prompt=(_static_rules if _static_rules else None),
                    )
                    if sig_fix['success'] and sig_fix['candidate']:
                        _saved_sid = candidate.get('strategy_id')
                        _saved_meta = candidate.get('_model_meta', {}).copy()
                        # instrument2 (pair archetype) is not derivable from the
                        # code, so carry it over the regenerated candidate.
                        _saved_instrument2 = _parse_instrument2(candidate.get('instrument2'))
                        candidate = sig_fix['candidate']
                        candidate['_model_meta'] = {**_saved_meta, **candidate.get('_model_meta', {}), 'repair': 'signal'}
                        if _saved_sid:
                            candidate['strategy_id'] = _saved_sid
                        candidate['instrument'] = instrument
                        candidate['rationale'] = rationale
                        candidate['timeframe'] = _locked_tf
                        if _thesis_instrument2:
                            candidate['instrument2'] = _thesis_instrument2
                        elif _saved_instrument2 and not _parse_instrument2(candidate.get('instrument2')):
                            candidate['instrument2'] = _saved_instrument2
                        if not _normalize_param_grid(candidate):
                            results['errors'] += 1
                            continue
                        grid_err_sig = _validate_param_grid_shape(candidate.get('param_grid'))
                        if grid_err_sig:
                            print(f"  ✗ Signal retry grid error: {grid_err_sig}")
                            results['errors'] += 1
                            continue
                        # Re-check code quality
                        code_err2, cleaned_code2 = _validate_code(
                            candidate['code'], param_grid=candidate.get('param_grid'))
                        if code_err2:
                            print(f"  ✗ Signal retry code error: {code_err2}")
                            results['errors'] += 1
                            continue
                        candidate['code'] = cleaned_code2
                        # Re-infer archetype from the regenerated code (the loose
                        # retry doesn't ask for it; the code is authoritative).
                        _reconcile_pair_metadata(candidate)
                        if candidate['archetype'] == 'pair' and not _parse_instrument2(candidate.get('instrument2'), primary=instrument):
                            _i2_retry = _infer_instrument2(
                                (candidate.get('rationale', '') or '') + ' ' + (candidate.get('code', '') or ''),
                                instrument)
                            if _i2_retry:
                                candidate['instrument2'] = _i2_retry
                            else:
                                print(f"  ✗ Signal retry pair code missing instrument2 for {instrument} — skipping",
                                      flush=True)
                                results['guarded'] += 1
                                time.sleep(self.min_delay)
                                continue
                        if candidate['archetype'] in ('calendar', 'news') and tf == 'W':
                            print(f"  ↳ Signal retry {candidate['archetype']} on weekly — forcing to daily",
                                  flush=True)
                            tf = 'D'; _locked_tf = 'D'; candidate['timeframe'] = 'D'
                        # Re-check signals
                        sig_err2 = _validate_basic_signals(
                            candidate['code'], candidate['param_grid'],
                            instrument=instrument, timeframe=tf,
                            archetype=candidate.get('archetype', 'standard'),
                            instrument2=candidate.get('instrument2'),
                            prune_grid=True,
                        )
                        if sig_err2:
                            print(f"  ✗ Signal retry still failed: {sig_err2}")
                            # "only N signals" means the strategy is too
                            # restrictive to trade — that is a validation
                            # failure, not a crash. Only genuine runtime errors
                            # ("runtime error: ...") count toward the error rate.
                            if sig_err2.startswith('only '):
                                results['failed'].append(
                                    candidate.get('strategy_id', 'unknown'))
                            else:
                                results['errors'] += 1
                            continue
                        print(f"  ✓ Signal retry passed", flush=True)
                    else:
                        print(f"  ✗ Signal retry error: {sig_fix.get('error', 'failed')}")
                        results['errors'] += 1
                        continue

                # Step 5: Check fingerprint dedup
                dup_status = self._check_duplicate(candidate)
                if dup_status:
                    print(f"  ✗ Duplicate fingerprint (status: {dup_status})")
                    results['failed'].append(candidate.get('strategy_id', 'unknown'))
                    time.sleep(self.min_delay)
                    continue

                candidate['instrument'] = instrument
                # Set HERE, after every code-gen repair path — a repair replaces
                # `candidate` wholesale, so an earlier assignment is discarded.
                candidate['academic_anomaly'] = academic_anomaly
                candidate['slot_label'] = slot_label

                print(f"  Strategy: {candidate['strategy_id']}")
                print(f"  Rationale: {candidate.get('rationale', 'none')}")

                # Step 7: Save candidate
                json_path = self._save_candidate(candidate, iteration)
                print(f"  Saved to: {json_path}")
                # Link the Jev decision (or its absence) to this strategy_id, so
                # re-rolled vs untouched cohorts can be scored separately later.
                # Skip when JEV_ENABLED=0 to avoid appending null-filled rows forever.
                if jev_client.JEV_ENABLED:
                    _record_jev_outcome(candidate.get('strategy_id', ''), instrument,
                                        thesis_data, _jev_route, _jev_p, _jev_match,
                                        _jev_regenerated, _def, _jev_defect_repaired,
                                        _jev_repair_holdout, _jev_novelty_holdout)

                # Step 8: Validate — hybrid: dispatch a share to ds81 worker and
                # keep processing the loop here; drain completed futures below.
                print(f"  Validating...")
                _use_remote = (REMOTE_VALIDATE_RATIO > 0
                               and random.random() < REMOTE_VALIDATE_RATIO)
                if _use_remote:
                    if _remote_executor is None:
                        from concurrent.futures import ThreadPoolExecutor
                        _remote_executor = ThreadPoolExecutor(max_workers=REMOTE_VALIDATE_CONCURRENCY)
                    print(f"  [Remote] dispatched to ds81 worker", flush=True)
                    _pending_remote.append(
                        (_remote_executor.submit(self._remote_validate_call,
                                                 dict(candidate),
                                                 _batch_validator_hash),
                         dict(candidate)))
                    time.sleep(self.min_delay)
                    continue
                passed, message = self._validate_candidate(candidate)
                self._finish_validation(candidate, passed, message, results)
                # Rate limit
                time.sleep(self.min_delay)

            except Exception as e:
                # The message alone was not enough to find this: it fired 1-3
                # times per batch (up to 6% of a batch's slots) and the traceback
                # was never printed, so the cause stayed invisible for days. Print
                # it; trim to the last frame so the log does not balloon.
                _tb = traceback.format_exc().strip().split('\n')
                print(f"  ❌ Iteration {iteration} crashed: {e}")
                print("  " + " | ".join(x.strip() for x in _tb[-4:]))
                print("  Continuing to next iteration...")
                results['errors'] += 1
                time.sleep(self.min_delay)
                continue

        _drain_remote(True)
        if _remote_executor is not None:
            _remote_executor.shutdown(wait=False)
        # Meta-review trigger, moved here from inside the loop (2026-08-03).
        # WHY END-OF-BATCH: theses are generated UP FRONT per batch, so a directive
        # written mid-batch cannot affect the batch producing it — only the next one.
        # The old site fired on `len(results['failed']) == 15` from INSIDE the
        # validation else-branch, which broke two ways. (1) EXACT EQUALITY at ONE of
        # FOUR append sites: results['failed'] is also appended in three earlier
        # paths that never ran this check, so a batch crossing 15 via one of those
        # skipped the trigger entirely — measured 2026-08-03, it fired on only 8 of
        # 51 batches despite most of them exceeding 15 failures. (2) It silently
        # STOPPED FIRING when the failure count fell below 15: adding the exit-
        # mechanism rule to _validate_thesis meant more theses are rejected before
        # they reach validation (batch-stage validity ran 14-17 of 20), so the
        # counted failures dropped from ~19 to 10-12 and the directive loop went
        # dead with nothing to indicate it. A >= threshold checked once, after the
        # loop, cannot be skipped by an append site and does not depend on the
        # funnel's shape.
        # A chain A/B FREEZES the directives. run_meta_review() rewrites the
        # <!-- RESEARCH_PHASE --> block inside thesis.md, which _load_thesis splices into
        # every thesis prompt — so letting it fire mid-experiment changes what BOTH arms
        # are asked to produce, part-way through. It did exactly that on 2026-08-11 at
        # 13:07 (between batches 6 and 7) and contaminated the first thesis A/B: the edit
        # is never committed, so git_sha reported the run as unchanged throughout. The
        # gen_sha content hash now DETECTS it; this skip is what PREVENTS it.
        ab_reasons = []
        try:
            import meta_review
            ab_reasons = meta_review.active_ab_flags(_AB_STATE)
        except Exception as e:
            print(f"  Meta-review import/freeze check skipped: {e}")
            meta_review = None
        ab_frozen = bool(ab_reasons)
        # Saturation damp: recompute which bucket/instrument has been passing a
        # lot in the recent window, so the NEXT batch's schedule spreads out.
        # Unconditional (not tied to the 15-failure meta-review trigger) because
        # it only affects selection, not prompts. Frozen during a generation A/B
        # for the same reason the directive is: moving the instrument/family mix
        # between arms confounds the comparison.
        if not ab_frozen and meta_review is not None:
            try:
                meta_review.write_saturation()
            except Exception as e:
                print(f"  Saturation update skipped: {e}")
        if ab_frozen and len(results['failed']) >= META_REVIEW_MIN_FAILURES:
            print(f"\n[Meta-Review] FROZEN ({', '.join(ab_reasons)}) — a generation A/B "
                  f"is active, so the research directives must not move mid-experiment "
                  f"({len(results['failed'])} failures would otherwise have triggered a rewrite).")
        elif len(results['failed']) >= META_REVIEW_MIN_FAILURES and meta_review is not None:
            print(f"\n[Meta-Review] {len(results['failed'])} failures this batch "
                  f"(>= {META_REVIEW_MIN_FAILURES}), generating new directive...")
            try:
                meta_review.run_meta_review()
            except Exception as e:
                print(f"  Meta-review error: {e}")
        elif meta_review is not None:
            print(f"\n[Meta-Review] skipped — {len(results['failed'])} failures "
                  f"< {META_REVIEW_MIN_FAILURES}")

        # Final summary
        elapsed = time.time() - start
        results['duration_seconds'] = elapsed

        print(f"\n{'='*70}")
        print(f"Auto Research Complete")
        print(f"{'='*70}")
        print(f"  Iterations:     {results['iterations']}")
        print(f"  Passed:         {len(results['passed'])}")
        for pid in results['passed']:
            print(f"    ✓ {pid}")
        print(f"  Failed:         {len(results['failed'])}")
        print(f"  Self-critiqued: {results['critiqued_out']}  (design-gated pre-codegen)")
        print(f"  Struct-rejected:{results['fingerprint_rejected']}  (contradicted measured structure)")
        print(f"  Jev near-dup:   {results['near_dup_rejected']} blocked | "
              f"{results['jev_shadow_near_dup']} shadow-would-block | "
              f"{results['jev_review_flagged']} review-band (mode={jev_client.JEV_TRIAGE_MODE})")
        print(f"  Jev defects:    {results['jev_defect_flagged']} theses with a named dominant defect (shadow)")
        print(f"  Jev novelty:    {results['jev_regenerated']} theses re-rolled to a different mechanism")
        print(f"  Jev repair:     {results['jev_defect_repaired']} theses repaired on a named defect")
        print(f"  Jev repair ctrl:{results['jev_repair_holdout']} flagged theses held out unrepaired (control)")
        print(f"  Jev regen ctrl: {results['jev_novelty_holdout']} near-dups held out of regeneration (control)")
        print(f"  Guarded:        {results['guarded']}  (deterministic pre-validation skips: bleed / pair-no-instrument2)")
        print(f"  Errors:         {results['errors']}")
        # The gate that actually READ the code. Booked as `errors` until
        # 2026-09-16, so a fidelity regression was indistinguishable from an API
        # failure. A thesis is lost only when the one repair attempt also fails.
        print(f"  Fidelity-lost:  {results.get('fidelity_rejected', 0)}  (code/thesis mismatch, subset of Errors; "
              f"{results.get('critique_fallback_ignored', 0)} fallback-judge reject(s) ignored)")
        if results.get('critique_failed_open'):
            print(f"  (critique failed OPEN ↑ unjudged: {results['critique_failed_open']} — "
                  f"a reject-rate reading over these theses is meaningless)")
        # iterations = passed + failed + self-critiqued + struct-rejected + guarded + errors
        _accounted = (len(results['passed']) + len(results['failed'])
                      + results['critiqued_out'] + results['fingerprint_rejected']
                      + results['guarded'] + results['errors'])
        if _accounted != results['iterations']:
            print(f"  (note: {results['iterations'] - _accounted} iteration(s) "
                  f"unaccounted — e.g. target-reached early stop)")
        print(f"  Duration:       {elapsed:.0f}s")
        print(f"{'='*70}\n")

        # Telegram batch-complete notification. Wrapped so a notify failure
        # (bad token / Telegram 4xx) never breaks the batch — same pattern as
        # the per-strategy notify above.
        try:
            notify_research_complete(
                iterations=results['iterations'],
                passed=results['passed'],
                failed=len(results['failed']),
                errors=results['errors'],
                duration=elapsed,
                critiqued_out=results['critiqued_out'],
                fingerprint_rejected=results['fingerprint_rejected'],
                guarded=results['guarded'],
            )
        except Exception as _tg_e:
            print(f"  [Telegram] batch-complete notify failed: {_tg_e}", flush=True)

        return results


# ============================================================================
# CLI
# ============================================================================

def main():
    parser = argparse.ArgumentParser(
        description='Auto Research: Automated strategy generation + validation loop'
    )
    parser.add_argument(
        '--target', type=int, default=3,
        help='Stop after N strategies pass validation (default: 3)'
    )
    parser.add_argument(
        '--max-iter', type=int, default=30,
        help='Maximum LLM calls before giving up (default: 30)'
    )
    parser.add_argument(
        '--instrument', type=str, default=','.join(AutoResearcher.DEFAULT_INSTRUMENT_POOL),
        help='Instrument(s) to cycle through (default: all 11 in pool). Use commas for subset, e.g. EUR_USD,XAU_USD'
    )
    parser.add_argument(
        '--model', type=str, default=DEFAULT_MODEL,
        help=f'OpenRouter model (default: {DEFAULT_MODEL})'
    )
    parser.add_argument(
        '--temperature', type=float, default=0.7,
        help='LLM temperature (default: 0.7)'
    )
    parser.add_argument(
        '--api-key', type=str, default=None,
        help='OpenRouter API key (or set OPENROUTER_API_KEY env var)'
    )
    args = parser.parse_args()

    api_key = args.api_key or OPENROUTER_API_KEY
    # Chains are provider-prefixed (ninerouter:/deepseek:/alibaba:...), so a bare
    # OPENROUTER_API_KEY is no longer the only way to start. Gate on ANY key.
    if not any((api_key, NINEROUTER_KEY, DEEPSEEK_KEY, ALIBABA_KEY, BYTEPLUS_KEY,
                CLINE_KEY, OPENCODE_KEY)):
        print("ERROR: no provider API key set (OPENROUTER_API_KEY, NINEROUTER_API_KEY, ...).")
        sys.exit(1)

    # A/B test: alternate the whole DATA-DRIVEN generation package per batch, so a
    # DRIVEN batch (fingerprint + exploit slots) is compared against a NORMAL batch
    # (the original pure-random rotation) interleaved over the same hours/instruments.
    if os.environ.get('AB_TEST_FINGERPRINT', '0').strip() == '1':
        global FINGERPRINT_ENABLED, EXPLOIT_ENABLED
        arm = _ab_select_fingerprint_arm()        # True = DRIVEN, False = NORMAL baseline
        FINGERPRINT_ENABLED = arm
        EXPLOIT_ENABLED = arm
        print(f"  [A/B] batch arm: "
              f"{'DRIVEN (fingerprint + exploit slots)' if arm else 'NORMAL (pure random baseline)'}",
              flush=True)

    # Chain-head A/B: swap the head of one model chain for this batch (AB_TEST_CHAIN).
    _ab_novelty_arm()      # no-op unless AB_TEST_NOVELTY_AVOID=1 (sets _AB_STATE itself)
    _ab_thesis_quality_arm()   # no-op unless AB_TEST_THESIS_QUALITY=1
    _ab_arm = _ab_chain_arm()
    if _ab_arm is not None:
        _ab_apply_arm(_ab_arm)
        # args.model defaulted to DEFAULT_MODEL when the parser was built, i.e. BEFORE the
        # swap. It is only ever printed (self.model is never called with), but a banner
        # naming the control model on a challenger batch would actively mislead the dry
        # run, so keep it truthful.
        if _ab_arm['chain'] == 'thesis':
            args.model = _ab_arm['model']

    instruments = [i.strip() for i in args.instrument.split(',')]

    ar = AutoResearcher(
        instruments=instruments,
        model=args.model,
        api_key=api_key,
        temperature=args.temperature,
    )

    results = ar.run(
        target_passed=args.target,
        max_iterations=args.max_iter,
    )

    # Exit code: 0 if target reached, 2 if exhausted iterations
    sys.exit(0 if results['passed'] else 2)


if __name__ == '__main__':
    main()
