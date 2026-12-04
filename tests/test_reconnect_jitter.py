"""Two clients on one account must not phase-lock into mutual eviction.

ds81 runs the prop runner and the h1 EA on the same cTrader account with their own
OAuth tokens. Both can authenticate, but each account-auth evicts the other side's
session, and on 2026-12-04 an immediate re-auth turned that into a 15-25s loop:
the 00:15 pass and the 05:11 boot both died in it. The mitigation is a random hold
before re-authenticating a dropped connection, and a random extra on the boot retry
so the two processes do not start their rounds together.
"""
import random

import pytest

import ctrader_client as cc
import fix_runner as fr


def test_first_connect_is_not_delayed():
    """Nothing was evicted, so there is nothing to yield the account to."""
    assert cc.reconnect_delay(False, rand=lambda: 0.99, cap=12) == 0.0


def test_a_dropped_session_waits_a_bounded_random_time():
    assert cc.reconnect_delay(True, rand=lambda: 0.0, cap=12) == 0.0
    assert cc.reconnect_delay(True, rand=lambda: 0.5, cap=12) == 6.0
    assert cc.reconnect_delay(True, rand=lambda: 0.999, cap=12) == 11.99


def test_delays_actually_spread():
    """A constant would still phase-lock the two clients."""
    seen = {cc.reconnect_delay(True, rand=random.random, cap=12) for _ in range(50)}
    assert len(seen) > 40
    assert all(0 <= d < 12 for d in seen)


def test_boot_retry_is_spread_on_top_of_the_base(monkeypatch):
    monkeypatch.setattr(fr, 'BOOT_RETRY_SECS', 60)
    monkeypatch.setattr(fr, 'BOOT_RETRY_JITTER_SECS', 30)
    slept = []

    def boom(_sleeves):
        raise ValueError('auth timed out')

    with pytest.raises(ValueError):
        fr.build_live_adapters_retrying([], build=boom, sleep=slept.append,
                                        max_attempts=2)
    assert len(slept) == 1
    assert 60 <= slept[0] <= 90
