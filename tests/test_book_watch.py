"""Pin book_watch's silence rules and its dedup.

The rules are the product here, not the queries. A watcher that fires on
weekends, on freshly deployed sleeves, or once per bar for the same ongoing
stall is worse than no watcher — it trains you to ignore the one alert that
matters (the orphan-sweep lesson, 2026-07-31).
"""
import os
import sqlite3
import sys
import types
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'scripts'))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import book_watch as bw


# --------------------------------------------------------------------------
# book_bars — the reference calendar
# --------------------------------------------------------------------------
def test_book_bar_needs_a_quorum_of_sleeves():
    """A bar only a couple of sleeves could trade is not a book bar."""
    rows = [('b1', 'a'), ('b1', 'b'), ('b1', 'c'), ('b1', 'd'),
            ('b2', 'a')]
    assert bw.book_bars(rows, n_live=4) == ['b1']


def test_crypto_only_weekend_bars_do_not_make_the_fx_book_stale():
    """BTC and ETH trade weekends; FX and the indices do not. Counting every
    distinct bar_time would mark 8 of 10 sleeves two bars behind every Monday."""
    live = [f's{i}' for i in range(10)]
    crypto = ('s0', 's1')
    fri, sat, sun = ('2026-07-24 21:00:00+00:00', '2026-07-25 21:00:00+00:00',
                     '2026-07-26 21:00:00+00:00')
    # Everyone traded Friday; only the two crypto sleeves have weekend bars.
    # The watcher runs on Sunday, before Monday's bar exists.
    rows = [(fri, s) for s in live] + [(bt, s) for bt in (sat, sun) for s in crypto]
    last = {}
    for bt, s in rows:
        last[s] = max(bt, last.get(s, ''))

    assert bw.book_bars(rows, n_live=10) == [fri]
    assert bw.stale_sleeves(bw.book_bars(rows, n_live=10), last, set(live), threshold=1) == []

    # Without the quorum every distinct bar_time would be a book bar, and the
    # eight FX sleeves would read two bars behind every single weekend.
    naive = sorted({bt for bt, _ in rows})
    assert naive == [fri, sat, sun]
    assert len(bw.stale_sleeves(naive, last, set(live), threshold=1)) == 8


# --------------------------------------------------------------------------
# stale_sleeves — the failure this script exists for
# --------------------------------------------------------------------------
def test_a_sleeve_that_stopped_evaluating_is_reported():
    """The usdchf_i21 shape: the book moved on nine bars, one sleeve did not."""
    bars = [f'b{i}' for i in range(10)]
    live = {'ok', 'stuck'}
    last = {'ok': 'b9', 'stuck': 'b0'}
    assert bw.stale_sleeves(bars, last, live) == [('stuck', 'b0', 9)]


def test_a_sleeve_one_bar_behind_is_not_reported():
    bars = ['b0', 'b1']
    assert bw.stale_sleeves(bars, {'s': 'b0'}, {'s'}, threshold=3) == []


def test_a_retired_sleeve_is_ignored():
    """A retired sleeve stops writing rows BY DESIGN and would alert forever."""
    bars = [f'b{i}' for i in range(10)]
    assert bw.stale_sleeves(bars, {'gone': 'b0'}, live=set()) == []


def test_a_sleeve_with_no_rows_at_all_is_not_reported():
    """Indistinguishable from a deploy an hour ago. main() lists it without
    alerting; inventing an alarm here would be the wolf-crying failure."""
    bars = [f'b{i}' for i in range(10)]
    assert bw.stale_sleeves(bars, {}, {'brand_new'}) == []


def test_lag_is_counted_from_a_non_book_bar_too():
    """A sleeve whose newest row is a crypto weekend bar still gets measured
    against the book calendar rather than silently skipped. Uses real ISO
    bar_times because the ordering is lexicographic — see book_bars()."""
    sun = '2026-07-26 21:00:00+00:00'
    bars = ['2026-07-27 21:00:00+00:00', '2026-07-28 21:00:00+00:00',
            '2026-07-29 21:00:00+00:00', '2026-07-30 21:00:00+00:00']
    assert bw.stale_sleeves(bars, {'s': sun}, {'s'}, threshold=3) == [('s', sun, 4)]


# --------------------------------------------------------------------------
# losing_bars
# --------------------------------------------------------------------------
def test_a_bad_day_is_reported_and_a_good_one_is_not():
    out = bw.losing_bars([('good', 950.73), ('bad', -3978.55)], equity=100_000, pct=0.015)
    assert [b for b, _, _ in out] == ['bad']
    assert out[0][2] == pytest.approx(-0.0397, abs=1e-4)


def test_a_null_pnl_bar_is_skipped_not_read_as_flat():
    """sleeve_pnl is NULL on log-backfilled rows and on everything before the
    currency columns existed. Treating no-data as zero is how a missing bar
    becomes an invisible one."""
    assert bw.losing_bars([('nodata', None)], equity=100_000, pct=0.015) == []


def test_threshold_is_a_fraction_of_nominal_equity():
    rows = [('x', -1400.0)]
    assert bw.losing_bars(rows, equity=100_000, pct=0.015) == []
    assert len(bw.losing_bars(rows, equity=100_000, pct=0.013)) == 1


# --------------------------------------------------------------------------
# provenance — did this sleeve earn its place on the book?
# --------------------------------------------------------------------------
def test_a_clean_pass_is_not_reported():
    assert bw.unvalidated_sleeves(
        {'s'}, {'s': 'PASS (D)'}, {'s': [('proposed', ''), ('passed', 'PASS (D)')]}) == []


def test_a_gate_failure_in_history_is_reported_even_when_the_row_says_pass():
    """The wticousd_i13 case: the row and the history disagree about one run,
    and every reader of the row alone sees a clean pass."""
    out = bw.unvalidated_sleeves(
        {'s'},
        {'s': 'PASS (D)'},
        {'s': [('proposed', ''),
               ('research_failed', 'FAIL: directional_bias(one_sided=long)'),
               ('paper_trading', 'deployed_for_live')]})
    assert len(out) == 1
    sid, problem, detail = out[0]
    assert sid == 's'
    assert 'research_failed' in problem
    assert 'directional_bias' in detail


def test_a_row_that_does_not_say_pass_is_reported():
    out = bw.unvalidated_sleeves({'s'}, {'s': 'FAIL: holdout below threshold'}, {})
    assert len(out) == 1 and 'does not say PASS' in out[0][1]


def test_a_missing_validation_row_is_reported():
    out = bw.unvalidated_sleeves({'s'}, {}, {})
    assert len(out) == 1 and 'no validation_results row' in out[0][1]


def test_only_live_sleeves_are_checked():
    """A retired sleeve's bad provenance is history, not a live exposure."""
    assert bw.unvalidated_sleeves(
        set(), {'gone': 'FAIL: whatever'},
        {'gone': [('research_failed', 'FAIL: directional_bias(one_sided=long)')]}) == []


def test_a_fragile_pass_is_still_a_pass():
    """passed_but_fragile is a legitimate deploy source — do not cry wolf."""
    assert bw.unvalidated_sleeves(
        {'s'}, {'s': 'PASS (H4) | DSR=0.42(desc)'},
        {'s': [('passed_but_fragile', 'PASS (H4)')]}) == []


# --------------------------------------------------------------------------
# dedup
# --------------------------------------------------------------------------
def test_an_already_announced_finding_is_suppressed():
    f = [(bw.SLEEVE_STALE, 's', 'b0', 'detail')]
    assert bw.suppress_recorded(f, {(bw.SLEEVE_STALE, 's', 'b0')}) == []
    assert bw.suppress_recorded(f, {(bw.SLEEVE_STALE, 's', 'b9')}) == f


def test_an_ongoing_stall_alerts_once_not_once_per_bar():
    """The key to the dedup: bar_time is the sleeve's LAST OBSERVED bar, which
    does not move while the sleeve is stuck. As the gap widens from 3 to 9 the
    finding keys the same, so it is announced exactly once per episode."""
    recorded = set()
    for behind in range(3, 10):
        f = bw.suppress_recorded([(bw.SLEEVE_STALE, 's', 'b0', f'{behind} behind')], recorded)
        for code, sid, bar, _ in f:
            recorded.add((code, sid, bar))
    assert recorded == {(bw.SLEEVE_STALE, 's', 'b0')}


def test_a_later_separate_stall_alerts_again():
    recorded = {(bw.SLEEVE_STALE, 's', 'b0')}
    later = [(bw.SLEEVE_STALE, 's', 'b40', 'stuck again')]
    assert bw.suppress_recorded(later, recorded) == later


# --------------------------------------------------------------------------
# the store
# --------------------------------------------------------------------------
@pytest.fixture
def db(tmp_path):
    """A temp DB — the real book_events is sealed against UPDATE/DELETE, so
    tests must never point at it."""
    path = tmp_path / 'x.db'
    conn = sqlite3.connect(path)
    conn.executescript(open(os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        'migrations', '006_book_events.sql')).read())
    yield conn
    conn.close()


def test_the_store_is_append_only(db):
    bw.record(db, bw.BOOK_LOSS, '', 'b1', 'detail')
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("UPDATE book_events SET detail='x'")
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("DELETE FROM book_events")


def test_recording_the_same_finding_twice_is_a_no_op(db):
    bw.record(db, bw.SLEEVE_STALE, 's', 'b0', 'first')
    bw.record(db, bw.SLEEVE_STALE, 's', 'b0', 'second')
    assert db.execute("SELECT COUNT(*) FROM book_events").fetchone()[0] == 1
    assert db.execute("SELECT detail FROM book_events").fetchone()[0] == 'first'


def test_book_level_rows_dedup_despite_having_no_sleeve(db):
    """sleeve_id is '' rather than NULL precisely so UNIQUE still bites —
    NULLs compare distinct in SQLite and every book-level row would re-alert."""
    bw.record(db, bw.BOOK_LOSS, '', 'b1', 'a')
    bw.record(db, bw.BOOK_LOSS, '', 'b1', 'b')
    bw.record(db, bw.BOOK_LOSS, '', 'b2', 'c')
    assert db.execute("SELECT COUNT(*) FROM book_events").fetchone()[0] == 2


# ---------------------------------------------------------------------------
# book_bars_by_tf / stale_sleeves_by_tf — the mixed-timeframe defect
#
# Found 2026-09-02, when the paper book shrank to one H1 and one D sleeve. The
# quorum is a FRACTION OF ALL LIVE SLEEVES, so at n_live=2 need==1 and the H1
# sleeve alone minted a bar every hour; the D sleeve then read ~24 bars behind
# per day and alerted as a stall. The 23-sleeve roster had masked it by keeping
# the quorum at 11, which no single sleeve could meet alone.
# ---------------------------------------------------------------------------
def _mixed_rows():
    """One D sleeve fully up to date, one H1 sleeve on an hourly cadence."""
    d_bars = [f'2026-08-{d:02d} 21:00:00+00:00' for d in range(25, 32)]
    h_bars = [f'2026-09-01 {h:02d}:00:00+00:00' for h in range(24)]
    rows = [(b, 'daily_sleeve') for b in d_bars] + [(b, 'hourly_sleeve') for b in h_bars]
    tfs = {'daily_sleeve': 'D', 'hourly_sleeve': 'H1'}
    last = {'daily_sleeve': d_bars[-1], 'hourly_sleeve': h_bars[-1]}
    return rows, tfs, last, d_bars, h_bars


def test_mixed_timeframes_get_separate_calendars():
    rows, tfs, _, d_bars, h_bars = _mixed_rows()
    cal = bw.book_bars_by_tf(rows, tfs)
    assert cal['D'] == d_bars
    assert cal['H1'] == h_bars


def test_current_daily_sleeve_is_not_stale_beside_an_hourly_one():
    """The regression: a D sleeve at its newest bar must read 0 behind even
    though 24 H1 bars were minted after it."""
    rows, tfs, last, _, _ = _mixed_rows()
    cal = bw.book_bars_by_tf(rows, tfs)
    live = set(tfs)
    assert bw.stale_sleeves_by_tf(cal, last, live, tfs, threshold=3) == []
    # and the old shared-calendar path is what got it wrong
    shared = bw.book_bars(rows, n_live=len(live))
    assert any(sid == 'daily_sleeve'
               for sid, _, _ in bw.stale_sleeves(shared, last, live, threshold=3))


def test_a_genuinely_stale_daily_sleeve_still_fires():
    """The fix must not silence the failure the script exists for."""
    rows, tfs, last, d_bars, _ = _mixed_rows()
    tfs['stuck'] = 'D'
    rows.append((d_bars[0], 'stuck'))
    last['stuck'] = d_bars[0]
    cal = bw.book_bars_by_tf(rows, tfs)
    found = bw.stale_sleeves_by_tf(cal, last, set(tfs), tfs, threshold=3)
    assert [sid for sid, _, _ in found] == ['stuck']
    assert found[0][2] == len(d_bars) - 1

# --------------------------------------------------------------------------
# EVENT_CALENDAR_STALE - the event family's dead-feed guard
# --------------------------------------------------------------------------
def _calendar_db(tmp_path, last_date):
    """A macro_data.db holding ONE release date, so the horizon is exact."""
    db = tmp_path / ('cal_%s.db' % last_date)
    con = sqlite3.connect(str(db))
    con.execute('CREATE TABLE fred_release_dates(release TEXT, date TEXT, '
                'PRIMARY KEY(release, date))')
    con.execute('INSERT INTO fred_release_dates VALUES (?,?)',
                ('Consumer Price Index', last_date))
    con.commit()
    con.close()
    return str(db)

def test_calendar_horizon_is_days_to_the_last_cached_release(tmp_path):
    today = datetime.now(timezone.utc).date()
    assert bw.calendar_horizon_days(
        _calendar_db(tmp_path, (today + timedelta(days=84)).isoformat())) == 84
    # A cache entirely in the PAST is negative, not zero and not an error: the
    # sleeve is blind by however long the last print was ago.
    assert bw.calendar_horizon_days(_calendar_db(tmp_path, '2026-06-25')) < 0

def test_calendar_horizon_of_a_missing_db_is_none_not_a_crash(tmp_path):
    """book_watch must survive a machine where the cache was never built."""
    assert bw.calendar_horizon_days(str(tmp_path / 'absent.db')) is None

def test_stale_calendar_fires_when_the_refresh_cannot_help(tmp_path, monkeypatch):
    """A refresh that SUCCEEDS is not news. A refresh that FAILS means the family
    is blind and nothing else in this repo will say so."""
    monkeypatch.setattr(bw, 'refresh_event_calendar', lambda: 'stub: FRED unreachable')
    found = bw.event_calendar_findings(db_path=_calendar_db(tmp_path, '2026-06-25'))
    assert [f[0] for f in found] == [bw.EVENT_CALENDAR_STALE]
    assert 'stub: FRED unreachable' in found[0][3]
    # No sleeve and no bar: this is a feed check, not a sleeve finding, so it must
    # not be keyed to one (and must therefore announce once book-wide).
    assert (found[0][1], found[0][2]) == ('', '')

def test_healthy_calendar_stays_silent_and_never_calls_fred(tmp_path, monkeypatch):
    """The guard costs one read on every normal run and no API call at all."""
    def boom():
        raise AssertionError('healthy cache must not reach the network')
    monkeypatch.setattr(bw, 'refresh_event_calendar', boom)
    today = datetime.now(timezone.utc).date()
    db = _calendar_db(tmp_path, (today + timedelta(days=84)).isoformat())
    assert bw.event_calendar_findings(db_path=db) == []

def test_refresh_never_raises(monkeypatch):
    """It runs inside a watcher, whose entire job is to still be reporting when
    something upstream is broken: a dead API must degrade into a finding, never
    into a traceback that replaces the finding."""
    def dead():
        raise RuntimeError('key revoked')
    monkeypatch.setitem(sys.modules, 'fred_events',
                        types.SimpleNamespace(refresh_release_dates=dead))
    assert 'key revoked' in bw.refresh_event_calendar()


# --------------------------------------------------------------------------
# provider_findings — the single-provider exposure (issue #5)
# --------------------------------------------------------------------------
class _Resp:
    def __init__(self, status=200):
        self.status = status
    def __enter__(self):
        return self
    def __exit__(self, *exc):
        return False


def test_router_reachable_is_silent(monkeypatch):
    monkeypatch.setenv('NINEROUTER_ENDPOINT', 'http://127.0.0.1:20128/v1')
    monkeypatch.setenv('NINEROUTER_API_KEY', 'k')
    assert bw.provider_findings(urlopen=lambda req, timeout: _Resp(200)) == []


def test_router_down_is_a_finding(monkeypatch):
    monkeypatch.setenv('NINEROUTER_ENDPOINT', 'http://127.0.0.1:20128/v1')
    def boom(req, timeout):
        raise OSError('connection refused')
    f = bw.provider_findings(urlopen=boom)
    assert len(f) == 1 and f[0][0] == bw.PROVIDER_UNREACHABLE
    assert 'single-provider' in f[0][3] and 'fail' in f[0][3].lower()


def test_unset_endpoint_is_a_finding(monkeypatch):
    monkeypatch.delenv('NINEROUTER_ENDPOINT', raising=False)
    f = bw.provider_findings(urlopen=lambda req, timeout: _Resp(200))
    assert len(f) == 1 and f[0][0] == bw.PROVIDER_UNREACHABLE
