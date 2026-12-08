"""Shared test isolation.

The provider circuit breaker (`auto_research._PROVIDER_HEALTH`) is deliberately
PROCESS-GLOBAL and survives for a 300s cooldown — correct in production, where a
batch should pay for an outage once rather than on every call. In a test session
it means one test that trips a provider silently reorders every later chain.

That is not hypothetical: it made three tests in test_self_critique.py fail in a
full-suite run while passing in isolation. `self_critique_thesis` correctly called
the demoted chain's new head (`ninerouter:thesis`) while the assertion compared
against the static alias `SELF_CRITIQUE_MODEL` (`byteplus:deepseek-v4-flash`), so
the failure looked like a routing bug and was really leaked state.

Reset it around every test so breaker state is never inherited.
"""
import pytest


@pytest.fixture(autouse=True)
def _reset_token_owner_flag(monkeypatch):
    """Drop the HOST token policy for tests.

    `.env` carries CTRADER_NO_REFRESH=1 on the Mac (the Zeabur pod is the only
    host allowed to rotate the cTrader grant — see ctrader_client._refresh_if_stale).
    env_loader.load_env() runs at conftest import, so every test process inherits
    it; tests that exercise the refresh path itself would then raise instead of
    POSTing. The guard's real behaviour is pinned by the explicit test that sets
    the flag for itself.
    """
    monkeypatch.delenv('CTRADER_NO_REFRESH', raising=False)

@pytest.fixture(autouse=True)
def _no_telegram_from_tests(monkeypatch):
    """A test run must never page a human.

    `fix_runner.flatten_all` reports a rejected pre-roll close through
    `_alert_flat_failure`, which imports and calls `telegram_bot.notify` — and
    `test_roll_flat_close` drives that path with fixtures. A plain pytest run
    therefore delivered a real "1 close(s) REJECTED on 2026-08-11" alert built
    entirely from test data (`nas100_x: AttributeError(...)`). The day in the
    message comes from the fixture clock, so every run re-sent that same alert.

    Tests that assert on notify/notify_html monkeypatch them themselves and
    still win, because their setattr runs after this fixture.
    """
    try:
        import telegram_bot
    except Exception:
        yield
        return
    monkeypatch.setattr(telegram_bot, 'notify', lambda *a, **k: True)
    monkeypatch.setattr(telegram_bot, 'notify_html', lambda *a, **k: True)
    yield


@pytest.fixture(autouse=True)
def _reset_provider_breaker():
    try:
        import auto_research as ar
    except Exception:            # a test env without the module — nothing to reset
        yield
        return
    saved = dict(getattr(ar, '_PROVIDER_HEALTH', {}))
    ar._PROVIDER_HEALTH.clear()
    yield
    ar._PROVIDER_HEALTH.clear()
    ar._PROVIDER_HEALTH.update(saved)


# ── stale-bytecode guard ─────────────────────────────────────────────────────
# `sys.pycache_prefix` on this machine points OUTSIDE the repo
# (~/Library/Caches/com.apple.python/<abs path>), so clearing ./__pycache__ does
# nothing, and CPython invalidates a .pyc on (mtime, size) only. Flip a
# one-character constant back and forth inside a single second — exactly what
# mutation-testing a threshold does — and neither changes, so the interpreter
# happily keeps running bytecode compiled from the edited file.
#
# That is not hypothetical. On 2026-08-22 `validator.DSR_GATE_ENABLED` read True
# with DSR_GATE unset and the source plainly reading '0'; the executed line was a
# stale `environ.get('DSR_GATE', '1')`. It was nearly reported as a production
# finding — the DSR gate silently defaulting ON contradicts a binding decision.
#
# A prose warning is what the validation gates already had, and they stayed wrong
# for eight months. So this checks instead: once per session, compare each repo
# module's cached bytecode against a fresh compile of its source.
import importlib.util
import marshal
import py_compile
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent


def _stale_pyc_modules():
    """Repo modules whose cached bytecode disagrees with their source."""
    stale = []
    for src in sorted(_REPO.glob('*.py')):
        cache = importlib.util.cache_from_source(str(src))
        if not cache or not Path(cache).exists():
            continue                     # never imported, or bytecode disabled
        try:
            # Recompile to a scratch path and compare the CODE, not the header:
            # the header carries the very (mtime, size) pair that failed us.
            # Compile from the ABSOLUTE path: co_filename is marshalled into the
            # code object, so compiling via a relative path makes every module
            # compare unequal for a reason that has nothing to do with staleness.
            fresh = Path(cache).with_suffix('.freshcheck')
            py_compile.compile(str(src.resolve()), cfile=str(fresh), doraise=True,
                               invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH)
            # Compare the CODE, never the 16-byte header — the header carries the
            # very (mtime, size) pair that fails to notice this in the first place.
            cur = marshal.loads(Path(cache).read_bytes()[16:])
            new = marshal.loads(fresh.read_bytes()[16:])
            fresh.unlink(missing_ok=True)
            if (cur.co_code, cur.co_consts) != (new.co_code, new.co_consts):
                stale.append(src.name)
        except Exception:
            continue                     # a syntax error is another test's problem
    return stale


def pytest_sessionstart(session):
    stale = _stale_pyc_modules()
    if not stale:
        return
    where = sys.pycache_prefix or '<alongside each source file>'
    raise pytest.UsageError(
        'STALE BYTECODE — these modules would run code that is NOT what their '
        f'source says: {", ".join(stale)}\n'
        f'Cached bytecode lives at: {where}\n'
        'CPython invalidates on (mtime, size), so a same-size edit inside one '
        'second is invisible to it. Delete the cache for this repo and re-run; '
        'do NOT trust any measurement taken before you do.')


@pytest.fixture(autouse=True)
def _isolate_rotation_counters(tmp_path_factory):
    """Keep the persistent generation walks out of the repo during tests.

    `_build_batch_schedule` resumes AND WRITES BACK its persistent walks when
    their offset argument is None: `.academic_rotation` (the anomaly walk),
    `.creative_rotation` (the creative-constraint walk, added 2026-08-27),
    `.macro_rotation` (the macro-driver walk, added 2026-09-12) and
    `.exploit_rotation` (the exploit cadence, added 2026-09-25). Dozens of call
    sites across the suite pass no offset, so a plain `pytest tests/` was
    advancing production's real walks — and some of those calls render 18,000-slot
    schedules, which drove the creative counter to five digits in one run. The
    exploit counter reached 1388 in the first suite run after it was added. A lost
    or jumped counter costs coverage rather than correctness, but a test run must
    not silently reach into the next batch's schedule.

    Redirect all of them to a temp dir for the whole session.
    """
    try:
        import auto_research as ar
    except Exception:
        yield
        return
    d = tmp_path_factory.mktemp('rotation')
    names = ('_ACADEMIC_ROTATION_FILE', '_CREATIVE_ROTATION_FILE',
             '_MACRO_ROTATION_FILE', '_EXPLOIT_ROTATION_FILE')
    saved = {n: getattr(ar, n, None) for n in names}
    for n in names:
        if saved[n] is not None:
            setattr(ar, n, d / ('.' + n.replace('_ROTATION_FILE', '').lower() + '_rotation'))
    yield
    for n, v in saved.items():
        if v is not None:
            setattr(ar, n, v)

@pytest.fixture(autouse=True)
def _no_live_saturation(monkeypatch, tmp_path):
    """Point `steering._read_saturation` at a file that cannot exist.

    `steering.load()` ends with `_apply_saturation()`, which divides bucket and
    instrument weights by meta_review's LIVE `.auto-research-logs/saturation.json`.
    That file is machine state, not code: on 2026-12-07 it held
    `bucket_divisor.macro = 8`, which turned a parsed `macro: 6` into 1 and made
    `test_steering.py::TestBucketWeights::test_unknown_bucket_and_bad_value_are_dropped`
    fail only in the working repo — a clean worktree passed. The same leak drove
    `test_auto_research.py::...distinct_pair_mechanisms` (damped buckets reshape
    the slot deal, so PAIR slots outnumbered the mechanism pool).

    The path is read at CALL time (`steering._saturation_path`), so the env var is
    enough — no reload. A test that actually wants damping sets `SATURATION_PATH`
    itself and writes the file; this fixture only removes the accidental input.
    """
    monkeypatch.setenv('SATURATION_PATH', str(tmp_path / 'no-saturation.json'))
