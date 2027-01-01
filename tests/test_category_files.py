"""Tests for categories/<name>.md — the single-source per-category instruction files.

Each generation category (macro, calendar, event, pair, asset, standard, wild) has
one md with a ## CONSTRAINT block (the injected text) + a ## GUIDANCE block (spliced
into the thesis prompt). The loader must be byte-identical to the inline fallback so
the refactor changed NOTHING the model sees, and must fail soft when a file is absent.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import auto_research as ar

CATEGORIES = ['macro', 'calendar', 'event', 'pair', 'asset', 'standard', 'wild', 'gap', 'nnfx', 'academic']


class TestCategoryFiles:
    def test_all_category_files_present_and_parsed(self):
        for name in CATEGORIES:
            cat = ar._load_category(name)
            assert cat is not None, f"categories/{name}.md missing or unparseable"
            assert cat['constraint'], f"{name}.md has empty ## CONSTRAINT"
            assert cat['guidance'], f"{name}.md has empty ## GUIDANCE"

    def test_all_constraints_byte_identical_to_fallback(self):
        # Every category's raw ## CONSTRAINT (including templated macro/asset/academic)
        # must equal its inline fallback byte-for-byte so fallback never drifts.
        for name in CATEGORIES:
            cat = ar._load_category(name)
            assert cat is not None, name
            assert cat['constraint'] == ar._FALLBACK_CONSTRAINTS[name], name

    def test_standard_list_matches_fallback(self):
        assert ar._category_list('standard') == ar._FALLBACK_STANDARD

    def test_creative_rotation_assembled_correctly(self):
        # Public rotation = standard items + the pair constraint, pair last.
        assert ar._CREATIVE_CONSTRAINTS == ar._FALLBACK_STANDARD + [ar._FALLBACK_PAIR]
        assert 'Cross-market PAIR' in ar._CREATIVE_CONSTRAINTS[-1]
        assert len(ar._CREATIVE_CONSTRAINTS) == 10

    def test_macro_dynamic_tokens_fill(self):
        out = ar._macro_constraint_for('EUR_USD')
        assert '{instrument}' not in out and '{cols}' not in out
        assert '{driver}' not in out                # driver token fills (to '')
        assert 'EUR_USD' in out and 'macro-archetype' in out

    def test_macro_pinned_driver_fills(self):
        out = ar._macro_constraint_for('EUR_USD', 0)
        assert '{driver}' not in out
        assert 'ASSIGNED DRIVER' in out

    def test_asset_dynamic_tokens_fill_and_keep_literal_braces(self):
        out = ar._asset_mode_for('XAU_USD', seed=1)
        assert out is not None
        assert '{instrument}' not in out and '{chosen}' not in out
        # literal brace list is NOT a token — must survive verbatim
        assert '{open, high, low, close, date}' in out

    def test_fallback_when_file_missing(self, monkeypatch, tmp_path):
        # Point the loader at an empty dir and clear the cache: it must fall back
        # to the inline constants, NOT crash or return ''.
        monkeypatch.setattr(ar, '_CATEGORY_DIR', tmp_path)
        monkeypatch.setattr(ar, '_CATEGORY_CACHE', {})
        assert ar._category_constraint('calendar') == ar._FALLBACK_CONSTRAINTS['calendar']
        assert ar._category_constraint('event') == ar._FALLBACK_CONSTRAINTS['event']
        assert ar._category_constraint('gap') == ar._FALLBACK_CONSTRAINTS['gap']
        assert ar._category_list('standard') == ar._FALLBACK_STANDARD
        assert '{instrument}' not in ar._macro_constraint_for('EUR_USD')  # tokens still fill

    def test_thesis_prompt_splices_all_four_sections(self):
        rules = ar._get_thesis_rules()
        assert '<!-- CATEGORY_GUIDANCE' not in rules      # sentinel replaced
        for h in ('## Macro data', '## Cross-market', '## Economic-event data',
                  '## Calendar / seasonal', '## Microstructure data'):
            assert rules.count(h) == 1, f"{h} appears {rules.count(h)}x"


class TestGapCategory:
    """The gap category encodes two MEASURED facts (2026-08-27, OANDA daily bars
    2015-01-01..2026-08-25, 31 instruments). Both are the kind of thing a later
    edit quietly softens into folklore, so pin them."""

    def test_constraint_forbids_the_unreachable_same_bar_fill(self):
        # compute_returns_with_stop enters at close[i-1], so the gap bar's own
        # open->close fill cannot be traded. The constraint must say so, because
        # "the gap fills during the day" is the thesis the model reaches for first.
        c = ar._category_constraint('gap')
        assert 'NOT capturable' in c
        assert 'entry is at the CLOSE of the signal bar' in c
        assert 'earns bar t+1' in c
        # ...but exiting AT the prior close IS reachable, and the constraint must
        # say so or the model drops the whole gap-fill exit family.
        assert 'Exiting AT the prior close is fine' in c

    def test_constraint_forbids_the_unconditional_form(self):
        # Measured ~0.02 ATR on the tradeable leg, at or under round-trip cost.
        c = ar._category_constraint('gap')
        assert 'No unconditional fade or continuation' in c
        assert 'SIGN SPLITS BY MECHANISM' in c
        assert 'GAP-UP and GAP-DOWN must BOTH trade' in c

    def test_constraint_computes_the_gap_rather_than_naming_a_column(self):
        # There is no injected `gap` column; inventing one fails at signal-check,
        # the same way cot_report_change did for the asset category.
        c = ar._category_constraint('gap')
        assert "df['open'] - df['close'].shift(1)" in c
        assert 'never invent a `gap` column' in c

    def test_gap_guidance_is_not_spliced_into_the_shared_prompt(self):
        # It is documentation for maintainers, not prompt text. Splicing it added
        # 977 tokens to EVERY thesis chunk's system prompt and blew the 12,000
        # guardrail (a real batch hit ~12,603 and returned 4/20 theses instead of
        # the usual 19-20/20). The gap family's operational content lives in its
        # CONSTRAINT, which is injected once, on the gap slot alone.
        rules = ar._get_thesis_rules()
        assert '## Overnight / weekend gaps' not in rules
        assert ar._category_guidance('gap')          # but the block still exists

    def test_thesis_prompt_fits_the_generation_guardrail(self):
        # _generate_candidate refuses any prompt over PROMPT_TOKEN_LIMIT.
        # Measured production maximum across the last 8 batches was 11,767, i.e.
        # 233 tokens of headroom, and NOTHING was watching it. This is the guard:
        # the shared system rules must leave room for the per-batch user message
        # (schedule + failure context + directives), which is the variable part.
        assert ar._estimate_tokens(ar._get_thesis_rules()) < 7800

    def test_full_rendered_prompt_fits_the_generation_guardrail(self, monkeypatch):
        """What is ACTUALLY SENT must fit, not just the shared rules block.

        WHY THIS EXISTS (2026-09-15): the test above watches only
        `_get_thesis_rules()` (<7800). That proxy passed while real requests were
        12,430 tokens — so from 2026-09-12 23:04 every batch logged 16x "Prompt
        too large", whole chunks were refused, and generation cratered (0 passes,
        26 failed). A macro-constraint rewrite added ~200 tokens to the two
        macro slots that share the heaviest chunk (ACADEMIC ~1000 + GAP ~937) and
        crossed the line. NOTHING caught it, because no test rendered a chunk.

        This renders the REAL slices through the real code path and asserts
        system + heaviest user chunk + the measured variable budget stays under
        the PROMPT_TOKEN_LIMIT guardrail. Add to the prompt -> this test fails FIRST.
        """
        import steering
        pool = list(ar.AutoResearcher.DEFAULT_INSTRUMENT_POOL)
        sched = ar._build_batch_schedule(
            pool, 31, 0, exploit_pool=[], steer=steering.load(),
            academic_offset=0, creative_offset=0, macro_offset=0)
        captured = []

        def fake_call(system_prompt=None, user_prompt=None, **kw):
            captured.append((ar._estimate_tokens(system_prompt or ''),
                             ar._estimate_tokens(user_prompt or '')))
            return {'success': False, 'candidate': None, 'error': 'probe'}

        monkeypatch.setattr(ar, 'call_openrouter', fake_call)
        monkeypatch.setattr(ar, '_chain_order', lambda models: list(models)[:1])
        monkeypatch.setattr(ar.time, 'sleep', lambda *a, **k: None)
        monkeypatch.setattr(ar, '_fp_compact', lambda *a, **k: '')
        ar._generate_thesis_batch(pool, 31, schedule=sched)

        assert captured, 'probe captured no prompts'
        worst = max(s + u for s, u in captured)
        # The per-batch variable part (failure context + steering directives) is
        # NOT in this probe. Measured at ~237 tokens in production
        # (auto_research._generate_thesis_batch comment: probe 11,872 + 237).
        PRODUCTION_VARIABLE_BUDGET = 237
        assert worst + PRODUCTION_VARIABLE_BUDGET < ar.PROMPT_TOKEN_LIMIT, (
            f'heaviest chunk probe is {worst} tokens; + '
            f'{PRODUCTION_VARIABLE_BUDGET} of variable context exceeds the '
            f'{ar.PROMPT_TOKEN_LIMIT:,} guardrail that call_openrouter enforces')

    def test_constraint_pins_the_size_calibration(self):
        # A fixed ATR multiple is the family's signature failure: |gap_atr| > 1.5
        # is 4 bars in 2,996 on NATGAS, and the first thesis this category ever
        # generated used exactly that. Must use .abs() so gap-downs trade too.
        c = ar._category_constraint('gap')
        assert 'NEVER A FIXED ATR MULTIPLE' in c
        assert 'FOUR BARS IN ELEVEN YEARS' in c
        assert 'gap_atr.abs() > gap_atr.abs().rolling(N).quantile(0.8)' in c

    def test_constraint_warns_against_stacking_selective_conditions(self):
        # Measured on the first real batch (2026-08-27): the percentile rule cured
        # the fixed-ATR-multiple starvation, but percentile AND still-unfilled AND
        # a vol regime still produced "only 4 signals across all param combos" on
        # BCO_USD. academic.md already carries this clause; gap needs it too.
        c = ar._category_constraint('gap')
        assert 'SIGNAL STARVATION' in c
        assert 'pick ONE conditioning axis' in c

    def test_constraint_allows_the_exit_state_its_own_exits_require(self):
        # THE DEFECT THIS PINS: the hard-limits line was copied from the standard
        # constraint and banned "per-bar loops or entry-price tracking" — which
        # forbids exactly the gap-fill exits the same constraint MANDATES.
        # codegen.md:187 explicitly prescribes one stateful single pass for exit
        # state; the real ban is on re-implementing the ATR stop.
        c = ar._category_constraint('gap')
        assert 'EXIT STATE IS ALLOWED' in c
        assert 'ONE stateful single pass' in c
        assert 'ENTRY and FILTER must be vectorized' in c
        assert 'compute_returns_with_stop' in c

    def test_constraint_names_the_real_directional_bias_gate(self):
        # validator.py:775 rejects long fraction > 60% or structurally one-sided.
        # The constraint states the number so the thesis pre-empts the gate
        # instead of discovering it after codegen.
        c = ar._category_constraint('gap')
        assert 'long more than 60% of its bars' in c

    def test_constraint_says_macro_columns_are_absent(self):
        c = ar._category_constraint('gap')
        assert 'macro columns' in c and 'NOT available' in c

    def test_guidance_records_why_gap_is_daily_only(self):
        # Measured, so an "intraday gaps are richer" proposal is answered by data
        # rather than relitigated: intraday bars gap LESS and far smaller.
        g = ar._category_guidance('gap')
        assert 'Intraday bars gap LESS' in g
        assert 'fix_runner.py:433' in g

    def test_constraint_does_not_ask_for_an_invalid_strategy_family(self):
        # strategy_family is a CLOSED set (auto_research._VALID_FAMILIES); a
        # thesis declaring "gap" is discarded with 'unknown strategy_family'.
        # Attribution comes from the slot (persisted as strategies.slot_label),
        # never from this field.
        c = ar._category_constraint('gap')
        assert 'flow-proxy' in c and 'Do NOT write "gap"' in c
        assert 'gap' not in ar._VALID_FAMILIES

    def test_constraint_gates_the_spread_column_behind_its_archetype(self):
        # `spread` exists only under archetype "spread"; referencing it otherwise
        # fails at signal-check, the same way invented asset columns did.
        c = ar._category_constraint('gap')
        assert 'ONLY under archetype "spread"' in c

    def test_guidance_carries_the_date_stamp_trap(self):
        # OANDA stamps a daily bar at its OPEN, so dow==6 is Monday's session and
        # dow==4 is ~4 bars in 3,010. A thesis written on the intuitive labels
        # gets ~0 signals. This is the single most expensive trap in the family.
        g = ar._category_guidance('gap')
        assert '`dow == 6`' in g and "Monday's session" in g
        assert '`dow == 4`' in g and 'BARELY EXISTS' in g


class TestRedundantGateDeadlock:
    """The rubric rejects a filter the entry already implies; two categories asked for one.

    Measured on the 2026-08-27 night batch: CALENDAR generated 14 theses and the
    self-critique rejected all 14 — a 100% kill rate, zero reaching codegen — and
    every rejection was the same finding ("the regime gate is strictly implied by
    the entry conditions"). EVENT lost 8 of 11 the same way. The critic was right
    each time: prompts/self_critique_v4.txt makes it a mechanical test, and its
    own worked example is entry `days_to_event<=2` with filter `days_to_event<=3`.

    The defect was in the categories. calendar.md said "The calendar window IS the
    regime gate (no separate price detector needed)" and event.md allowed the
    event column in "ENTRY or FILTER", so the model put a calendar/event condition
    in both slots exactly as instructed and the critic killed it. asset.md and
    gap.md already carried the correct wording, which is why those two reached
    codegen. This pins the fix in both the file and its inline fallback.
    """

    def _both(self, name):
        # the .md the loader reads AND the inline constant it falls back to
        return [ar._category_constraint(name), ar._FALLBACK_CONSTRAINTS[name]]

    def test_calendar_no_longer_calls_the_window_its_regime_gate(self):
        for c in self._both('calendar'):
            assert 'IS the regime gate' not in c
            assert 'no separate price detector' not in c

    def test_calendar_demands_a_separate_regime_condition(self):
        for c in self._both('calendar'):
            assert 'ENTRY trigger' in c
            assert 'SEPARATE price/volatility regime condition' in c
            assert 'REJECTED' in c
            # the escape hatch the rubric itself names: repeat the window only
            # alongside a conjunct that does real work
            assert 'ONE conjunct' in c

    def test_event_timing_site_follows_the_visit_pin(self):
        for c in self._both('event'):
            assert 'GATE SITE pin decides' in c
            assert 'The thesis MUST reference at least one of' in c
            assert 'ONE conjunct' in c
            assert 'not put the timing in both places' in c
        # the schedule's is_event daily-pin greps for these literals — the
        # rewrite must not drop them (event.md header records this)
        for c in self._both('event'):
            assert 'days_to_event' in c and 'event_window' in c

    def test_no_category_file_advertises_a_modulus_forced_slot(self):
        # The ten files are an equal DEAL (3 of 31 slots each, wild takes the
        # remainder), so a header claiming a residue is worse than stale: it tells
        # the next reader that a family's rate comes from `i % N`, which is the bug
        # the deal deleted — i%15==8 rendered a healthy 5.83% over 3,000 slots and
        # fired ZERO times in production. This test used to assert the opposite,
        # pinning gap.md's header to 'i%15==14' long after the schedule stopped
        # producing it.
        for name in ('academic', 'asset', 'calendar', 'event', 'gap', 'macro',
                     'nnfx', 'pair', 'standard', 'wild'):
            path = ar._CATEGORY_DIR / f'{name}.md'
            head = path.read_text().splitlines()[0]
            assert 'Forced slot (' not in head, (name, head)
            if name in ('calendar', 'event', 'gap', 'nnfx', 'pair', 'wild'):
                assert 'DEALT' in head, (name, head)


class TestCategoryHardening20261224:
    """Regression pins for the 2026-12-24 14-day empirical category audit fixes."""

    def test_list_fresh_columns_filters_stale_series(self, tmp_path):
        import sqlite3
        import pandas as pd
        import macro_fetcher as mf

        db = tmp_path / 'macro_data.db'
        con = sqlite3.connect(str(db))
        con.execute('CREATE TABLE fred_series (series_id TEXT, date TEXT, value REAL)')
        fresh_dt = pd.Timestamp.now().strftime('%Y-%m-%d')
        con.executemany(
            'INSERT INTO fred_series VALUES (?, ?, ?)',
            [
                ('DGS10', fresh_dt, 4.2),
                ('JPNCPIALLMINMEI', '2021-01-01', 100.0),
                ('IRLTLT01JPM156N', '2025-01-01', 1.1),
            ],
        )
        con.commit()
        con.close()

        fresh = mf.list_fresh_columns('USD_JPY', db_path=db)
        assert 'us10y' in fresh
        assert 'jp_cpi' not in fresh
        assert 'jp10y' not in fresh

        # Missing DB fails soft to all available columns
        fallback = mf.list_fresh_columns('USD_JPY', db_path=tmp_path / 'missing.db')
        assert fallback == mf.list_available_columns('USD_JPY')

    def test_nnfx_vol_filter_alternates_none_per_visit_with_full_coverage(self):
        import re
        # Even visits get 'none', odd visits get a vol filter (no 20-visit starvation streak)
        vols6 = [
            re.search(r'VOLATILITY FILTER = (\S+)', ar._nnfx_mode_for(v)).group(1)
            for v in range(6)
        ]
        assert vols6[0] == 'none' and vols6[2] == 'none' and vols6[4] == 'none'
        assert all(vols6[i] != 'none' for i in (1, 3, 5))

        # Full Cartesian coverage of all 20 combos x 6 vol filter phases = 120 visits
        seen_pairs = set()
        for v in range(len(ar._NNFX_COMBOS) * len(ar._NNFX_VOL_FILTERS)):
            t = ar._nnfx_mode_for(v)
            b = re.search(r'BASELINE = (\S+)', t).group(1)
            c = re.search(r'CONFIRMATION = (\S+)', t).group(1)
            vf = re.search(r'VOLATILITY FILTER = (\S+)', t).group(1)
            seen_pairs.add((b, c, vf))
        # 20 combos x 4 distinct vol labels (none + 3 filters) = 80 distinct triples
        assert len(seen_pairs) == len(ar._NNFX_COMBOS) * len({v for v, _ in ar._NNFX_VOL_FILTERS})

    def test_event_slot_routes_to_us_macro_instruments(self):
        pool = list(ar.AutoResearcher.DEFAULT_INSTRUMENT_POOL)
        sch = ar._build_batch_schedule(
            pool, 62, 0, exploit_pool=[], exploit_offset=0, academic_offset=0
        )
        event_insts = [s[0] for s in sch if ar._slot_label(s[1], s[2]) == 'EVENT']
        assert event_insts
        assert all(inst in ar._EVENT_US_INSTRUMENTS for inst in event_insts), event_insts

        # Fail-soft when a caller's pool has no US macro instruments
        non_us = ['CN50_USD', 'CORN_USD', 'HK33_HKD']
        sch2 = ar._build_batch_schedule(
            non_us, 31, 0, exploit_pool=[], exploit_offset=0, academic_offset=0
        )
        assert any(ar._slot_label(s[1], s[2]) == 'EVENT' for s in sch2)

    def test_wild_and_event_constraints_carry_audit_guards(self):
        w = ar._wild_mode_for(0)
        assert '<= 16' in w
        assert 'H1' in w and 'H4' in w
        e = ar._category_constraint('event')
        assert 'compute_returns_with_stop' in e
        assert 'atr_stop_mult' in e


class TestDirectCodegenPromptAlignment20270101:
    """Regression pins for the 2027-01-01 category pass-rate audit fixes."""

    def test_nnfx_and_academic_allow_causal_timeout_loop_matching_direct_codegen(self):
        for name in ('nnfx', 'academic'):
            for text in (ar._category_constraint(name), ar._FALLBACK_CONSTRAINTS[name]):
                assert 'per-bar position loops' not in text
                assert '(in_pos, bars_held)' in text
                assert 'compute_returns_with_stop' in text
                assert 'timeout' in text.lower()

    def test_pair_and_asset_constraints_carry_causality_and_starvation_guards(self):
        for text in (ar._category_constraint('pair'), ar._FALLBACK_CONSTRAINTS['pair']):
            assert 'ROLLING' in text
            assert 'truncation look-ahead' in text
            assert '|z| <= 1.5' in text
        for text in (ar._category_constraint('asset'), ar._FALLBACK_CONSTRAINTS['asset']):
            assert '60-bar rolling median' in text
            assert 'outer quantile' in text

    def test_direct_codegen_covers_all_category_mechanics(self):
        tpl = ar._get_direct_codegen_template()
        for token in ('`macro`', '`pair`', '`nnfx`', '`gap`', '`event`',
                      '`calendar`', '`asset`', '`academic`', '`wild`'):
            assert token in tpl, f'direct_codegen.md missing category recipe for {token}'
        assert 'NEVER set `"archetype"` to a slot name' in tpl

    def test_nnfx_v2_replaces_dead_confirmations_and_kijun(self):
        baselines = {b for b, _ in ar._NNFX_BASELINES}
        assert baselines == {'EMA-slope', 'Donchian-midpoint-slope', 'regression-slope', 'ZLEMA-slope'}
        confs = {c for c, _ in ar._NNFX_CONFIRMATIONS_V2}
        assert confs == {'Vortex', 'DMI', 'Williams-R', 'Stochastic', 'Awesome-Oscillator'}
        assert len(ar._NNFX_COMBOS) == 20
        assert 'aligned & ~aligned.shift(1)' in ar._category_constraint('nnfx')
        assert 'aligned & ~aligned.shift(1)' in ar._get_direct_codegen_template()
