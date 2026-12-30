"""Tests for the Telegram-safe HTML escaping in the status report.

A single stray '<' (e.g. incubation's '(< 5)' or a 'IS 0.21 < 0.3' fail string)
made Telegram's HTML parser 400 the entire report, so no report was delivered.
_telegram_safe_html escapes stray <,>,& while preserving the report's <b> tags.
"""
import sqlite3

import hourly_report
from hourly_report import _telegram_safe_html as S


def _empty_research_db(tmp_path):
    db = tmp_path / 'pipeline.db'
    conn = sqlite3.connect(db)
    conn.execute(
        'CREATE TABLE validation_results(strategy_id TEXT, is_gt_score REAL,'
        ' walk_forward_gt_score REAL, final_status TEXT, tested_at TEXT)'
    )
    conn.close()
    return db


def test_preserves_bold_tags():
    assert S("<b>Status</b>") == "<b>Status</b>"


def test_escapes_stray_less_than():
    assert S("0 active days (< 5)") == "0 active days (&lt; 5)"


def test_escapes_is_comparison():
    assert S("FAIL: IS 0.21 < 0.3") == "FAIL: IS 0.21 &lt; 0.3"


def test_escapes_ampersand():
    assert S("P&L") == "P&amp;L"


def test_escapes_stray_greater_than():
    assert S("WF > 0.5") == "WF &gt; 0.5"


def test_mixed_bold_and_stray():
    assert S("<b>Incubation</b>\n  sleeve 0 active (< 5)") == \
        "<b>Incubation</b>\n  sleeve 0 active (&lt; 5)"


def test_real_report_line_is_telegram_safe():
    # the exact line that broke it at byte 1102
    out = S("🧪 xauusd_auto_..._i9  10d  incubating — 0 active days (< 5)")
    assert "(&lt; 5)" in out and "(< 5)" not in out


def test_live_section_prefers_sleeve_units():
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.executescript('''
        CREATE TABLE strategies(id TEXT, status TEXT);
        CREATE TABLE live_status(strategy_id TEXT, equity_curve TEXT,
          current_gt_score REAL, current_position INTEGER, last_updated TEXT, start_date TEXT);
        CREATE TABLE sleeve_units(sleeve_id TEXT, units REAL, stop REAL);
        INSERT INTO strategies VALUES ('eurusd_auto_test', 'paper_trading');
        INSERT INTO live_status VALUES ('eurusd_auto_test', NULL, NULL, 0, NULL, '2026-01-01');
        INSERT INTO sleeve_units VALUES ('eurusd_auto_test', -1000, NULL);
    ''')
    out = hourly_report.build_live_section(conn.cursor())
    assert '1 in-market' in out
    assert 'SHORT' in out


class TestReportTargetsTheFundedAccount:
    """The 4h report is about the PROP account.

    prop_guard defaults to VENUE='oanda' and only the pod sets the env var, so
    the section headed "Prop Limits" was rendering the OANDA PAPER book's
    drawdown. Measured 2026-08-09: -1.57% total from a 102,051 start, while the
    funded account sat at -0.02% from 100,000. The venues keep separate state
    files because their anchors differ — reading the wrong one is the wrong
    account, not a rounding error.
    """

    def test_report_pins_the_ctrader_venue(self):
        import inspect
        src = inspect.getsource(hourly_report.build_report)
        assert "PROP_GUARD_VENUE" in src and "'ctrader'" in src
        assert 'importlib.reload' in src, 'no guard against an earlier import'

    def test_incubation_and_live_equity_are_not_assembled(self, tmp_path, monkeypatch):
        """Behavioural, not textual. A first cut grepped the source and failed on
        the comment that RECORDS why these were dropped — the explanation is not
        the thing under test. Inject sections that shout, and assert silence.
        """
        import sys, types

        monkeypatch.setattr(hourly_report, 'DB_PATH', _empty_research_db(tmp_path))
        monkeypatch.setattr(hourly_report, 'FIX_STATE_PATH', tmp_path / 'missing.json')

        incub = types.ModuleType('incubation')
        incub.report_section = lambda: 'INCUB_MARKER'
        monkeypatch.setitem(sys.modules, 'incubation', incub)

        guard = types.ModuleType('prop_guard')
        guard.VENUE = 'ctrader'
        guard.report_section = lambda m=None, compact=False: 'PROP_MARKER'
        monkeypatch.setitem(sys.modules, 'prop_guard', guard)

        monkeypatch.setattr(hourly_report, 'build_live_section',
                            lambda cur: 'LIVE_EQUITY_MARKER')

        out = hourly_report.build_report()
        assert 'INCUB_MARKER' not in out
        assert 'LIVE_EQUITY_MARKER' not in out
        assert 'PROP_MARKER' in out, 'the prop section must still be assembled'

    def test_compact_prop_section_keeps_every_figure(self):
        import prop_guard
        m = {'nav': 99980.0, 'start_nav': 100000.0, 'day_anchor': 99987.56,
             'daily_dd_now': -0.0001, 'daily_dd_worst': -0.0009,
             'total_dd_now': -0.0002, 'gain': -0.0002,
             'max_total_dd': -0.0009, 'worst_daily_dd_all': -0.0009,
             'day_base_balance': 99987.56, 'day_base_equity': 99977.52}
        short = prop_guard.report_section(m, compact=True)
        assert short.count('\n') == 1, 'compact must be two lines'
        for frag in ('99,980', 'day ', 'worst', 'total', 'P '):
            assert frag in short, frag

    def test_stale_fix_state_is_not_reported_as_current(self, tmp_path, monkeypatch):
        # Since the Zeabur cutover the local file stops changing; printing it as
        # current showed 13-day-old positions.
        f = tmp_path / 'fix_runner_state.json'
        f.write_text('{"xagusd_auto_20260719_072203_i16": '
                     '{"pos_id": "1", "side": 1, "units": 100}}')
        monkeypatch.setattr(hourly_report, 'FIX_STATE_PATH', f)
        assert hourly_report.build_fix_section() != ''
        import os as _os, time as _t
        old = _t.time() - (hourly_report.FIX_STATE_MAX_AGE_H + 1) * 3600
        _os.utime(f, (old, old))
        assert hourly_report.build_fix_section() == ''

    def test_test_fixture_ids_are_never_a_prop_position(self, tmp_path, monkeypatch):
        """2026-12-09: the report printed 'XAG_X LONG | units 50'.

        XAG_X is `test_weekend_flat`'s fixture sleeve: TestRejection calls the real
        `flatten_all(live=True)`, which persists the book to STATE_FILE, and that
        test did not isolate the path — so every suite run dropped
        `{'xag_x': pos_id P-1, units 50}` at the repo root. The file was seconds
        old, so the 24h gate waved it through. Deployed ids always carry '_auto_'.
        """
        f = tmp_path / 'fix_runner_state.json'
        f.write_text('{"xag_x": {"pos_id": "P-1", "side": 1, "units": 50}}')
        monkeypatch.setattr(hourly_report, 'FIX_STATE_PATH', f)
        assert hourly_report.build_fix_section() == ''


class TestStandbyPodGuardIsNotTheFundedAccount:
    """The pod is scaled to 0, so its guard file cannot be the live account.

    Measured 2026-12-08: the report showed $103,615 / -0.20% day / -2.53% total,
    which is exactly the pod's snapshot from 2026-12-01T05:57Z (cutover), while
    ds81 was at -0.96% day / -3.36% total. Stale by 6 days and presented as live.
    """

    NOW = None  # set per test; module import must not freeze a clock

    def _now(self):
        from datetime import datetime, timezone
        return datetime(2026, 12, 8, 17, 0, tzinfo=timezone.utc)

    def test_fresh_snapshot_counts_as_live(self):
        st = {'last_updated': '2026-12-08T16:59:00+00:00', 'last_nav': 103000}
        assert not hourly_report._pod_guard_stale(st, self._now())

    def test_cutover_snapshot_is_stale(self):
        st = {'last_updated': '2026-12-01T05:57:36.158690+00:00',
              'last_nav': 103615.42}
        assert hourly_report._pod_guard_stale(st, self._now())

    def test_missing_timestamp_cannot_prove_liveness(self):
        assert hourly_report._pod_guard_stale({}, self._now())
        assert hourly_report._pod_guard_stale(None, self._now())

    def test_frozen_section_prints_no_account_figures(self):
        st = {'last_updated': '2026-12-01T05:57:36+00:00'}
        out = hourly_report._frozen_prop_section(st)
        assert 'frozen at 2026-12-01T05:57:36+00:00' in out
        assert '$' not in out, 'a stale NAV must not read as the funded account'

    def test_probe_reads_production_not_the_standby(self):
        """Detecting staleness stops the lie but yields no NAV. The live number
        has to come from ds81, and prop_health's DEFAULT script is the standby
        interlock — so the script argument is the behaviour under test."""
        import inspect
        src = inspect.getsource(hourly_report._pod_guard_state)
        assert 'ds81_probe.sh' in src
        assert 'run_probe()' not in src, 'bare run_probe probes the scaled-to-0 pod'

    def test_probe_failure_reports_unreachable_not_frozen(self, tmp_path, monkeypatch):
        """When SSH to ds81 fails, _pod_guard_state returns (None, err).
        Reporting 'guard snapshot frozen at unknown timestamp (n/a)' blames the
        runner for a local network/SSH failure and hides the actual error."""
        import sys, types

        monkeypatch.setattr(hourly_report, 'DB_PATH', _empty_research_db(tmp_path))
        monkeypatch.setattr(hourly_report, 'FIX_STATE_PATH', tmp_path / 'missing.json')
        monkeypatch.setenv('CTRADER_NO_REFRESH', '1')
        monkeypatch.setattr(
            hourly_report, '_pod_guard_state',
            lambda: (None, 'could not read the pod (ssh: Connection timed out)'),
        )

        guard = types.ModuleType('prop_guard')
        guard.VENUE = 'ctrader'
        guard.report_section = lambda m=None, compact=False: 'UNEXPECTED_REPORT'
        monkeypatch.setitem(sys.modules, 'prop_guard', guard)

        out = hourly_report.build_report()
        assert 'ds81 unreachable' in out
        assert 'Connection timed out' in out
        assert 'frozen at' not in out

    def test_missing_guard_file_on_ds81_is_distinct_from_frozen(self, tmp_path, monkeypatch):
        import sys, types

        monkeypatch.setattr(hourly_report, 'DB_PATH', _empty_research_db(tmp_path))
        monkeypatch.setattr(hourly_report, 'FIX_STATE_PATH', tmp_path / 'missing.json')
        monkeypatch.setenv('CTRADER_NO_REFRESH', '1')
        monkeypatch.setattr(hourly_report, '_pod_guard_state', lambda: (None, None))

        guard = types.ModuleType('prop_guard')
        guard.VENUE = 'ctrader'
        guard.report_section = lambda m=None, compact=False: 'UNEXPECTED_REPORT'
        monkeypatch.setitem(sys.modules, 'prop_guard', guard)

        out = hourly_report.build_report()
        assert 'no guard snapshot on ds81' in out
        assert 'frozen at' not in out

    def test_stale_snapshot_still_reports_frozen(self, tmp_path, monkeypatch):
        import sys, types

        monkeypatch.setattr(hourly_report, 'DB_PATH', _empty_research_db(tmp_path))
        monkeypatch.setattr(hourly_report, 'FIX_STATE_PATH', tmp_path / 'missing.json')
        monkeypatch.setenv('CTRADER_NO_REFRESH', '1')
        monkeypatch.setattr(
            hourly_report, '_pod_guard_state',
            lambda: ({'last_updated': '2026-12-01T05:57:36+00:00', 'last_nav': 103615.42}, None),
        )

        guard = types.ModuleType('prop_guard')
        guard.VENUE = 'ctrader'
        guard.report_section = lambda m=None, compact=False: 'UNEXPECTED_REPORT'
        monkeypatch.setitem(sys.modules, 'prop_guard', guard)

        out = hourly_report.build_report()
        assert 'guard snapshot frozen at 2026-12-01T05:57:36+00:00' in out
        assert '103,615' not in out

    def test_unreachable_reason_escapes_html_characters(self, tmp_path, monkeypatch):
        import sys, types

        monkeypatch.setattr(hourly_report, 'DB_PATH', _empty_research_db(tmp_path))
        monkeypatch.setattr(hourly_report, 'FIX_STATE_PATH', tmp_path / 'missing.json')
        monkeypatch.setenv('CTRADER_NO_REFRESH', '1')
        monkeypatch.setattr(
            hourly_report, '_pod_guard_state',
            lambda: (None, "RuntimeError('<bad & err>')"),
        )

        guard = types.ModuleType('prop_guard')
        guard.VENUE = 'ctrader'
        guard.report_section = lambda m=None, compact=False: 'UNEXPECTED_REPORT'
        monkeypatch.setitem(sys.modules, 'prop_guard', guard)

        out = hourly_report.build_report()
        assert '&lt;bad &amp; err&gt;' in out
        assert '<bad' not in out


class TestResearchStallRespectsTheWindow:
    """STALL_MIN fired on every hour outside RESEARCH_WINDOW (00:00-04:00), i.e.
    20 of 24 hours, re-sending the same warning. A closed gate is idle, not stuck.
    """

    def _cur(self, age_h):
        from datetime import datetime, timedelta, timezone
        ts = (datetime.now(timezone.utc) - timedelta(hours=age_h)).isoformat()
        conn = sqlite3.connect(':memory:')
        conn.row_factory = sqlite3.Row
        conn.executescript('''
            CREATE TABLE validation_results(strategy_id TEXT, is_gt_score REAL,
              walk_forward_gt_score REAL, final_status TEXT, tested_at TEXT);
        ''')
        conn.execute('INSERT INTO validation_results VALUES (?,?,?,?,?)',
                     ('eurusd_auto_x', 0.3, 0.2, 'FAIL: IS', ts))
        return conn.cursor()

    def test_closed_window_is_idle(self, monkeypatch):
        monkeypatch.setattr(hourly_report, '_research_window_state',
                            lambda: (False, '23:26 vs 00:00-04:00'))
        out = hourly_report.build_research_section(self._cur(20))
        assert 'STALLED' not in out and 'Idle' in out

    def test_open_window_still_warns(self, monkeypatch):
        monkeypatch.setattr(hourly_report, '_research_window_state', lambda: (True, 'forced'))
        out = hourly_report.build_research_section(self._cur(20))
        assert 'STALLED' in out
