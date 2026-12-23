"""Tests for passed_dashboard --state override and non-destructive ds81 sync."""
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import passed_dashboard as pdash  # noqa: E402


def _seed_min_db(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE strategies (
            id TEXT PRIMARY KEY,
            instrument TEXT,
            timeframe TEXT,
            status TEXT,
            archetype TEXT,
            created_at TEXT,
            academic_anomaly TEXT,
            slot_label TEXT,
            refine_depth INTEGER
        );
        CREATE TABLE validation_results (
            strategy_id TEXT PRIMARY KEY,
            is_gt_score REAL,
            walk_forward_gt_score REAL,
            holdout_gt_score REAL,
            final_status TEXT,
            torture_flags TEXT,
            tested_at TEXT
        );
        CREATE TABLE evaluations (
            strategy_id TEXT,
            run_at TEXT,
            r12 REAL,
            sharpe REAL,
            maxdd REAL,
            inmkt REAL,
            tot_return REAL,
            decay_status TEXT,
            entries_in_window INTEGER,
            near_miss INTEGER
        );
        CREATE TABLE live_status (
            strategy_id TEXT PRIMARY KEY,
            start_date TEXT,
            current_signal INTEGER,
            current_position REAL,
            current_gt_score REAL
        );
        INSERT INTO strategies (id, instrument, timeframe, status, archetype, created_at)
        VALUES ('live_on_ds81', 'EUR_USD', 'D', 'passed', 'macro', '2026-12-20'),
               ('candidate_only', 'USD_JPY', 'D', 'passed', 'macro', '2026-12-20');
        """
    )
    con.commit()
    return con


def test_state_flag_overrides_live_weights_and_deploy_classification(tmp_path, monkeypatch):
    db_path = tmp_path / "research.db"
    _seed_min_db(db_path).close()

    synced_state = tmp_path / "book_state.json"
    synced_state.write_text(json.dumps({
        "weighting": "equal",
        "weights": {"live_on_ds81": 0.025},
    }))
    out_html = tmp_path / "passed_sleeves.html"

    monkeypatch.setattr(pdash, "DB", db_path)
    monkeypatch.setattr(pdash, "OUT", out_html)
    monkeypatch.setattr(pdash, "STATE", tmp_path / "missing_default.json")
    monkeypatch.setattr(
        sys, "argv",
        ["passed_dashboard.py", "--no-backtest", "--check", "--state", str(synced_state)],
    )

    pdash.main()

    assert pdash.STATE == synced_state
    assert pdash.live_weights() == {"live_on_ds81": 0.025}
    html = out_html.read_text()
    assert '"id": "live_on_ds81"' in html
    assert '"runtime": true' in html


def test_sync_script_writes_state_to_gitignored_reports_path():
    script = (ROOT / "scripts" / "sync_passed_dashboard.sh").read_text()
    assert "STATE=reports/book_state.json" in script
    assert '--state "$STATE"' in script
    assert "portfolio_state.json portfolio_state.json" not in script
