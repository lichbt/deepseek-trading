"""Tests for trading cost model in pipeline_utils.py."""

import os

import pytest
import pandas as pd
import numpy as np

import pipeline_utils as pu


class TestCostConfig:
    def test_spread_known_instruments(self):
        assert pu.get_spread_pips('EUR_USD') == 1.2
        assert pu.get_spread_pips('XAU_USD') == 30.0
        assert pu.get_spread_pips('USD_JPY') == 0.12

    def test_spread_unknown_instrument(self):
        assert pu.get_spread_pips('EXOTIC_XYZ') == 2.0

    def test_pip_value_forex(self):
        assert pu.get_pip_value('EUR_USD') == 0.0001

    def test_pip_value_jpy(self):
        assert pu.get_pip_value('USD_JPY') == 0.01

    def test_commission_forex(self):
        assert pu.get_commission('EUR_USD') == 0.0

    def test_commission_commodity(self):
        assert pu.get_commission('XAU_USD') == 0.30
        # CORN/NATGAS are deliberately 0.0, NOT 0.10 (pipeline_utils, 2026-07-06):
        # a flat $0.10/unit is trivial on $2000 gold but ~2.4% per trade on a ~$4
        # grain, which made every grain strategy lose money after costs (424/468
        # corn hit the IS=0 wall). OANDA prices these CFDs in the spread instead.
        # Do not "restore" 0.10 here — that reintroduces the bug.
        assert pu.get_commission('CORN_USD') == 0.0
        assert pu.get_commission('NATGAS_USD') == 0.0

    def test_daily_swap(self):
        # Card-derived 2026-09-03, NOT the pre-2026-09-03 guesses. EUR_USD moved
        # -0.00003 -> -8.8368e-05 and BTC_USD stopped being carry-free.
        assert pu.get_daily_swap('EUR_USD') == pytest.approx(-0.000088368)
        assert pu.get_daily_swap('BTC_USD') == pytest.approx(-0.00074264)
        assert pu.get_daily_swap('LTC_USD') == pytest.approx(-0.0095010)
        assert pu.get_daily_swap('LTC_USD', -1) == pytest.approx(-0.0095010)
        assert 'LTC_USD' not in pu.SWAP_UNSOURCED

    def test_every_pooled_instrument_is_rated_or_declared(self):
        """No instrument may be carry-free by silent omission.

        This is the check that was missing when the 2026-08-22 swap-card work
        fixed the simulator's table and left the validator's alone, so GBP_JPY
        was scored carry-free while the simulator charged it 5.8%/yr.
        """
        from auto_research import AutoResearcher
        pool = set(AutoResearcher.DEFAULT_INSTRUMENT_POOL)
        covered = set(pu.DAILY_SWAP_RATE) | set(pu.SWAP_UNSOURCED)
        assert not (pool - covered), (
            f"carry-free by omission: {sorted(pool - covered)} — derive a rate "
            f"with scripts/swap_card.py or add to SWAP_UNSOURCED"
        )

    def test_unknown_instrument_warns_instead_of_silently_zeroing(self):
        with pytest.warns(RuntimeWarning, match='CARRY-FREE'):
            pu._SWAP_WARNED.discard('ZZZ_ZZZ')
            assert pu.get_daily_swap('ZZZ_ZZZ') == 0.0

    def test_declared_unsourced_is_silent(self):
        import warnings as _w
        with _w.catch_warnings(record=True) as rec:
            _w.simplefilter('always')
            assert pu.get_daily_swap('WTICO_USD') == 0.0
        assert not rec, 'declared-unsourced must not warn'

    def test_agrees_with_the_simulator_where_both_have_a_rate(self):
        """The two tables drifting apart IS the bug this fix closes."""
        import oanda_book_simulator as sim
        # WTICO is a deliberate disagreement: the simulator charges the card's
        # -0.7/unit, which this table rejects as a contract-size artifact.
        deliberate = {'WTICO_USD', 'WHEAT_USD'}
        shared = (set(pu.DAILY_SWAP_RATE) & set(sim.SWAP_PCT_NOTIONAL_DAY)) - deliberate
        assert shared, 'expected overlap between the two swap tables'
        for inst in sorted(shared):
            assert pu.DAILY_SWAP_RATE[inst] == pytest.approx(
                sim.SWAP_PCT_NOTIONAL_DAY[inst], rel=0.02
            ), f"{inst} disagrees between validator and simulator"


class TestRollFlatScope:
    """The scorer's roll-flat scope must mirror the POD's, which is the live source.

    These were TWO independent literals and they DRIFTED APART: the validator kept
    the 2026-09-03 list (13, including EUR_GBP, without AU200_AUD/SPX500_USD) while
    the pod had moved to 14 on 2026-09-04. So the scorer over-charged carry on
    AU200_AUD and SPX500_USD (both roll-flat live) and exempted EUR_GBP, which
    actually pays swap. fix_runner now imports the same constant; these pins are
    what keep them from separating again.
    """

    # Re-read from the LIVE pod on 2026-09-25 (`zeabur_interlock.sh risk`).
    # CHANGING THIS IS A DEPLOY — it must match the pod's ROLL_FLAT_INSTRUMENTS.
    POD_SCOPE = {
        'NAS100_USD', 'DE30_EUR', 'XAU_USD', 'XAG_USD', 'BTC_USD', 'ETH_USD',
        'EUR_USD', 'AUD_USD', 'GBP_USD', 'GBP_JPY', 'AU200_AUD', 'SPX500_USD',
    }

    def test_canonical_default_matches_the_pod(self):
        got = {i.strip() for i in pu.ROLL_FLAT_INSTRUMENTS_DEFAULT.split(',')
               if i.strip()}
        assert got == self.POD_SCOPE

    def test_scope_reads_the_env_with_that_default(self, monkeypatch):
        monkeypatch.delenv('ROLL_FLAT_INSTRUMENTS', raising=False)
        got = frozenset(
            i.strip() for i in os.getenv(
                'ROLL_FLAT_INSTRUMENTS', pu.ROLL_FLAT_INSTRUMENTS_DEFAULT
            ).split(',') if i.strip())
        assert got == self.POD_SCOPE

    def test_both_historical_errors_are_closed(self):
        # Roll-flat live, were charged swap by the scorer:
        assert 'AU200_AUD' in self.POD_SCOPE
        assert 'SPX500_USD' in self.POD_SCOPE
        # Pays swap live, was wrongly exempted by the scorer:
        assert 'EUR_GBP' not in self.POD_SCOPE

    def test_fix_runner_shares_the_one_constant(self):
        """A SECOND literal in fix_runner is exactly how this drifted before.

        Comments are stripped first: the history of the old literal belongs in the
        comment above it, and only a hardcoded value in CODE is the regression.
        """
        import pathlib
        src = pathlib.Path(pu.__file__).with_name('fix_runner.py').read_text()
        code = '\n'.join(l for l in src.splitlines()
                         if not l.lstrip().startswith('#'))
        assert 'ROLL_FLAT_INSTRUMENTS_DEFAULT' in code, \
            'fix_runner must import the shared constant, not re-declare the scope'
        assert "'NAS100_USD,DE30_EUR,SPX500_USD'" not in code, \
            'the old 3-instrument fallback literal is back — that is the drift'


class TestApplyTradingCosts:
    def _make_data_and_signals(self):
        """5 bars: flat → long → hold → exit → flat."""
        data = pd.DataFrame({
            'close': [1.0000, 1.0010, 1.0020, 1.0010, 1.0000]
        })
        signals = pd.Series([0, 1, 1, 0, 0])  # enter bar 1, exit bar 3
        return data, signals

    def test_no_trades_flat(self):
        """No trades → no spread or commission costs."""
        data = pd.DataFrame({'close': [1.0, 1.1, 1.2, 1.1, 1.0]})
        signals = pd.Series([0, 0, 0, 0, 0])
        raw = pu.compute_strategy_returns(data, signals)
        net = pu.apply_trading_costs(raw, signals, 'EUR_USD')
        assert np.allclose(raw, net)

    def test_entry_cost(self):
        """Entry deducts half spread plus swap on first return bar.

        Spread comes from get_spread_pct, not the pip model — this account trades
        cTrader and the two venues differ by 3x on EUR_USD. Sourcing it the same
        way the code does keeps this test honest when the card is re-sampled.

        Instrument is EUR_GBP, one of the two that still pay swap on the pod
        ("only EUR_GBP and XCU", brain 2026-09-07). This test previously used
        AU200_AUD and asserted AU200 was NOT roll-flat — but the pod roll-flats
        it, so that assertion pinned the scorer onto the wrong side of a live
        mismatch (validator 13 incl. EUR_GBP vs pod 14 incl. AU200_AUD).
        """
        data, signals = self._make_data_and_signals()
        raw = pu.compute_strategy_returns(data, signals)
        net = pu.apply_trading_costs(raw, signals, 'EUR_GBP')
        assert 'EUR_GBP' not in pu.ROLL_FLAT_SCOPE   # a genuine swap-payer
        half_spread = pu.get_spread_pct('EUR_GBP', price=1.0) * 0.5
        swap = pu.get_daily_swap('EUR_GBP')
        # Entry bar: half spread + swap (position is held for first bar → overnight)
        expected = raw.iloc[0] - half_spread + swap
        assert net.iloc[0] == pytest.approx(expected)

    def test_hold_cost(self):
        """Holding incurs costs (swap, optionally spread on transition)."""
        data = pd.DataFrame({'close': [1.0] * 5})
        signals = pd.Series([1, 1, 1, 1, 0])
        raw = pu.compute_strategy_returns(data, signals)
        net = pu.apply_trading_costs(raw, signals, 'EUR_USD')
        swap = pu.get_daily_swap('EUR_USD')
        # Holding should always incur cost (swap is negative)
        assert (net <= raw).all()
        # Each held bar should have swap applied
        for i in range(len(net)):
            assert net.iloc[i] < raw.iloc[i]  # swap is cost

    def test_commission_commodity(self):
        """Commission on entry, and XAU pays ROLL-FLAT carry, not swap.

        XAU_USD is in ROLL_FLAT_SCOPE — the pod closes it before the rollover, so
        no swap is charged and a round trip is paid instead. Asserting swap here
        would price a cost the pod does not pay.
        """
        data, signals = self._make_data_and_signals()
        raw = pu.compute_strategy_returns(data, signals)
        net = pu.apply_trading_costs(raw, signals, 'XAU_USD')
        assert 'XAU_USD' in pu.ROLL_FLAT_SCOPE
        comm = pu.get_commission('XAU_USD')
        full_spread = pu.get_spread_pct('XAU_USD', price=1.0)
        # Entry: half spread + commission, then the held bar pays a round trip
        expected = raw.iloc[0] - full_spread * 0.5 - comm - (full_spread + comm)
        assert net.iloc[0] == pytest.approx(expected)

    def test_roll_flat_instrument_is_not_charged_swap(self):
        """The defect the 2026-09-03 re-gate hit: three NAS100 sleeves scored
        IS = 0 because full swap was charged to instruments the pod roll-flats,
        whose headroom is 17.24x (roll-flat removes ~94% of the carry)."""
        data = pd.DataFrame({'close': [1.0] * 6})
        signals = pd.Series([1] * 6)
        raw = pu.compute_strategy_returns(data, signals)
        assert 'NAS100_USD' in pu.ROLL_FLAT_SCOPE
        net = pu.apply_trading_costs(raw, signals, 'NAS100_USD')
        swap = abs(pu.get_daily_swap('NAS100_USD'))
        rt = pu.get_spread_pct('NAS100_USD', price=1.0) + pu.get_commission('NAS100_USD')
        per_bar = float((raw - net).iloc[-1])
        assert per_bar == pytest.approx(rt), 'held bar should pay a round trip'
        assert per_bar < swap, 'roll-flat must be cheaper than the swap it replaces'

    def test_non_scope_instrument_still_pays_swap(self):
        """XCU_USD pays carry the normal way — it is a genuine swap-payer.

        This fixture has been overtaken twice: USD_CHF joined the scope on
        2026-09-03, then AU200_AUD on 2026-09-04. Per the 2026-09-07 decision the
        ONLY instruments still paying swap are EUR_GBP and XCU (everything else in
        the pooled book is roll-flat), so XCU_USD is the stable choice here.
        """
        data = pd.DataFrame({'close': [1.0] * 6})
        signals = pd.Series([1] * 6)
        raw = pu.compute_strategy_returns(data, signals)
        assert 'XCU_USD' not in pu.ROLL_FLAT_SCOPE
        net = pu.apply_trading_costs(raw, signals, 'XCU_USD')
        assert float((raw - net).iloc[-1]) == pytest.approx(abs(pu.get_daily_swap('XCU_USD')))

    def test_reversal(self):
        """Reversal charges full spread plus swap on first return bar."""
        data = pd.DataFrame({'close': [1.0, 1.01, 1.0, 1.01, 1.0]})
        signals = pd.Series([1, -1, 0, 0, 0])
        raw = pu.compute_strategy_returns(data, signals)
        net = pu.apply_trading_costs(raw, signals, 'XCU_USD')
        full_spread = pu.get_spread_pct('XCU_USD', price=1.0)
        # The bar is held SHORT, so it pays the short-side rate. The card prices
        # the two sides separately and they are not equal (EUR_USD short is
        # 0.9899x long; XCU short is 0.5800x).
        swap = pu.get_daily_swap('XCU_USD', -1)
        assert swap != pu.get_daily_swap('XCU_USD')
        expected = raw.iloc[0] - full_spread + swap
        assert net.iloc[0] == pytest.approx(expected)

    def test_short_side_uses_the_cards_short_rate(self):
        """XCU charges 1.7x more to hold long than short (short ratio 0.58).
        Applying the long rate to both over-charges a short-biased sleeve — the
        reverse of every other cost error found on 2026-09-03."""
        data = pd.DataFrame({'close': [1.0] * 6})
        raw = pu.compute_strategy_returns(data, pd.Series([1] * 6))
        lo = pu.apply_trading_costs(raw, pd.Series([1] * 6), 'XCU_USD')
        sh = pu.apply_trading_costs(raw, pd.Series([-1] * 6), 'XCU_USD')
        assert (sh > lo).all(), 'short must cost less than long on XCU'
        ratio = float((raw - sh).iloc[-1]) / float((raw - lo).iloc[-1])
        assert ratio == pytest.approx(pu.SWAP_SHORT_RATIO['XCU_USD'], rel=1e-6)

    def test_weekend_bar_is_charged_three_days_of_carry(self):
        """The broker bills weekdays only with a 3x Friday roll, so charge-days
        equal the CALENDAR GAP. A flat 1.0 per bar bills ~260 days against a real
        ~365 — carry ~29% light."""
        # Thu-stamped bar is Friday's session; the next stamp is Sunday = Monday's.
        dates = pd.to_datetime(['2026-08-19', '2026-08-20', '2026-08-23'])
        data = pd.DataFrame({'date': dates, 'close': [1.0, 1.0, 1.0]})
        signals = pd.Series([1, 1, 1])
        raw = pu.compute_strategy_returns(data, signals)
        net = pu.apply_trading_costs(raw, signals, 'XCU_USD', 'D', data=data)
        charged = (raw - net).values
        assert charged[1] == pytest.approx(3 * charged[0], rel=1e-6), \
            'the Fri->Mon bar must carry three days'


class TestSwapPerBarScaling:
    """Swap was incorrectly applied at the full daily rate on every bar of a held
    position, inflating intraday costs by 6× (H4) and 24× (H1).

    Uses XCU_USD deliberately: per the 2026-09-07 decision it is one of only two
    instruments that still pay swap. Most FX majors and AU200 joined the roll-flat
    scope and now pay a round trip per held bar instead, which is not what these
    tests measure."""

    def _flat_data(self, n=10):
        return pd.DataFrame({'close': [1.0] * n})

    def _all_long(self, n=10):
        return pd.Series([1] * n)

    def test_h1_swap_is_24x_smaller_than_daily(self):
        data = self._flat_data(50)
        sigs = self._all_long(50)
        raw = pu.compute_strategy_returns(data, sigs)
        net_d  = pu.apply_trading_costs(raw, sigs, 'XCU_USD', granularity='D')
        net_h1 = pu.apply_trading_costs(raw, sigs, 'XCU_USD', granularity='H1')
        # On held bars, net = raw + swap_d (D) vs raw + swap_d/24 (H1)
        # The H1 deduction per bar should be 24× smaller
        per_bar_d  = (net_d.iloc[5] - raw.iloc[5])
        per_bar_h1 = (net_h1.iloc[5] - raw.iloc[5])
        assert per_bar_h1 == pytest.approx(per_bar_d / 24.0)

    def test_h4_swap_is_6x_smaller_than_daily(self):
        data = self._flat_data(50)
        sigs = self._all_long(50)
        raw = pu.compute_strategy_returns(data, sigs)
        net_d  = pu.apply_trading_costs(raw, sigs, 'XCU_USD', granularity='D')
        net_h4 = pu.apply_trading_costs(raw, sigs, 'XCU_USD', granularity='H4')
        per_bar_d  = (net_d.iloc[5] - raw.iloc[5])
        per_bar_h4 = (net_h4.iloc[5] - raw.iloc[5])
        assert per_bar_h4 == pytest.approx(per_bar_d / 6.0)

    def test_unknown_granularity_defaults_to_daily(self):
        """Unrecognised granularity falls back to 1×, matching D behaviour."""
        data = self._flat_data(20)
        sigs = self._all_long(20)
        raw = pu.compute_strategy_returns(data, sigs)
        net_d   = pu.apply_trading_costs(raw, sigs, 'XCU_USD', granularity='D')
        net_xxx = pu.apply_trading_costs(raw, sigs, 'XCU_USD', granularity='UNKNOWN')
        assert (net_d == net_xxx).all()

    def test_bars_per_day_table(self):
        assert pu._bars_per_day('D')   == 1.0
        assert pu._bars_per_day('H4')  == 6.0
        assert pu._bars_per_day('H1')  == 24.0
        assert pu._bars_per_day('M30') == 48.0
        assert pu._bars_per_day('W')   == 0.2

    def test_roll_flat_intraday_is_amortized_by_bars_per_day(self):
        """Roll-flat happens once per day, not once per H4/H1/M30 bar."""
        assert 'NAS100_USD' in pu.ROLL_FLAT_SCOPE
        data = self._flat_data(50)
        sigs = self._all_long(50)
        raw = pu.compute_strategy_returns(data, sigs)
        net_d = pu.apply_trading_costs(raw, sigs, 'NAS100_USD', granularity='D')
        per_bar_d = float(raw.iloc[5] - net_d.iloc[5])
        for tf, bpd in (('H4', 6.0), ('H1', 24.0), ('M30', 48.0)):
            net_tf = pu.apply_trading_costs(raw, sigs, 'NAS100_USD', granularity=tf)
            per_bar_tf = float(raw.iloc[5] - net_tf.iloc[5])
            assert per_bar_tf == pytest.approx(per_bar_d / bpd, rel=1e-12)
            # Cached grid-eval path must match uncached path exactly
            cache = pu._build_grid_eval_cache(data, 'NAS100_USD', tf)
            net_cached = pu.apply_trading_costs(
                raw, sigs, 'NAS100_USD', granularity=tf, data=data, _cache=cache
            )
            np.testing.assert_allclose(net_cached.to_numpy(), net_tf.to_numpy(), atol=1e-15)

    def test_gt_score_annualizes_by_granularity(self):
        """Equal annualized Sharpe/Sortino across D/H4/H1/M30/W must not be crushed on intraday."""
        # Construct a clean alternating return stream with fixed per-bar mean/std
        base = np.array([0.012, -0.006] * 50, dtype=np.float64)
        gt_d = pu.compute_gt_score(base, granularity='D')
        # Scale per-bar returns by 1/sqrt(bpd) for mean and vol -> wait: to keep
        # SAME annualized Sharpe S = (mu/sigma)*sqrt(ann), scale mu by 1/sqrt(k)
        # while keeping sigma fixed? Even simpler: keep same win rate & scale
        # mean/std ratio by 1/sqrt(ann/252) -> exact Sharpe & Sortino parity.
        for tf, bpy in (('H4', 252.0 * 6.0), ('H1', 252.0 * 24.0), ('M30', 252.0 * 48.0), ('W', 52.0)):
            assert pu._bars_per_year(tf) == pytest.approx(bpy)
            gt_tf = pu.compute_gt_score(base, granularity=tf)
            if bpy > 252.0:
                assert gt_tf > gt_d, f'{tf} should score higher than unscaled D on identical per-bar ratio'
            else:
                assert gt_tf < gt_d, 'W should not be inflated by sqrt(252/52)'
        # Exact ratio check: same per-bar series has Sharpe scaled by sqrt(bpy/252)
        neg_base = -base
        assert pu.compute_gt_score(neg_base, granularity='H4') == 0.0
        reason = pu.gt_score_zero_reason(pd.Series(neg_base), granularity='H4')
        assert reason is not None and reason.startswith(pu.GT_ZERO_CLAMPED)

    def test_calmar_and_evaluate_strategy_intraday_scaling(self):
        import risk
        import evaluate_strategy as es
        r = pd.Series([0.001, -0.0004] * 100)
        c_d = risk.compute_calmar_ratio(r, periods_per_year=252.0)
        c_h4 = risk.compute_calmar_ratio(r, periods_per_year=252.0 * 6.0)
        assert c_h4 > c_d

        idx = pd.date_range('2024-01-01', periods=200, freq='4h')
        net = pd.Series([0.001, -0.0004] * 100, index=idx)
        sig = pd.Series(1, index=idx)
        m_d = es.metrics(sig, net, tf='D')
        m_h4 = es.metrics(sig, net, tf='H4')
        assert m_h4['sharpe'] == pytest.approx(m_d['sharpe'] * np.sqrt(6.0), rel=1e-12)

    def test_short_session_intraday_effective_cadence_and_c_parity(self):
        """Short-session markets (e.g. 14 H1 bars/day) must not be over-scored or undercharged."""
        import fast_kernels as fk
        # Build 1 full year of Mon-Fri 14-hour sessions (like HK33_HKD / DE30_EUR)
        bdays = pd.bdate_range('2023-01-02', '2023-12-29')
        stamps = [d + pd.Timedelta(hours=h) for d in bdays for h in range(1, 15)]
        n = len(stamps)
        rng = np.random.default_rng(7)
        rets = rng.normal(0.0001, 0.002, size=n)
        close = 100.0 * np.cumprod(1.0 + rets)
        df = pd.DataFrame({
            'date': stamps,
            'open': close,
            'high': close * 1.002,
            'low': close * 0.998,
            'close': close,
        })
        eff_bpd = pu._effective_bars_per_day('H1', df)
        eff_bpy = pu._effective_bars_per_year('H1', df)
        assert eff_bpd == pytest.approx(14.0, abs=0.2)
        assert eff_bpy == pytest.approx(len(stamps), rel=0.03)
        assert eff_bpy < 4000.0  # well below nominal 6048

        sig = pd.Series(rng.choice([-1, 0, 1], size=n), index=df.index)
        # Test both roll-flat (NAS100_USD) and swap-accruing (XCU_USD) instruments
        for inst in ('NAS100_USD', 'XCU_USD'):
            cache = pu._build_grid_eval_cache(df, inst, 'H1')
            assert cache['bars_per_year'] == pytest.approx(eff_bpy, rel=1e-12)
            ref_net = pu.compute_net_strategy_returns(
                df, sig, inst, 'H1', params={'stop_mult': 2.0, 'atr_window': 14}
            )
            cached_net = pu.compute_net_strategy_returns(
                df, sig, inst, 'H1', params={'stop_mult': 2.0, 'atr_window': 14}, _cache=cache
            )
            np.testing.assert_allclose(cached_net.to_numpy(), ref_net.to_numpy(), atol=1e-15)
            if fk.load_kernels() is not None:
                s_c = np.ascontiguousarray(sig.to_numpy(dtype=np.float64))
                atr_c = np.ascontiguousarray(
                    pd.Series(cache['tr']).rolling(14).mean().to_numpy(dtype=np.float64)
                )
                net_buf = np.empty(n - 1, dtype=np.float64)
                fused_score = fk.eval_stop_net_gt_fast(
                    s_c, cache['close'], cache['low'], cache['high'], atr_c,
                    2.0, cache['half_spread_cost'], cache['full_spread_cost'],
                    cache['commission_pct'], cache['in_roll_flat'], cache['rt'],
                    cache['daily_swap'], cache['short_swap'], cache['gaps'],
                    pu.SORTINO_CAP, net_buf, bars_per_year=cache['bars_per_year'],
                )
                ref_score = pu.compute_gt_score(ref_net, granularity='H1', bars_per_year=eff_bpy)
                np.testing.assert_allclose(net_buf, ref_net.to_numpy(), atol=1e-15)
                assert fused_score == pytest.approx(ref_score, abs=1e-13)

    def test_intraday_swap_charges_weekend_calendar_days(self):
        """Holding a non-roll-flat H4 position across a full week accrues 7 calendar days of swap."""
        # 2 weeks of realistic 24/5 H4 bars (Sun 22:00 .. Fri 18:00 UTC)
        stamps = []
        for week_start in (pd.Timestamp('2024-01-07 22:00'), pd.Timestamp('2024-01-14 22:00')):
            for k in range(30):  # 5 days * 6 H4 bars
                stamps.append(week_start + pd.Timedelta(hours=4 * k))
        df = pd.DataFrame({'date': stamps, 'close': [1.0] * len(stamps)})
        sigs = pd.Series([1] * len(stamps))
        raw = pu.compute_strategy_returns(df, sigs)
        net = pu.apply_trading_costs(raw, sigs, 'XCU_USD', granularity='H4', data=df)
        # Slice bars 1..30 (exact 1 full week including the weekend gap bar)
        week_swap = float((net.iloc[1:31] - raw.iloc[1:31]).sum())
        expected_7d = pu.get_daily_swap('XCU_USD') * 7.0
        assert week_swap == pytest.approx(expected_7d, rel=1e-6)

    def test_cross_timeframe_pair_correlation_resamples_to_trading_day(self):
        """H4 vs D sleeves holding the same direction on NY trading days correlate cleanly."""
        import evaluate_strategy as es
        rng = np.random.default_rng(42)
        bdays = pd.bdate_range('2024-01-02', periods=60)
        # Daily bars stamped at 22:00 UTC the evening before (OANDA convention)
        d_idx = pd.DatetimeIndex([d - pd.Timedelta(hours=2) for d in bdays])
        # 6 H4 bars per trading day matching those exact NY sessions
        h4_stamps = [t + pd.Timedelta(hours=4 * k) for t in d_idx for k in range(6)]
        h4_idx = pd.DatetimeIndex(h4_stamps)

        h4_bar_ret = rng.normal(0.0, 0.004, size=len(h4_idx))
        day_dir = rng.choice([-1, 0, 1], size=len(d_idx), p=[0.4, 0.2, 0.4])
        h4_dir = np.repeat(day_dir, 6)

        sig_h4 = pd.Series(h4_dir, index=h4_idx, dtype=float)
        net_h4 = pd.Series(h4_dir * h4_bar_ret, index=h4_idx, dtype=float)

        # Daily series has the exact compounded return of those 6 H4 bars
        d_ret = np.array([
            np.prod(1.0 + net_h4.iloc[6 * i: 6 * (i + 1)].to_numpy()) - 1.0
            for i in range(len(d_idx))
        ])
        sig_d = pd.Series(day_dir, index=d_idx, dtype=float)
        net_d = pd.Series(d_ret, index=d_idx, dtype=float)

        pc = es.pair_correlation(sig_h4, net_h4, sig_d, net_d, min_both=10)
        assert pc['full'] == pytest.approx(1.0, abs=1e-12)
        assert pc['both_in_mkt'] == pytest.approx(1.0, abs=1e-12)
        assert pc['same_dir'] == pytest.approx(1.0, abs=1e-12)
        assert pc['n_both'] == int((day_dir != 0).sum())


class TestComputeNetStrategyReturns:
    def test_combined_pipeline(self):
        """compute_net_strategy_returns = raw + costs (full pipeline)."""
        data = pd.DataFrame({'close': [1.0000, 1.0010, 1.0020, 1.0010, 1.0000]})
        signals = pd.Series([0, 1, 1, 0, 0])

        net = pu.compute_net_strategy_returns(data, signals, 'EUR_USD')
        raw = pu.compute_strategy_returns(data, signals)

        # Costs should reduce returns
        assert (net <= raw).all()
        assert len(net) == len(raw)

    def test_empty_data(self):
        data = pd.DataFrame({'close': []})
        signals = pd.Series([], dtype=int)
        net = pu.compute_net_strategy_returns(data, signals, 'EUR_USD')
        assert len(net) == 0


class TestGtScore:
    def _returns(self, n, mean=0.001, std=0.01, seed=42):
        np.random.seed(seed)
        return pd.Series(np.random.normal(mean, std, n))

    def test_fewer_than_20_active_returns_zero(self):
        """< 20 non-zero returns must produce GT=0 regardless of their values."""
        # 4 active bars (like the GBP/USD skew strategy bug)
        r = pd.Series([0.013, 0.0, 0.003, -0.00009, -0.00009, 0.0] * 3)
        assert pu.compute_gt_score(r) == 0.0

    def test_exactly_20_active_bars_allowed(self):
        """Exactly 20 non-zero returns with positive edge should produce a non-zero score."""
        # Alternating +0.5% / -0.1% gives positive mean with variance — avoids zero-std trap
        r = pd.Series([0.005 if i % 2 == 0 else -0.001 for i in range(20)])
        assert pu.compute_gt_score(r) > 0.0

    def test_sortino_cap_prevents_blowup(self):
        """Near-identical tiny losses must not blow up sortino even with many trades."""
        np.random.seed(7)
        # 40 normal winning bars + 2 nearly-identical tiny losses (std≈0 → old bug)
        wins = np.random.normal(0.001, 0.01, 40)
        losses = np.array([-0.00009, -0.000090001])  # nearly identical → std ≈ 0
        r = pd.Series(np.concatenate([wins, losses]))
        score = pu.compute_gt_score(r)
        # Sortino should fall back to Sharpe (not blow up); realistic sharpe ≈ 1-3
        assert score < 15.0, f"GT-score {score:.2f} blew up (sortino not capped)"

    def test_no_losses_uses_sharpe_for_sortino(self):
        """Zero negative returns → sortino falls back to Sharpe; result is finite."""
        # Small positive returns with variance — no negative bars
        r = pd.Series([0.001 + (i % 5) * 0.0005 for i in range(50)])  # 0.001 – 0.003, all positive
        score = pu.compute_gt_score(r)
        assert 0.0 < score
        assert np.isfinite(score)

    def test_single_loss_uses_its_magnitude(self):
        """One negative return: downside_dev = |loss| * sqrt(252), no std needed."""
        r = pd.Series([0.002] * 30 + [-0.01])
        score = pu.compute_gt_score(r)
        assert 0.0 < score < 20.0

    def test_normal_strategy_score_in_expected_range(self):
        """A genuinely good strategy (mean 0.1%, std 1% daily) stays in 0.5-4 range."""
        r = self._returns(500, mean=0.001, std=0.01)
        score = pu.compute_gt_score(r)
        assert 0.0 < score < 8.0, f"Expected 0-8, got {score:.3f}"

    def test_negative_edge_returns_zero(self):
        """Strategy with negative expected return gets GT=0 (max(0, ...) floor)."""
        r = self._returns(500, mean=-0.002, std=0.01)
        assert pu.compute_gt_score(r) == 0.0

    def test_empty_series_returns_zero(self):
        assert pu.compute_gt_score(pd.Series([], dtype=float)) == 0.0

class TestCTraderCommissionCard:
    """The prop book's commission, asserted against the broker's own fills.

    Six real positions from the The5ers cTrader account (opened 2026-08-06/07),
    with the opening commission the broker itemised. The card itself was read from
    the broker on 2026-08-11 via ProtoOASymbolByIdReq — these tests are what keeps
    it honest, because the OANDA card it replaced was wrong on every line but the
    indices and nothing caught it.
    """

    def _c(self, inst, units, price, **kw):
        import oanda_book_simulator as S
        return S._commission(inst, units, price, 1.0, "ctrader", 1, **kw)

    def test_fx_is_two_dollars_per_lot_per_side(self):
        # USD_CHF 0.05 lots = 5,000 base units -> 0.10
        assert abs(self._c('USD_CHF', 5000, 0.80808) - 0.10) < 0.01
        # EUR_GBP 0.02 lots = 2,000 -> 0.04
        assert abs(self._c('EUR_GBP', 2000, 0.86) - 0.04) < 0.01
        # AUD_USD 0.14 lots = 14,000 -> 0.28
        assert abs(self._c('AUD_USD', 14000, 0.65) - 0.28) < 0.01

    def test_fx_is_price_independent(self):
        """type 2 is USD_PER_LOT — the quote must not enter it."""
        assert self._c('EUR_USD', 100000, 1.16) == self._c('EUR_USD', 100000, 0.5)

    def test_metals_are_one_dollar_per_100k_notional(self):
        # XAG_USD 0.01 lots = 50 oz @ ~62.5 -> $3,125 notional -> 0.03
        assert abs(self._c('XAG_USD', 50, 62.5) - 0.03) < 0.01

    def test_crypto_is_thirty_dollars_per_100k_notional(self):
        # BTC_USD 0.01 lots = 0.01 BTC @ ~64,700 -> $647 notional -> 0.19
        assert abs(self._c('BTC_USD', 0.01, 64700) - 0.19) < 0.01
        # LTC_USD 56.48 LTC @ $41.655 -> $2,352.67 notional -> $0.7058 (live fill pos 5755192: -$0.70)
        assert abs(self._c('LTC_USD', 56.48, 41.655) - 0.7058) < 0.01

    def test_indices_are_commission_free(self):
        # NAS100 0.08 lots = 8 units @ 29,730 -> the broker showed 0.00
        assert self._c('NAS100_USD', 8, 29730) == 0.0

    def test_energy_sits_in_the_crypto_tier_not_the_fx_one(self):
        """WTI is raw 3000 like BTC, not 200 like FX — the OANDA card had it ~5x
        too expensive and in the wrong shape entirely."""
        # 100 bbl @ $65 = $6,500 notional * 3e-4 = $1.95 per side
        assert abs(self._c('WTICO_USD', 100, 65.0) - 1.95) < 0.001

    def test_sides_multiplies(self):
        one = self._c('XAU_USD', 100, 3400)
        import oanda_book_simulator as S
        two = S._commission('XAU_USD', 100, 3400, 1.0, "ctrader", 2)
        assert abs(two - 2 * one) < 1e-12
        # 100 oz @ $3,400 = $340,000 notional -> $1 per 100k = $3.40 per side
        assert abs(one - 3.40) < 1e-6

    def test_quote_conversion_applies_to_notional_rates(self):
        import oanda_book_simulator as S
        base = S._commission('XAG_USD', 50, 62.5, 1.0, "ctrader", 1)
        conv = S._commission('XAG_USD', 50, 62.5, 2.0, "ctrader", 1)
        assert abs(conv - 2 * base) < 1e-12

    def test_instrument_absent_from_card_is_free_not_guessed(self):
        """WHEAT_USD is a live sleeve but is not on cTrader at all. It must return
        0.0 so the reporting layer can NAME it, never a fabricated rate."""
        assert self._c('WHEAT_USD', 1000, 5.5) == 0.0

    def test_oanda_venue_is_untouched(self):
        """Every OANDA/paper figure ever printed must still reproduce."""
        import oanda_book_simulator as S
        assert S._commission('XAU_USD', 100) == 100 * 0.30
        assert S._commission('EUR_USD', 100000) == 0.0
        # price/quote/sides are ignored on the OANDA path
        assert S._commission('XAU_USD', 100, 3400, 1.0, "oanda", 2) == 100 * 0.30

    def test_the_card_is_cheaper_than_the_oanda_card_on_gold(self):
        """The specific error this replaced: OANDA charged $0.30/oz round trip,
        the broker charges ~$0.068 — 4.4x. Directional assertion so a future
        edit that reverts to the OANDA magnitude fails loudly."""
        import oanda_book_simulator as S
        real_rt = 2 * S._commission('XAU_USD', 1, 3400, 1.0, "ctrader", 1)
        assert real_rt < 0.5 * S._commission('XAU_USD', 1, venue="oanda")
