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
