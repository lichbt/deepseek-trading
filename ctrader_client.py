"""
cTrader Open API client core — connection, auth, heartbeat, reconnect, tokens.

READ-ONLY by design: this module never places, amends or closes an order. It is the
foundation the execution layer is built on, kept separate so the risky surface can be
reviewed on its own.

Why this exists instead of `ctrader_adapter.CTraderAdapter`: that class cannot run.
`_connect()` calls `self._client.connect()`, which does not exist — `ctrader_open_api.Client`
subclasses Twisted's `ClientService`, whose entry point is `startService()` and which does
nothing without a RUNNING REACTOR. Its `_send_sync()` then blocks on `queue.get()` while no
reactor turns, so it deadlocks even once the method name is fixed.

The core problem this module solves: `fix_runner.py` is synchronous (a plain `while` loop)
but Twisted is asynchronous. So the reactor runs in a background daemon thread and every
public method blocks the caller until the reactor thread answers.

Usage:
    client = get_client()
    client.start()
    for pos in client.get_positions():
        print(pos['position_id'], pos['sl'])
"""

import json
import os
import queue
import random
import threading
import time
from typing import Dict, List, Optional, Tuple

import requests

from twisted.internet import reactor
from twisted.internet.task import LoopingCall

from ctrader_open_api import Client, TcpProtocol, EndPoints, Protobuf
from ctrader_open_api.messages.OpenApiCommonMessages_pb2 import ProtoHeartbeatEvent
from ctrader_open_api.messages.OpenApiMessages_pb2 import (
    ProtoOAApplicationAuthReq,
    ProtoOAAccountAuthReq,
    ProtoOATraderReq,
    ProtoOASymbolsListReq,
    ProtoOASymbolByIdReq,
    ProtoOAReconcileReq,
    ProtoOAGetPositionUnrealizedPnLReq,
    ProtoOASubscribeSpotsReq,
    ProtoOADealListReq,
    ProtoOAOrderListReq,
)
from ctrader_open_api.messages.OpenApiModelMessages_pb2 import ProtoOAPayloadType


# ── config ───────────────────────────────────────────────────────────────────

_REPO = os.path.dirname(os.path.abspath(__file__))
_ENV_FILE = os.path.join(_REPO, '.env')


def _resolve_token_dir(here=None):
    """Where the token blob lives: the mounted volume on the pod, else here.

    WHY THIS EXISTS. The refresh token ROTATES — cTrader issues a new one on every
    refresh and invalidates the old. This file used to persist beside the module,
    i.e. /app in the container, which is ephemeral. So the pod's own refresh wrote
    the replacement somewhere that does not survive a restart, and the next boot
    fell back to the STATIC `CTRADER_TOKENS` env blob, whose refresh token that
    same refresh had already rotated away. Any restart after any refresh therefore
    came up on a dead credential — no second host required. Observed 2026-09-07:
    the pod ran 2d1h, was restarted, and came back CH_ACCESS_TOKEN_INVALID with
    `NOT TRADING`.

    `_save_tokens`'s premise — "the refresh token is what matters and that comes
    from the environment" — holds only for a token that never changes. It does
    change, so the environment is a SEED, not the source of truth.

    Resolved through the symlink rather than a new env var, exactly as
    prop_guard._resolve_state_dir does and for the reason recorded there: a new
    env var is one more thing to forget on the pod. /app/fix_runner_state.json is
    a symlink to the volume, so realpath'ing it finds /data. Falls back to the
    module directory when there is no symlink (every local and dev run), so
    behaviour off the pod is unchanged.
    """
    override = os.getenv('CTRADER_TOKEN_DIR', '').strip()
    if override:
        return override
    if here is None:
        here = _REPO
    runner_state = os.path.join(here, 'fix_runner_state.json')
    if os.path.islink(runner_state):
        volume = os.path.dirname(os.path.realpath(runner_state))
        if os.path.isdir(volume):
            return volume
    return here


_TOKEN_DIR = _resolve_token_dir()
_TOKEN_FILE = os.path.join(_TOKEN_DIR, '.ctrader_tokens.json')

TOKEN_URL = 'https://openapi.ctrader.com/apps/token'
HEARTBEAT_SECS = 10          # server drops an idle connection at 30s
AUTH_TIMEOUT = 45.0
# Consecutive auth timeouts before the client is DISCARDED and rebuilt.
#
# WHY THIS EXISTS: on 2026-08-09 the prop guard went blind for 15.5 HOURS. The Open
# API protobuf handshake wedged — not token expiry, the refresh token does not
# expire — and start() could never recover, because `if self._client is None` was
# the only path that built one. A wedged client is not None, so every later call
# waited AUTH_TIMEOUT and raised the same error forever. Twisted's ClientService
# reconnects the TRANSPORT, but nothing escalated to "throw this client away".
# Only a pod restart cleared it.
#
# 3 x 45s means a wedge self-heals in ~2.5 minutes instead of never, while a single
# transient timeout still does NOT tear down a connection that is about to succeed.
AUTH_REBUILD_AFTER = 3

# Jitter, in seconds, applied before RE-AUTHENTICATING a connection the server just
# dropped. Two processes trading one account from one host (prop runner + the h1
# EA on ds81) each hold their own OAuth token, so both CAN authenticate — but every
# ProtoOAAccountAuthReq evicts the other side's account session, and an immediate
# re-auth therefore makes them take turns at 15-25s intervals (2026-12-04: pass at
# 00:15 and boot at 05:11 both died this way). Waiting a RANDOM time before the
# handshake breaks the phase lock: one side wins the account and the other settles
# on the next round instead of both spending the minute evicting each other.
RECONNECT_JITTER_MAX = float(os.getenv('CTRADER_RECONNECT_JITTER_MAX', '12'))

def reconnect_delay(had_session, rand=random.random, cap=RECONNECT_JITTER_MAX):
    """Seconds to hold before re-auth on a reconnect. Pure, so it can be tested.

    Zero when this is the first connect: nothing was evicted, so there is nothing
    to yield to. Otherwise a uniform draw in [0, cap).
    """
    if not had_session:
        return 0.0
    return round(rand() * cap, 2)
# Consecutive REQUEST timeouts before the same escalation fires.
#
# WHY: the 2026-12-02 wedged runner on ds81 answered every equity/snapshot call
# with `TimeoutError(10, 'Deferred')` for ~20 minutes while half the ticks still
# succeeded, so the runner's own 10-tick miss streak never tripped (a single
# success resets it) and only a manual container restart cleared it. Auth timeouts
# were already escalated; plain request timeouts were not, and they wedge the same
# way. 3 consecutive failures on the SAME connection is a dead transport, not
# jitter — the request that follows tears it down and hands the caller a rebuild.
REQUEST_REBUILD_AFTER = 3
AUTH_REQ_TIMEOUT = 20      # per-request; SDK default of 5s is too tight for a cold boot
REFRESH_MARGIN = 300         # refresh when the access token is within 5 min of expiry

# Spot ticks carry prices as integers scaled by a FIXED 1e5, independent of the
# symbol's own `digits`. This was previously divided by 10**digits, which is right
# only where digits happens to be 5 (most FX) and returns a price 10**(5-digits) too
# LARGE everywhere else — 1000x on every digits=2 instrument, i.e. all indices, oil
# and metals. Measured 2026-07-31 against the broker's own reconcile entry price:
# NAS100 read 28,465,810 against a true 27,447 and WTI 83,000 against 84.04.
# Nothing consumed it in production (fix_runner builds its price map from OANDA for
# BOTH venues, fix_runner.py:679), but it is exposed on CTraderExecAdapter's
# get_current_price, which exists for FixAdapter parity — so the first caller to use
# the cTrader price path would have gotten a soft stop that can never trigger on a
# long and triggers instantly on a short.
SPOT_SCALE = 10 ** 5

ACCESS_RIGHTS = {0: 'FULL_ACCESS', 1: 'CLOSE_ONLY', 2: 'NO_TRADING', 3: 'NO_LOGIN'}


def _load_env() -> Dict[str, str]:
    """Parse .env directly — the runner does not depend on python-dotenv."""
    env = {}
    if os.path.exists(_ENV_FILE):
        with open(_ENV_FILE) as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith('#') or '=' not in line:
                    continue
                if line.startswith('export '):
                    line = line[len('export '):]
                key, val = line.split('=', 1)
                val = val.split('#')[0].strip().strip('"').strip("'")
                env[key.strip()] = val
    env.update({k: v for k, v in os.environ.items() if k.startswith('CTRADER_')})
    return env


# ── reactor thread — process-global, started at most once ────────────────────

_reactor_lock = threading.Lock()
_reactor_started = False


def _ensure_reactor() -> None:
    """Start the Twisted reactor in a daemon thread, once per process.

    `installSignalHandlers=False` is mandatory: signal handlers may only be installed
    from the main thread, and without this the reactor raises on startup. The reactor
    cannot be restarted once stopped, hence the module-level guard.
    """
    global _reactor_started
    with _reactor_lock:
        if _reactor_started:
            return
        threading.Thread(
            target=lambda: reactor.run(installSignalHandlers=False),
            name='ctrader-reactor', daemon=True).start()
        _reactor_started = True
        deadline = time.time() + 10
        while not reactor.running and time.time() < deadline:
            time.sleep(0.02)
        if not reactor.running:
            raise RuntimeError('Twisted reactor failed to start')


# ── tokens ───────────────────────────────────────────────────────────────────

def _minted_at(tokens: Dict, path: str = None) -> float:
    """When this pair was issued, for deciding which of two is the live one.

    `created_at` is what _refresh_if_stale stamps. A blob that predates that field
    falls back to its expiry (same ordering, offset by the token lifetime) and then,
    for a file, to the mtime — an on-disk pair with no timestamps at all is still
    evidence of a refresh that happened after the seed was pasted.
    """
    for key in ('created_at', 'expires_at'):
        try:
            val = float(tokens.get(key))
        except (TypeError, ValueError):
            continue
        if val > 0:
            return val
    if path:
        try:
            return os.path.getmtime(path)
        except OSError:
            pass
    return 0.0


def _load_tokens() -> Dict:
    """The live pair: whichever of the env seed and the volume file is NEWER.

    WHY THIS IS NOT "env wins" ANY MORE (2026-09-08). CTRADER_TOKENS is set on the
    pod, so the old precedence returned the static seed on every call and the file
    _save_tokens writes onto the volume was never read back — write-only. The
    volume fix (2026-09-07) was therefore inert exactly where it was needed: the
    pod's own refresh rotated the seed's refresh token, and the next restart came
    up on the spent seed, which is the CH_ACCESS_TOKEN_INVALID / NOT TRADING boot.

    WHY NOT "file wins" EITHER. Recovering from a dead credential means minting a
    pair by hand and pasting it in as CTRADER_TOKENS. If the file always won, that
    recovery would be ignored in favour of the stale pair that caused the outage.
    Comparing when each was ISSUED handles both directions with one rule: a fresh
    paste beats an old file, and a refresh beats the seed it rotated away from.

    The env blob stays the seed for a volume that has no file yet, and a local run
    with no CTRADER_TOKENS still just reads the file.
    """
    seed = None
    blob = os.environ.get('CTRADER_TOKENS', '').strip()
    if blob:
        try:
            seed = json.loads(blob)
        except ValueError as exc:
            raise RuntimeError('CTRADER_TOKENS is set but is not valid JSON: %s' % exc)
    saved = None
    if os.path.exists(_TOKEN_FILE):
        try:
            with open(_TOKEN_FILE) as fh:
                saved = json.load(fh)
        except (ValueError, OSError) as exc:
            # A damaged file must never be fatal while a usable seed exists — the
            # runner losing its broker over an unparseable side-file would be a
            # worse outage than the stale credential it might fall back to.
            print('[cTrader] WARNING could not read %s (%s) — falling back to the '
                  'CTRADER_TOKENS seed' % (_TOKEN_FILE, exc), flush=True)
    if saved and not saved.get('refresh_token'):
        print('[cTrader] WARNING %s holds no refresh_token — using the seed'
              % _TOKEN_FILE, flush=True)
        saved = None
    if saved and seed:
        return saved if _minted_at(saved, _TOKEN_FILE) > _minted_at(seed) else seed
    if saved or seed:
        return saved or seed
    raise RuntimeError(
        'No cTrader tokens: set CTRADER_TOKENS or run ctrader_auth.py. '
        'NOTE: on this Mac, ControlCenter/AirPlay holds the *:5000 wildcard, so a '
        'v4-only callback server never receives the redirect — bind 127.0.0.1 AND ::1.')


def _save_tokens(tokens: Dict) -> None:
    """Persist the rotated pair. Best-effort, but NOT unimportant.

    The old docstring said an ephemeral FS "is not an error — the refresh token is
    what matters and that comes from the environment". That was the bug: the
    refresh token rotates, so the environment holds a SEED that its own first
    refresh invalidates. _TOKEN_FILE now resolves onto the volume on the pod (see
    _resolve_token_dir), so this write is what carries the live credential across
    a restart. A failure here still must not kill the process — the in-memory
    token keeps the current session alive — but it does mean the NEXT restart
    comes up on the stale seed, so it is worth shouting about.
    """
    try:
        with open(_TOKEN_FILE, 'w') as fh:
            json.dump(tokens, fh, indent=2)
    except OSError as exc:
        print('[cTrader] WARNING could not persist tokens to %s (%s) — this '
              'session continues on the in-memory token, but the NEXT restart '
              'will fall back to the CTRADER_TOKENS seed, which this refresh has '
              'just invalidated. Expect CH_ACCESS_TOKEN_INVALID on reboot.'
              % (_TOKEN_FILE, exc), flush=True)


def timeout_rebuild(streak, limit=None):
    """True when N consecutive request timeouts justify dropping the connection.

    Pure, so the threshold is testable without a reactor or a socket.
    """
    return streak >= (REQUEST_REBUILD_AFTER if limit is None else limit)


def _is_timeout_failure(payload):
    """Is this twisted Failure a TimeoutError? String fallback included because
    twisted's TimeoutError is NOT the builtin, and importing defer here would add
    an import cycle risk for no gain."""
    try:
        if payload.check(TimeoutError):
            return True
    except Exception:
        pass
    return 'TimeoutError' in str(payload)


def _is_auth_rejection(code, desc) -> bool:
    """Does this ProtoOAErrorRes mean 'your authorization is no longer good'?

    Matched on BOTH code and description because the server DEGRADES: the first
    rejection after expiry is OA_AUTH_TOKEN_EXPIRED, and every one after it is the
    generic INVALID_REQUEST / 'Trading account is not authorized'. Keying on that
    generic code alone would swallow unrelated INVALID_REQUESTs, so the description
    is what disambiguates them. Observed live 2026-09-04, in that exact order.

    CH_ACCESS_TOKEN_INVALID added 2026-09-07 — the REVOCATION shape, which is not
    the expiry shape and was not caught. `_refresh_if_stale` already describes the
    cause: whichever host refreshes first ROTATES the refresh token and revokes the
    other host's access token, whose `expires_at` still reads as comfortably in the
    future. So the staleness test says 'fine', the server says CH_ACCESS_TOKEN_INVALID
    / 'Invalid access token', and this predicate matched NEITHER the code (no
    AUTH_TOKEN_EXPIRED substring, not one of the three exact codes) nor the
    description ('invalid access token' contains neither 'not authorized' nor 'token
    has been expired'). Recovery was therefore never attempted, and the failure looked
    like a dead tool rather than a revoked token. Observed live 2026-09-07 on the Mac
    with 28 days of nominal headroom left on the blob.
    """
    c = str(code or '').upper()
    d = str(desc or '').lower()
    if ('AUTH_TOKEN_EXPIRED' in c or 'ACCESS_TOKEN_INVALID' in c
            or c in ('NOT_AUTHENTICATED', 'ACCOUNT_NOT_AUTHORIZED')):
        return True
    return ('not authorized' in d or 'token has been expired' in d
            or 'invalid access token' in d)


def _auth_backend_down(status_code, data) -> bool:
    """Is this token-endpoint reply the VENUE failing, rather than our grant?

    The 2026-12-13 outage answered HTTP 200 with {"errorCode": 502, "description":
    "Bad Gateway"} for every request, a deliberately bogus refresh token included.
    Reading only the missing access_token turned a Spotware outage into a
    credential-looking "NOT TRADING" line on every host at once, which is exactly
    the wrong operator instruction. 5xx in either the HTTP status or the
    application errorCode means retry, never re-auth.
    """
    try:
        code = int(data.get('errorCode')) if isinstance(data, dict) else None
    except (TypeError, ValueError):
        code = None
    return status_code >= 500 or (code is not None and 500 <= code < 600)


def _refresh_if_stale(env: Dict[str, str], force: bool = False) -> str:
    """Return a valid access token, refreshing it if near expiry.

    A failed refresh RAISES. Silent expiry is the worst failure mode of this migration:
    the runner would keep looping while quietly placing nothing.

    `force` exists because EXPIRY IS NOT THE ONLY WAY A TOKEN DIES. Whichever host
    refreshes first ROTATES the refresh token, which revokes the other host's access
    token while its `expires_at` still reads as comfortably in the future — so the
    staleness test below says 'fine' and hands back a token the server rejects. A
    re-auth driven by an actual rejection must therefore bypass that test, or it
    resends the dead token and fails identically. Measured 2026-09-05: the Mac's
    5-minute prop guard always wins that race, so the pod always loses it.
    """
    tokens = _load_tokens()
    if not force and tokens.get('expires_at', 0) > time.time() + REFRESH_MARGIN:
        return tokens['access_token']

    # ONE REFRESHER PER GRANT. cTrader rotates the refresh token on use, and the
    # old one dies — so two hosts refreshing the same pair revoke each other's
    # access token. 2026-10-05: the pod rotated the pair, the Mac's launchd prop
    # guard and hourly report then looped on CH_ACCESS_TOKEN_INVALID and reported
    # 'account NAV unavailable'. Production is the Zeabur pod, so every OTHER host
    # runs with CTRADER_NO_REFRESH=1 (set in .env) and reads the pod's guard-state
    # snapshot instead of the broker. Refuse here, loudly, rather than rotate.
    if os.getenv('CTRADER_NO_REFRESH', '').strip() == '1':
        raise RuntimeError(
            'CTRADER_NO_REFRESH=1: this host must not rotate the cTrader token — '
            'the Zeabur pod owns the grant and a refresh here revokes the pod. '
            'Read the pod state instead: ./scripts/zeabur_interlock.sh guard-state. '
            '(Unset CTRADER_NO_REFRESH only for a deliberate cutover, then hand the '
            'new blob to the pod.)')
    print('[cTrader] %s — refreshing'
          % ('re-auth forced a token refresh' if force else 'access token near expiry'),
          flush=True)
    resp = requests.post(TOKEN_URL, data={
        'grant_type': 'refresh_token',
        'refresh_token': tokens['refresh_token'],
        'client_id': env['CTRADER_CLIENT_ID'],
        'client_secret': env['CTRADER_CLIENT_SECRET'],
    }, timeout=20)
    try:
        data = resp.json()
    except ValueError:
        data = {}
    if resp.status_code != 200 or not isinstance(data, dict) \
            or 'access_token' not in data:
        detail = 'http %s errorCode=%s %r' % (
            resp.status_code,
            data.get('errorCode') if isinstance(data, dict) else None,
            str((data.get('description') if isinstance(data, dict) else '')
                or resp.text or '')[:200])
        if _auth_backend_down(resp.status_code, data):
            raise RuntimeError(
                'cTrader auth backend unavailable (%s) — venue outage, the token '
                'was NOT rotated; retrying' % detail)
        raise RuntimeError(
            'cTrader token refresh rejected (%s) — NOT TRADING until fixed' % detail)
    merged = {
        'access_token': data['access_token'],
        # the response may omit the refresh token; keep the one we have
        'refresh_token': data.get('refresh_token') or tokens['refresh_token'],
        'expires_at': time.time() + data.get('expires_in', 2592000),
        'created_at': time.time(),
    }
    _save_tokens(merged)
    return merged['access_token']


# ── client ───────────────────────────────────────────────────────────────────

class CTraderError(RuntimeError):
    """A ProtoOAErrorRes came back, or the connection is not usable."""


class CTraderClient:
    """Synchronous facade over the async cTrader Open API.

    One instance per account; use `get_client()` rather than constructing directly.
    """

    def __init__(self) -> None:
        env = _load_env()
        missing = [k for k in ('CTRADER_CLIENT_ID', 'CTRADER_CLIENT_SECRET',
                               'CTRADER_ACCOUNT_ID') if not env.get(k)]
        if missing:
            raise RuntimeError('missing in .env: %s' % ', '.join(missing))

        self._env = env
        self.client_id = env['CTRADER_CLIENT_ID']
        self.client_secret = env['CTRADER_CLIENT_SECRET']
        # the ctidTraderAccountId (47916240), NOT the 5047309 dashboard login FIX uses
        self.account_id = int(env['CTRADER_ACCOUNT_ID'])
        self.env_name = env.get('CTRADER_ENV', 'demo')

        self._client = None                     # type: Optional[Client]
        self._authed = threading.Event()
        self._auth_error = None                 # type: Optional[str]
        self._heartbeat = None                  # type: Optional[LoopingCall]
        self._digits = {}                       # type: Dict[int, int]
        self._price_waiters = {}                # type: Dict[int, queue.Queue]
        # Spot subscriptions are PER CONNECTION and persist until it drops. Re-sending
        # ProtoOASubscribeSpotsReq for a symbol already subscribed is an ERROR
        # (ALREADY_SUBSCRIBED), not a no-op, so this must be tracked rather than
        # re-requested. Cleared on disconnect: a reconnect starts with none.
        self._subscribed = set()                # type: set
        self._auth_fails = 0                    # consecutive start() timeouts
        self._req_timeouts = 0                  # consecutive READ/request timeouts
        self._forced_refresh = False            # one connect-time retry per auth
        self._contended = False                 # the last connect REPLACED a live session
        self._lock = threading.Lock()

    # --- lifecycle ---

    def start(self, timeout: float = AUTH_TIMEOUT) -> 'CTraderClient':
        """Connect and authenticate. Idempotent; blocks until ready or raises.

        SELF-HEALS A WEDGED HANDSHAKE. After AUTH_REBUILD_AFTER consecutive
        timeouts the client is discarded, so the NEXT call builds a fresh one
        rather than waiting on a connection that will never authenticate. This
        still raises every time — the caller's job is unchanged — but the failure
        stops being permanent.
        """
        with self._lock:
            if self._authed.is_set():
                self._auth_fails = 0
                return self
            self._auth_error = None
            if self._client is None:
                _ensure_reactor()
                host = (EndPoints.PROTOBUF_LIVE_HOST if self.env_name == 'live'
                        else EndPoints.PROTOBUF_DEMO_HOST)
                self._client = Client(host, EndPoints.PROTOBUF_PORT, TcpProtocol)
                self._client.setConnectedCallback(self._on_connected)
                self._client.setDisconnectedCallback(self._on_disconnected)
                self._client.setMessageReceivedCallback(self._on_message)
                reactor.callFromThread(self._client.startService)

        if not self._wait_auth(timeout):
            with self._lock:
                self._auth_fails += 1
                fails = self._auth_fails
                if fails >= AUTH_REBUILD_AFTER:
                    # Discard UNDER THE LOCK and reset the count, so a concurrent
                    # caller cannot tear down the replacement it just built.
                    self._discard_locked()
                    self._auth_fails = 0
                    print('[cTrader] auth wedged after %d attempts — discarding the '
                          'client; the next call rebuilds' % fails, flush=True)
            raise CTraderError(self._auth_error or
                               'cTrader auth timed out after %ss' % timeout)
        with self._lock:
            self._auth_fails = 0
        return self

    def _wait_auth(self, timeout: float) -> bool:
        """Wait for auth success or a known failure, whichever comes first."""
        deadline = time.monotonic() + timeout
        while not self._authed.is_set():
            if self._auth_error:
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            self._authed.wait(min(0.05, remaining))
        return True

    def close(self) -> None:
        """Stop this connection. Leaves the global reactor running."""
        with self._lock:
            self._discard_locked()

    def _discard_locked(self) -> None:
        """Tear the connection down and FORGET it. Caller holds self._lock.

        Nulling `_client` is the whole point: start() rebuilds only when it is
        None, so a teardown that leaves it set makes the wedge permanent. That is
        the 2026-08-09 outage.
        """
        self._authed.clear()
        if self._heartbeat is not None and self._heartbeat.running:
            reactor.callFromThread(self._heartbeat.stop)
        self._heartbeat = None
        if self._client is not None:
            client, self._client = self._client, None

            def _stop():
                try:
                    # Abort instead of graceful FIN: a peer that stopped answering
                    # holds the socket ESTABLISHED until the kernel gives up (~15 min).
                    (client.whenConnected(failAfterFailures=1)
                     .addCallbacks(lambda proto: proto.transport.abortConnection(),
                                   lambda _: None))
                except Exception:                   # noqa: BLE001 — already broken
                    pass
                try:
                    # Client.stopService() no-ops unless connected, so a reconnect loop
                    # survives discard and keeps firing callbacks on the dead service.
                    from twisted.application.internet import ClientService
                    ClientService.stopService(client)
                except Exception:                   # noqa: BLE001 — already broken
                    try:
                        client.stopService()
                    except Exception:
                        pass
            reactor.callFromThread(_stop)
        # Spot subscriptions are per connection; a rebuild starts with none.
        self._subscribed.clear()

    # --- connection callbacks (all run on the reactor thread) ---

    def _on_connected(self, _client=None, force_refresh: bool = False) -> None:
        """Runs on every connection, including reconnects — so it re-authenticates.

        Also re-entered by `_reauth()` on a live connection, with force_refresh, when
        the server rejects our authorization mid-session.

        `client` is captured rather than read back through self._client on every
        step: `_reauth` now discards a client whose forced handshake fails, so an
        in-flight deferral from the old connection would otherwise reach a torn-down
        self._client and raise AttributeError('NoneType' has no 'send') — the exact
        error the 2026-10-03 wedge emitted for hours instead of reconnecting.
        """
        client = _client if _client is not None else self._client
        if client is None:
            self._auth_error = 'cTrader client was torn down mid-handshake'
            return
        contended, self._contended = self._contended, False
        delay = reconnect_delay(contended)
        if delay > 0:
            print('[cTrader] reconnect after a dropped session — holding the '
                  'handshake %.1fs so a second client on this account is not '
                  'evicted in return' % delay, flush=True)
            reactor.callLater(delay, self._begin_auth, client, force_refresh)
            return
        self._begin_auth(client, force_refresh)

    def _begin_auth(self, client, force_refresh=False):
        client = client if client is not None else self._client
        if client is None:
            self._auth_error = 'cTrader client was torn down mid-handshake'
            return
        if client is not self._client:
            return                      # a rebuild replaced this transport meanwhile
        try:
            token = _refresh_if_stale(self._env, force=force_refresh)
        except Exception as exc:                        # noqa: BLE001 — surfaced to caller
            self._auth_error = str(exc)
            print('[cTrader] %s' % exc, flush=True)
            return

        req = ProtoOAApplicationAuthReq()
        req.clientId = self.client_id
        req.clientSecret = self.client_secret
        # Explicit timeout: the SDK defaults to 5s, which is too tight for a cold
        # container boot or a slow link — a transient stall then reads as auth failure
        # and the runner never starts.
        d = client.send(req, responseTimeoutInSeconds=AUTH_REQ_TIMEOUT)
        d.addCallbacks(lambda _: self._auth_account(token, client),
                       lambda f, c=client: self._auth_failed(f, c))

    def _auth_account(self, token: str, client=None) -> None:
        client = client if client is not None else self._client
        if client is None:
            return self._auth_failed('cTrader client was torn down mid-handshake')
        req = ProtoOAAccountAuthReq()
        req.ctidTraderAccountId = self.account_id
        req.accessToken = token
        d = client.send(req, responseTimeoutInSeconds=AUTH_REQ_TIMEOUT)
        d.addCallbacks(lambda r: self._auth_done(r, client),
                       lambda f, c=client: self._auth_failed(f, c))

    def _auth_done(self, resp, client=None) -> None:
        # A ProtoOAErrorRes arrives as a RESPONSE, so the deferred fires its callback,
        # not its errback — without this check a rejected account auth reads as success
        # and the client reports itself connected while nothing works. Seen live: the
        # 5047309 login (instead of ctid 47916240) printed "authenticated".
        if resp.payloadType == ProtoOAPayloadType.PROTO_OA_ERROR_RES:
            err = Protobuf.extract(resp)
            code = getattr(err, 'errorCode', '?')
            desc = getattr(err, 'description', '')
            # CONNECT-TIME rejection, added 2026-09-07. `_reauth` covers a token
            # revoked MID-SESSION, but it is only reachable from send() on an
            # already-authenticated client. A token revoked while the process was
            # DOWN fails here instead, on the very first auth, where nothing
            # consulted _is_auth_rejection and nothing retried — so the tool just
            # died. Seen live: scripts/swap_card.py --verify against a blob with 28
            # days of nominal headroom, revoked by the other host's refresh.
            #   ONE forced-refresh retry, guarded by _forced_refresh so a genuinely
            # dead REFRESH token cannot ping-pong against the token endpoint. The
            # guard is cleared on success and on disconnect, so a later revocation
            # still gets its own single retry.
            if _is_auth_rejection(code, desc) and not self._forced_refresh:
                self._forced_refresh = True
                print('[cTrader] %s: %s at connect — forcing a token refresh and '
                      'retrying once' % (code, desc), flush=True)
                reactor.callFromThread(self._on_connected, self._client, True)
                return None
            return self._auth_failed('%s: %s' % (code, desc))
        if resp.payloadType != ProtoOAPayloadType.PROTO_OA_ACCOUNT_AUTH_RES:
            return self._auth_failed('unexpected auth reply payloadType=%s'
                                     % resp.payloadType)
        # A reply from a connection that `_reauth` discarded while this was in
        # flight must not mark the client up: start() would then return a client
        # with no transport. Identity, not just None — a rebuild can already have
        # installed a replacement, and the old socket's reply must not bless it.
        if client is not None and client is not self._client:
            return
        if self._client is None:
            return self._auth_failed('cTrader client was torn down mid-handshake')
        self._auth_error = None
        self._forced_refresh = False    # a later revocation gets its own retry
        self._authed.set()
        if self._heartbeat is None:
            self._heartbeat = LoopingCall(self._send_heartbeat)
            self._heartbeat.start(HEARTBEAT_SECS, now=False)
        print('[cTrader] authenticated account=%s env=%s' %
              (self.account_id, self.env_name), flush=True)

    def _auth_failed(self, failure, client=None) -> None:
        if client is not None and client is not self._client:
            return
        with self._lock:
            if client is not None and client is not self._client:
                return
            self._auth_error = 'cTrader auth failed: %s' % failure
            self._discard_locked()
        print('[cTrader] %s' % self._auth_error, flush=True)

    def _on_disconnected(self, _client, reason) -> None:
        if _client is not None and _client is not self._client:
            return
        # ClientService reconnects on its own with backoff; clearing the flag means a
        # call made before re-auth raises instead of quietly returning stale data.
        self._contended = self._authed.is_set()
        self._authed.clear()
        self._forced_refresh = False
        # Spot subscriptions die with the connection. Keeping them here would make
        # get_price skip the re-subscribe after a reconnect and then block forever
        # waiting for ticks that were never subscribed to.
        self._subscribed.clear()
        print('[cTrader] disconnected (%s) — will reconnect and re-auth' % reason, flush=True)

    def _send_heartbeat(self) -> None:
        try:
            if self._client is not None and self._client.isConnected:
                d = self._client.send(ProtoHeartbeatEvent())
                # A heartbeat gets NO reply, so its deferred ALWAYS times out at the
                # SDK's 5s default. The failure is asynchronous, so a try/except here
                # cannot catch it — without an errback Twisted logs an unhandled
                # TimeoutError every HEARTBEAT_SECS and buries real errors in the log.
                d.addErrback(lambda _failure: None)
        except Exception:                               # noqa: BLE001 — never kill the loop
            pass

    def _on_message(self, _client, message) -> None:
        if message.payloadType != ProtoOAPayloadType.PROTO_OA_SPOT_EVENT:
            return
        event = Protobuf.extract(message)
        waiter = self._price_waiters.get(event.symbolId)
        if waiter is not None and not waiter.full():
            waiter.put(event)

    # --- request/response ---

    def _reauth(self, timeout: float = AUTH_REQ_TIMEOUT + 5) -> None:
        """Redo the handshake on the LIVE connection, forcing a token refresh.

        THE OUTAGE THIS EXISTS FOR (live, 2026-09-04): the access token expired in
        place and the pod was dead to the broker for ~9h. `_refresh_if_stale` was
        reachable only from `_on_connected`, so a long-lived runner re-checked expiry
        ONLY when the transport reconnected — and the transport never dropped (zero
        disconnect events in 619 log lines). `_authed` stayed set, so `send()` never
        raised its own 'not authenticated'; the failure surfaced only as a server
        rejection, on every request, forever. Both nightly carry windows fired and
        closed 0 of 9 positions, the daily pass died in 1s, and the prop guard was
        blind the whole time. Nothing alerted.

        Re-authenticating in place rather than tearing down the socket keeps this
        cheap enough to sit in the request path.
        """
        with self._lock:
            self._authed.clear()
            self._auth_error = None
            client = self._client
        reactor.callFromThread(self._on_connected, client, True)
        if not self._wait_auth(timeout):
            err = self._auth_error or 'timed out'
            # DROP THE TRANSPORT, do not hand the caller back a half-dead one.
            # 2026-10-03: after a TCP drop the server answered the forced
            # handshake with CANT_ROUTE_REQUEST, `_authed` stayed clear, and
            # every later request re-entered this path on the SAME wedged
            # session — hours of 'Trading account is not authorized' until a
            # pod restart. nulling _client makes the next start() build a
            # fresh connection, which is what the restart did by hand.
            # A genuinely dead REFRESH token still raises, exactly as before.
            with self._lock:
                if client is self._client or self._client is None:
                    self._discard_locked()
                self._auth_fails = 0
            raise CTraderError(
                'cTrader re-auth after an authorization rejection FAILED: %s'
                % err)

    def _request_timeout(self, detail) -> None:
        """Count a read timeout; past REQUEST_REBUILD_AFTER, drop the connection.

        Tearing down rather than raising a new error is deliberate: start() only
        rebuilds when `_client` is None, so a wedge that leaves the transport set
        survives every later call. The caller still sees its TimeoutError — the
        next call rebuilds instead of waiting forever.
        """
        self._req_timeouts += 1
        if not timeout_rebuild(self._req_timeouts):
            return
        print('[cTrader] %d consecutive request timeouts — discarding the connection '
              'so the next call rebuilds it (%s)' % (self._req_timeouts, detail),
              flush=True)
        self._req_timeouts = 0
        with self._lock:
            self._discard_locked()
            self._auth_fails = 0

    def send(self, req, timeout: int = 10, _retry_auth: bool = True):
        """Send a request and block for its response. Returns the extracted payload."""
        if not self._authed.is_set():
            raise CTraderError('cTrader client is not authenticated')

        box = queue.Queue(1)                    # type: queue.Queue

        def _fire():
            d = self._client.send(req, responseTimeoutInSeconds=timeout)
            d.addCallbacks(lambda m: box.put(('ok', m)),
                           lambda f: box.put(('err', f)))

        reactor.callFromThread(_fire)
        try:
            kind, payload = box.get(timeout=timeout + 5)
        except queue.Empty:
            self._request_timeout('(no response)')
            raise TimeoutError('cTrader request timed out after %ss' % timeout)

        if kind == 'err':
            if _is_timeout_failure(payload):
                self._request_timeout(payload)
                raise TimeoutError('cTrader request timed out: %s' % payload)
            self._req_timeouts = 0
            raise CTraderError('cTrader request failed: %s' % payload)
        self._req_timeouts = 0

        if payload.payloadType == ProtoOAPayloadType.PROTO_OA_ERROR_RES:
            err = Protobuf.extract(payload)
            code, desc = getattr(err, 'errorCode', '?'), getattr(err, 'description', '')
            # ONE retry, and only for an authorization rejection. _retry_auth=False on
            # the retry is what stops a permanently-revoked token from looping: the
            # second rejection raises like any other error.
            if _retry_auth and _is_auth_rejection(code, desc):
                print('[cTrader] authorization rejected (%s: %s) — re-authenticating'
                      % (code, desc), flush=True)
                self._reauth()
                return self.send(req, timeout, _retry_auth=False)
            raise CTraderError('%s: %s' % (code, desc))
        return Protobuf.extract(payload)

    # --- read-only queries ---

    def get_trader(self) -> Dict:
        req = ProtoOATraderReq()
        req.ctidTraderAccountId = self.account_id
        trader = self.send(req).trader
        digits = getattr(trader, 'moneyDigits', 2)
        rights = getattr(trader, 'accessRights', None)
        return {
            'account_id': self.account_id,
            'balance': trader.balance / (10 ** digits),
            'money_digits': digits,
            'access_rights': rights,
            'access_rights_name': ACCESS_RIGHTS.get(rights, 'UNKNOWN'),
        }

    def get_symbols(self) -> Dict[int, str]:
        req = ProtoOASymbolsListReq()
        req.ctidTraderAccountId = self.account_id
        return {s.symbolId: s.symbolName for s in self.send(req).symbol}

    def get_symbol_details(self, symbol_ids: List[int]) -> Dict[int, Dict]:
        """Per-symbol volume specs. FIX cannot supply these at all — the VOL_SPEC gap."""
        req = ProtoOASymbolByIdReq()
        req.ctidTraderAccountId = self.account_id
        req.symbolId.extend(list(symbol_ids))
        out = {}
        for sym in self.send(req).symbol:
            self._digits[sym.symbolId] = sym.digits
            out[sym.symbolId] = {
                'symbol_id': sym.symbolId,
                'digits': sym.digits,
                'pip_position': getattr(sym, 'pipPosition', None),
                'min_volume': getattr(sym, 'minVolume', None),
                'step_volume': getattr(sym, 'stepVolume', None),
                'max_volume': getattr(sym, 'maxVolume', None),
                'lot_size': getattr(sym, 'lotSize', None),
            }
        return out

    def get_positions(self) -> List[Dict]:
        req = ProtoOAReconcileReq()
        req.ctidTraderAccountId = self.account_id
        res = self.send(req)
        positions = []
        for pos in res.position:
            trade = pos.tradeData
            positions.append({
                'position_id': pos.positionId,
                'symbol_id': trade.symbolId,
                'side': 'BUY' if trade.tradeSide == 1 else 'SELL',
                'volume': trade.volume,
                'entry_price': pos.price,
                # 0 on the wire means "no stop", never a real price of zero
                'sl': pos.stopLoss or None,
                'tp': pos.takeProfit or None,
            })
        return positions

    def get_unrealized_pnl(self) -> Dict[int, Dict]:
        """{position_id: {'gross': float, 'net': float}} in DEPOSIT currency.

        The broker's own valuation, which is the whole point. ProtoOATrader carries
        `balance` and no equity field, so prop_guard used to assemble equity by
        hand: bid/ask per symbol, exit-side of the spread, quote->USD conversion.
        That reconstruction has two defects this replaces —

          * it values the PRICE MOVE ONLY, so it silently omits swap and
            commission. Swap is this book's largest unmodelled cost and it accrues
            the longer a position is held, so the hand-rolled NAV reads optimistic
            by a margin that GROWS with holding time — against a drawdown limit
            that counts floating loss.
          * it needs every symbol in ctrader_symbols.json and a live tick for
            each, so ONE unmapped symbol or one shut market blinded the entire
            guard rather than one position.

        `net` is gross including commission and swap; it is the figure that belongs
        in equity. Values arrive as integers scaled by the response's moneyDigits.
        """
        req = ProtoOAGetPositionUnrealizedPnLReq()
        req.ctidTraderAccountId = self.account_id
        res = self.send(req)
        scale = 10 ** getattr(res, 'moneyDigits', 2)
        return {p.positionId: {'gross': p.grossUnrealizedPnL / scale,
                               'net': p.netUnrealizedPnL / scale}
                for p in res.positionUnrealizedPnL}

    def get_orders(self, from_ms: int, to_ms: int) -> List[Dict]:
        """Orders in [from_ms, to_ms). Read-only.

        `client_order_id` is the ONLY attribution field that survives a round trip:
        `label` is a field on NewOrderReq and has NO counterpart on ProtoOAOrder in
        this proto version, so an order sent with `req.label` cannot be read back.
        Anything that wants per-sleeve P&L out of history must stamp
        `clientOrderId` at entry (see ctrader_exec.execute_order).
        """
        req = ProtoOAOrderListReq()
        req.ctidTraderAccountId = self.account_id
        req.fromTimestamp, req.toTimestamp = int(from_ms), int(to_ms)
        out = []
        for o in self.send(req, timeout=20).order:
            out.append({
                'order_id': o.orderId,
                'position_id': o.positionId or None,
                'client_order_id': o.clientOrderId or None,
                'order_type': o.orderType,
                'order_status': o.orderStatus,
                'executed_volume': o.executedVolume,
                'symbol_id': o.tradeData.symbolId,
            })
        return out

    def get_deals(self, from_ms: int, to_ms: int) -> Tuple[List[Dict], bool]:
        """Closed and opening deals in [from_ms, to_ms). Read-only. Returns
        (deals, hasMore) — `hasMore` means the window was too wide and rows were
        dropped, so callers MUST chunk (one week is the documented ceiling).

        P&L exists only on CLOSE deals (closePositionDetail). Amounts are integers
        scaled by moneyDigits, which the wire may report on either the deal or the
        close detail; 2 is the fallback the proto documents.
        """
        req = ProtoOADealListReq()
        req.ctidTraderAccountId = self.account_id
        req.fromTimestamp, req.toTimestamp = int(from_ms), int(to_ms)
        res = self.send(req, timeout=20)
        out = []
        for d in res.deal:
            cpd = d.closePositionDetail if d.HasField('closePositionDetail') else None
            digits = getattr(d, 'moneyDigits', 0) or (
                getattr(cpd, 'moneyDigits', 0) if cpd else 0) or 2
            scale = float(10 ** digits)
            out.append({
                'deal_id': d.dealId,
                'order_id': d.orderId,
                'position_id': d.positionId,
                'symbol_id': d.symbolId,
                'volume': d.volume,
                'side': 'BUY' if d.tradeSide == 1 else 'SELL',
                'create_ts': d.createTimestamp,
                'exec_ts': d.executionTimestamp,
                'execution_price': d.executionPrice,
                'commission': d.commission / scale,
                'closed': cpd is not None,
                'entry_price': cpd.entryPrice if cpd else None,
                'gross_profit': cpd.grossProfit / scale if cpd else 0.0,
                'swap': cpd.swap / scale if cpd else 0.0,
                'close_commission': cpd.commission / scale if cpd else 0.0,
                'pnl_conversion_fee': cpd.pnlConversionFee / scale if cpd else 0.0,
                # ProtoOAClosePositionDetail has NO closeTimestamp in this proto
                # version; the deal's executionTimestamp is the close time.
                'close_ts': getattr(cpd, 'closeTimestamp', None) or d.executionTimestamp,
            })
        return out, bool(res.hasMore)

    def get_price(self, symbol_id: int, timeout: int = 15) -> Tuple[float, float]:
        """Live (bid, ask). Raises on timeout — a closed market yields no ticks."""
        box = queue.Queue(1)                    # type: queue.Queue
        self._price_waiters[symbol_id] = box
        try:
            # SUBSCRIBE ONCE PER CONNECTION. This used to fire on every call, which
            # worked in every test because each was a short-lived `python -c` — one
            # process, one connection, one call. The pod is the first long-lived
            # caller, and there the SECOND call raised ALREADY_SUBSCRIBED, which
            # _fetch_nav_ctrader turns into None, which guard_tick treats as "no
            # equity" and skips. Net effect: the armed breaker sampled exactly once
            # per pod lifetime and was blind afterwards (observed 2026-08-06, every
            # tick from 01:41 UTC onward).
            if symbol_id not in self._subscribed:
                req = ProtoOASubscribeSpotsReq()
                req.ctidTraderAccountId = self.account_id
                req.symbolId.extend([symbol_id])
                try:
                    self.send(req, timeout=timeout)
                except CTraderError as exc:
                    # Benign: something else already holds the subscription (another
                    # session on this account, or our own state lost across a
                    # reconnect). Ticks still arrive, so treat it as subscribed —
                    # but never swallow a DIFFERENT error.
                    if 'ALREADY_SUBSCRIBED' not in str(exc):
                        raise
                self._subscribed.add(symbol_id)

            bid = ask = None
            deadline = time.time() + timeout
            while time.time() < deadline:
                try:
                    event = box.get(timeout=max(0.1, deadline - time.time()))
                except queue.Empty:
                    break
                # ticks carry bid or ask or both; hold the last seen of each
                if getattr(event, 'bid', 0):
                    bid = event.bid / SPOT_SCALE
                if getattr(event, 'ask', 0):
                    ask = event.ask / SPOT_SCALE
                if bid is not None and ask is not None:
                    return bid, ask
                box = queue.Queue(1)
                self._price_waiters[symbol_id] = box
            if bid is not None or ask is not None:
                return bid or ask, ask or bid
            raise TimeoutError(
                'no tick for symbolId %s in %ss — market may be closed' % (symbol_id, timeout))
        finally:
            self._price_waiters.pop(symbol_id, None)


# ── singleton ────────────────────────────────────────────────────────────────

_client_singleton = None                        # type: Optional[CTraderClient]
_singleton_lock = threading.Lock()


def get_client() -> CTraderClient:
    """The one client for this account. Mirrors fix_adapter._FixSession."""
    global _client_singleton
    with _singleton_lock:
        if _client_singleton is None:
            _client_singleton = CTraderClient()
    return _client_singleton


# ── selftest ─────────────────────────────────────────────────────────────────

def _selftest() -> int:
    client = get_client().start()

    trader = client.get_trader()
    print('account      : %s' % trader['account_id'])
    print('accessRights : %s (%s)' % (trader['access_rights'], trader['access_rights_name']))
    print('balance      : %.2f' % trader['balance'])

    symbols = client.get_symbols()
    print('symbols      : %d' % len(symbols))

    details = client.get_symbol_details([1, 6, 109])
    for sid in (1, 6, 109):
        det = details.get(sid)
        if not det:
            print('SELFTEST FAIL: symbolId %s did not resolve' % sid)
            return 1
        print('  id=%-4s %-8s minVolume=%-8s stepVolume=%s'
              % (sid, symbols.get(sid, '?'), det['min_volume'], det['step_volume']))

    positions = client.get_positions()
    print('positions    : %d' % len(positions))
    for pos in positions:
        print('  posId=%s symbolId=%s %s vol=%s entry=%s sl=%s'
              % (pos['position_id'], pos['symbol_id'], pos['side'],
                 pos['volume'], pos['entry_price'], pos['sl']))

    print('SELFTEST PASS')
    return 0


if __name__ == '__main__':
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--selftest', action='store_true',
                        help='connect, authenticate and read account state (places nothing)')
    args = parser.parse_args()

    if not args.selftest:
        parser.error('nothing to do — pass --selftest')

    try:
        raise SystemExit(_selftest())
    except SystemExit:
        raise
    except Exception as exc:                            # noqa: BLE001 — selftest reports, never traces
        print('SELFTEST FAIL: %s' % exc)
        raise SystemExit(1)
