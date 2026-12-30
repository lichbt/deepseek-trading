"""The pre-roll close pass (roll-flat ticket 03).

The close itself is the easy half — it reuses `flatten_all`, which already
cancels the stop first, aborts the sleeve on an unconfirmed cancel, and writes
FLAT(0). The half that needs pinning is WHEN it fires.

The broker's day rolls at 00:00 on its own clock, which is 21:00 UTC in US summer
and 22:00 UTC in US winter (server = America/New_York + 7h). A window expressed
as a UTC constant is therefore correct for one regime and silently pays the
entire carry in the other — for about four and a half months a year, with nothing
to report it. So the window is defined backwards from the broker's midnight, and
these tests run it in both regimes.

REVISED after the first live night (2026-08-10), which failed: the broker's
midnight is not the only deadline. The cash indices shut at 23:50 Europe/Bucharest
— 20:50 UTC in summer, the exact minute the original window OPENED — so every
close was rejected and the position was left with its stop already cancelled. The
window now ends before BOTH the roll and the session close, and a rejected close
puts the stop back. See the two classes at the foot of this file.
"""
import json
from datetime import datetime, timezone

import pytest

import fix_runner as fr
import prop_guard


def utc(s):
    return datetime.fromisoformat(s).replace(tzinfo=timezone.utc)


# 2026-08-11 is US DST (broker UTC+3, roll 21:00 UTC).
# 2026-12-15 is US standard (broker UTC+2, roll 22:00 UTC).
SUMMER_ROLL = '2026-08-11T21:00:00'
WINTER_ROLL = '2026-12-15T22:00:00'


class TestTheWindowFollowsTheBrokerClock:
    def test_summer_fires_in_the_lead_before_2100_utc(self):
        assert fr.roll_flat_due(utc('2026-08-11T20:52:00'), None)[0] is True

    def test_it_stops_GRACE_minutes_short_of_the_deadline(self):
        """A close that fills at 23:49:59 is a fill; one arriving at 23:50:01 is
        a reject — and a reject after the stop was cancelled is how a position
        ended up bare on 2026-08-10."""
        assert fr.roll_flat_due(utc('2026-08-11T20:59:00'), None)[0] is False

    def test_summer_does_not_fire_an_hour_early(self):
        assert fr.roll_flat_due(utc('2026-08-11T19:52:00'), None)[0] is False

    def test_winter_fires_an_hour_later_in_utc(self):
        """The whole point. A fixed 20:50 UTC close would run 70 minutes before
        the winter roll, the book would be reopened by then, and the carry would
        be paid in full."""
        assert fr.roll_flat_due(utc('2026-12-15T21:52:00'), None)[0] is True
        assert fr.roll_flat_due(utc('2026-12-15T20:52:00'), None)[0] is False

    def test_it_never_fires_after_the_roll(self):
        """Past the roll the carry is already charged; closing then pays the
        round trip on top of it."""
        for t in (SUMMER_ROLL, '2026-08-11T21:05:00'):
            assert fr.roll_flat_due(utc(t), None)[0] is False

    def test_the_day_label_is_the_broker_day_not_the_utc_date(self):
        """In summer the window sits just before 21:00 UTC, where the UTC date
        and the broker date agree — but one minute later they do not. The latch
        has to key on the same label the window is measured in."""
        due, day = fr.roll_flat_due(utc('2026-08-11T20:52:00'), None)
        assert due and day == '2026-08-11'
        assert prop_guard._trading_day(utc('2026-08-11T21:05:00')) == '2026-08-12'

    @pytest.mark.parametrize('roll', [SUMMER_ROLL, WINTER_ROLL])
    def test_the_lead_is_measured_from_the_roll_in_both_regimes(self, roll):
        r = utc(roll)
        just_inside = r.timestamp() - 60 * (fr.ROLL_FLAT_LEAD - 1)
        just_outside = r.timestamp() - 60 * (fr.ROLL_FLAT_LEAD + 1)
        assert fr.roll_flat_due(
            datetime.fromtimestamp(just_inside, timezone.utc), None)[0] is True
        assert fr.roll_flat_due(
            datetime.fromtimestamp(just_outside, timezone.utc), None)[0] is False


class TestTheLatch:
    def test_a_closed_day_does_not_fire_again(self):
        assert fr.roll_flat_due(utc('2026-08-11T20:52:00'), '2026-08-11')[0] is False

    def test_yesterdays_latch_does_not_block_today(self):
        assert fr.roll_flat_due(utc('2026-08-11T20:52:00'), '2026-08-10')[0] is True


class TestTheClosePass:
    def _adapters(self, ok=True):
        class _Ad:
            def cancel_stop(self, ref, side):
                return {'ok': True}

            def close_position(self, pos_id, units, side):
                return {'ord_status': '2'} if ok else {'ord_status': '8'}

            def place_stop(self, pos_id, units, side, stop_px):
                # flatten_all re-attaches the stop it cancelled when a close is
                # rejected. Without this the reject path died on AttributeError
                # and the test still passed, so the reason it reported was the
                # exception instead of the broker's refusal — and alert_flat_failure
                # sent that fixture text to Telegram.
                return {'ord_status': '0', 'ref': pos_id}
        return {'fix': {i: _Ad() for i in ('NAS100_USD', 'XAG_USD')},
                'price': {}, 'equity': lambda: 100_000.0}

    def _book(self):
        return {
            'nas100_x': {'signal': 1, 'pos_id': 'P1', 'units': 1.0, 'side': 1,
                         'stop': 1.0, 'stop_ref': 'S1', 'inst': 'NAS100_USD'},
            'xag_y': {'signal': -1, 'pos_id': 'P2', 'units': 5.0, 'side': -1,
                      'stop': 9.0, 'stop_ref': 'S2', 'inst': 'XAG_USD'},
        }

    @pytest.fixture(autouse=True)
    def _armed(self, tmp_path, monkeypatch):
        monkeypatch.setattr(fr, 'ROLL_FLAT', True)
        # Pin the scope. These tests assert COVERED vs NOT-COVERED, so they must
        # OWN the set instead of inheriting the module default — that default
        # mirrors the live pod and legitimately changes (XAG_USD has been in it
        # since 2026-09-03), so inheriting it made these expectations depend on a
        # deploy detail. NAS100 covered, XAG deliberately not.
        monkeypatch.setattr(fr, 'ROLL_FLAT_INSTS', {'NAS100_USD'})
        monkeypatch.setattr(fr, 'STATE_FILE', str(tmp_path / 'state.json'))
        monkeypatch.setattr(fr, 'ROLL_FLAT_FILE', str(tmp_path / 'latch.json'))

    def test_it_closes_the_covered_instrument_and_leaves_the_rest(self):
        book = self._book()
        closed, failed = fr.roll_flat_close(book, self._adapters(), True,
                                            now=utc('2026-08-11T20:52:00'))
        assert closed == ['nas100_x'] and failed == []
        assert book['nas100_x']['signal'] == 0        # FLAT(0) -> reopens
        assert book['xag_y']['pos_id'] == 'P2'        # untouched, still carrying

    def test_it_is_a_noop_outside_the_window(self):
        book = self._book()
        assert fr.roll_flat_close(book, self._adapters(), True,
                                  now=utc('2026-08-11T19:00:00')) is None
        assert book['nas100_x']['pos_id'] == 'P1'

    def test_it_is_inert_when_the_flag_is_off(self, monkeypatch):
        monkeypatch.setattr(fr, 'ROLL_FLAT', False)
        assert fr.roll_flat_close(self._book(), self._adapters(), True,
                                  now=utc('2026-08-11T20:52:00')) is None

    def test_a_successful_close_latches_the_day(self):
        fr.roll_flat_close(self._book(), self._adapters(), True,
                           now=utc('2026-08-11T20:52:00'))
        assert json.load(open(fr.ROLL_FLAT_FILE))['day'] == '2026-08-11'

    def test_a_rejected_close_keeps_the_position_and_does_not_latch(self):
        """THE REJECTION PATH. The broker refuses at 20:52; the position stays
        open, stays in state and stays stopped, and the day is NOT latched — so
        the next poll retries while the window lasts. The cost of the miss is one
        night of carry, which is strictly cheaper than a close after the roll."""
        book = self._book()
        closed, failed = fr.roll_flat_close(book, self._adapters(ok=False), True,
                                            now=utc('2026-08-11T20:52:00'))
        assert closed == [] and [s for s, _ in failed] == ['nas100_x']
        why = failed[0][1]
        assert 'close rejected' in why and 'stop re-attached' in why, why
        assert 'AttributeError' not in why, why
        assert book['nas100_x']['pos_id'] == 'P1'
        assert book['nas100_x']['signal'] == 1        # NOT FLAT(0): still owned
        assert fr._read_roll_flat_latch() is None

    def test_the_retry_succeeds_on_the_next_poll(self):
        book = self._book()
        fr.roll_flat_close(book, self._adapters(ok=False), True,
                           now=utc('2026-08-11T20:52:00'))
        closed, failed = fr.roll_flat_close(book, self._adapters(), True,
                                            now=utc('2026-08-11T20:53:00'))
        assert closed == ['nas100_x'] and failed == []

    def test_a_dry_run_places_no_orders_but_shows_the_intent(self):
        """How this gets rehearsed against the real venue without moving the
        book: live=False takes the same path and reports the same sleeves."""
        book = self._book()
        closed, failed = fr.roll_flat_close(book, self._adapters(), False,
                                            now=utc('2026-08-11T20:52:00'))
        assert closed == ['nas100_x'] and failed == []
        assert fr._read_roll_flat_latch() is None     # dry runs never latch


class TestItDoesNotFightTheGuard:
    def test_a_halt_that_already_flattened_leaves_nothing_to_close(self, tmp_path,
                                                                   monkeypatch):
        """Guard halts at 19:00 and writes FLAT(0) everywhere; the 20:52 pass
        finds no pos_id and closes nothing. The two writers agree because they
        write the same thing."""
        monkeypatch.setattr(fr, 'ROLL_FLAT', True)
        monkeypatch.setattr(fr, 'STATE_FILE', str(tmp_path / 'state.json'))
        monkeypatch.setattr(fr, 'ROLL_FLAT_FILE', str(tmp_path / 'latch.json'))
        book = {'nas100_x': fr.FLAT(0)}
        closed, failed = fr.roll_flat_close(book, {'fix': {}, 'price': {}}, True,
                                            now=utc('2026-08-11T20:52:00'))
        assert closed == [] and failed == []


# --- the session schedule (added after the first live night, 2026-08-10) ------

INDEX_SESSIONS = [(d * 86400 + 65 * 60, d * 86400 + 23 * 3600 + 50 * 60)
                  for d in range(1, 6)]     # Mon-Fri 01:05-23:50 Europe/Bucharest


class TestTheWindowRespectsTheSessionNotJustTheRoll:
    """WHY THIS EXISTS. Version one closed in the ten minutes before the broker's
    midnight. On its first live night every close was rejected, eight times, and
    the position was left with its stop cancelled: the cash indices shut at 23:50
    Europe/Bucharest = 20:50 UTC in summer, which is the exact minute that window
    OPENED. It sat entirely inside the session break.

    The session is published in Europe/Bucharest; the swap roll follows the
    broker's America/New_York + 7h clock. They agree most of the year and diverge
    for about four weeks, and in that gap the session shuts AFTER the roll — so
    neither one alone is the deadline.
    """

    def _window(self, day):
        from datetime import timedelta
        base = utc(day + 'T17:00:00')
        fired = []
        for m in range(10 * 60):
            t = base + timedelta(minutes=m)
            due, _ = fr.roll_flat_due(t, None, fr.session_end(t, INDEX_SESSIONS), True)
            if due:
                fired.append(t)
        return fired

    @pytest.mark.parametrize('day,roll,close', [
        ('2026-08-11', '21:00', '20:50'),      # US summer, EU summer
        ('2026-12-15', '22:00', '21:50'),      # US winter, EU winter
        ('2026-10-27', '21:00', '21:50'),      # EU already winter, US still summer
    ])
    def test_every_attempt_lands_before_both_deadlines(self, day, roll, close):
        fired = self._window(day)
        assert fired, 'the window never opened on %s' % day
        assert fired[-1] < fr.next_broker_midnight(fired[0])
        assert fired[-1] < fr.session_end(fired[0], INDEX_SESSIONS)

    def test_the_window_does_not_reopen_once_the_session_shuts(self):
        """The bug this replaced: past the session close, `min(roll, session)`
        fell back to the NEXT roll 24h away and the window looked open again —
        into a market that could only reject."""
        fired = self._window('2026-08-11')
        gaps = [(b - a).total_seconds() for a, b in zip(fired, fired[1:])]
        assert all(g == 60 for g in gaps), 'the window opened more than once'

    def test_a_shut_market_is_never_due(self):
        t = utc('2026-08-11T21:30:00')          # after the 20:50 UTC session close
        assert fr.session_end(t, INDEX_SESSIONS) is None
        assert fr.roll_flat_due(t, None, None, True)[0] is False

    def test_no_schedule_degrades_to_the_roll_rather_than_to_silence(self):
        """A failed schedule fetch must not disarm the policy — it falls back to
        the old roll-only window, which may be rejected but never trades at the
        wrong time."""
        assert fr.roll_flat_due(utc('2026-08-11T20:52:00'), None,
                                None, False)[0] is True


class TestARejectedCloseNeverLeavesTheStopOff:
    """THE 2026-08-10 DEFECT. flatten_all cancels the stop BEFORE closing. When
    the close was rejected it returned with the cancel already done, so the
    position sat unstopped at the broker for nearly three hours while the log
    said 'still stopped'. Under netting the software stop only runs during a
    pass, and passes are daily."""

    class _Ad:
        def __init__(self, close_ok):
            self.calls = []
            self._close_ok = close_ok

        def cancel_stop(self, ref, side):
            self.calls.append('cancel'); return {'ord_status': '4'}

        def close_position(self, pos_id, units, side):
            self.calls.append('close')
            return {'ord_status': '2'} if self._close_ok else {'ord_status': '8'}

        def place_stop(self, pid, units, side, px):
            self.calls.append('place_stop'); return {'ord_status': '0', 'ref': pid}

    def _book(self):
        return {'nas100_x': {'signal': 1, 'pos_id': 'P1', 'units': 1.0, 'side': 1,
                             'stop': 28009.29, 'stop_ref': {'ord_status': '0'},
                             'inst': 'NAS100_USD'}}

    def _run(self, tmp_path, monkeypatch, close_ok):
        monkeypatch.setattr(fr, 'STATE_FILE', str(tmp_path / 's.json'))
        book, ad = self._book(), self._Ad(close_ok)
        closed, failed = fr.flatten_all(book, {'fix': {'NAS100_USD': ad}}, True,
                                        'roll-flat test', only={'NAS100_USD'})
        return book, ad, closed, failed

    def test_a_rejected_close_re_attaches_the_stop(self, tmp_path, monkeypatch):
        book, ad, closed, failed = self._run(tmp_path, monkeypatch, close_ok=False)
        assert ad.calls == ['cancel', 'close', 'place_stop']
        assert book['nas100_x']['pos_id'] == 'P1'          # still owned
        assert book['nas100_x']['stop_ref'] == {'ord_status': '0', 'ref': 'P1'}
        assert 'stop re-attached' in failed[0][1]

    def test_a_successful_close_does_not_re_attach(self, tmp_path, monkeypatch):
        book, ad, closed, failed = self._run(tmp_path, monkeypatch, close_ok=True)
        assert ad.calls == ['cancel', 'close']
        assert closed == ['nas100_x'] and failed == []
        assert book['nas100_x']['signal'] == 0

    def test_a_failed_re_attach_says_so_instead_of_claiming_stopped(self, tmp_path,
                                                                   monkeypatch):
        monkeypatch.setattr(fr, 'STATE_FILE', str(tmp_path / 's.json'))
        book, ad = self._book(), self._Ad(close_ok=False)
        ad.place_stop = lambda *a: {'ord_status': '8'}
        closed, failed = fr.flatten_all(book, {'fix': {'NAS100_USD': ad}}, True,
                                        'roll-flat test', only={'NAS100_USD'})
        assert book['nas100_x']['stop_ref'] is None
        assert 'STOP NOT RE-ATTACHED' in failed[0][1]


class TestPositionAlreadyGoneAtVenue:
    """2026-12-21 5695009: close rejected POSITION_NOT_FOUND, then the retry path
    tried to re-attach a stop to a position that no longer existed, reported
    'STOP NOT RE-ATTACHED, software stop only', and kept alerting/retrying while
    the window lasted. Already gone is a stopped-out flat, not a reject."""

    def test_position_not_found_reconciles_to_preserved_signal_flat(self, tmp_path,
                                                                    monkeypatch):
        monkeypatch.setattr(fr, 'STATE_FILE', str(tmp_path / 's.json'))
        book = {'de30_x': {'signal': -1, 'pos_id': '5695009', 'units': 1.0,
                           'side': -1, 'stop': 20000.0, 'stop_ref': None,
                           'inst': 'DE30_EUR'}}

        class _Ad:
            def __init__(self):
                self.calls = []

            def cancel_stop(self, ref, side):
                self.calls.append('cancel'); return {'ord_status': '0'}

            def close_position(self, pos_id, units, side):
                self.calls.append('close')
                return {'ord_status': '8',
                        'reject': 'venue rejected: POSITION_NOT_FOUND Position not '
                                  'found with id 5695009'}

            def place_stop(self, pos_id, units, side, px):
                self.calls.append('place_stop')
                return {'ord_status': '0', 'ref': pos_id}

        ad = _Ad()
        closed, failed = fr.flatten_all(book, {'fix': {'DE30_EUR': ad}}, True,
                                        'roll-flat 2026-12-21', only={'DE30_EUR'})
        assert ad.calls == ['close']       # no futile stop re-attach
        assert closed == [] and failed == []
        assert book['de30_x']['signal'] == -1   # stopped-out flat, not FLAT(0)
        assert not book['de30_x']['pos_id']

    def test_weekend_flat_position_not_found_is_not_reopened_on_monday(
            self, tmp_path, monkeypatch):
        """A position already stopped out before Friday weekend-flat must NOT
        enter the weekend latch's `closed` list, or Monday's weekend_flat_reopen
        would clear FLAT(signal) -> FLAT(0) and re-open a stopped-out trade."""
        from datetime import datetime, timezone
        monkeypatch.setattr(fr, 'STATE_FILE', str(tmp_path / 's.json'))
        wf_latch = tmp_path / 'wf.json'
        monkeypatch.setattr(fr, 'WEEKEND_FLAT_FILE', str(wf_latch))
        monkeypatch.setattr(fr, 'WEEKEND_FLAT', True)
        monkeypatch.setattr(fr, 'WEEKEND_FLAT_REENTRY', True)
        monkeypatch.setattr(fr, 'WEEKEND_FLAT_INSTS', {'DE30_EUR'})
        monkeypatch.setattr(fr, '_SESSION_CACHE', {})

        book = {
            'de30_stopped': {'signal': -1, 'pos_id': '5695009', 'units': 1.0,
                             'side': -1, 'stop': 20000.0, 'stop_ref': '5695009',
                             'inst': 'DE30_EUR'},
            'de30_open': {'signal': 1, 'pos_id': '5695010', 'units': 1.0,
                          'side': 1, 'stop': 19500.0, 'stop_ref': '5695010',
                          'inst': 'DE30_EUR'},
        }

        class _Ad:
            def __init__(self):
                self.place_stops = []

            def cancel_stop(self, ref, side):
                return {'ord_status': '0'}

            def close_position(self, pos_id, units, side):
                if pos_id == '5695009':
                    return {'ord_status': '8',
                            'reject': 'venue rejected: POSITION_NOT_FOUND 5695009'}
                return {'ord_status': '2'}

            def place_stop(self, pos_id, units, side, px):
                self.place_stops.append(pos_id)
                return {'ord_status': '0', 'ref': pos_id}

        ad = _Ad()
        # Friday 2026-12-18 21:45 UTC = 23:45 Europe/Bucharest (America/New_York+7h),
        # inside the pre-roll close window (grace=5m, lead=45m before 22:00 UTC).
        fri = datetime(2026, 12, 18, 21, 45, tzinfo=timezone.utc)
        res = fr.weekend_flat_close(book, {'fix': {'DE30_EUR': ad}}, True, now=fri)
        assert res == (['de30_open'], [])
        assert ad.place_stops == []
        assert book['de30_stopped']['signal'] == -1 and not book['de30_stopped']['pos_id']
        assert book['de30_open']['signal'] == 1 and not book['de30_open']['pos_id']
        assert wf_latch.exists()

        # Monday 2026-12-21 00:15 UTC: reopen only the sleeve weekend-flat actually closed.
        mon = datetime(2026, 12, 21, 0, 15, tzinfo=timezone.utc)
        reopened = fr.weekend_flat_reopen(book, True, now=mon)
        assert reopened == ['de30_open']
        assert book['de30_open']['signal'] == 0       # handed back to strategy
        assert book['de30_stopped']['signal'] == -1   # still surrendered (stopped out)

class TestTheRejectReasonSurvives:
    """WHY the broker refused must reach the log line and the alert.

    The 2026-09-07 roll-flat window printed six identical "close rejected" lines
    for four sleeves. The session had flapped 30 times that evening AND the cash
    indices shut at 20:50 UTC inside the window, and nothing in the log could
    separate the two — the ack carried the answer and flatten_all dropped it.
    """

    def _fail_with(self, tmp_path, monkeypatch, ack):
        monkeypatch.setattr(fr, 'STATE_FILE', str(tmp_path / 's.json'))
        book = {'nas100_x': {'signal': 1, 'pos_id': 'P1', 'units': 1.0, 'side': 1,
                             'stop': 28009.29, 'stop_ref': {'ord_status': '0'},
                             'inst': 'NAS100_USD'}}

        class _Ad:
            def cancel_stop(self, ref, side):
                return {'ord_status': '4'}

            def close_position(self, pos_id, units, side):
                return ack

            def place_stop(self, pid, units, side, px):
                return {'ord_status': '0', 'ref': pid}

        _, failed = fr.flatten_all(book, {'fix': {'NAS100_USD': _Ad()}}, True,
                                   'roll-flat test', only={'NAS100_USD'})
        return failed[0][1]

    def test_the_ctrader_reject_text_reaches_the_reason(self, tmp_path, monkeypatch):
        why = self._fail_with(tmp_path, monkeypatch,
                              {'ord_status': '8', 'reject': 'MARKET_CLOSED'})
        assert 'MARKET_CLOSED' in why
        assert 'stop re-attached' in why          # the stop's fate is still reported

    def test_the_fix_reject_code_is_kept_too(self, tmp_path, monkeypatch):
        why = self._fail_with(tmp_path, monkeypatch,
                              {'ord_status': '8', 'reject': 'TRADING_BAD',
                               'rej_code': '99'})
        assert '99' in why and 'TRADING_BAD' in why

    def test_a_missing_ack_says_so_rather_than_going_blank(self, tmp_path, monkeypatch):
        """`ack is None` is a distinct failure — the close got no answer at all."""
        assert 'no ack' in self._fail_with(tmp_path, monkeypatch, None)

    def test_an_ack_with_no_text_falls_back_to_the_status(self, tmp_path, monkeypatch):
        assert 'ord_status 8' in self._fail_with(tmp_path, monkeypatch,
                                                 {'ord_status': '8'})

    def test_a_long_multi_line_reject_stays_one_short_line(self, tmp_path, monkeypatch):
        """A twisted traceback as the reject text must not shred the log."""
        why = self._fail_with(tmp_path, monkeypatch,
                              {'ord_status': '8',
                               'reject': 'Failure instance:\n' + 'x' * 400})
        assert '\n' not in why and len(why) < 200

    def test_the_reason_is_what_the_alert_renders(self, tmp_path, monkeypatch):
        """The Telegram alert formats the same string, so no second fix is needed."""
        sent = []
        import telegram_bot
        monkeypatch.setattr(telegram_bot, 'notify', lambda msg: sent.append(msg))
        fr._FLAT_ALERTED.clear()
        why = self._fail_with(tmp_path, monkeypatch,
                              {'ord_status': '8', 'reject': 'MARKET_CLOSED'})
        fr._alert_flat_failure('roll-flat', '2026-09-07', [('nas100_x', why)], 'night')
        assert sent and 'MARKET_CLOSED' in sent[0]


class TestRejectedCloseIsAlerted:
    """A rejected pre-roll close was print-only, so nobody was told.

    The position is safe on a rejection — it stays open, in state and STOPPED
    (2026-08-11) — and the window retries every TRIGGER_POLL. But if every retry
    fails, the sleeve silently carries another night of swap. The scope went from
    4 instruments to 13 on 2026-09-03, so there is more of it to miss.
    """

    def _sent(self, monkeypatch):
        import telegram_bot
        out = []
        monkeypatch.setattr(telegram_bot, 'notify', lambda m: out.append(m) or True)
        return out

    def test_alerts_once_then_stays_quiet_for_the_retry_loop(self, monkeypatch):
        import fix_runner as F
        sent = self._sent(monkeypatch)
        F._FLAT_ALERTED.clear()
        failed = [('nas100usd_auto_x_i1', 'MARKET_HALTED')]
        for _ in range(20):          # the window polls every 60s for 20 minutes
            F._alert_flat_failure('roll-flat', '2026-09-03', failed, 'night')
        assert len(sent) == 1, f'retry loop sent {len(sent)} copies'
        assert 'REJECTED' in sent[0] and 'MARKET_HALTED' in sent[0]

    def test_a_newly_failing_sleeve_still_alerts(self, monkeypatch):
        import fix_runner as F
        sent = self._sent(monkeypatch)
        F._FLAT_ALERTED.clear()
        F._alert_flat_failure('roll-flat', '2026-09-03', [('a', 'x')], 'night')
        F._alert_flat_failure('roll-flat', '2026-09-03',
                              [('a', 'x'), ('b', 'y')], 'night')
        assert len(sent) == 2
        assert 'a' not in sent[1].split('\n', 1)[1]   # 'a' not repeated

    def test_a_new_day_alerts_again_and_the_latch_does_not_grow(self, monkeypatch):
        import fix_runner as F
        sent = self._sent(monkeypatch)
        F._FLAT_ALERTED.clear()
        for day in ('2026-09-03', '2026-09-04', '2026-09-05'):
            F._alert_flat_failure('roll-flat', day, [('a', 'x')], 'night')
        assert len(sent) == 3
        assert len(F._FLAT_ALERTED) == 1, 'latch must not accumulate days'

    def test_a_broken_notifier_never_reaches_the_trading_path(self, monkeypatch):
        import fix_runner as F, telegram_bot
        def boom(_):
            raise RuntimeError('telegram down')
        monkeypatch.setattr(telegram_bot, 'notify', boom)
        F._FLAT_ALERTED.clear()
        F._alert_flat_failure('roll-flat', '2026-09-03', [('a', 'x')], 'night')


class TestSessionScheduleFailureIsNotCached:
    """2026-12-09: the client was wedged when `_session_intervals` first ran, so the
    empty result was cached for the process lifetime. `have_schedule` went False and
    the due-window fell back to the ROLL ALONE — retries then ran past the index
    session close (23:50 Europe/Bucharest = 21:50 UTC) into a market that could only
    reject. A success is stable for the day; a failure must be retried."""

    def _adapter(self, outcomes):
        class Ad:
            def __init__(self):
                self.calls = 0

            def session_intervals(self):
                self.calls += 1
                out = outcomes[min(self.calls - 1, len(outcomes) - 1)]
                if isinstance(out, Exception):
                    raise out
                return out

        return Ad()

    def test_a_failed_fetch_is_retried(self, monkeypatch):
        import fix_runner as F
        monkeypatch.setattr(F, '_SESSION_CACHE', {})
        ad = self._adapter([RuntimeError('client wedged'), [(3900, 85800)]])
        assert F._session_schedule('DE30_EUR', ad)[0] == []
        assert F._session_schedule('DE30_EUR', ad)[0] == [(3900, 85800)]
        assert ad.calls == 2

    def test_a_successful_fetch_stays_cached(self, monkeypatch):
        import fix_runner as F
        monkeypatch.setattr(F, '_SESSION_CACHE', {})
        ad = self._adapter([[(3900, 85800)]])
        for _ in range(3):
            assert F._session_schedule('DE30_EUR', ad)[0] == [(3900, 85800)]
        assert ad.calls == 1
