"""Tests for the pure-Python performance optimizations in pipeline_utils and
oanda_book_simulator: grid_search stop_mult signal caching + safety guards,
precomputed cost/ATR cache parity, NumPy compute_gt_score parity, and
pre-indexed book simulator edge cases.
"""
import numpy as np
import pandas as pd
import pytest

import oanda_book_simulator as obs
import pipeline_utils as pu


def _ohlc_df(n=120, seed=42):
    rng = np.random.default_rng(seed)
    rets = rng.normal(0.0005, 0.01, size=n)
    close = 100.0 * np.cumprod(1.0 + rets)
    high = close * (1.0 + rng.uniform(0.001, 0.012, size=n))
    low = close * (1.0 - rng.uniform(0.001, 0.012, size=n))
    open_ = np.roll(close, 1)
    open_[0] = close[0]
    return pd.DataFrame({
        'date': pd.date_range('2020-01-01', periods=n, freq='B'),
        'open': open_,
        'high': high,
        'low': low,
        'close': close,
    })


def _ref_pandas_gt_score(returns: pd.Series) -> float:
    """Reference pandas implementation of compute_gt_score."""
    if len(returns) < 2:
        return 0.0
    returns = returns.dropna()
    if len(returns) < 2:
        return 0.0
    active = returns[returns != 0]
    if len(active) < 20:
        return 0.0
    annual_ret = returns.mean() * 252
    annual_vol = returns.std() * np.sqrt(252)
    if annual_vol < 1e-6:
        return 0.0
    sharpe = annual_ret / annual_vol
    downside = returns[returns < 0]
    if len(downside) >= 2:
        dd = downside.std() * np.sqrt(252)
    elif len(downside) == 1:
        dd = abs(downside.iloc[0]) * np.sqrt(252)
    else:
        dd = 0.0
    sortino = annual_ret / dd if dd > 1e-8 else sharpe
    sortino = max(-pu.SORTINO_CAP, min(pu.SORTINO_CAP, sortino))
    win_rate = (active > 0).sum() / len(active)
    return float(max(0.0, (sharpe + 2 * sortino + 2 * (win_rate - 0.5)) / 3.0))


class TestGridSearchStopMultSignalCache:
    def test_caches_signals_when_strategy_ignores_stop_mult(self):
        df = _ohlc_df(120)
        calls = []

        def strat(data, params):
            lb = params['lb']
            calls.append(lb)
            ma = data['close'].rolling(lb).mean()
            sig = pd.Series(0, index=data.index)
            sig[data['close'] > ma] = 1
            sig[data['close'] < ma] = -1
            return sig

        grid = {'lb': [5, 10], 'stop_mult': [3.0, 2.0, 1.5]}
        best_p, best_s = pu.grid_search(df, strat, grid, instrument='EUR_USD', granularity='D')
        # 2 lb values × 3 stop_mult = 6 combos, but only 2 strategy_func calls
        assert len(calls) == 2
        assert 'stop_mult' in best_p
        assert best_s >= 0.0

    def test_does_not_cache_when_strategy_reads_stop_mult_statically(self):
        df = _ohlc_df(120)
        calls = []

        def strat_reads_stop(data, params):
            calls.append(params['stop_mult'])
            s = pd.Series(1 if params['stop_mult'] >= 2.0 else -1, index=data.index)
            return s

        grid = {'lb': [5, 10], 'stop_mult': [3.0, 2.0, 1.5]}
        pu.grid_search(df, strat_reads_stop, grid, instrument='EUR_USD', granularity='D')
        assert len(calls) == 6

    def test_spy_catches_dynamic_stop_mult_lookup(self):
        df = _ohlc_df(120)
        calls = []

        def strat_dynamic(data, params):
            key = 'stop' + '_mult'
            val = params.get(key, 2.0)
            calls.append(val)
            return pd.Series(1 if val > 2.0 else -1, index=data.index)

        grid = {'lb': [5, 10], 'stop_mult': [3.0, 2.0, 1.5]}
        pu.grid_search(df, strat_dynamic, grid, instrument='EUR_USD', granularity='D')
        assert len(calls) == 6

    def test_spy_catches_dict_iteration_and_kwargs_unpacking(self):
        df = _ohlc_df(120)
        calls_iter = []
        calls_kw = []

        def strat_iter(data, params):
            calls_iter.append(dict(params.items()))
            return pd.Series(1, index=data.index)

        def _inner(**kw):
            return kw.get('stop_mult', 2.0)

        def strat_kw(data, params):
            calls_kw.append(_inner(**params))
            return pd.Series(1, index=data.index)

        grid = {'lb': [5, 10], 'stop_mult': [3.0, 2.0, 1.5]}
        pu.grid_search(df, strat_iter, grid, instrument='EUR_USD', granularity='D')
        pu.grid_search(df, strat_kw, grid, instrument='EUR_USD', granularity='D')
        assert len(calls_iter) == 6
        assert len(calls_kw) == 6


class TestGridEvalCacheParity:
    @pytest.mark.parametrize('instrument,granularity', [
        ('EUR_USD', 'D'),
        ('NAS100_USD', 'D'),
        ('AU200_AUD', 'D'),
        ('EUR_JPY', 'H4'),
    ])
    def test_cached_net_returns_match_uncached_bit_exact(self, instrument, granularity):
        df = _ohlc_df(200, seed=7)
        ma = df['close'].rolling(10).mean()
        sig = pd.Series(0, index=df.index)
        sig[df['close'] > ma] = 1
        sig[df['close'] < ma] = -1

        cache = pu._build_grid_eval_cache(df, instrument, granularity)
        for stop_mult in (3.0, 2.0, 1.5):
            params = {'stop_mult': stop_mult, 'atr_window': 14}
            uncached = pu.compute_net_strategy_returns(
                df, sig, instrument, granularity, params=params
            )
            cached_arr = pu.compute_net_strategy_returns(
                df, sig, instrument, granularity, params=params,
                _cache=cache, _return_array=True,
            )
            np.testing.assert_allclose(cached_arr, uncached.to_numpy(), rtol=0.0, atol=1e-15)


class TestComputeGtScoreParity:
    @pytest.mark.parametrize('vals', [
        [],
        [0.01],
        [0.01] * 15,
        [0.0] * 40,
        [0.01] * 30,                                      # zero losses
        [0.01] * 25 + [-0.005] + [0.01] * 5,             # 1 loss
        [0.01, -0.005] * 25,                              # 2+ losses
        [-0.02, 0.001] * 25,                              # negative clamped to 0
        [np.nan, 0.01, -0.005, 0.0, 0.02] * 15,           # NaNs + zeros mixed
    ])
    def test_matches_pandas_reference(self, vals):
        s = pd.Series(vals, dtype=float)
        ref = _ref_pandas_gt_score(s)
        assert pu.compute_gt_score(s) == pytest.approx(ref, rel=0.0, abs=1e-14)
        assert pu.compute_gt_score(s.to_numpy()) == pytest.approx(ref, rel=0.0, abs=1e-14)


class TestSimulatorPreindexEdgeCases:
    def test_handles_quote_to_usd_none_and_duplicate_dates(self):
        dates = pd.to_datetime(['2026-01-01', '2026-01-02', '2026-01-02', '2026-01-05'])
        frame = pd.DataFrame({
            'date': dates,
            'open': [100.0, 100.0, 999.0, 102.0],
            'high': [100.0, 103.0, 999.0, 104.0],
            'low': [100.0, 99.0, 999.0, 101.0],
            'close': [100.0, 102.0, 999.0, 103.0],
        })
        sleeve = obs.Sleeve(
            's', 'EUR_USD', frame, pd.Series([1, 1, 1, 1]), pd.Series([1.0] * 4),
            1.0, set(), 100.0, None, units=10.0, direction=1, entry=100.0, stop=0.0,
        )
        res = obs.simulate([sleeve], dates[1], dates[-1])
        # First occurrence of 2026-01-02 (close=102, not 999) must win
        assert len(res) == 2
        assert res.pnl.iloc[0] == pytest.approx(20.0)


class TestCFastKernelsParity:
    def test_c_kernel_compiles_and_loads(self):
        import fast_kernels as fk
        assert fk.load_kernels() is not None

    def test_compute_returns_with_stop_c_matches_python_bit_exact(self, monkeypatch):
        import fast_kernels as fk
        assert fk.load_kernels() is not None
        df = _ohlc_df(500, seed=123)
        rng = np.random.default_rng(99)
        sig = pd.Series(rng.choice([-1, 0, 1], size=len(df)), index=df.index)

        for stop_mult in (1.0, 1.5, 2.0, 3.0):
            # C path
            g_c, h_c = pu.compute_returns_with_stop(df, sig, stop_mult=stop_mult, atr_window=14)
            # Pure-Python fallback
            monkeypatch.setattr(pu, '_stop_loop_fast', None)
            g_py, h_py = pu.compute_returns_with_stop(df, sig, stop_mult=stop_mult, atr_window=14)
            monkeypatch.undo()
            np.testing.assert_allclose(g_c.to_numpy(), g_py.to_numpy(), rtol=0.0, atol=1e-15)
            np.testing.assert_allclose(h_c.to_numpy(), h_py.to_numpy(), rtol=0.0, atol=0.0)

    @pytest.mark.parametrize('guard_mode', ['none', 'perfect', 'slipped', 'leaky'])
    @pytest.mark.parametrize('total_mode', ['underwater', 'static', 'step'])
    @pytest.mark.parametrize('post_halt_flat', [0, 1, 2])
    def test_mc_guarded_replay_matches_python_run_step_bit_exact(
        self, guard_mode, total_mode, post_halt_flat
    ):
        import ctypes
        import sys
        from pathlib import Path
        from types import SimpleNamespace

        import fast_kernels as fk
        lib = fk.load_kernels()
        assert lib is not None

        scripts_dir = str(Path(__file__).resolve().parent.parent / 'scripts')
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import prop_guarded_mc as pg

        rng = np.random.default_rng(42)
        n = 60
        rets = rng.normal(0.001, 0.015, size=n)
        rets[5] = -0.026   # between caught_at (-0.028) and halt (-0.024)
        rets[12] = -0.045  # deep breach
        intra = rets - rng.uniform(0.0, 0.008, size=n)
        intra_eq = intra - rng.uniform(0.0, 0.004, size=n)

        n_steps = 80
        indices = rng.integers(0, n, size=n_steps, dtype=np.int64)
        shock_draws = rng.random(size=n_steps)
        miss_draws = rng.random(size=n_steps)

        class _ReplayRng:
            def __init__(self):
                self.k = 0
                self.cur_day = -1

            def integers(self, lo, hi):
                self.cur_day = self.k
                v = int(indices[self.k])
                self.k += 1
                return v

            def random(self):
                # First draw on a day is shock (if shock_p > 0), next is miss (if leaky)
                if self._used_shock_on == self.cur_day:
                    return float(miss_draws[self.cur_day])
                self._used_shock_on = self.cur_day
                return float(shock_draws[self.cur_day])

        rr = _ReplayRng()
        rr._used_shock_on = -999
        shock_p = 0.05
        a = SimpleNamespace(
            mode=guard_mode, halt=-0.024, slip=0.004, p_miss=0.35,
            post_halt_flat=post_halt_flat, daily=-0.03, total=-0.10,
            total_mode=total_mode, consistency=0.50, max_days=n_steps,
            block=1, bootstrap='moving', tail_shock_prob=shock_p, tail_shock_mult=1.5,
        )
        acct_py = pg._Acct()
        step_total = -0.09 if total_mode == 'static' else -0.10
        out_py, days_py = pg.run_step(
            0.08, rets, rr, a, total=step_total, acct=acct_py,
            intraday=intra, intraday_eq=intra_eq,
        )

        worst_obs = min(float(rets.min()), float(intra.min()), float(intra_eq.min()))
        shock_ret = max(-0.99, min(0.0, worst_obs) * 1.5)
        acct_io = np.array([1.0, 1.0, 0.0, 1.0, 0.0, 0.0], dtype=np.float64)
        days_c = ctypes.c_int64(0)
        rc = lib.mc_guarded_replay_step_c(
            n_steps,
            indices.ctypes.data_as(fk._c_i64_p),
            rets.ctypes.data_as(fk._c_dbl_p),
            intra.ctypes.data_as(fk._c_dbl_p),
            intra_eq.ctypes.data_as(fk._c_dbl_p),
            shock_draws.ctypes.data_as(fk._c_dbl_p),
            miss_draws.ctypes.data_as(fk._c_dbl_p),
            0.08, step_total, -0.10,
            fk._TOTAL_MODE_MAP[total_mode],
            fk._GUARD_MODE_MAP[guard_mode],
            -0.024, 0.004, 0.35, post_halt_flat, -0.03, 0.50, n_steps,
            shock_p, shock_ret,
            acct_io.ctypes.data_as(fk._c_dbl_p),
            ctypes.byref(days_c),
        )
        code_to_name = {0: 'pass', 1: 'daily', 2: 'total', 3: 'timeout'}
        assert code_to_name[rc] == out_py
        assert days_c.value == days_py
        assert acct_io[0] == pytest.approx(acct_py.equity, abs=1e-14)
        assert acct_io[1] == pytest.approx(acct_py.peak, abs=1e-14)
        assert acct_io[2] == pytest.approx(acct_py.max_dd, abs=1e-14)
        assert acct_io[3] == pytest.approx(acct_py.low, abs=1e-14)
        assert acct_io[4] == pytest.approx(acct_py.gain, abs=1e-14)
        assert acct_io[5] == pytest.approx(acct_py.loss, abs=1e-14)

    def test_mc_batch_c_matches_python_distribution(self):
        import fast_kernels as fk
        rng = np.random.default_rng(7)
        rets = rng.normal(0.0006, 0.0055, size=1000)

        # Deterministic check on realsim
        always_pass = fk.mc_realsim_batch_fast(np.full(50, 0.01), 100, 30, 5, -0.03, -0.10, 0.10, 1)
        assert always_pass['counts']['pass'] == 100
        always_daily = fk.mc_realsim_batch_fast(np.full(50, -0.04), 100, 30, 5, -0.03, -0.10, 0.10, 1)
        assert always_daily['counts']['daily'] == 100

        # Statistical agreement on realistic distribution (50k C vs 5k Python)
        import sys
        from pathlib import Path
        scripts_dir = str(Path(__file__).resolve().parent.parent / 'scripts')
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import prop_realsim_mc as prm

        c_res = fk.mc_realsim_batch_fast(rets, 50000, 252, 10, prm.DAILY, prm.TOTAL, prm.PROFIT, 777)
        py_rng = np.random.default_rng(777)
        py_outs = [prm.classify(prm.sample_block(py_rng, rets, 252, 10)) for _ in range(4000)]
        py_pass = sum(1 for o in py_outs if o[0] == 'pass') / 4000
        c_pass = c_res['counts']['pass'] / 50000
        assert abs(c_pass - py_pass) < 0.025

    @pytest.mark.parametrize('instrument,granularity', [
        ('EUR_USD', 'D'),
        ('NAS100_USD', 'D'),
        ('NAS100_USD', 'H4'),
        ('EUR_USD', 'H1'),
        ('AU200_AUD', 'D'),
        ('EUR_JPY', 'H4'),
        ('EUR_JPY', 'W'),
        ('UNKNOWN_PAIR', 'D'),  # exercises array half_spread_cost pip-model path
    ])
    def test_fused_eval_stop_net_gt_c_matches_unfused_bit_exact(self, instrument, granularity):
        import fast_kernels as fk
        assert fk.load_kernels() is not None
        df = _ohlc_df(300, seed=55)
        rng = np.random.default_rng(11)
        sig = pd.Series(rng.choice([-1, 0, 1], size=len(df)), index=df.index)
        s_c = np.ascontiguousarray(sig.to_numpy(dtype=np.float64))

        cache = pu._build_grid_eval_cache(df, instrument, granularity)
        atr_c = np.ascontiguousarray(
            pd.Series(cache['tr']).rolling(14).mean().to_numpy(dtype=np.float64)
        )
        for stop_mult in (3.0, 2.0, 1.5):
            ref_net = pu.compute_net_strategy_returns(
                df, sig, instrument, granularity,
                params={'stop_mult': stop_mult, 'atr_window': 14},
            )
            ref_score = pu.compute_gt_score(ref_net, granularity=granularity)

            net_buf = np.empty(len(df) - 1, dtype=np.float64)
            fused_score = fk.eval_stop_net_gt_fast(
                s_c, cache['close'], cache['low'], cache['high'], atr_c,
                stop_mult, cache['half_spread_cost'], cache['full_spread_cost'],
                cache['commission_pct'], cache['in_roll_flat'], cache['rt'],
                cache['daily_swap'], cache['short_swap'], cache['gaps'],
                pu.SORTINO_CAP, net_buf,
                bars_per_year=cache['bars_per_year'],
            )
            np.testing.assert_allclose(net_buf, ref_net.to_numpy(), rtol=0.0, atol=1e-15)
            assert fused_score == pytest.approx(ref_score, rel=0.0, abs=1e-13)


class TestWalkForwardEarlyAbort:
    def test_early_aborts_when_edge_target_unreachable(self):
        # Monotonically falling series: always-long loses every window (GT=0.0)
        n = 400
        close = 100.0 * np.cumprod(np.full(n, 0.998))
        df = pd.DataFrame({
            'date': pd.date_range('2020-01-01', periods=n, freq='B'),
            'open': close, 'high': close * 1.001, 'low': close * 0.999, 'close': close,
        })
        grid_calls = []

        def always_long(data, params):
            grid_calls.append(len(data))
            return pd.Series(1, index=data.index)

        wf_full = pu.walk_forward(df, always_long, {'p': [1]}, n_windows=5, min_windows_with_edge=0)
        assert wf_full['total_windows'] == 5

        grid_calls.clear()
        wf_early = pu.walk_forward(df, always_long, {'p': [1]}, n_windows=5, min_windows_with_edge=3)
        # After 3 losing windows, 0 + 2 remaining < 3 -> aborts at 3 windows
        assert wf_early['total_windows'] == 3
        assert wf_early['windows_with_edge'] == 0

    def test_does_not_abort_winning_strategy(self):
        # Rising series: always-long wins every window
        n = 400
        rng = np.random.default_rng(7)
        rets = rng.normal(0.005, 0.002, size=n)
        close = 100.0 * np.cumprod(1.0 + rets)
        df = pd.DataFrame({
            'date': pd.date_range('2020-01-01', periods=n, freq='B'),
            'open': close, 'high': close * 1.001, 'low': close * 0.999, 'close': close,
        })

        def always_long(data, params):
            return pd.Series(1, index=data.index)

        wf_full = pu.walk_forward(df, always_long, {'p': [1]}, n_windows=5, min_windows_with_edge=0)
        wf_early = pu.walk_forward(df, always_long, {'p': [1]}, n_windows=5, min_windows_with_edge=3)
        assert wf_early['total_windows'] == 5
        assert wf_early['combined_gt_score'] == pytest.approx(wf_full['combined_gt_score'], abs=1e-14)
        assert wf_early['windows_with_edge'] == wf_full['windows_with_edge']


class TestEvaluateLiveCostAndCache:
    @pytest.mark.parametrize('instrument,tf', [
        ('EUR_USD', 'D'),
        ('NAS100_USD', 'D'),
        ('WTICO_USD', 'D'),
        ('EUR_JPY', 'H4'),
        ('BTC_USD', 'D'),
    ])
    def test_vectorized_live_cost_net_matches_scalar_reference(self, instrument, tf, monkeypatch):
        import evaluate_strategy as E
        import oanda_book_simulator as S

        df = _ohlc_df(120, seed=31)
        df = df.set_index(pd.DatetimeIndex(df['date']))
        # Pin quote_to_usd so test is offline and deterministic
        monkeypatch.setattr(
            S, '_add_quote_to_usd',
            lambda data, inst, s, e, g: data.assign(quote_to_usd=1.0 if inst.endswith('_USD') else 0.01),
        )
        E._Q2U_CACHE.clear()

        rng = np.random.default_rng(77)
        held = rng.choice([-1.0, 0.0, 1.0], size=len(df))
        held[0] = 0.0
        gross = pd.Series(rng.normal(0.0, 0.01, size=len(df) - 1))

        got = E._live_cost_net(df, gross, held, instrument, tf, {})

        # Scalar bar-by-bar reference calling S._half_spread / _commission / swap_charge
        dates = df.index
        prices = df['close'].to_numpy(dtype=float)
        q = np.full(len(df), 1.0 if instrument.endswith('_USD') else 0.01)
        ret = gross.to_numpy(dtype=float).copy()
        pos = held.copy()
        roll_spec, weekend_spec = S.live_carry_scopes()
        roll = S.roll_flat_scope(roll_spec)
        weekend = S.weekend_flat_scope(weekend_spec)
        swaps = S.historical_swap_pct_override()
        daily = tf == 'D'
        bpd = pu._bars_per_day(tf)
        if daily:
            for i in range(1, len(df)):
                if S._weekend_flat_applies(weekend, instrument) and dates[i].weekday() == 3 and pos[i] != 0 and i + 1 < len(df):
                    pos[i + 1] = 0.0
                    ret[i] = 0.0
        ref = ret.copy()
        for i in range(1, len(df)):
            j = i - 1
            p_prev, p_now = pos[i - 1], pos[i]
            px, qq = prices[i], q[i]
            notional = px * qq
            side = (abs(S._half_spread(instrument, 1.0, px, qq)) + abs(S._commission(instrument, 1.0, px, qq, 'ctrader', 1))) / notional
            if (p_prev == 0 and p_now != 0) or (p_prev != 0 and p_now == 0):
                ref[j] -= side
            elif p_prev != 0 and p_now != 0 and p_prev != p_now:
                ref[j] -= 2.0 * side
            elif p_prev != 0 and p_now != 0:
                if roll is None or instrument in roll:
                    ref[j] -= 2.0 * side
                else:
                    gap = max(1, int((dates[i + 1] - dates[i]).days)) if (daily and i + 1 < len(df)) else (1 if daily else 1.0 / bpd)
                    cost = S.swap_charge(instrument, 1.0, px, qq, gap, daily and gap >= 3, False, swap_pct_override=swaps)
                    ref[j] += cost / notional

        np.testing.assert_allclose(got.to_numpy(), ref, rtol=0.0, atol=1e-14)

    def test_book_corr_disk_cache_hits_and_invalidates(self, tmp_path, monkeypatch):
        import evaluate_strategy as E
        import oanda_book_simulator as S

        monkeypatch.setattr(E, '_EVAL_BOOK_CACHE_DIR', tmp_path)
        monkeypatch.setattr(S, '_add_quote_to_usd', lambda data, *a, **k: data.assign(quote_to_usd=1.0))
        E._Q2U_CACHE.clear()

        df = _ohlc_df(80, seed=9)
        df = df.set_index(pd.DatetimeIndex(df['date']))
        builds = []
        monkeypatch.setattr(E, 'build_data', lambda st, start=E.FULL_START, end=E.FULL_END: (builds.append(st['id']), df)[1])

        bst = {
            'id': 'eurusd_cache_test_i1',
            'inst': 'EUR_USD',
            'tf': 'D',
            'arch': 'standard',
            'instrument2': None,
            'code': 'import pandas as pd\ndef generate_signals(df, params):\n    return pd.Series(1, index=df.index)\n',
            'params': {'lb': 5, 'stop_mult': 2.0},
        }
        sig1, net1 = E._get_live_sleeve_series(bst, start='2020-01-01', end='2020-05-01')
        assert len(builds) == 1

        # Second call hits disk cache (no build_data call)
        sig2, net2 = E._get_live_sleeve_series(bst, start='2020-01-01', end='2020-05-01')
        assert len(builds) == 1
        pd.testing.assert_series_equal(sig1, sig2)
        pd.testing.assert_series_equal(net1, net2)

        # Changing params invalidates cache
        bst2 = dict(bst, params={'lb': 10, 'stop_mult': 2.0})
        E._get_live_sleeve_series(bst2, start='2020-01-01', end='2020-05-01')
        assert len(builds) == 2

        # EVAL_BOOK_CACHE=0 bypasses cache
        monkeypatch.setenv('EVAL_BOOK_CACHE', '0')
        E._get_live_sleeve_series(bst, start='2020-01-01', end='2020-05-01')
        assert len(builds) == 3



