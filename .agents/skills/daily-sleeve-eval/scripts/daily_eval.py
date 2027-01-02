#!/usr/bin/env python3
"""Read-only daily evaluation of yesterday's passed sleeves against the live prop book.

Combines:
  1. Live prop book snapshot + sizing/carry knobs from ds81 (/srv/ctrader/data & /srv/ctrader/env)
     (falls back to reports/book_snapshot.db & reports/book_state.json if ds81 is unreachable).
  2. Yesterday's (UTC) passed / passed_but_fragile candidates from local research pipeline.db.
  3. Full 6-check evaluation lens (evaluate_strategy.py): tradeability on cTrader, WF/HO/torture,
     look-ahead flip rate, data freshness, exit/hold-cap & entry-operator checks, full-history
     reconstruction, long/short split, top-2-year concentration, RECENT30 decay.
  4. Correlation vs live ds81 book: same-instrument incumbents head-to-head AND whole-book top-5
     ranked by both-in-market correlation and same-direction %.
  5. Real-sized cTrader book simulation (risk_model_sim.py) + two-step underwater prop Monte Carlo
     (prop_guarded_mc.py --total-mode underwater --bootstrap stationary --intraday cotimed) on
     BOTH the multi-regime (2020-08-01) and OOS (2024-01-01) windows for every surviving
     ADD / SWAP / COMBO arm.

Strictly READ-ONLY: never modifies pipeline.db, portfolio_state.json, or ds81.
"""
import argparse
import concurrent.futures
import json
import math
import os
import pickle
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import warnings
from datetime import datetime, timedelta, timezone
from pathlib import Path

warnings.filterwarnings("ignore")


def _resolve_repo_root(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit).resolve()
    cwd = Path.cwd().resolve()
    if (cwd / "pipeline.db").exists():
        return cwd
    script_repo = Path(__file__).resolve().parents[4]
    if (script_repo / "pipeline.db").exists():
        return script_repo
    # Check git worktree main checkout (first entry in `git worktree list --porcelain`)
    try:
        out = subprocess.check_output(
            ["git", "worktree", "list", "--porcelain"],
            cwd=str(cwd), text=True, stderr=subprocess.DEVNULL,
        )
        for line in out.splitlines():
            if line.startswith("worktree "):
                wt = Path(line.split(" ", 1)[1].strip())
                if (wt / "pipeline.db").exists():
                    return wt
    except Exception:
        pass
    return cwd


def _sync_ds81(repo_root: Path, tmpdir: Path, ds81_host: str, use_local_snapshot: bool):
    """Fetch read-only live prop DB, state, and env knobs from ds81 (with local fallback)."""
    book_db = tmpdir / "book.db"
    book_state = tmpdir / "book_state.json"
    env_knobs: dict[str, str] = {}
    source = f"ds81 ({ds81_host})"

    fetched = False
    if not use_local_snapshot:
        try:
            subprocess.run(
                ["scp", "-q", "-o", "ClearAllForwardings=yes", "-o", "BatchMode=yes",
                 "-o", "ConnectTimeout=8",
                 f"{ds81_host}:/srv/ctrader/data/pipeline.db", str(book_db)],
                check=True, capture_output=True, text=True, timeout=30,
            )
            subprocess.run(
                ["scp", "-q", "-o", "ClearAllForwardings=yes", "-o", "BatchMode=yes",
                 "-o", "ConnectTimeout=8",
                 f"{ds81_host}:/srv/ctrader/data/portfolio_state.json", str(book_state)],
                check=True, capture_output=True, text=True, timeout=30,
            )
            env_proc = subprocess.run(
                ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", ds81_host,
                 'grep -E "^(BASE_RISK|BOOK_SCALE|FIX_MAXRISK|CLUSTER_CAP|CLUSTER_CAPS|'
                 'EQUITY_CLUSTER_CAP|FRAGILE_HAIRCUT|ROLL_FLAT|'
                 'WEEKEND_FLAT|PROP_HALT_FRACTION)" /srv/ctrader/env'],
                check=True, capture_output=True, text=True, timeout=15,
            )
            for line in env_proc.stdout.splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                env_knobs[k.strip()] = v.strip().strip('"').strip("'")
            fetched = True
        except Exception as exc:
            print(f"[WARN] ds81 sync failed ({exc}); falling back to local reports/ snapshot",
                  file=sys.stderr)

    if not fetched:
        snap_db = repo_root / "reports" / "book_snapshot.db"
        snap_state = repo_root / "reports" / "book_state.json"
        if not snap_db.exists() or not snap_state.exists():
            raise SystemExit(
                f"ERROR: ds81 unreachable and local fallback missing ({snap_db}, {snap_state})"
            )
        shutil.copy2(snap_db, book_db)
        shutil.copy2(snap_state, book_state)
        mtime = datetime.fromtimestamp(snap_db.stat().st_mtime, tz=timezone.utc).strftime(
            "%Y-%m-%d %H:%M UTC"
        )
        source = f"FALLBACK local reports/book_snapshot.db (mtime {mtime})"

    return book_db, book_state, env_knobs, source


def _parse_live_config(env_knobs: dict[str, str], live_state_raw: dict | None = None):
    base_risk = float(env_knobs.get("BASE_RISK") or os.getenv("BASE_RISK") or "0.005")
    book_scale = float(env_knobs.get("BOOK_SCALE") or os.getenv("BOOK_SCALE") or "1.0")
    eff_risk = base_risk * book_scale
    max_risk = float(env_knobs.get("FIX_MAXRISK") or os.getenv("FIX_MAXRISK") or "0.02")
    cluster_cap = float(env_knobs.get("CLUSTER_CAP") or os.getenv("CLUSTER_CAP") or "99.0")
    halt_frac = float(env_knobs.get("PROP_HALT_FRACTION") or os.getenv("PROP_HALT_FRACTION") or "0.80")

    # Per-cluster caps: prefer ds81 /srv/ctrader/env, fall back to baked portfolio_state.json
    cluster_caps: dict[str, float] = {}
    if live_state_raw:
        for k, v in (live_state_raw.get("cluster_caps") or {}).items():
            cluster_caps[str(k).strip().lower()] = float(v)
        if live_state_raw.get("equity_cluster_cap") is not None:
            cluster_caps["equity"] = float(live_state_raw["equity_cluster_cap"])
    raw_caps = (env_knobs.get("CLUSTER_CAPS") or os.getenv("CLUSTER_CAPS") or "").strip()
    if raw_caps and raw_caps.lower() not in ("off", "none", "0", "false"):
        for item in raw_caps.split(","):
            if ":" in item:
                c, v = item.split(":", 1)
                cluster_caps[c.strip().lower()] = float(v.strip())
    eq_raw = (env_knobs.get("EQUITY_CLUSTER_CAP") or os.getenv("EQUITY_CLUSTER_CAP") or "").strip()
    if eq_raw and eq_raw.lower() not in ("off", "none", "false"):
        cluster_caps["equity"] = float(eq_raw)

    roll_on = str(env_knobs.get("ROLL_FLAT", "1")).lower() not in ("0", "false", "off")
    roll_inst = (
        env_knobs.get("ROLL_FLAT_INSTRUMENTS")
        or "NAS100_USD,DE30_EUR,XAU_USD,XAG_USD,SPX500_USD,WTICO_USD"
    )
    roll_flat = roll_inst if roll_on else "off"

    wk_on = str(env_knobs.get("WEEKEND_FLAT", "1")).lower() not in ("0", "false", "off")
    wk_inst = (
        env_knobs.get("WEEKEND_FLAT_INSTRUMENTS")
        or "NAS100_USD,DE30_EUR,XAU_USD,XAG_USD,AU200_AUD,SPX500_USD,WTICO_USD"
    )
    weekend_flat = wk_inst if wk_on else "off"
    monday_reentry = str(env_knobs.get("WEEKEND_FLAT_REENTRY", "1")).lower() not in (
        "0", "false", "off"
    )

    weighting = (
        env_knobs.get("WEIGHTING")
        or (live_state_raw.get("weighting") if live_state_raw else None)
        or os.getenv("WEIGHTING")
        or "equal"
    ).strip().lower()
    erc_min_ws = float(
        env_knobs.get("ERC_MIN_WS")
        or (live_state_raw.get("erc_min_ws") if live_state_raw and live_state_raw.get("erc_min_ws") is not None else None)
        or os.getenv("ERC_MIN_WS")
        or "0.35"
    )
    erc_max_ws = float(
        env_knobs.get("ERC_MAX_WS")
        or (live_state_raw.get("erc_max_ws") if live_state_raw and live_state_raw.get("erc_max_ws") is not None else None)
        or os.getenv("ERC_MAX_WS")
        or "1.50"
    )
    erc_shrinkage = float(
        env_knobs.get("ERC_SHRINKAGE")
        or (live_state_raw.get("erc_shrinkage") if live_state_raw and live_state_raw.get("erc_shrinkage") is not None else None)
        or os.getenv("ERC_SHRINKAGE")
        or "0.15"
    )

    return {
        "base_risk": base_risk,
        "book_scale": book_scale,
        "eff_risk": eff_risk,
        "max_risk": max_risk,
        "cluster_cap": cluster_cap,
        "cluster_caps": cluster_caps,
        "weighting": weighting,
        "erc_min_ws": erc_min_ws,
        "erc_max_ws": erc_max_ws,
        "erc_shrinkage": erc_shrinkage,
        "halt_fraction": halt_frac,
        "roll_flat": roll_flat,
        "weekend_flat": weekend_flat,
        "monday_reentry": monday_reentry,
    }


def _find_candidates(research_db: Path, target_date: str | None, since_hours: int | None,
                     explicit_sids: list[str] | None):
    conn = sqlite3.connect(str(research_db), timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        if explicit_sids:
            placeholders = ",".join("?" * len(explicit_sids))
            rows = conn.execute(
                f"""
                SELECT s.id, s.instrument, s.timeframe, s.status, s.archetype, s.instrument2,
                       s.created_at, v.tested_at, v.is_gt_score, v.walk_forward_gt_score,
                       v.holdout_gt_score, v.final_status, v.torture_flags
                FROM strategies s
                LEFT JOIN validation_results v ON v.strategy_id = s.id
                WHERE s.id IN ({placeholders})
                ORDER BY COALESCE(v.tested_at, s.created_at) DESC
                """,
                explicit_sids,
            ).fetchall()
            window_desc = f"explicit sids ({len(explicit_sids)})"
        elif since_hours is not None:
            cutoff = (datetime.now(timezone.utc) - timedelta(hours=since_hours)).isoformat()
            rows = conn.execute(
                """
                SELECT s.id, s.instrument, s.timeframe, s.status, s.archetype, s.instrument2,
                       s.created_at, v.tested_at, v.is_gt_score, v.walk_forward_gt_score,
                       v.holdout_gt_score, v.final_status, v.torture_flags
                FROM strategies s
                LEFT JOIN validation_results v ON v.strategy_id = s.id
                WHERE s.status IN ('passed', 'passed_but_fragile')
                  AND COALESCE(v.tested_at, s.created_at) >= ?
                ORDER BY COALESCE(v.tested_at, s.created_at) DESC
                """,
                (cutoff,),
            ).fetchall()
            window_desc = f"last {since_hours}h (since {cutoff[:19]}Z)"
        else:
            rows = conn.execute(
                """
                SELECT s.id, s.instrument, s.timeframe, s.status, s.archetype, s.instrument2,
                       s.created_at, v.tested_at, v.is_gt_score, v.walk_forward_gt_score,
                       v.holdout_gt_score, v.final_status, v.torture_flags
                FROM strategies s
                LEFT JOIN validation_results v ON v.strategy_id = s.id
                WHERE s.status IN ('passed', 'passed_but_fragile')
                  AND date(COALESCE(v.tested_at, s.created_at)) = ?
                ORDER BY COALESCE(v.tested_at, s.created_at) DESC
                """,
                (target_date,),
            ).fetchall()
            window_desc = f"UTC date {target_date}"
        return [dict(r) for r in rows], window_desc
    finally:
        conn.close()


def _build_merged_db(book_db: Path, research_db: Path, candidate_ids: list[str], out_db: Path):
    """Copy live book_db (paper_trading) and insert candidate rows from research_db."""
    shutil.copy2(book_db, out_db)
    dst = sqlite3.connect(str(out_db), timeout=30)
    src = sqlite3.connect(str(research_db), timeout=30)
    dst.row_factory = sqlite3.Row
    src.row_factory = sqlite3.Row
    try:
        for table, key_col in (("strategies", "id"), ("validation_results", "strategy_id")):
            dst_cols = [r[1] for r in dst.execute(f"PRAGMA table_info({table})").fetchall()]
            src_cols = [r[1] for r in src.execute(f"PRAGMA table_info({table})").fetchall()]
            common = [c for c in dst_cols if c in src_cols]
            col_list = ",".join(common)
            ph = ",".join("?" * len(common))
            for sid in candidate_ids:
                row = src.execute(
                    f"SELECT {col_list} FROM {table} WHERE {key_col} = ?", (sid,)
                ).fetchone()
                if row is not None:
                    dst.execute(
                        f"INSERT OR REPLACE INTO {table} ({col_list}) VALUES ({ph})",
                        tuple(row[c] for c in common),
                    )
        dst.commit()
    finally:
        src.close()
        dst.close()


def _check_tradeability(repo_root: Path, instrument: str):
    sym_file = repo_root / "ctrader_symbols.json"
    if not sym_file.exists():
        return "unknown", "ctrader_symbols.json missing"
    data = json.loads(sym_file.read_text())
    if instrument in (data.get("instruments") or {}):
        info = data["instruments"][instrument]
        return "routable", f"cTrader {info.get('ctrader_name')} (id={info.get('symbol_id')})"
    if instrument in (data.get("unmapped_but_available") or {}):
        info = data["unmapped_but_available"][instrument]
        return "unmapped", f"available as {info.get('ctrader_name')} but unmapped in fix_runner"
    if instrument in (data.get("unroutable") or []):
        return "unroutable", "listed in ctrader_symbols.json unroutable"
    return "absent", "not present in ctrader_symbols.json"


def _safe_float(v, nd=4):
    if v is None:
        return None
    try:
        fv = float(v)
    except (TypeError, ValueError):
        return None
    return None if not math.isfinite(fv) else round(fv, nd)


def _pair_corr_aligned(E, st_a, sig_a, net_a, st_b, sig_b, net_b, min_both, pd, np):
    """Compute pair_correlation, resampling to weekly (W-FRI) when timeframes differ.

    Prevents a daily vs weekly sleeve pair from colliding on only 1-2 overlapping
    timestamps and reporting a spurious full=+1.00 / n_both=0 artifact.
    """
    tf_a = (st_a.get("tf") or "D").upper()
    tf_b = (st_b.get("tf") or "D").upper()
    if tf_a == tf_b:
        pc = E.pair_correlation(sig_a, net_a, sig_b, net_b, min_both=min_both)
        pc["aligned_tf"] = tf_a
        return pc
    # Cross-timeframe (e.g. D vs W): compound both to W-FRI
    net_a_w = (1.0 + net_a).resample("W-FRI").prod() - 1.0
    net_b_w = (1.0 + net_b).resample("W-FRI").prod() - 1.0
    sig_a_w = np.sign(sig_a.resample("W-FRI").mean().fillna(0.0)).astype(int)
    sig_b_w = np.sign(sig_b.resample("W-FRI").mean().fillna(0.0)).astype(int)
    pc = E.pair_correlation(sig_a_w, net_a_w, sig_b_w, net_b_w, min_both=min(min_both, 10))
    pc["aligned_tf"] = f"{tf_a}/{tf_b}->W"
    return pc


def _short_id(sid: str) -> str:
    parts = sid.split("_auto_")
    if len(parts) == 2:
        tail = parts[1].split("_")[-1]
        return f"{parts[0]}_{tail}"
    return sid[:18]


def _classify_beta_risk(inst: str) -> bool:
    """Equity indices & crypto carry structural upward drift — check directionality strictly."""
    return inst in {
        "BTC_USD", "ETH_USD", "LTC_USD",
        "SPX500_USD", "NAS100_USD", "DE30_EUR", "AU200_AUD",
        "HK33_HKD", "UK100_GBP", "CN50_USD", "JP225_USD",
    }


def _sleeve_1r_daily(slv, pd, np):
    """Build causal ATR-1R daily return series from an already-constructed Sleeve."""
    f = slv.frame
    ret = slv.signal.shift(1).fillna(0).astype(float) * f["close"].pct_change().fillna(0.0)
    stop_pct = (slv.stop_mult * slv.atr / f["close"].replace(0, np.nan)).shift(1)
    r_vals = ret.to_numpy(dtype=float)
    sp_vals = stop_pct.to_numpy(dtype=float)
    r_unit = np.where((sp_vals > 1e-6) & np.isfinite(sp_vals), r_vals / sp_vals, 0.0)
    r_unit = np.clip(r_unit, -1.5, 5.0)
    dates = pd.to_datetime(f["date"], utc=True).dt.normalize().dt.tz_localize(None)
    s = pd.Series(r_unit, index=dates).groupby(level=0).sum()
    s.name = slv.sid
    return s


def _arm_weights(
    sids: list[str],
    cluster_cap: float,
    portfolio_mod,
    cluster_caps: dict[str, float] | None = None,
    instruments: dict[str, str] | None = None,
    weighting: str = "equal",
    risk_returns_by_sid: dict | None = None,
    erc_min_ws: float = 0.35,
    erc_max_ws: float = 1.50,
    erc_shrinkage: float = 0.15,
):
    """Compute arm weights honoring live WEIGHTING ('equal'/'erc'), CLUSTER_CAP, and per-cluster overrides."""
    n = len(sids)
    if n == 0:
        return {}, 0.0
    if weighting == "erc" and risk_returns_by_sid and hasattr(portfolio_mod, "compute_erc_weights"):
        sub = {sid: risk_returns_by_sid[sid] for sid in sids if sid in risk_returns_by_sid}
        elig = [sid for sid, ser in sub.items() if int((ser != 0.0).sum()) >= 5]
        raw = portfolio_mod.compute_erc_weights(
            sub, active_sids=elig, min_ws=erc_min_ws, max_ws=erc_max_ws, shrinkage=erc_shrinkage
        )
        for sid in sids:
            raw.setdefault(sid, 0.0)
    else:
        raw = {sid: 1.0 / n for sid in sids}
    caps = cluster_caps or {}
    if cluster_cap >= 50.0 and not caps:
        return raw, sum(raw.values())
    orig_cap = getattr(portfolio_mod, "CLUSTER_CAP", 3.0)
    try:
        portfolio_mod.CLUSTER_CAP = cluster_cap
        capped = portfolio_mod._apply_cluster_caps(
            raw, instruments=instruments, cluster_caps=caps
        )
        return capped, sum(capped.values())
    finally:
        portfolio_mod.CLUSTER_CAP = orig_cap


def _build_sim_sleeve(sid: str, row: dict, fetch_start: str, fetch_end: str,
                      weight: float, n_sleeves: int, peers: set[str], state_decay: float,
                      S, portfolio_mod, get_candles_date_range,
                      inject_supplementary_data, create_strategy_function, pd, np):
    inst = row.get("instrument") or portfolio_mod._infer_instrument(sid)
    tf = row.get("timeframe") or "D"
    data = get_candles_date_range(inst, fetch_start, fetch_end, granularity=tf).reset_index(drop=True)
    data = S._drop_stale_flat_bars(data)
    data["date"] = pd.to_datetime(data["date"])
    archetype = portfolio_mod._infer_archetype(
        row["code"], row.get("archetype") or "standard", instrument2=row.get("instrument2")
    )
    if archetype != "standard":
        data = inject_supplementary_data(
            data, archetype, inst, row.get("instrument2"), fetch_start, fetch_end, tf
        )
    data = S._add_quote_to_usd(data, inst, fetch_start, fetch_end, tf)
    params = json.loads(row.get("best_params") or "{}")
    raw_sig = create_strategy_function(row["code"])(data, params)
    if isinstance(raw_sig, tuple):
        raw_sig = raw_sig[0]
    sig = pd.Series(np.asarray(raw_sig), index=data.index).fillna(0).astype(int)
    if len(sig) != len(data):
        raise ValueError(f"{sid}: signal length mismatch ({len(sig)} != {len(data)})")
    return S.Sleeve(
        sid=sid,
        instrument=inst,
        frame=data,
        signal=sig,
        atr=S.atr(data, params.get("atr_window", 14)),
        weight_scale=min(float(weight) * n_sleeves, 3.0),
        peers=set(peers),
        stop_mult=float(params.get("stop_mult", 2.0)),
        quote_to_usd=data["quote_to_usd"],
        state_decay=float(state_decay),
    )


def _run_sim_worker(job: dict):
    """Subprocess worker for a single (window, arm) risk_model_sim.run call."""
    import importlib.util
    repo_root = job["repo_root"]
    code_root = job["code_root"]
    # Keep repo_root first so caches/data/env resolve from repo_root; load
    # risk_model_sim directly from code_root to get the O(T*S) indexed loop.
    for p in (str(Path(repo_root) / "scripts"), repo_root):
        if p not in sys.path:
            sys.path.insert(0, p)
    import pandas as pd
    import oanda_book_simulator as S
    rms_path = Path(code_root) / "scripts" / "risk_model_sim.py"
    spec = importlib.util.spec_from_file_location("risk_model_sim_opt", str(rms_path))
    R = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(R)

    os.environ["ROLL_FLAT"] = "0" if job["roll_flat"] == "off" else "1"
    if job["roll_flat"] != "off":
        os.environ["ROLL_FLAT_INSTRUMENTS"] = job["roll_flat"]
    os.environ["WEEKEND_FLAT"] = "0" if job["weekend_flat"] == "off" else "1"
    if job["weekend_flat"] != "off":
        os.environ["WEEKEND_FLAT_INSTRUMENTS"] = job["weekend_flat"]

    sleeves = pickle.loads(job["blob"])
    # Trim frames to [win_start - warmup_days, sim_end] so shorter windows match
    # oanda_book_simulator's exact warmup and avoid extra O(T^2) bars.
    cut_start = pd.Timestamp(job["win_start"]) - pd.Timedelta(days=int(job["warmup_days"]))
    for s in sleeves:
        mask = s.frame["date"] >= cut_start
        if not mask.all():
            idx = s.frame.index[mask]
            s.frame = s.frame.loc[idx].reset_index(drop=True)
            s.signal = s.signal.loc[idx].reset_index(drop=True)
            s.atr = s.atr.loc[idx].reset_index(drop=True)
            if s.quote_to_usd is not None:
                s.quote_to_usd = s.quote_to_usd.loc[idx].reset_index(drop=True)

    cfg = R.config_from(
        job["eff_risk"], job["max_risk"], job["halt_fraction"], components=()
    )
    res_df, summary = R.run(
        cfg, pickle.dumps(sleeves), start=job["win_start"], end=job["sim_end"],
        initial_equity=100000.0, venue="ctrader", skip_min_lot=True,
        guard=True, charge_swap=True, charge_spread=True,
        weekend_flat=job["weekend_flat"],
        roll_flat=job["roll_flat"],
        monday_reentry=job["monday_reentry"],
        respect_state_decay=True,
        halt_resume="wait",
        swap_pct_override=S.historical_swap_pct_override(),
    )
    res_df.to_csv(job["csv_path"])
    return job["win_start"], job["arm_name"], summary


def _run_mc_on_csvs(repo_root: Path, curve_map: dict[str, Path], paths: int, halt: float):
    """Invoke scripts/prop_guarded_mc.py (underwater, stationary, cotimed, leaky + none)."""
    cmd = [
        sys.executable, str(repo_root / "scripts" / "prop_guarded_mc.py"),
        "--total-mode", "underwater",
        "--bootstrap", "stationary",
        "--intraday", "cotimed",
        "--mode", "leaky",
        "--halt", str(halt),
        "--paths", str(paths),
        "--risk-stats",
    ]
    for label, csv_path in curve_map.items():
        cmd += ["--curve", f"{label}={csv_path}"]
    proc = subprocess.run(cmd, cwd=str(repo_root), capture_output=True, text=True, timeout=600)
    if proc.returncode != 0:
        raise RuntimeError(f"prop_guarded_mc failed:\n{proc.stderr}\n{proc.stdout}")
    return proc.stdout


def main():
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--repo-root", default=None, help="Path to repo checkout owning pipeline.db")
    ap.add_argument("--date", default=None,
                    help="Target UTC date YYYY-MM-DD (default: yesterday UTC)")
    ap.add_argument("--since-hours", type=int, default=None,
                    help="Alternative to --date: candidates tested within last N hours")
    ap.add_argument("--sids", default=None,
                    help="Comma-separated strategy IDs to evaluate explicitly")
    ap.add_argument("--ds81", default="ds81", help="SSH host for live prop book")
    ap.add_argument("--local-snapshot", action="store_true",
                    help="Skip SSH and use reports/book_snapshot.db + book_state.json")
    ap.add_argument("--windows", default="2020-08-01,2024-01-01",
                    help="Comma-separated sim start dates for book MC")
    ap.add_argument("--paths", type=int, default=20000, help="MC paths (default 20000)")
    ap.add_argument("--skip-mc", action="store_true",
                    help="Run evaluate + correlation only, skip book sim & MC")
    ap.add_argument("--force-mc", action="store_true",
                    help="Run MC even for candidates flagged REJECT pre-MC (if routable)")
    ap.add_argument("--out-json", default=None, help="Write structured JSON report to path")
    args = ap.parse_args()

    repo_root = _resolve_repo_root(args.repo_root)
    code_root = Path(__file__).resolve().parents[4]
    if not (code_root / "scripts" / "risk_model_sim.py").exists():
        code_root = repo_root
    research_db = repo_root / "pipeline.db"
    if not research_db.exists():
        raise SystemExit(f"ERROR: research DB not found at {research_db}")

    target_date = args.date or (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
    explicit_sids = [s.strip() for s in args.sids.split(",") if s.strip()] if args.sids else None

    # Keep repo_root on sys.path so data caches (OANDA candles, FRED calendar, macro, .env)
    # resolve from repo_root rather than a clean worktree.
    for p in (str(repo_root / "scripts"), str(repo_root)):
        if p not in sys.path:
            sys.path.insert(0, p)
    try:
        import env_loader  # noqa: F401
    except Exception:
        pass

    tmpdir = Path(tempfile.mkdtemp(prefix=f"daily_sleeve_eval_{target_date}_"))
    try:
        book_db, book_state_path, env_knobs, book_source = _sync_ds81(
            repo_root, tmpdir, args.ds81, args.local_snapshot
        )
        live_state_raw = json.loads(book_state_path.read_text())
        live_cfg = _parse_live_config(env_knobs, live_state_raw=live_state_raw)

        # Propagate live ds81 carry scopes into os.environ so evaluate_strategy & oanda_book_simulator align
        os.environ["ROLL_FLAT"] = "0" if live_cfg["roll_flat"] == "off" else "1"
        if live_cfg["roll_flat"] != "off":
            os.environ["ROLL_FLAT_INSTRUMENTS"] = live_cfg["roll_flat"]
        os.environ["WEEKEND_FLAT"] = "0" if live_cfg["weekend_flat"] == "off" else "1"
        if live_cfg["weekend_flat"] != "off":
            os.environ["WEEKEND_FLAT_INSTRUMENTS"] = live_cfg["weekend_flat"]

        live_weights = live_state_raw.get("weights", {})
        live_sids = sorted(live_weights.keys())
        deployed_risk = sum(float(v) for v in live_weights.values())

        caps_note = (
            f" ({', '.join(f'{k}={v:g}' for k, v in sorted(live_cfg['cluster_caps'].items()))})"
            if live_cfg["cluster_caps"] else ""
        )
        print("=" * 80)
        print(f"DAILY SLEEVE EVALUATION — {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}")
        print(f"Repo root   : {repo_root}")
        print(f"Live book   : {len(live_sids)} sleeves | deployed_risk={deployed_risk:.4f} | source={book_source}")
        print(f"Live knobs  : BASE_RISK={live_cfg['base_risk']} x BOOK_SCALE={live_cfg['book_scale']} "
              f"= EFF_RISK {live_cfg['eff_risk']:.6f} | WEIGHTING={live_cfg['weighting']} | FIX_MAXRISK={live_cfg['max_risk']} "
              f"| CLUSTER_CAP={live_cfg['cluster_cap']}{caps_note} | HALT={live_cfg['halt_fraction']}")
        print(f"Carry policy: roll_flat={live_cfg['roll_flat']} | weekend_flat={live_cfg['weekend_flat']} "
              f"| monday_reentry={live_cfg['monday_reentry']}")

        candidates, window_desc = _find_candidates(
            research_db, target_date, args.since_hours, explicit_sids
        )
        print(f"Candidates  : {len(candidates)} passed sleeve(s) for {window_desc}")
        print("=" * 80)

        report = {
            "generated_at_utc": datetime.now(timezone.utc).isoformat(),
            "repo_root": str(repo_root),
            "window": window_desc,
            "live_book": {
                "source": book_source,
                "n_sleeves": len(live_sids),
                "deployed_risk": round(deployed_risk, 6),
                "config": live_cfg,
            },
            "candidates": [],
            "mc_runs": {},
        }

        if not candidates:
            print("\nNo new passed sleeves to evaluate. Done.")
            if args.out_json:
                Path(args.out_json).write_text(json.dumps(report, indent=2, default=str))
            return 0

        # Build merged read-only DB containing live paper_trading + yesterday's candidates
        cand_ids = [c["id"] for c in candidates]
        merged_db = tmpdir / "merged.db"
        _build_merged_db(book_db, research_db, cand_ids, merged_db)

        # Now import repo analysis modules
        import numpy as np
        import pandas as pd
        import evaluate_strategy as E
        import oanda_book_simulator as S
        import portfolio as P
        import risk_model_sim as R
        from data_fetcher import get_candles_date_range
        from supplementary_data import inject_supplementary_data, stale_feed
        from validator import (
            LOOKAHEAD_MAX_FLIP_RATE,
            create_strategy_function,
            get_dev_window,
            truncation_lookahead_flip_rate,
        )

        # Redirect evaluate_strategy to the read-only merged DB
        E.DB = merged_db
        conn = E._conn()

        # Pre-load all live paper_trading sleeves ONCE for fast correlation & incumbent head-to-head
        print(f"\n[1/3] Pre-loading {len(live_sids)} live book sleeves for correlation checks...")
        live_cache = {}
        for lsid in live_sids:
            try:
                lst = E.load(lsid, conn)
                if not lst:
                    continue
                ldf = E.build_data(lst)
                lsig = E.signal(lst, ldf)
                lnet = E.net_returns(lst, ldf, lsig)
                lm = E.metrics(lsig, lnet)
                ldec = E.recent_entry_decay(lsig, lnet, lst["wf"])
                live_cache[lsid] = {
                    "st": lst, "df": ldf, "sig": lsig, "net": lnet, "m": lm, "decay": ldec,
                }
            except Exception as exc:
                print(f"  [WARN] failed to reconstruct live sleeve {lsid}: {exc}", file=sys.stderr)
        print(f"  reconstructed {len(live_cache)}/{len(live_sids)} live sleeves.")

        # Evaluate each candidate
        print(f"\n[2/3] Evaluating {len(candidates)} candidate(s) + live-book correlation...")
        mc_arms: dict[str, dict] = {}
        cand_rows_for_sim: dict[str, dict] = {}

        for idx, crow in enumerate(candidates, 1):
            sid = crow["id"]
            if sid in live_weights:
                print(f"\n--- [{idx}/{len(candidates)}] {sid} ({crow.get('instrument')}, status={crow.get('status')}) ---")
                print("  SKIP       : ALREADY LIVE on ds81 prop book — no ADD/SWAP needed.")
                report["candidates"].append({
                    "id": sid, "instrument": crow.get("instrument"), "status": crow.get("status"),
                    "already_live": True, "pre_mc_verdict": "ALREADY_LIVE",
                })
                continue
            st = E.load(sid, conn)
            if not st:
                print(f"\n--- [{idx}/{len(candidates)}] {sid}: NOT FOUND in merged DB ---")
                continue

            inst = st["inst"]
            trade_status, trade_detail = _check_tradeability(repo_root, inst)
            torture = json.loads(crow.get("torture_flags") or "[]")

            print(f"\n--- [{idx}/{len(candidates)}] {sid} ({inst}, tf={st['tf']}, status={st['status']}) ---")
            print(f"  Tested UTC : {crow.get('tested_at') or crow.get('created_at')}")
            print(f"  Tradeable  : {trade_status.upper()} — {trade_detail}")
            print(f"  IS/WF/HO   : {_safe_float(st['is_s'], 2)} / {_safe_float(st['wf'], 2)} / "
                  f"{_safe_float(st['ho'], 2)} | torture={torture} | {st['final']}")

            try:
                stale_before = len(stale_feed())
                df = E.build_data(st)
                sig = E.signal(st, df)
                net = E.net_returns(st, df, sig)
                m = E.metrics(sig, net)
                decay = E.recent_entry_decay(sig, net, st["wf"])

                # Long / short split
                lsig_only = sig.where(sig > 0, 0)
                ssig_only = sig.where(sig < 0, 0)
                m_long = E.metrics(lsig_only, E.net_returns(st, df, lsig_only))
                m_short = E.metrics(ssig_only, E.net_returns(st, df, ssig_only))

                # Look-ahead truncation test
                ddf = E.build_data(st, *get_dev_window(inst))
                la_rate, la_n = truncation_lookahead_flip_rate(
                    create_strategy_function(st["code"]), ddf, st["params"]
                )
                la_verd = (
                    "UNTESTABLE" if la_rate is None
                    else ("FAIL" if la_rate > LOOKAHEAD_MAX_FLIP_RATE else "PASS")
                )

                # Freshness (scoped to feeds touched by THIS candidate), hold cap, entry conflict
                stale = list(dict.fromkeys(stale_feed()[stale_before:]))
                hc = E.hold_cap_check(sig, st["params"])
                ec = E.entry_conflict_check(st, df)
                entryop = (
                    "DEFECT" if ec["status"] == "ok" and ec["both"] > 0
                    else "OK" if ec["status"] == "ok"
                    else "LONGONLY" if ec["status"] == "long-only"
                    else "NA"
                )
            except Exception as exc:
                print(f"  [ERROR] reconstruction failed: {exc}")
                report["candidates"].append({
                    "id": sid, "instrument": inst, "status": st["status"],
                    "tradeability": trade_status, "error": str(exc),
                    "pre_mc_verdict": "REJECT", "reasons": [f"reconstruction error: {exc}"],
                })
                continue

            print(f"  LOOKAHEAD  : {la_verd} (flip={'n/a' if la_rate is None else f'{la_rate:.1%}'} of {la_n})"
                  f" | FRESHNESS={'FAIL: ' + '; '.join(stale) if stale else 'OK'} | ENTRYOP={entryop}")
            if hc:
                print(f"  HOLD-CAP   : {hc['param']}={hc['cap']}, max_run={hc['max_run']}, "
                      f"over={hc['over']}/{hc['runs']} -> {hc['verdict']}")
            print("  " + E._fmt("CAND", m))
            print("  " + E._fmt_decay(decay))
            print("  " + E._fmt("LONG", m_long))
            print("  " + E._fmt("SHORT", m_short))
            print("  per-year   :", {int(y): round(x * 100) for y, x in m["yr"].items()})

            # Correlation vs LIVE ds81 book — same-instrument incumbents AND whole book
            same_inst_inc = []
            whole_book = []
            for lsid, lc in live_cache.items():
                if lsid == sid:
                    continue
                is_same = (lc["st"]["inst"] == inst)
                pc_inc = _pair_corr_aligned(
                    E, st, sig, net, lc["st"], lc["sig"], lc["net"],
                    min_both=10 if is_same else 30, pd=pd, np=np,
                )
                entry = {
                    "sid": lsid,
                    "instrument": lc["st"]["inst"],
                    "timeframe": lc["st"]["tf"],
                    "aligned_tf": pc_inc.get("aligned_tf"),
                    "full": _safe_float(pc_inc["full"], 3),
                    "both_in_mkt": _safe_float(pc_inc["both_in_mkt"], 3),
                    "same_dir": _safe_float(pc_inc["same_dir"], 3),
                    "n_both": pc_inc["n_both"],
                    "inc_sharpe": _safe_float(lc["m"]["sharpe"], 2),
                    "inc_maxdd": _safe_float(lc["m"]["maxdd"], 3),
                    "inc_r12": _safe_float(lc["m"]["r12"], 3),
                    "inc_decay": lc["decay"]["status"],
                    "inc_recent_gt": _safe_float(lc["decay"].get("recent_gt"), 2),
                }
                if is_same:
                    same_inst_inc.append(entry)
                whole_book.append(entry)

            whole_book.sort(
                key=lambda x: -(abs(x["both_in_mkt"]) if x["both_in_mkt"] is not None else -1.0)
            )
            finite_full = [abs(x["full"]) for x in whole_book if x["full"] is not None]
            finite_both = [abs(x["both_in_mkt"]) for x in whole_book if x["both_in_mkt"] is not None]
            max_full = max(finite_full) if finite_full else None
            max_both = max(finite_both) if finite_both else None

            if same_inst_inc:
                print(f"  INCUMBENTS ({len(same_inst_inc)} live on {inst}):")
                for inc in same_inst_inc:
                    bstr = f"{inc['both_in_mkt']:+.2f}" if inc["both_in_mkt"] is not None else " n/a"
                    fstr = f"{inc['full']:+.2f}" if inc["full"] is not None else " n/a"
                    tf_note = f" [{inc['aligned_tf']}]" if "->" in (inc.get("aligned_tf") or "") else ""
                    print(f"    {inc['sid']:38s} tf={inc['timeframe']} SR={inc['inc_sharpe']} DD={inc['inc_maxdd']} "
                          f"decay={inc['inc_decay']} | full={fstr} both={bstr} "
                          f"same-dir={inc['same_dir']*100:.0f}% n={inc['n_both']}{tf_note}")
            else:
                print(f"  INCUMBENTS : none on {inst} (new instrument to live book)")

            print(f"  BOOK CORR  : max |full|={max_full if max_full is not None else 'n/a'}  "
                  f"max |both-in-mkt|={max_both if max_both is not None else 'n/a'}")
            for top in whole_book[:5]:
                bstr = f"{top['both_in_mkt']:+.2f}" if top["both_in_mkt"] is not None else " n/a"
                fstr = f"{top['full']:+.2f}" if top["full"] is not None else " n/a"
                print(f"    top: {top['sid']:38s} ({top['instrument']:10s}) "
                      f"full={fstr} both={bstr} same-dir={top['same_dir']*100:.0f}% "
                      f"n={top['n_both']} [{top['inc_decay']}]")

            # Pre-MC hard gates & flags
            hard_fails = []
            warnings_list = []

            if trade_status != "routable":
                hard_fails.append(f"not routable on cTrader ({trade_status}: {trade_detail})")
            if la_verd == "FAIL":
                hard_fails.append(f"LOOKAHEAD FAIL (flip={la_rate:.1%} > {LOOKAHEAD_MAX_FLIP_RATE:.0%})")
            if stale:
                hard_fails.append(f"stale supplementary feed ({'; '.join(stale)})")
            if entryop == "DEFECT":
                hard_fails.append(f"ENTRYOP DEFECT ({ec.get('both')} conflict bars)")
            if decay["status"] == "DECAYED":
                hard_fails.append(
                    f"RECENT30 DECAYED (ret={decay.get('recent_ret', 0)*100:+.1f}%, "
                    f"GT={decay.get('recent_gt', 0):.2f} < {decay.get('threshold', 0):.2f})"
                )
            if m["sharpe"] <= 0 or m["tot"] <= 0:
                hard_fails.append(f"non-positive reconstruction (SR={m['sharpe']:.2f}, tot={m['tot']*100:.0f}%)")
            if m["conc"] == m["conc"] and m["conc"] > 0.65:
                hard_fails.append(f"regime concentration >65% (top-2-yr={m['conc']*100:.0f}%)")
            elif m["conc"] == m["conc"] and m["conc"] > 0.55:
                warnings_list.append(f"elevated top-2-yr concentration ({m['conc']*100:.0f}%)")

            if _classify_beta_risk(inst) and m["longpct"] > 0.65 and m_short["sharpe"] <= 0:
                hard_fails.append(
                    f"net-long beta on {inst} (long={m['longpct']*100:.0f}%, short SR={m_short['sharpe']:.2f})"
                )
            elif m["longpct"] > 0.70 or m["longpct"] < 0.30:
                warnings_list.append(f"directional skew (long={m['longpct']*100:.0f}%)")

            if m_long["inmkt"] > 0.01 and m_short["inmkt"] > 0.01:
                if m_long["sharpe"] < 0 or m_short["sharpe"] < 0:
                    warnings_list.append(
                        f"one dead leg (L SR={m_long['sharpe']:.2f}, S SR={m_short['sharpe']:.2f})"
                    )
            if m["sharpe"] > 3.0:
                warnings_list.append(f"Sharpe {m['sharpe']:.2f} > 3.0 — run manual causal replay before deploy")
            if st["status"] == "passed_but_fragile" or torture:
                warnings_list.append(f"fragile ({st['status']}, torture={torture})")
            if hc and hc["over"] > 0 and hc["max_run"] > max(60, hc["cap"] * 4):
                warnings_list.append(
                    f"hold-cap extreme overshoot ({hc['param']}={hc['cap']}, max_run={hc['max_run']})"
                )

            # Determine candidate curation action & MC arms
            correlated_inc = [
                inc for inc in same_inst_inc
                if (inc["both_in_mkt"] is not None and abs(inc["both_in_mkt"]) >= 0.30)
                or (inc["n_both"] >= 10 and inc["same_dir"] >= 0.70)
            ]
            # Check dominance vs correlated same-instrument incumbents
            swap_target = None
            if correlated_inc:
                # Weakest correlated incumbent: DECAYED first, then lowest Sharpe
                correlated_inc.sort(
                    key=lambda x: (0 if x["inc_decay"] == "DECAYED" else 1, x["inc_sharpe"] or 0.0)
                )
                weakest = correlated_inc[0]
                if (weakest["inc_decay"] != "DECAYED"
                        and (weakest["inc_sharpe"] or 0.0) >= m["sharpe"] + 0.05
                        and (weakest["inc_maxdd"] or -1.0) >= m["maxdd"] - 0.02):
                    hard_fails.append(
                        f"dominated by correlated live incumbent {weakest['sid']} "
                        f"(inc SR={weakest['inc_sharpe']} vs cand {m['sharpe']:.2f}, "
                        f"both={weakest['both_in_mkt']}, same-dir={weakest['same_dir']*100:.0f}%)"
                    )
                else:
                    swap_target = weakest["sid"]

            pre_verdict = "REJECT" if hard_fails else "TEST_MC"
            print(f"  PRE-MC     : {pre_verdict}"
                  + (f" | FAILS: {'; '.join(hard_fails)}" if hard_fails else "")
                  + (f" | WARN: {'; '.join(warnings_list)}" if warnings_list else ""))

            cand_rec = {
                "id": sid,
                "instrument": inst,
                "timeframe": st["tf"],
                "status": st["status"],
                "tested_at": crow.get("tested_at") or crow.get("created_at"),
                "tradeability": {"status": trade_status, "detail": trade_detail},
                "scores": {
                    "is": _safe_float(st["is_s"], 3),
                    "wf": _safe_float(st["wf"], 3),
                    "ho": _safe_float(st["ho"], 3),
                    "torture_flags": torture,
                    "final_status": st["final"],
                },
                "checks": {
                    "lookahead": la_verd,
                    "lookahead_flip_rate": _safe_float(la_rate, 4),
                    "lookahead_n": la_n,
                    "stale_feeds": stale,
                    "entryop": entryop,
                    "hold_cap": hc,
                    "decay": {
                        "status": decay["status"],
                        "near_miss": bool(decay.get("near_miss")),
                        "recent_gt": _safe_float(decay.get("recent_gt"), 3),
                        "threshold": _safe_float(decay.get("threshold"), 3),
                        "recent_ret": _safe_float(decay.get("recent_ret"), 4),
                        "entries_in_window": decay.get("in_window"),
                    },
                },
                "metrics": {
                    "sharpe": _safe_float(m["sharpe"], 3),
                    "tot_return": _safe_float(m["tot"], 4),
                    "maxdd": _safe_float(m["maxdd"], 4),
                    "inmkt": _safe_float(m["inmkt"], 4),
                    "longpct": _safe_float(m["longpct"], 4),
                    "conc_top2yr": _safe_float(m["conc"], 4),
                    "pos_years": f"{m['posyr']}/{m['nyr']}",
                    "r12": _safe_float(m["r12"], 4),
                    "per_year_pct": {int(y): round(x * 100, 1) for y, x in m["yr"].items()},
                    "long_sharpe": _safe_float(m_long["sharpe"], 3),
                    "long_tot": _safe_float(m_long["tot"], 4),
                    "short_sharpe": _safe_float(m_short["sharpe"], 3),
                    "short_tot": _safe_float(m_short["tot"], 4),
                },
                "correlation": {
                    "same_instrument_incumbents": same_inst_inc,
                    "max_abs_full": _safe_float(max_full, 3),
                    "max_abs_both_in_mkt": _safe_float(max_both, 3),
                    "top5_book": whole_book[:5],
                },
                "pre_mc_verdict": pre_verdict,
                "hard_fails": hard_fails,
                "warnings": warnings_list,
                "proposed_swap_target": swap_target,
            }
            report["candidates"].append(cand_rec)

            should_mc = (pre_verdict == "TEST_MC") or (args.force_mc and trade_status == "routable")
            if should_mc:
                # Fetch full strategy row from merged DB for sim sleeve construction
                full_row = dict(conn.execute(
                    """SELECT s.*, v.best_params FROM strategies s
                       LEFT JOIN validation_results v ON v.strategy_id = s.id
                       WHERE s.id = ?""",
                    (sid,),
                ).fetchone())
                cand_rows_for_sim[sid] = full_row

                # Determine peer set (|both_in_mkt| > 0.5 or |full| > 0.5)
                c_peers = {
                    x["sid"] for x in whole_book
                    if (x["both_in_mkt"] is not None and abs(x["both_in_mkt"]) > 0.5)
                    or (x["full"] is not None and abs(x["full"]) > 0.5)
                }
                tag = _short_id(sid)
                if swap_target:
                    mc_arms[f"SWAP_{tag}"] = {
                        "action": "SWAP",
                        "add": [sid],
                        "remove": [swap_target],
                        "peers_map": {sid: c_peers},
                        "desc": f"Swap {swap_target} -> {sid}",
                    }
                else:
                    mc_arms[f"ADD_{tag}"] = {
                        "action": "ADD",
                        "add": [sid],
                        "remove": [],
                        "peers_map": {sid: c_peers},
                        "desc": f"Add {sid}",
                    }
                    # If same-instrument incumbent exists (even uncorrelated), also test SWAP vs weakest
                    if same_inst_inc:
                        weak_any = sorted(
                            same_inst_inc,
                            key=lambda x: (0 if x["inc_decay"] == "DECAYED" else 1, x["inc_sharpe"] or 0.0),
                        )[0]["sid"]
                        mc_arms[f"SWAP_{tag}"] = {
                            "action": "SWAP",
                            "add": [sid],
                            "remove": [weak_any],
                            "peers_map": {sid: c_peers},
                            "desc": f"Swap {weak_any} -> {sid} (alt to keep-both)",
                        }

        # Step 3: Real-sized book sim + two-step underwater MC
        if args.skip_mc or not mc_arms:
            reason = "--skip-mc set" if args.skip_mc else "no candidates survived pre-MC gates"
            print(f"\n[3/3] Skipping Book Sim & MC ({reason}).")
            if args.out_json:
                Path(args.out_json).write_text(json.dumps(report, indent=2, default=str))
            return 0

        # Add COMBO arm if >1 distinct candidates survived
        surviving_adds = [
            arm for name, arm in mc_arms.items()
            if not arm["desc"].endswith("(alt to keep-both)")
        ]
        if len(surviving_adds) >= 2:
            combo_add, combo_rem, combo_peers = [], [], {}
            for arm in surviving_adds:
                combo_add.extend(arm["add"])
                combo_rem.extend(arm["remove"])
                combo_peers.update(arm["peers_map"])
            mc_arms["COMBO"] = {
                "action": "COMBO",
                "add": combo_add,
                "remove": list(dict.fromkeys(combo_rem)),
                "peers_map": combo_peers,
                "desc": f"Combined: +{len(combo_add)} / -{len(set(combo_rem))}",
            }

        windows = [w.strip() for w in args.windows.split(",") if w.strip()]
        sim_end = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
        earliest_start = min(windows)
        fetch_start = (
            pd.Timestamp(earliest_start) - pd.Timedelta(days=S.DEFAULT_WARMUP_DAYS)
        ).strftime("%Y-%m-%d")

        print(f"\n[3/3] Real-sized cTrader Book Sim + Two-Step Underwater MC ({args.paths} paths)")
        print(f"  Windows: {windows} -> {sim_end} | Arms: LIVE_BASE + {list(mc_arms.keys())}")

        # Build base Sleeve objects ONCE for earliest_start warmup
        _, live_n, live_peer_map, live_state_decay = S._state(str(book_state_path))
        live_db_rows = {
            r["id"]: dict(r)
            for r in conn.execute(
                """SELECT s.*, v.best_params FROM strategies s
                   LEFT JOIN validation_results v ON v.strategy_id = s.id
                   WHERE s.status = 'paper_trading'"""
            ).fetchall()
        }

        base_sleeves_by_sid = {}
        for lsid in live_sids:
            row = live_db_rows.get(lsid)
            if not row:
                continue
            base_sleeves_by_sid[lsid] = _build_sim_sleeve(
                lsid, row, fetch_start, sim_end,
                weight=float(live_weights[lsid]),
                n_sleeves=len(live_sids),
                peers=live_peer_map.get(lsid, set()),
                state_decay=float(live_state_decay.get(lsid, 1.0)),
                S=S, portfolio_mod=P,
                get_candles_date_range=get_candles_date_range,
                inject_supplementary_data=inject_supplementary_data,
                create_strategy_function=create_strategy_function,
                pd=pd, np=np,
            )

        cand_sleeves_by_sid = {}
        for csid, crow in cand_rows_for_sim.items():
            cand_sleeves_by_sid[csid] = _build_sim_sleeve(
                csid, crow, fetch_start, sim_end,
                weight=1.0 / (len(live_sids) + 1),
                n_sleeves=len(live_sids) + 1,
                peers=set(),
                state_decay=1.0,
                S=S, portfolio_mod=P,
                get_candles_date_range=get_candles_date_range,
                inject_supplementary_data=inject_supplementary_data,
                create_strategy_function=create_strategy_function,
                pd=pd, np=np,
            )

        halt_pct = -0.03 * live_cfg["halt_fraction"]
        arm_defs = {"LIVE_BASE": {"action": "BASE", "add": [], "remove": [], "peers_map": {}, "desc": "Live ds81 book"}}
        arm_defs.update(mc_arms)

        arm_inst_map = {
            sid: (row.get("instrument") or P._infer_instrument(sid))
            for sid, row in {**live_db_rows, **cand_rows_for_sim}.items()
        }
        risk_returns_by_sid = {}
        if live_cfg["weighting"] == "erc":
            for sid, slv in {**base_sleeves_by_sid, **cand_sleeves_by_sid}.items():
                risk_returns_by_sid[sid] = _sleeve_1r_daily(slv, pd, np)
        # Build pickled sleeve blobs per arm ONCE, then run all (window, arm) sims in parallel
        arm_meta = {}
        sim_jobs = []
        for arm_name, arm in arm_defs.items():
            arm_sids = list(dict.fromkeys(
                [s for s in live_sids if s not in arm["remove"]] + list(arm["add"])
            ))
            arm_w, arm_dep_risk = _arm_weights(
                arm_sids, live_cfg["cluster_cap"], P,
                cluster_caps=live_cfg["cluster_caps"],
                instruments=arm_inst_map,
                weighting=live_cfg["weighting"],
                risk_returns_by_sid=risk_returns_by_sid,
                erc_min_ws=live_cfg["erc_min_ws"],
                erc_max_ws=live_cfg["erc_max_ws"],
                erc_shrinkage=live_cfg["erc_shrinkage"],
            )
            n_arm = len(arm_sids)
            arm_sleeves = []
            for sid in arm_sids:
                src_slv = base_sleeves_by_sid.get(sid) or cand_sleeves_by_sid.get(sid)
                if src_slv is None:
                    continue
                slv = pickle.loads(pickle.dumps(src_slv))
                slv.weight_scale = min(float(arm_w[sid]) * n_arm, 3.0)
                if sid in arm["peers_map"]:
                    slv.peers = set(arm["peers_map"][sid]) & set(arm_sids)
                else:
                    slv.peers = set(slv.peers) & set(arm_sids)
                    for added_sid, ap in arm["peers_map"].items():
                        if sid in ap:
                            slv.peers.add(added_sid)
                arm_sleeves.append(slv)

            blob = pickle.dumps(arm_sleeves)
            arm_meta[arm_name] = {
                "desc": arm["desc"],
                "n_sleeves": n_arm,
                "deployed_risk": round(arm_dep_risk, 4),
            }
            for win_start in windows:
                csv_path = tmpdir / f"sim_{win_start}_{arm_name}.csv"
                sim_jobs.append({
                    "code_root": str(code_root),
                    "repo_root": str(repo_root),
                    "win_start": win_start,
                    "sim_end": sim_end,
                    "warmup_days": S.DEFAULT_WARMUP_DAYS,
                    "arm_name": arm_name,
                    "blob": blob,
                    "csv_path": str(csv_path),
                    "eff_risk": live_cfg["eff_risk"],
                    "max_risk": live_cfg["max_risk"],
                    "halt_fraction": live_cfg["halt_fraction"],
                    "weekend_flat": live_cfg["weekend_flat"],
                    "roll_flat": live_cfg["roll_flat"],
                    "monday_reentry": live_cfg["monday_reentry"],
                })

        max_workers = min(len(sim_jobs), max(1, (os.cpu_count() or 2) - 1))
        print(f"  Running {len(sim_jobs)} book simulation(s) across {max_workers} worker(s)...")
        sim_results: dict[tuple[str, str], dict] = {}
        if max_workers == 1:
            for job in sim_jobs:
                ws, an, sm = _run_sim_worker(job)
                sim_results[(ws, an)] = sm
        else:
            with concurrent.futures.ProcessPoolExecutor(max_workers=max_workers) as ex:
                for ws, an, sm in ex.map(_run_sim_worker, sim_jobs):
                    sim_results[(ws, an)] = sm

        for win_start in windows:
            print(f"\n=== WINDOW {win_start} -> {sim_end} ===")
            curve_map: dict[str, Path] = {}
            win_summaries: dict[str, dict] = {}

            for arm_name in arm_defs:
                summary = sim_results[(win_start, arm_name)]
                meta = arm_meta[arm_name]
                csv_path = tmpdir / f"sim_{win_start}_{arm_name}.csv"
                curve_map[arm_name] = csv_path
                win_summaries[arm_name] = {
                    "desc": meta["desc"],
                    "n_sleeves": meta["n_sleeves"],
                    "deployed_risk": meta["deployed_risk"],
                    "total_return": _safe_float(summary.get("total_return"), 4),
                    "sharpe": _safe_float(summary.get("sharpe"), 3),
                    "max_dd": _safe_float(summary.get("max_dd"), 4),
                    "worst_day_close": _safe_float(summary.get("worst_day_close"), 4),
                    "worst_day_intraday": _safe_float(summary.get("worst_day_intraday"), 4),
                    "worst_day_intraday_worst1": _safe_float(summary.get("worst_day_intraday_worst1"), 4),
                    "n_halts_daily": summary.get("n_halts_daily"),
                    "not_offered": summary.get("not_offered"),
                }
                print(
                    f"  {arm_name:18s} (N={meta['n_sleeves']:2d}, dep={meta['deployed_risk']:.3f}) | "
                    f"ret={summary['total_return']*100:+6.1f}%  SR={summary['sharpe']:.3f}  "
                    f"maxDD={summary['max_dd']*100:6.2f}%  "
                    f"wDay(cl)={summary['worst_day_close']*100:6.2f}%  "
                    f"wDay(intra)={summary['worst_day_intraday']*100:6.2f}%  "
                    f"halts={summary['n_halts_daily']}"
                )

            mc_stdout = _run_mc_on_csvs(code_root, curve_map, args.paths, halt_pct)
            print("\n  [Two-step underwater stationary cotimed MC — leaky guard]")
            for line in mc_stdout.splitlines():
                print("  " + line)

            report["mc_runs"][win_start] = {
                "end": sim_end,
                "sim_summaries": win_summaries,
                "mc_output": mc_stdout,
            }

        conn.close()
        if args.out_json:
            Path(args.out_json).write_text(json.dumps(report, indent=2, default=str))
            print(f"\nWrote JSON report: {args.out_json}")
        return 0
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
