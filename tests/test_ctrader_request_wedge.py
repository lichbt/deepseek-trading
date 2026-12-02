"""A stream of REQUEST timeouts must not wedge the client forever.

2026-12-02, ds81: equity and the deferred-drain snapshot answered
`TimeoutError(10, 'Deferred')` for ~20 minutes while interleaved samples
succeeded, so the runner's 10-tick miss streak never tripped and only a manual
container restart cleared it. Auth timeouts already escalated
(AUTH_REBUILD_AFTER); plain request timeouts did not.

The contract: every timeout still raises to the caller, but once the streak hits
the limit the transport is DISCARDED, so the next start() builds a fresh one
instead of waiting on a connection that will never answer.
"""
import os
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ctrader_client as cc  # noqa: E402


def _client():
    """A CTraderClient whose connection is faked: no env, no tokens, no socket."""
    c = object.__new__(cc.CTraderClient)
    c._req_timeouts = 0
    c._auth_fails = 0
    c._lock = threading.Lock()
    c._authed = threading.Event()
    c._authed.set()
    c._subscribed = set()
    c._heartbeat = None

    class _Conn:
        def stopService(self):
            pass
    c._client = _Conn()
    return c


def test_threshold_is_three_and_exclusive():
    assert cc.timeout_rebuild(1) is False
    assert cc.timeout_rebuild(2) is False
    assert cc.timeout_rebuild(cc.REQUEST_REBUILD_AFTER) is True
    assert cc.timeout_rebuild(5) is True
    assert cc.timeout_rebuild(1, limit=1) is True


def test_timeouts_below_threshold_keep_the_connection():
    c = _client()
    for _ in range(cc.REQUEST_REBUILD_AFTER - 1):
        c._request_timeout('test')
    assert c._client is not None, 'jitter must not tear down a working transport'
    assert c._req_timeouts == cc.REQUEST_REBUILD_AFTER - 1


def test_streak_of_timeouts_discards_so_next_start_rebuilds():
    c = _client()
    for _ in range(cc.REQUEST_REBUILD_AFTER):
        c._request_timeout('test')
    assert c._client is None, 'a wedged transport must be forgotten, not kept'
    assert c._authed.is_set() is False
    assert c._req_timeouts == 0, 'counter resets with the connection'


def test_twisted_timeout_failure_is_recognised():
    class F:
        def check(self, exc):
            return False

        def __str__(self):
            return "[Failure instance: Traceback: TimeoutError: (10, 'Deferred')]"
    assert cc._is_timeout_failure(F()) is True

    class G:
        def check(self, exc):
            return False

        def __str__(self):
            return '[Failure instance: TRADING_DISABLED]'
    assert cc._is_timeout_failure(G()) is False
