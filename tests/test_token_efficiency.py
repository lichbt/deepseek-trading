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

    def test_runtime_research_phase_file_overrides_thesis_without_touching_rules(self, tmp_path, monkeypatch):
        fake_md = tmp_path / 'thesis.md'
        fake_md.write_text("# Rules\nStatic body.\n")
        phase_md = tmp_path / '.research_phase.md'
        monkeypatch.setattr(ar, '__file__', str(tmp_path / 'auto_research.py'))

        r1 = ar._get_thesis_rules()
        assert ar._get_research_phase() == ''

        phase_md.write_text('- Runtime directive 1\n')
        assert ar._get_research_phase() == '- Runtime directive 1'
        assert ar._get_thesis_rules() == r1

        phase_md.write_text('- Runtime directive 2\n')
        assert ar._get_research_phase() == '- Runtime directive 2'
        assert ar._get_thesis_rules() == r1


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


class TestDirectBatchGeneration:
    """Single-pass direct batch generation (DIRECT_CODEGEN=1)."""

    def test_direct_prompt_is_slim_and_complete(self):
        tmpl = ar._get_direct_codegen_template()
        assert ar._estimate_tokens(tmpl) < 2000
        for required in ('### ITEM k', 'generate_signals', 'param_grid',
                         'instrument2', 'close_leg2', 'us_real_yield',
                         'event_window', 'turn_of_month', 'ZERO comments',
                         '27–48 combos', 'NEVER 4 params × 4 values',
                         '.rolling(w)', 'Do NOT use bare `.ffill()`',
                         'for i in range(n):', 'low.rolling(N).min().shift(1)',
                         'np.asarray(...)', "params['max_bars']"):
            assert required in tmpl, f'missing {required!r} in direct_codegen.md'

    def test_default_direct_batch_size_splits_31_slots_into_six_small_chunks(self):
        assert ar.DIRECT_BATCH_SIZE == 6
        n_groups = max(1, (31 + ar.DIRECT_BATCH_SIZE - 1) // ar.DIRECT_BATCH_SIZE)
        base, rem = divmod(31, n_groups)
        sizes = [base + (1 if g < rem else 0) for g in range(n_groups)]
        assert sizes == [6, 5, 5, 5, 5, 5]

    def test_code_candidate_from_pair_extracts_optional_rationale_and_timeframe(self):
        code = "def generate_signals(df, params):\n    return df['close'] * 0\n"
        cand = ar._code_candidate_from_pair(
            code,
            '{"param_grid": {"n": [10, 20]}, "archetype": "pair", '
            '"instrument2": "XAG_USD", "rationale": "Gold/silver ratio reverts.", '
            '"timeframe": "h4"}',
        )
        assert cand['rationale'] == 'Gold/silver ratio reverts.'
        assert cand['timeframe'] == 'H4'
        assert cand['instrument2'] == 'XAG_USD'

        # Back-compatible when rationale/timeframe omitted
        plain = ar._code_candidate_from_pair(code, '{"param_grid": {"n": [10]}}')
        assert 'rationale' not in plain and 'timeframe' not in plain

    def test_direct_batch_balances_31_slots_warms_cache_and_preserves_iterations(self, monkeypatch):
        import steering

        pool = list(ar.AutoResearcher.DEFAULT_INSTRUMENT_POOL)
        sched = ar._build_batch_schedule(
            pool, 31, 0, exploit_pool=[], steer=steering.load(),
            academic_offset=0, creative_offset=0, macro_offset=0)
        events = []
        chunk_sizes = []
        prompt_sizes = []
        lock = threading.Lock()

        def fake_direct(user_prompt, n, system_prompt=None):
            with lock:
                idx = len([e for e in events if e[0] == 'start'])
                events.append(('start', idx))
                chunk_sizes.append(n)
                prompt_sizes.append(
                    ar._estimate_tokens(system_prompt or '') + ar._estimate_tokens(user_prompt))
            if idx == 0:
                time.sleep(0.05)
            with lock:
                events.append(('end', idx))
            return {
                'success': True,
                'candidates': [{
                    'code': "import pandas as pd\ndef generate_signals(df, p): return pd.Series(0, index=df.index)\n",
                    'param_grid': {'n': [10, 20]},
                    'archetype': 'standard',
                    'rationale': f'chunk {idx} item {k}',
                    'timeframe': 'H1',
                } for k in range(n)],
                'error': None,
            }

        monkeypatch.setenv('DIRECT_CACHE_WARMUP', '1')
        monkeypatch.setattr(ar, 'DIRECT_BATCH_SIZE', 11)
        monkeypatch.setattr(ar, 'CODEGEN_BATCH_CONCURRENCY', 3)
        monkeypatch.setattr(ar, 'generate_direct_batch_via_openrouter', fake_direct)
        monkeypatch.setattr(ar, '_fp_compact', lambda *a, **k: '')

        out = ar._generate_direct_batch(sched, phase_block='\n- MACRO strong.\n')
        assert sorted(chunk_sizes, reverse=True) == [11, 10, 10]
        assert max(prompt_sizes) < ar.PROMPT_TOKEN_LIMIT
        assert events.index(('end', 0)) < events.index(('start', 1)), events
        assert set(out.keys()) == set(range(1, 32))
        for i, slot in enumerate(sched, 1):
            inst, _constraint, _wild, _, _det, tf_forced = slot
            assert out[i]['instrument'] == inst
            if tf_forced:
                assert out[i]['timeframe'] == tf_forced

    def test_generate_direct_batch_posts_with_direct_batch_stage(self, monkeypatch):
        posted = []

        class FakeResp:
            status_code = 200
            text = '{}'

            def json(self):
                return {'choices': [{'message': {'content': (
                    "### ITEM 1\n"
                    "```python\ndef generate_signals(df, params):\n    return df['close'] * 0\n```\n"
                    '```json\n{"rationale": "Mean reversion edge.", "timeframe": "D", '
                    '"archetype": "standard", "param_grid": {"n": [10, 20]}}\n```'
                )}, 'finish_reason': 'stop'}]}

        def fake_post(base, headers, payload, timeout, stage=None, note=None):
            posted.append((stage, payload))
            return FakeResp()

        monkeypatch.setattr(ar, '_post_chat', fake_post)
        monkeypatch.setattr(ar, '_route_model', lambda m, k=None: ('https://x/v1', 'k', m, True))
        monkeypatch.setattr(ar, 'CODE_FALLBACK_MODELS', ['ninerouter:codegen'])
        monkeypatch.setattr(ar, '_chain_order', lambda models: list(models))

        res = ar.generate_direct_batch_via_openrouter('### SLOT 1', 1, system_prompt='SYS')
        assert res['success'] is True
        assert posted[0][0] == 'direct_batch'
        assert res['candidates'][0]['rationale'] == 'Mean reversion edge.'
        assert res['candidates'][0]['_model_meta']['route'] == 'direct_batch'

    def test_run_direct_codegen_bypasses_two_stage_and_validates(self, monkeypatch):
        validated = []
        valid_cand = {
            'code': (
                "import pandas as pd\n"
                "def generate_signals(df, params):\n"
                "    return (df['close'] > df['close'].rolling(params['n']).mean()).astype(int)\n"
            ),
            'param_grid': {'n': [10, 20]},
            'archetype': 'standard',
            'rationale': 'Direct breakout edge.',
            'timeframe': 'D',
            'instrument': 'EUR_USD',
            '_slot_label': 'STANDARD',
            'academic_anomaly': None,
            '_model_meta': {'route': 'direct_batch'},
        }

        monkeypatch.setattr(ar, 'DIRECT_CODEGEN', True)
        monkeypatch.setattr(ar, 'SELF_CRITIQUE_ENABLED', False)
        monkeypatch.setattr(ar, 'SIGNAL_RETRY_ENABLED', False)
        monkeypatch.setattr(ar, 'REMOTE_VALIDATE_RATIO', 0.0)
        monkeypatch.setattr(ar.pu, 'get_failed_strategies', lambda *a, **k: [])
        monkeypatch.setattr(ar, '_exploit_instruments', lambda *a, **k: [])
        monkeypatch.setattr(ar, '_build_batch_schedule', lambda *a, **k: [
            ('EUR_USD', 'standard', False, 0, None, 'D'),
            ('GBP_USD', 'standard', False, 1, None, 'D'),
        ])
        monkeypatch.setattr(ar, '_generate_direct_batch', lambda **k: {1: dict(valid_cand)})
        monkeypatch.setattr(ar, '_generate_thesis_batch',
                            lambda *a, **k: (_ for _ in ()).throw(AssertionError('2-stage thesis called')))
        monkeypatch.setattr(ar, '_prefetch_codegen_batch',
                            lambda *a, **k: (_ for _ in ()).throw(AssertionError('2-stage codegen called')))
        monkeypatch.setattr(ar, 'call_openrouter',
                            lambda *a, **k: (_ for _ in ()).throw(AssertionError('call_openrouter called')))
        monkeypatch.setattr(ar, 'generate_code_via_openrouter',
                            lambda *a, **k: (_ for _ in ()).throw(AssertionError('single codegen called')))
        monkeypatch.setattr(ar, '_validate_basic_signals', lambda *a, **k: None)
        monkeypatch.setattr(ar.time, 'sleep', lambda *a, **k: None)
        monkeypatch.setattr(ar, '_log_steering_allocation', lambda *a, **k: None)
        monkeypatch.setattr(ar.pu, 'validator_hash', lambda: 'testhash')
        monkeypatch.setattr(ar, 'notify_research_complete', lambda *a, **k: None)
        monkeypatch.setattr(mr, 'write_saturation', lambda: False)

        researcher = ar.AutoResearcher(instruments=['EUR_USD', 'GBP_USD'], api_key='k')
        researcher.min_delay = 0.0
        monkeypatch.setattr(researcher, '_check_duplicate', lambda c: None)
        monkeypatch.setattr(researcher, '_save_candidate', lambda c, i: Path('/tmp/c.json'))
        monkeypatch.setattr(researcher, '_validate_candidate',
                            lambda c: (validated.append(c), (False, 'IS 0.1 < 0.3'))[1])

        res = researcher.run(target_passed=2, max_iterations=2)
        assert len(validated) == 1
        assert validated[0]['instrument'] == 'EUR_USD'
        assert validated[0]['rationale'] == 'Direct breakout edge.'
        assert len(res['failed']) == 1
        assert res['guarded'] == 1  # slot 2 missing -> skipped cleanly


class TestDeterministicMetaReview:
    def test_meta_review_llm_disabled_uses_rule_based_with_zero_llm_calls(self, tmp_path, monkeypatch):
        stamp = tmp_path / 'meta_review_last.txt'
        written = []

        monkeypatch.setattr(mr, 'META_REVIEW_STAMP_PATH', stamp)
        monkeypatch.setattr(mr, 'META_REVIEW_COOLDOWN_MINUTES', 60.0)
        monkeypatch.setattr(mr, 'META_REVIEW_LLM', False)
        monkeypatch.setattr(mr, 'active_ab_flags', lambda *a, **k: [])
        monkeypatch.setattr(mr, 'write_saturation', lambda: True)
        monkeypatch.setattr(mr, 'get_recent_results', lambda limit=100: [
            {'status': 'research_failed', 'is_gt_score': 0.1, 'walk_forward_gt_score': 0.0,
             'failure_cause': 'VERDICT', 'instrument': 'EUR_USD', 'rationale': 'x'}
        ] * 10)
        monkeypatch.setattr(mr, 'dd_blocked_families', lambda: [])
        monkeypatch.setattr(mr, 'extract_current_directive', lambda: '')
        monkeypatch.setattr(mr, '_llm_available', lambda: True)
        monkeypatch.setattr(mr, 'call_llm',
                            lambda *a, **k: (_ for _ in ()).throw(AssertionError('call_llm should not run')))
        monkeypatch.setattr(mr, 'diversity_directive', lambda: '')
        monkeypatch.setattr(mr, 'update_research_phase', lambda d: (written.append(d), True)[1])
        monkeypatch.setattr(mr, 'ROLE_PROPOSAL_ENABLED', False)

        out = mr.run_meta_review()
        assert out and written
        assert stamp.exists()


class TestDeadParamGridPruning:
    """Zero-token dead-value pruning in _validate_basic_signals(prune_grid=True)."""

    def _dummy_df(self, n=180):
        import numpy as np
        import pandas as pd
        return pd.DataFrame({
            'date': pd.date_range('2019-01-01', periods=n, freq='D'),
            'open': np.ones(n), 'high': np.ones(n) * 1.1,
            'low': np.ones(n) * 0.9, 'close': np.ones(n),
        })

    def test_prunes_dead_threshold_values_on_27_combo_grid(self, monkeypatch):
        import data_fetcher as df_mod
        monkeypatch.setattr(df_mod, 'get_candles_date_range', lambda *a, **k: self._dummy_df())
        # Fires 18 signals when th <= 1.0, 0 signals when th > 1.0 -> 9/27 combos clear
        code = (
            "import numpy as np\nimport pandas as pd\n"
            "def generate_signals(df, params):\n"
            "    if params['th'] > 1.0:\n"
            "        return pd.Series(0, index=df.index, dtype=int)\n"
            "    return pd.Series((np.arange(len(df)) % 10 == 0).astype(int), index=df.index)\n"
        )
        grid = {'lb': [10, 20, 30], 'th': [0.8, 1.5, 2.5], 'reg': [0.2, 0.35, 0.5]}

        # Default prune_grid=False still rejects and does not mutate
        grid_copy = {k: list(v) for k, v in grid.items()}
        err_no_prune = ar._validate_basic_signals(code, grid_copy, instrument='EUR_USD')
        assert err_no_prune is not None and 'only 9 of 27' in err_no_prune
        assert grid_copy == grid

        # prune_grid=True drops th=1.5 and th=2.5 -> 9/9 combos clear (>=4 floor)
        err = ar._validate_basic_signals(code, grid, instrument='EUR_USD', prune_grid=True)
        assert err is None
        assert grid == {'lb': [10, 20, 30], 'th': [0.8], 'reg': [0.2, 0.35, 0.5]}

    def test_prunes_partial_dead_values_via_greedy_trim(self, monkeypatch):
        import data_fetcher as df_mod
        monkeypatch.setattr(df_mod, 'get_candles_date_range', lambda *a, **k: self._dummy_df())
        # th=0.8 clears all 9 (lb x reg); th=1.5 clears only lb=10 (3/9); th=2.5 clears 0/9 -> 12/27
        code = (
            "import numpy as np\nimport pandas as pd\n"
            "def generate_signals(df, params):\n"
            "    ok = (params['th'] <= 0.8) or (params['th'] <= 1.5 and params['lb'] == 10)\n"
            "    if not ok:\n"
            "        return pd.Series(0, index=df.index, dtype=int)\n"
            "    return pd.Series((np.arange(len(df)) % 10 == 0).astype(int), index=df.index)\n"
        )
        grid = {'lb': [10, 20, 30], 'th': [0.8, 1.5, 2.5], 'reg': [0.2, 0.35, 0.5]}
        err = ar._validate_basic_signals(code, grid, instrument='EUR_USD', prune_grid=True)
        assert err is None
        # Dropping th=2.5 leaves 18 combos with 12/18 (66.7%) clearing majority
        assert grid == {'lb': [10, 20, 30], 'th': [0.8, 1.5], 'reg': [0.2, 0.35, 0.5]}

    def test_rejects_degenerate_grid_below_min_combos_floor(self, monkeypatch):
        import data_fetcher as df_mod
        monkeypatch.setattr(df_mod, 'get_candles_date_range', lambda *a, **k: self._dummy_df())
        # Only 2 of 27 combos fire -> cannot form >=4-combo majority sub-grid
        code = (
            "import numpy as np\nimport pandas as pd\n"
            "def generate_signals(df, params):\n"
            "    if params['th'] == 0.8 and params['lb'] == 10 and params['reg'] in (0.2, 0.35):\n"
            "        return pd.Series((np.arange(len(df)) % 10 == 0).astype(int), index=df.index)\n"
            "    return pd.Series(0, index=df.index, dtype=int)\n"
        )
        orig = {'lb': [10, 20, 30], 'th': [0.8, 1.5, 2.5], 'reg': [0.2, 0.35, 0.5]}
        grid = {k: list(v) for k, v in orig.items()}
        err = ar._validate_basic_signals(code, grid, instrument='EUR_USD', prune_grid=True)
        assert err is not None and 'only 2 of 27' in err
        assert grid == orig

    def test_does_not_prune_uncapped_grids_over_30_combos(self, monkeypatch):
        import data_fetcher as df_mod
        monkeypatch.setattr(df_mod, 'get_candles_date_range', lambda *a, **k: self._dummy_df())
        # 36 combos > 30 cap: not fully probed, so pruning must not drop untested values
        code = (
            "import numpy as np\nimport pandas as pd\n"
            "def generate_signals(df, params):\n"
            "    if params['th'] == 0.8:\n"
            "        return pd.Series((np.arange(len(df)) % 10 == 0).astype(int), index=df.index)\n"
            "    return pd.Series(0, index=df.index, dtype=int)\n"
        )
        orig = {'lb': [10, 20, 30], 'th': [0.8, 1.5, 2.5, 3.5], 'reg': [0.2, 0.35, 0.5]}
        grid = {k: list(v) for k, v in orig.items()}
        err = ar._validate_basic_signals(code, grid, instrument='EUR_USD', prune_grid=True)
        assert err is not None and 'of 30 param combos' in err
        assert grid == orig


class TestValidateCodeZeroTokenSafetyRewrites:
    """Zero-token AST guards for .to_numpy(), undeclared params keys, and &/and regex."""

    def test_rewrites_to_numpy_on_ndarray_so_np_where_runs_cleanly(self):
        import numpy as np
        import pandas as pd
        code = (
            "def generate_signals(df, params):\n"
            "    raw = np.where(df['close'] > df['close'].rolling(params['w']).mean(), 1, -1)\n"
            "    arr = raw.to_numpy()\n"
            "    return pd.Series(arr, index=df.index, dtype=int)\n"
        )
        err, cleaned = ar._validate_code(code, param_grid={'w': [5, 10]})
        assert err is None, err
        assert 'np.asarray(raw)' in cleaned
        assert '.to_numpy()' not in cleaned
        ns = {}
        exec(cleaned, ns)
        df = pd.DataFrame({'close': np.linspace(1.0, 2.0, 30)})
        out = ns['generate_signals'](df, {'w': 5})
        assert len(out) == 30

    def test_auto_defaults_undeclared_max_bars_and_flags_other_missing_keys(self):
        import numpy as np
        import pandas as pd
        code_timeout = (
            "import numpy as np\nimport pandas as pd\n"
            "def generate_signals(df, params):\n"
            "    mb = int(params['max_bars'])\n"
            "    w = int(params['w'])\n"
            "    return (df['close'] > df['close'].rolling(w).mean()).astype(int) * (mb > 0)\n"
        )
        err, cleaned = ar._validate_code(code_timeout, param_grid={'w': [5, 10]})
        assert err is None, err
        assert "params.get('max_bars', 20)" in cleaned
        ns = {}
        exec(cleaned, ns)
        df = pd.DataFrame({'close': np.linspace(1.0, 2.0, 20)})
        assert len(ns['generate_signals'](df, {'w': 5})) == 20

        # Declared max_bars is preserved untouched
        err_decl, cleaned_decl = ar._validate_code(
            code_timeout, param_grid={'w': [5, 10], 'max_bars': [10, 20]})
        assert err_decl is None
        assert "params['max_bars']" in cleaned_decl

        # Non-timeout undeclared keys return a repairable error naming the key
        code_missing = (
            "import numpy as np\nimport pandas as pd\n"
            "def generate_signals(df, params):\n"
            "    w = int(params['w'])\n"
            "    vw = int(params['vol_w'])\n"
            "    return (df['close'].rolling(w).mean() > df['close'].rolling(vw).mean()).astype(int)\n"
        )
        err_miss, _ = ar._validate_code(code_missing, param_grid={'w': [5, 10]})
        assert err_miss is not None and "'vol_w'" in err_miss

    def test_mixed_and_regex_allows_identifiers_ending_in_and_or(self):
        code = (
            "import numpy as np\nimport pandas as pd\n"
            "def generate_signals(df, params):\n"
            "    in_band = df['close'] > df['close'].rolling(params['w']).mean()\n"
            "    above_floor = df['close'] > df['low'].rolling(params['w']).min().shift(1)\n"
            "    order_ok = df['close'] > 0\n"
            "    sig = (in_band & above_floor & order_ok).astype(int)\n"
            "    return sig\n"
        )
        err, _ = ar._validate_code(code, param_grid={'w': [10, 20]})
        assert err is None, err

        bad = (
            "import numpy as np\nimport pandas as pd\n"
            "def generate_signals(df, params):\n"
            "    if a & and b:\n"
            "        pass\n"
            "    return (df['close'] > 0).astype(int)\n"
        )
        err_bad, _ = ar._validate_code(bad, param_grid={'w': [10, 20]})
        assert err_bad is not None and 'mixed "&"' in err_bad

    def test_prune_unused_param_keys_drops_dead_keys_and_preserves_dynamic(self):
        code_static = (
            "def generate_signals(df, params):\n"
            "    w = int(params['z_n'])\n"
            "    th = float(params.get('entry_th', 1.2))\n"
            "    return (df['close'].rolling(w).mean() > th).astype(int)\n"
        )
        grid = {'z_n': [20, 30], 'entry_th': [1.0, 1.5], 'vol_n': [20, 26, 30]}
        pruned, kept = ar._prune_unused_param_keys(code_static, grid)
        assert pruned == ['vol_n']
        assert kept == {'z_n': [20, 30], 'entry_th': [1.0, 1.5]}

        # Dynamic lookup disables pruning so no key is dropped falsely
        code_dyn = (
            "def generate_signals(df, params):\n"
            "    k = 'vol_n'\n"
            "    w = int(params[k])\n"
            "    return (df['close'].rolling(w).mean() > 0).astype(int)\n"
        )
        pruned_d, kept_d = ar._prune_unused_param_keys(code_dyn, grid)
        assert pruned_d == []
        assert kept_d == grid

        # Passing params to a helper disables pruning
        code_helper = (
            "def generate_signals(df, params):\n"
            "    return _helper(df, params)\n"
        )
        pruned_h, kept_h = ar._prune_unused_param_keys(code_helper, grid)
        assert pruned_h == []
        assert kept_h == grid

        # Never empties param_grid when zero keys match
        code_none = (
            "def generate_signals(df, params):\n"
            "    return (df['close'] > 0).astype(int)\n"
        )
        pruned_n, kept_n = ar._prune_unused_param_keys(code_none, grid)
        assert pruned_n == []
        assert kept_n == grid

