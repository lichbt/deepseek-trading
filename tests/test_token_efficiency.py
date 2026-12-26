"""Tests for token-efficiency changes across auto_research, meta_review, and llm_prices."""
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / 'scripts'))

import auto_research as ar
import llm_prices as lp
import meta_review as mr
import token_budget as tb


class TestThesisRulesCacheStability:
    """RESEARCH_PHASE must live only in the user message, never in batch_system."""

    def test_get_thesis_rules_strips_research_phase_block(self):
        rules = ar._get_thesis_rules()
        assert 'RESEARCH_PHASE_START' not in rules
        assert 'RESEARCH_PHASE_END' not in rules
        assert '## Current Research Directives' not in rules

    def test_directive_rewrite_does_not_mutate_thesis_rules(self, tmp_path, monkeypatch):
        fake_md = tmp_path / 'thesis.md'
        base = (
            "# Rules\nStatic body.\n\n"
            "## Current Research Directives\n"
            "<!-- RESEARCH_PHASE_START -->\n"
            "{directive}\n"
            "<!-- RESEARCH_PHASE_END -->\n"
        )
        fake_md.write_text(base.format(directive='- Directive A'))
        monkeypatch.setattr(ar, '__file__', str(tmp_path / 'auto_research.py'))
        r1 = ar._get_thesis_rules()
        p1 = ar._get_research_phase()

        fake_md.write_text(base.format(directive='- Completely different directive B'))
        r2 = ar._get_thesis_rules()
        p2 = ar._get_research_phase()

        assert r1 == r2, 'system prompt must remain byte-identical across directive edits'
        assert p1 == '- Directive A'
        assert p2 == '- Completely different directive B'


class TestThesisBatchChunkingAndWarmup:
    def test_default_chunk_size_avoids_one_item_tail_for_31_slots(self):
        assert ar._thesis_chunk_size() == 8
        # 31 slots -> 8 + 8 + 8 + 7 (4 balanced chunks, no 1-item remainder)
        sizes = [len(range(31)[i:i + ar._thesis_chunk_size()])
                 for i in range(0, 31, ar._thesis_chunk_size())]
        assert sizes == [8, 8, 8, 7]

    def test_thesis_batch_warms_first_chunk_before_parallel_rest(self, monkeypatch):
        events = []
        lock = threading.Lock()

        def fake_call(system_prompt=None, user_prompt=None, **kw):
            with lock:
                idx = len([e for e in events if e[0] == 'start'])
                events.append(('start', idx))
            if idx == 0:
                time.sleep(0.05)
            with lock:
                events.append(('end', idx))
            n_items = user_prompt.count('Instrument=')
            return {
                'success': True,
                'candidate': [{
                    'instrument': 'EUR_USD',
                    'strategy_family': 'regime',
                    'timeframe': 'D',
                    'rationale': 'EUR_USD breakout persists on trend continuation.',
                    'entry_condition': 'go LONG when close > high.shift(1).rolling(20).max()',
                    'filter_condition': 'ADX(14) > 20',
                    'exit_condition': 'exit when close < low.shift(1).rolling(10).min()',
                    'param_hints': {'lookback': [10, 20]},
                }] * n_items,
                'error': None,
            }

        monkeypatch.setenv('THESIS_CACHE_WARMUP', '1')
        monkeypatch.setenv('THESIS_CONCURRENCY', '4')
        monkeypatch.setattr(ar, 'call_openrouter', fake_call)
        monkeypatch.setattr(ar, '_chain_order', lambda models: list(models)[:1])
        monkeypatch.setattr(ar, '_fp_compact', lambda *a, **k: '')
        ar._generate_thesis_batch(['EUR_USD'] * 24, 24)

        # Chunk 0 must finish BEFORE chunk 1 even starts (prefix cache warmed).
        end0 = events.index(('end', 0))
        start1 = events.index(('start', 1))
        assert end0 < start1, f'chunk 0 did not finish before chunk 1 started: {events}'


class TestCodegenPrefetchWarmup:
    def test_prefetch_warms_first_group_before_parallel_rest(self, monkeypatch):
        events = []
        lock = threading.Lock()

        def fake_batch(prompts, system_prompt=None):
            with lock:
                idx = len([e for e in events if e[0] == 'start'])
                events.append(('start', idx))
            if idx == 0:
                time.sleep(0.05)
            with lock:
                events.append(('end', idx))
            return {
                'success': True,
                'candidates': [{'code': 'def generate_signals(df, p): return 0',
                                'param_grid': {'n': [10]},
                                'archetype': 'standard'} for _ in prompts],
                'error': None,
            }

        thesis = {
            'instrument': 'EUR_USD',
            'strategy_family': 'regime',
            'timeframe': 'D',
            'rationale': 'EUR_USD breakout persists on trend continuation.',
            'entry_condition': 'go LONG when close > high.shift(1).rolling(20).max()',
            'filter_condition': 'ADX(14) > 20',
            'exit_condition': 'exit when close < low.shift(1).rolling(10).min()',
            'param_hints': {'lookback': [10, 20]},
        }
        schedule = [('EUR_USD', 'standard', False, i, None, 'D') for i in range(6)]
        monkeypatch.setenv('CODEGEN_CACHE_WARMUP', '1')
        monkeypatch.setattr(ar, 'CODEGEN_BATCH_SIZE', 2)
        monkeypatch.setattr(ar, 'CODEGEN_BATCH_CONCURRENCY', 3)
        monkeypatch.setattr(ar, 'SELF_CRITIQUE_ENABLED', False)
        monkeypatch.setattr(ar, 'FINGERPRINT_ENABLED', False)
        monkeypatch.setattr(ar, 'generate_code_batch_via_openrouter', fake_batch)

        cache = ar._prefetch_codegen_batch([dict(thesis) for _ in range(6)], schedule, 6)
        assert len(cache) == 6
        assert events.index(('end', 0)) < events.index(('start', 1)), events


class TestMetaReviewCooldown:
    def test_cooldown_skips_llm_but_still_updates_saturation(self, tmp_path, monkeypatch):
        stamp = tmp_path / 'meta_review_last.txt'
        sat_calls = []
        llm_calls = []

        monkeypatch.setattr(mr, 'META_REVIEW_STAMP_PATH', stamp)
        monkeypatch.setattr(mr, 'META_REVIEW_COOLDOWN_MINUTES', 60.0)
        monkeypatch.setattr(mr, 'active_ab_flags', lambda *a, **k: [])
        monkeypatch.setattr(mr, 'write_saturation', lambda: (sat_calls.append(1), True)[1])
        monkeypatch.setattr(mr, 'get_recent_results', lambda limit=100: [
            {'status': 'research_failed', 'is_gt_score': 0.1, 'walk_forward_gt_score': 0.0,
             'failure_cause': 'VERDICT', 'instrument': 'EUR_USD', 'rationale': 'x'}
        ] * 10)
        monkeypatch.setattr(mr, 'dd_blocked_families', lambda: [])
        monkeypatch.setattr(mr, 'record_jev_failure_modes', lambda r: 0)
        monkeypatch.setattr(mr, 'extract_current_directive', lambda: '')
        monkeypatch.setattr(mr, '_llm_available', lambda: True)
        monkeypatch.setattr(mr, 'call_llm', lambda *a, **k: (
            llm_calls.append(1), '- bullet 1\n- bullet 2\n- bullet 3')[1])
        monkeypatch.setattr(mr, 'diversity_directive', lambda: '')
        monkeypatch.setattr(mr, 'update_research_phase', lambda d: True)
        monkeypatch.setattr(mr, 'ROLE_PROPOSAL_ENABLED', False)

        # 1st call runs LLM and writes stamp
        out1 = mr.run_meta_review()
        assert out1
        assert len(llm_calls) == 1
        assert len(sat_calls) == 1
        assert stamp.exists()

        # 2nd call inside cooldown skips LLM but still updates saturation
        out2 = mr.run_meta_review()
        assert out2 == ''
        assert len(llm_calls) == 1
        assert len(sat_calls) == 2

        # force=True bypasses cooldown
        out3 = mr.run_meta_review(force=True)
        assert out3
        assert len(llm_calls) == 2

    def test_zero_cooldown_disables_gating(self, tmp_path, monkeypatch):
        stamp = tmp_path / 'meta_review_last.txt'
        stamp.write_text('2026-12-26T15:00:00+00:00\n')
        monkeypatch.setattr(mr, 'META_REVIEW_STAMP_PATH', stamp)
        monkeypatch.setattr(mr, 'META_REVIEW_COOLDOWN_MINUTES', 0.0)
        assert mr._meta_review_on_cooldown() is False


class TestSignalRetryAndInvalidSlotDefaults:
    def test_defaults_disable_wasteful_fallbacks(self):
        assert ar.SIGNAL_RETRY_ENABLED is False
        assert ar.SKIP_INVALID_BATCH_SLOTS is True

    def test_run_skips_signal_retry_and_invalid_batch_slot_without_llm_calls(self, monkeypatch):
        """End-to-end check on AutoResearcher.run():
        - slot 1 (valid batch thesis, sparse signal probe) skips single-codegen retry
        - slot 2 (None in a partially-valid batch) skips thesis_single fallback
        """
        valid_thesis = {
            'instrument': 'EUR_USD',
            'strategy_family': 'regime',
            'timeframe': 'D',
            'rationale': 'EUR_USD breakout persists on trend continuation.',
            'entry_condition': 'go LONG when close > high.shift(1).rolling(20).max()',
            'filter_condition': 'ADX(14) > 20',
            'exit_condition': 'exit when close < low.shift(1).rolling(10).min()',
            'param_hints': {'lookback': [10, 20]},
            '_slot_label': 'STANDARD',
        }
        valid_cand = {
            'code': (
                "import pandas as pd\n"
                "def generate_signals(df, params):\n"
                "    return (df['close'] > df['close'].rolling(params['lookback']).mean()).astype(int)\n"
            ),
            'param_grid': {'lookback': [10, 20]},
            'archetype': 'standard',
        }
        single_thesis_calls = []
        single_codegen_calls = []

        monkeypatch.setattr(ar, 'SIGNAL_RETRY_ENABLED', False)
        monkeypatch.setattr(ar, 'SKIP_INVALID_BATCH_SLOTS', True)
        monkeypatch.setattr(ar, 'SELF_CRITIQUE_ENABLED', False)
        monkeypatch.setattr(ar, 'FIDELITY_CRITIQUE_ENABLED', False)
        monkeypatch.setattr(ar, 'FINGERPRINT_ENABLED', False)
        monkeypatch.setattr(ar.pu, 'get_failed_strategies', lambda *a, **k: [])
        monkeypatch.setattr(ar, '_exploit_instruments', lambda *a, **k: [])
        monkeypatch.setattr(ar, '_build_batch_schedule', lambda *a, **k: [
            ('EUR_USD', 'standard', False, 0, None, 'D'),
            ('GBP_USD', 'standard', False, 1, None, 'D'),
        ])
        monkeypatch.setattr(ar, '_generate_thesis_batch', lambda *a, **k: [valid_thesis, None])
        monkeypatch.setattr(ar, '_prefetch_codegen_batch', lambda tb, sched, n: {
            (1, ar._build_codegen_prompt(valid_thesis, 'EUR_USD')[0]): {
                'success': True, 'candidate': dict(valid_cand), 'error': None,
            }
        })
        monkeypatch.setattr(ar, 'call_openrouter', lambda *a, **k: (
            single_thesis_calls.append(k.get('stage')),
            {'success': False, 'error': 'should not be called', 'candidate': None},
        )[1])
        monkeypatch.setattr(ar, 'generate_code_via_openrouter', lambda *a, **k: (
            single_codegen_calls.append(1),
            {'success': False, 'error': 'should not be called', 'candidate': None},
        )[1])
        monkeypatch.setattr(ar, '_validate_basic_signals',
                            lambda *a, **k: 'only 0 of 27 param combos reached 5 signals')
        monkeypatch.setattr(ar.time, 'sleep', lambda *a, **k: None)
        monkeypatch.setattr(ar, '_log_steering_allocation', lambda *a, **k: None)
        monkeypatch.setattr(ar.pu, 'validator_hash', lambda: 'testhash')
        monkeypatch.setattr(ar, 'notify_research_complete', lambda *a, **k: None)
        monkeypatch.setattr(mr, 'write_saturation', lambda: False)

        researcher = ar.AutoResearcher(instruments=['EUR_USD', 'GBP_USD'], api_key='k')
        researcher.min_delay = 0.0
        res = researcher.run(target_passed=2, max_iterations=2)

        assert single_thesis_calls == [], f'thesis_single should be skipped: {single_thesis_calls}'
        assert single_codegen_calls == [], f'signal retry codegen should be skipped: {single_codegen_calls}'
        assert len(res['failed']) == 1, res
        assert res['guarded'] >= 1, res

    def test_run_keeps_thesis_single_fallback_when_whole_batch_fails(self, monkeypatch):
        """If thesis_batch returns all None (outage), single-thesis fallback still runs."""
        single_thesis_calls = []

        monkeypatch.setattr(ar, 'SKIP_INVALID_BATCH_SLOTS', True)
        monkeypatch.setattr(ar, 'SELF_CRITIQUE_ENABLED', False)
        monkeypatch.setattr(ar, 'FINGERPRINT_ENABLED', False)
        monkeypatch.setattr(ar.pu, 'get_failed_strategies', lambda *a, **k: [])
        monkeypatch.setattr(ar, '_exploit_instruments', lambda *a, **k: [])
        monkeypatch.setattr(ar, '_build_batch_schedule', lambda *a, **k: [
            ('EUR_USD', 'standard', False, 0, None, 'D'),
        ])
        monkeypatch.setattr(ar, '_generate_thesis_batch', lambda *a, **k: [None])
        monkeypatch.setattr(ar, '_prefetch_codegen_batch', lambda *a, **k: {})
        monkeypatch.setattr(ar, '_chain_order', lambda models: ['m1'])
        monkeypatch.setattr(ar, 'call_openrouter', lambda *a, **k: (
            single_thesis_calls.append(k.get('stage')),
            {'success': False, 'error': 'simulated outage', 'candidate': None},
        )[1])
        monkeypatch.setattr(ar.time, 'sleep', lambda *a, **k: None)
        monkeypatch.setattr(ar, '_log_steering_allocation', lambda *a, **k: None)
        monkeypatch.setattr(ar.pu, 'validator_hash', lambda: 'testhash')
        monkeypatch.setattr(ar, 'notify_research_complete', lambda *a, **k: None)
        monkeypatch.setattr(mr, 'write_saturation', lambda: False)

        researcher = ar.AutoResearcher(instruments=['EUR_USD'], api_key='k')
        researcher.min_delay = 0.0
        researcher.run(target_passed=1, max_iterations=1)

        assert single_thesis_calls == ['thesis_single']


class TestDeepSeekV41Pricing:
    @pytest.mark.parametrize('model', [
        'DeepSeek-V4.1-Flash-1214',
        'deepseek-v4.1-flash-1214',
        'deepseek-v4-1-flash-1214',
        'deepseek-v4-1-flash-economy-261017',
        'ninerouter:DeepSeek-V4.1-Flash-1214',
    ])
    def test_v41_flash_variants_are_priced_and_halve_offpeak(self, model):
        peak = datetime(2026, 12, 24, 2, 0, tzinfo=timezone.utc)      # Thu 02:00 UTC (peak)
        offpeak = datetime(2026, 12, 24, 18, 0, tzinfo=timezone.utc)  # Thu 18:00 UTC (offpeak)
        p_peak = lp.price_for(model, peak)
        p_off = lp.price_for(model, offpeak)
        assert p_peak is not None
        assert p_off is not None
        assert p_off[0] == pytest.approx(p_peak[0] * 0.5)
        assert p_off[1] == pytest.approx(p_peak[1] * 0.5)

    def test_tokens_since_reports_zero_unpriced_for_v41_flash(self, tmp_path):
        import json
        now = datetime.now(timezone.utc)
        log = tmp_path / 'u.jsonl'
        rec = {
            'ts': now.isoformat(),
            'stage': 'thesis_batch',
            'served': 'DeepSeek-V4.1-Flash-1214',
            'prompt_tokens': 16000,
            'cached_tokens': 12000,
            'completion_tokens': 1200,
            'total_tokens': 17200,
        }
        log.write_text(json.dumps(rec) + '\n')
        used, calls, cost, unpriced = tb.tokens_since(log, datetime(2026, 1, 1, tzinfo=timezone.utc))
        assert used == 17200
        assert calls == 1
        assert cost > 0
        assert unpriced == 0
