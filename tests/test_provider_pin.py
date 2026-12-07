"""Tests for _provider_for_model — the OpenRouter provider pin that lands paid
first-party DeepSeek calls on a consistent provider so its prompt cache hits
across batches, without breaking :free variants or non-deepseek models."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import auto_research as ar


class TestProviderForModel:
    def test_paid_deepseek_is_pinned_with_fallbacks_on(self):
        p = ar._provider_for_model('deepseek/deepseek-v4-flash')
        assert p == {'order': ['deepseek'], 'allow_fallbacks': True}
        # allow_fallbacks MUST stay True — pinning must not remove resilience
        assert p['allow_fallbacks'] is True

    def test_paid_deepseek_chat_is_pinned(self):
        assert ar._provider_for_model('deepseek/deepseek-chat') is not None

    def test_free_deepseek_variant_not_pinned(self):
        # ':free' routes to third-party free hosts — pinning 'deepseek' would break it
        assert ar._provider_for_model('deepseek/deepseek-v4-flash:free') is None

    def test_non_deepseek_not_pinned(self):
        assert ar._provider_for_model('openai/gpt-oss-120b:free') is None
        assert ar._provider_for_model('meta-llama/llama-3.3-70b-instruct:free') is None

    def test_direct_models_not_pinned(self):
        assert ar._provider_for_model(ar.THESIS_MODEL) is None
        assert ar._provider_for_model(ar.THESIS_FALLBACK) is None
        assert ar._provider_for_model(ar.THESIS_FINAL_FALLBACK) is None
        assert ar._provider_for_model(ar.SELF_CRITIQUE_MODEL) is None


class TestDirectProviderRoutes:
    def test_cline_route_strips_prefix(self, monkeypatch):
        monkeypatch.setattr(ar, "CLINE_BASE", "https://cline.example/v1")
        monkeypatch.setattr(ar, "CLINE_KEY", "token")
        assert ar._route_model("cline:code-model") == (
            "https://cline.example/v1", "token", "code-model", True)

    def test_opencode_route_strips_prefix(self, monkeypatch):
        monkeypatch.setattr(ar, "OPENCODE_BASE", "https://opencode.example/v1")
        monkeypatch.setattr(ar, "OPENCODE_KEY", "token")
        assert ar._route_model("opencode:glm-5.2") == (
            "https://opencode.example/v1", "token", "glm-5.2", True)

    def test_codegen_head_is_explicitly_routed_and_a_tail_would_have_to_differ(self):
        """The head is explicitly routed; if a tail exists it must be a DIFFERENT
        provider.

        DECISION 2026-12-07 (issue #5): the deployed chains are single-provider
        and that is accepted, because no second leg is reachable — alibaba tokens
        answer 401/403, the OpenRouter key is at $0 (402), and
        byteplus/cline/deepseek keys are absent. A one-entry chain therefore
        passes. The property still worth pinning is the one that catches a
        half-added fallback: a second entry on the SAME provider buys nothing and
        looks like redundancy, and the head must never be silently defaulted to
        OpenRouter. Router liveness is watched by
        `scripts/book_watch.py::provider_findings`, not by this test.
        """
        chain = ar.CODE_FALLBACK_MODELS
        head = chain[0]
        assert ar._provider_of(head).endswith(':'), f'head is not explicitly routed: {head}'
        if len(chain) > 1:
            providers = {ar._provider_of(m) for m in chain}
            assert len(providers) >= 2, (
                f'chain has {len(chain)} entries but only one provider '
                f'{sorted(providers)} — a same-provider tail is not a fallback: {chain}')


class TestParseModelChain:
    """_parse_model_chain turns comma-separated route IDs
    (THESIS_MODELS=cline:foo,byteplus:bar,ninerouter:thesis) into a clean list,
    falling back to the default when unset/effectively empty. Stdlib only."""
    ENV = 'THESIS_MODELS'

    def test_unset_returns_default_copy(self, monkeypatch):
        monkeypatch.delenv(self.ENV, raising=False)
        dflt = ['byteplus:a', 'ninerouter:b']
        out = ar._parse_model_chain(self.ENV, dflt)
        assert out == dflt
        assert out is not dflt  # always a fresh list, never the caller's object

    def test_empty_or_whitespace_returns_default(self, monkeypatch):
        for raw in ('', '   ', '\t'):
            monkeypatch.setenv(self.ENV, raw)
            assert ar._parse_model_chain(self.ENV, ['byteplus:a']) == ['byteplus:a']

    def test_trims_whitespace_per_entry(self, monkeypatch):
        monkeypatch.setenv(self.ENV, '  byteplus:a , ninerouter:b ,cline:c  ')
        assert ar._parse_model_chain(self.ENV, []) == [
            'byteplus:a', 'ninerouter:b', 'cline:c']

    def test_drops_empty_entries(self, monkeypatch):
        monkeypatch.setenv(self.ENV, 'byteplus:a,, ,ninerouter:b')
        assert ar._parse_model_chain(self.ENV, []) == [
            'byteplus:a', 'ninerouter:b']

    def test_drops_unresolved_prefix_tokens(self, monkeypatch):
        # a bare `cline:` (prefix with no model after it) is skipped
        monkeypatch.setenv(self.ENV, 'byteplus:a,cline:,ninerouter:b')
        assert ar._parse_model_chain(self.ENV, []) == [
            'byteplus:a', 'ninerouter:b']

    def test_all_filtered_falls_back_to_default(self, monkeypatch):
        # never an empty chain — a misconfigured env falls back to the default
        monkeypatch.setenv(self.ENV, 'cline:,,:')
        dflt = ['byteplus:a', 'ninerouter:b']
        assert ar._parse_model_chain(self.ENV, dflt) == dflt

    def test_env_override_preserves_order(self, monkeypatch):
        monkeypatch.setenv(self.ENV, 'ninerouter:z,byteplus:a,cline:c')
        assert ar._parse_model_chain(self.ENV, []) == [
            'ninerouter:z', 'byteplus:a', 'cline:c']


class TestModelChainWiring:
    """The live module wires each *_MODELS chain through _parse_model_chain, and
    the legacy single-model aliases are derived from the chain head/tail."""

    def test_thesis_chain_wired_to_thesis_models_env(self):
        assert ar.THESIS_MODELS == ar._parse_model_chain(
            'THESIS_MODELS', ar._DEFAULT_THESIS_MODELS)

    def test_critique_chain_wired_to_critique_models_env(self):
        assert ar.CRITIQUE_MODELS == ar._parse_model_chain(
            'CRITIQUE_MODELS', ar._DEFAULT_CRITIQUE_MODELS)
        assert ar.SELF_CRITIQUE_MODELS is ar.CRITIQUE_MODELS

    def test_codegen_chain_wired_to_codegen_models_env(self):
        assert ar.CODEGEN_MODELS == ar._parse_model_chain(
            'CODEGEN_MODELS', ar._DEFAULT_CODEGEN_MODELS)
        assert ar.CODE_FALLBACK_MODELS is ar.CODEGEN_MODELS

    def test_legacy_aliases_derived_from_chain(self):
        assert ar.THESIS_MODEL == ar.THESIS_MODELS[0]
        assert ar.THESIS_FALLBACK == (
            ar.THESIS_MODELS[1] if len(ar.THESIS_MODELS) > 1 else ar.THESIS_MODELS[0])
        assert ar.THESIS_FINAL_FALLBACK == ar.THESIS_MODELS[-1]
        assert ar.SELF_CRITIQUE_MODEL == ar.CRITIQUE_MODELS[0]

    def test_chains_never_empty(self):
        for label, chain in (('thesis', ar.THESIS_MODELS),
                             ('critique', ar.CRITIQUE_MODELS),
                             ('codegen', ar.CODEGEN_MODELS),
                             ('default_thesis', ar._DEFAULT_THESIS_MODELS)):
            assert chain, f'{label} chain must never be empty'

    def test_live_env_chains_match_current_routing(self):
        """Every chain is explicitly routed; a multi-entry chain must span providers.

        DECISION 2026-12-07 (issue #5): single-provider chains are ACCEPTED. No
        second leg is reachable — alibaba answers 401/403, OpenRouter is at $0
        (402), byteplus/cline/deepseek keys are absent — so a one-entry chain is
        the honest state, not a misconfiguration to fail on. What still fails is
        the half-added fallback: two entries on the same provider look like
        redundancy and buy nothing. Router liveness is covered by
        `scripts/book_watch.py::provider_findings` (PROVIDER_UNREACHABLE), which
        matters here because the critique gate fails OPEN.

        This used to assert `opencode:` led every chain. Which provider leads is
        DEPLOYMENT config, not code — the chains moved to byteplus in 2026-08 and
        the assertion went stale, exactly the failure commit 4a58d69 fixed
        elsewhere. That lesson is why the multi-provider assertion is now
        conditional instead of absolute.
        """
        for name in ('THESIS_MODELS', 'CRITIQUE_MODELS', 'CODEGEN_MODELS'):
            chain = getattr(ar, name)
            assert ar._provider_of(chain[0]).endswith(':'), \
                f'{name} head is not explicitly routed: {chain}'
            if len(chain) > 1:
                providers = {ar._provider_of(m) for m in chain}
                assert len(providers) >= 2, (
                    f'{name} has {len(chain)} entries but only one provider '
                    f'{sorted(providers)} — that is not a fallback: {chain}')


class TestNinerouterModelIds:
    """Each 9router chain tail names a model/combo that must exist in 9router.
    `codegen` and `thesis` both serve ds/deepseek-flash; `critique` is a
    multi-member combo (deepseek-v4-pro first)."""

    def _defaults_with(self, **env):
        import json, subprocess
        code = (
            "import os, json, sys;"
            "os.environ.update(%r);" % (env,)
            + "os.environ.pop('THESIS_MODELS', None); os.environ.pop('CRITIQUE_MODELS', None);"
            "os.environ.pop('CODEGEN_MODELS', None);"
            "sys.path.insert(0, %r);" % os.path.dirname(os.path.dirname(__file__))
            + "import auto_research as a;"
            "print(json.dumps([a._DEFAULT_THESIS_MODELS[-1], a._DEFAULT_CRITIQUE_MODELS[-1],"
            " a._DEFAULT_CODEGEN_MODELS[-1]]))")
        out = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True)
        assert out.returncode == 0, out.stderr
        return json.loads(out.stdout.strip().splitlines()[-1])

    def test_ids_come_from_env_with_combo_defaults(self):
        assert self._defaults_with(NINEROUTER_THESIS_MODEL='thesis',
                                   NINEROUTER_CRITIQUE_MODEL='critique',
                                   NINEROUTER_CODEGEN_MODEL='codegen') == [
            'ninerouter:thesis', 'ninerouter:critique', 'ninerouter:codegen']

    def test_critique_has_its_own_env_var(self):
        # Before 2026-09-17 critique reused NINEROUTER_THESIS_MODEL, so pointing
        # thesis at a new combo silently moved the critique leg with it.
        assert self._defaults_with(NINEROUTER_THESIS_MODEL='thesis',
                                   NINEROUTER_CRITIQUE_MODEL='other')[1] == 'ninerouter:other'
