"""Batched codegen: one LLM call amortises the static system rules across specs."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
import auto_research as ar


def _item(k):
    return (
        f"### ITEM {k}\n"
        f"```python\ndef generate_signals(df, params):\n    return df['close'] * 0 + {k}\n```\n"
        f"```json\n{{\"param_grid\": {{\"n\": [10, 20]}}, \"archetype\": \"standard\"}}\n```"
    )


def test_extract_code_batch_markers():
    text = _item(1) + "\n" + _item(2)
    out = ar._extract_code_batch(text, 2)
    assert [c['param_grid'] for c in out] == [{'n': [10, 20]}, {'n': [10, 20]}]
    assert '0 + 1' in out[0]['code'] and '0 + 2' in out[1]['code']


def test_extract_code_batch_without_markers_falls_back_to_pairs():
    text = (
        "```python\ndef generate_signals(df, params):\n    return df['close'] * 0 + 1\n```\n"
        "```json\n{\"param_grid\": {\"n\": [10]}}\n```\n"
        "```python\ndef generate_signals(df, params):\n    return df['close'] * 0 + 2\n```\n"
        "```json\n{\"param_grid\": {\"n\": [20]}}\n```"
    )
    out = ar._extract_code_batch(text, 2)
    assert all(c is not None for c in out)
    assert out[0]['param_grid'] == {'n': [10]}
    assert out[1]['param_grid'] == {'n': [20]}


def test_extract_code_batch_partial_marker_failure_does_not_shift_slots():
    """If ITEM 2 fails to parse while ITEM 1 and ITEM 3 succeed, slot 2 must
    stay None (never shifted to receive ITEM 3's code)."""
    broken_item_2 = "### ITEM 2\n```python\ndef generate_signals(df, params):\n    return 0\n```\n```json\n{bad json\n```"
    text = _item(1) + "\n" + broken_item_2 + "\n" + _item(3)
    out = ar._extract_code_batch(text, 3)
    assert out[0] is not None and '0 + 1' in out[0]['code']
    assert out[1] is None
    assert out[2] is not None and '0 + 3' in out[2]['code']


def test_extract_code_batch_markerless_wrong_count_or_parse_error_returns_none():
    """Without markers, a truncated response OR one with a parse error inside
    >n pairs must never shift later pairs onto earlier slots."""
    short = (
        "```python\ndef generate_signals(df, params):\n    return df['close'] * 0 + 1\n```\n"
        "```json\n{\"param_grid\": {\"n\": [10]}}\n```"
    )
    assert ar._extract_code_batch(short, 2) == [None, None]

    # 3 pairs for n=2 where pair #1 fails JSON parse: must NOT return [pair2, pair3]
    over_with_error = (
        "```python\ndef generate_signals(df, params):\n    return df['close'] * 0 + 1\n```\n"
        "```json\n{broken\n```\n"
        "```python\ndef generate_signals(df, params):\n    return df['close'] * 0 + 2\n```\n"
        "```json\n{\"param_grid\": {\"n\": [20]}}\n```\n"
        "```python\ndef generate_signals(df, params):\n    return df['close'] * 0 + 3\n```\n"
        "```json\n{\"param_grid\": {\"n\": [30]}}\n```"
    )
    assert ar._extract_code_batch(over_with_error, 2) == [None, None]


def test_instrument2_extracted_prompted_and_pair_archetype_preserved():
    import pytest
    block = (
        "```python\ndef generate_signals(df, params):\n"
        "    z = (df['spread'] - df['spread'].rolling(20).mean()) / df['spread'].rolling(20).std()\n"
        "    return (z < -2).astype(int) - (z > 2).astype(int)\n```\n"
        "```json\n{\"param_grid\": {\"n\": [20]}, \"archetype\": \"pair\", \"instrument2\": \"XAG_USD\"}\n```"
    )
    cand = ar._extract_code_blocks(block)
    assert cand['instrument2'] == 'XAG_USD'
    assert cand['archetype'] == 'pair'

    # Placeholder/non-string instrument2 values must be ignored; non-dict JSON raises ValueError
    assert ar._parse_instrument2('null') is None
    assert ar._parse_instrument2('None') is None
    assert ar._parse_instrument2(['XAG_USD']) is None
    # Common hallucinated tickers alias to real OANDA symbols; invalid/self return None
    assert ar._parse_instrument2('WTI_USD') == 'WTICO_USD'
    assert ar._parse_instrument2('CL_USD') == 'WTICO_USD'
    assert ar._parse_instrument2('BRENT_USD') == 'BCO_USD'
    assert ar._parse_instrument2('HK50_USD') == 'HK33_HKD'
    assert ar._parse_instrument2('ZW_USD') == 'WHEAT_USD'
    assert ar._parse_instrument2('JPY_USD') == 'USD_JPY'
    assert ar._parse_instrument2('NG_USD') == 'NATGAS_USD'
    assert ar._parse_instrument2('DXY_USD') is None
    assert ar._parse_instrument2('NZ200_AUD') is None
    assert ar._parse_instrument2('XTI_USD', primary='WTICO_USD') is None
    assert ar._parse_instrument2('WTICO_USD', primary='WTICO_USD') is None
    # _reconcile_pair_metadata normalizes aliases and clears invalid/self pairs for fallback
    pair_code = "def generate_signals(df, p): return (df['close'] > df['close_leg2']).astype(int)"
    c_alias = {'instrument': 'BCO_USD', 'archetype': 'pair', 'instrument2': 'CL_USD', 'code': pair_code}
    assert ar._reconcile_pair_metadata(c_alias) == 'pair'
    assert c_alias['instrument2'] == 'WTICO_USD'
    c_self = {'instrument': 'WTICO_USD', 'archetype': 'pair', 'instrument2': 'XTI_USD', 'code': pair_code}
    assert ar._reconcile_pair_metadata(c_self) == 'pair'
    assert 'instrument2' not in c_self
    c_bad = {'instrument': 'CORN_USD', 'archetype': 'pair', 'instrument2': 'DXY_USD', 'code': pair_code}
    assert ar._reconcile_pair_metadata(c_bad) == 'pair'
    assert 'instrument2' not in c_bad
    with pytest.raises(ValueError):
        ar._code_candidate_from_pair('def generate_signals(df, p): return 0', '[]')

    # Pair strategy using only df['spread'] must NOT be hijacked into OANDA bid-ask 'spread'
    assert ar._infer_archetype(cand['code'], declared='pair') == 'pair'
    assert ar._infer_archetype(cand['code'], declared='standard', instrument2='XAG_USD') == 'pair'
    # Plain OANDA spread strategy (not declared pair, no instrument2) still maps to 'spread'
    assert ar._infer_archetype(cand['code'], declared='standard') == 'spread'

    import portfolio
    import live_test
    assert portfolio._infer_archetype(cand['code'], declared='pair') == 'pair'
    assert portfolio._infer_archetype(cand['code'], declared='standard', instrument2='XAG_USD') == 'pair'
    assert live_test._infer_archetype(cand['code'], declared='pair') == 'pair'
    assert live_test._infer_archetype(cand['code'], declared='standard', instrument2='XAG_USD') == 'pair'

    prompt, _tf, _static = ar._build_codegen_prompt(
        {'timeframe': 'D', 'strategy_family': 'cross-market', 'rationale': 'gold/silver',
         'instrument2': 'XAG_USD'},
        'XAU_USD',
    )
    assert 'XAG_USD' in prompt


def test_single_series_code_clears_phantom_pair_archetype_and_instrument2():
    """A single-series OHLC strategy (e.g. WILD thesis mis-tagged cross-market)
    that never references close_leg2 or spread must downgrade to 'standard' and
    drop any phantom instrument2."""
    import portfolio
    import live_test

    single_code = (
        "import pandas as pd\n"
        "def generate_signals(df, params):\n"
        "    c = df['close']\n"
        "    return (c > c.rolling(params['n']).mean()).astype(int)\n"
    )
    assert ar._infer_archetype(single_code, declared='pair', instrument2='EUR_USD') == 'standard'
    assert portfolio._infer_archetype(single_code, declared='pair', instrument2='EUR_USD') == 'standard'
    assert live_test._infer_archetype(single_code, declared='pair', instrument2='EUR_USD') == 'standard'

    cand = {'code': single_code, 'archetype': 'pair', 'instrument2': 'EUR_USD'}
    assert ar._reconcile_pair_metadata(cand) == 'standard'
    assert cand['archetype'] == 'standard'
    assert 'instrument2' not in cand

    # Genuine pair code (subscript or attribute access) keeps archetype='pair' and instrument2
    pair_attr_code = "def generate_signals(df, params):\n    return (df.close > df.close_leg2).astype(int)\n"
    pair_cand = {'code': pair_attr_code, 'archetype': 'pair', 'instrument2': 'EUR_USD'}
    assert ar._reconcile_pair_metadata(pair_cand) == 'pair'
    assert pair_cand['instrument2'] == 'EUR_USD'

    # Slot category names echoed as declared archetype must normalize to 'standard'
    # when code uses OHLC only, while still inferring real data archetypes when referenced.
    for bogus in ('wild', 'academic', 'nnfx', 'gap', 'asset', 'event', '', None):
        assert portfolio._infer_archetype(single_code, declared=bogus) == 'standard'
        assert ar._infer_archetype(single_code, declared=bogus) == 'standard'
        assert live_test._infer_archetype(single_code, declared=bogus) == 'standard'
    macro_code = "def generate_signals(df, params):\n    return (df['us_real_yield'] < 0).astype(int)\n"
    assert portfolio._infer_archetype(macro_code, declared='academic') == 'macro'


def test_validate_code_preserves_scalar_loops_and_still_catches_series_misuse():
    """Stateful numpy loops (bare, parenthesized, inline scalar assignment, if(...))
    must not be rewritten or rejected, while real un-subscripted Series misuse in if
    statements alongside params[...] or other indexed arrays must still be rejected."""
    valid_loop = (
        "import pandas as pd\n"
        "import numpy as np\n"
        "def generate_signals(df, params):\n"
        "    close = df['close'].to_numpy()\n"
        "    long_entry = (df['close'] > df['close'].rolling(10).mean()).to_numpy()\n"
        "    trend_ok = (df['close'] > df['close'].rolling(50).mean()).to_numpy()\n"
        "    pos = np.zeros(len(close), dtype=int)\n"
        "    in_pos = False\n"
        "    for i in range(len(close)):\n"
        "        enter_ok = not in_pos and long_entry[i] and trend_ok[i]\n"
        "        long_signal = (not in_pos) and (long_entry[i]) and (trend_ok[i])\n"
        "        if (not in_pos) and (long_entry[i]) and (trend_ok[i]):\n"
        "            in_pos = True\n"
        "            pos[i] = 1\n"
        "        elif(in_pos == True and not trend_ok[i] and enter_ok and long_signal):\n"
        "            in_pos = False\n"
        "    return pd.Series(pos, index=df.index)\n"
    )
    err, cleaned = ar._validate_code(valid_loop)
    assert err is None
    assert 'enter_ok = not in_pos and long_entry[i] and trend_ok[i]' in cleaned
    assert 'long_signal = (not in_pos) and (long_entry[i]) and (trend_ok[i])' in cleaned
    assert 'if (not in_pos) and (long_entry[i]) and (trend_ok[i]):' in cleaned
    assert 'elif(in_pos == True and not trend_ok[i] and enter_ok and long_signal):' in cleaned

    for bad_if in (
        "    if long_entry and params['use_filter']:\n        pass\n",
        "    if long_entry and close_arr[i] > 0:\n        pass\n",
    ):
        bad_code = (
            "import pandas as pd\n"
            "import numpy as np\n"
            "def generate_signals(df, params):\n"
            "    close_arr = df['close'].to_numpy()\n"
            "    long_entry = df['close'] > df['close'].rolling(10).mean()\n"
            "    i = 0\n"
            + bad_if
            + "    return long_entry.astype(int)\n"
        )
        bad_err, _ = ar._validate_code(bad_code)
        assert bad_err is not None and '"and"/"or"' in bad_err


def test_validate_basic_signals_returns_timeout_even_after_prior_clearing_combos(monkeypatch):
    import contextlib
    import pandas as pd
    import data_fetcher as df_mod

    df = pd.DataFrame({
        'date': pd.date_range('2019-01-01', periods=60, freq='D'),
        'open': 1.0, 'high': 1.1, 'low': 0.9, 'close': 1.0,
    })
    monkeypatch.setattr(df_mod, 'get_candles_date_range', lambda *a, **k: df)

    calls = {'n': 0}

    @contextlib.contextmanager
    def timeout_on_second():
        calls['n'] += 1
        if calls['n'] >= 2:
            raise TimeoutError('Strategy call exceeded 30s timeout')
        yield

    monkeypatch.setattr(ar.pu, '_strategy_timeout', timeout_on_second)
    # Combo 1 fires 60 signals (clearing min_signals and setting best_count=60);
    # Combo 2 times out: must return TimeoutError immediately (never None or 'only ...')
    code = (
        "import pandas as pd\n"
        "def generate_signals(df, params):\n"
        "    return pd.Series(1, index=df.index)\n"
    )
    err = ar._validate_basic_signals(code, {'n': [5, 10, 15]},
                                     instrument='EUR_USD', timeframe='D')
    assert err is not None and err.startswith('runtime error: TimeoutError:')
    assert calls['n'] == 2


def test_validator_full_data_failure_returns_clean_fail_not_unboundlocal(monkeypatch):
    import pandas as pd
    import validator as V

    dev_df = pd.DataFrame({
        'date': pd.date_range('2015-01-01', periods=150, freq='D'),
        'open': 1.0, 'high': 1.1, 'low': 0.9, 'close': 1.0,
    })
    fetch_calls = {'n': 0}

    def fake_fetch(*a, **k):
        fetch_calls['n'] += 1
        if fetch_calls['n'] == 1:
            return dev_df
        raise RuntimeError('OANDA 502 on full_data')

    recorded = []
    monkeypatch.setattr(V, 'get_candles_date_range', fake_fetch)
    monkeypatch.setattr(V, 'record_validation', lambda *a, **k: recorded.append(a))

    cand = {
        'strategy_id': 'test_full_fail_1',
        'code': "import pandas as pd\ndef generate_signals(df, params):\n    return pd.Series(0, index=df.index)\n",
        'param_grid': {'n': [10]},
        'rationale': 'test',
        'instrument': 'EUR_USD',
        'timeframe': 'D',
        'archetype': 'standard',
    }
    passed, msg = V.validate_strategy(cand, skip_insert=True)
    assert passed is False
    assert 'full_data' in msg and 'OANDA 502' in msg
    assert len(recorded) == 1 and recorded[0][0] == 'test_full_fail_1'


def test_batch_codegen_uses_one_call_for_two_specs(monkeypatch):
    calls = []

    class FakeResp:
        status_code = 200
        text = '{}'

        def json(self):
            return {'choices': [{'message': {'content': _item(1) + '\n' + _item(2)},
                                 'finish_reason': 'stop'}]}

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append(json)
        return FakeResp()

    monkeypatch.setattr(ar.requests, 'post', fake_post)
    monkeypatch.setattr(ar, '_route_model', lambda m, k=None: ('https://x/v1', 'k', m, True))
    monkeypatch.setattr(ar, 'CODE_FALLBACK_MODELS', ['ninerouter:codegen'])
    monkeypatch.setattr(ar, '_chain_order', lambda models: list(models))
    res = ar.generate_code_batch_via_openrouter(['SPEC ONE', 'SPEC TWO'], system_prompt='RULES')
    assert res['success'] is True
    assert len(calls) == 1
    assert len(res['candidates']) == 2
    assert all(c is not None for c in res['candidates'])
    assert calls[0]['max_tokens'] >= 2 * 2200


def test_fidelity_judge_disabled_by_default_but_pin_check_still_runs(monkeypatch):
    monkeypatch.setattr(ar, 'FIDELITY_CRITIQUE_ENABLED', False)

    def boom(*a, **k):
        raise AssertionError('LLM fidelity judge called while disabled')

    monkeypatch.setattr(ar, 'post_codegen_fidelity_critique', boom)
    ok = ar._fidelity_verdict({}, {'code': 'x'}, 'EUR_USD')
    assert ok['verdict'] == 'pass'
    bad = ar._fidelity_verdict(
        {'_pinned': 'window=post-event-reaction|gate-site=filter-when',
         'filter_condition': 'days_to_event <= 2'},
        {'code': 'signal = days_to_event <= 2'}, 'EUR_USD')
    assert bad['verdict'] == 'reject' and bad['served_by'] == 'deterministic-pin'
