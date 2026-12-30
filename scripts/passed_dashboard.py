#!/usr/bin/env python3
"""Dashboard for passed sleeves: reports/passed_sleeves.html, three tabs.

recent = passed / passed_but_fragile, not yet reviewed (backtest columns + curve)
passed = a recent row the reviewer marked done — the reviewed set
deploy = paper_trading / incubating (in the book)

`retired` is not on the page at all: it has no tab and nothing to review.

Marks live in the page's own localStorage (key `passed_done_v1`), never in the
DB: moving strategies.status would also move the research loop's saturation
divisor, and a review click must not do that. No server, no sidecar file — the
static HTML is fully functional. Clear site data to un-review everything.
Run: python scripts/passed_dashboard.py [--open] [--book-db PATH] [--state PATH]
"""
import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "pipeline.db"
OUT = ROOT / "reports" / "passed_sleeves.html"
STATE = ROOT / "portfolio_state.json"
sys.path.insert(0, str(ROOT))
import env_loader  # noqa: E402  .env -> OANDA creds, else uncached instruments can't be backtested

SQL = """
WITH last_eval AS (
    SELECT strategy_id, MAX(run_at) AS run_at FROM evaluations GROUP BY strategy_id
)
SELECT s.id, s.instrument, s.timeframe, s.status, s.archetype, s.created_at,
       s.academic_anomaly, s.slot_label, s.refine_depth,
       v.is_gt_score, v.walk_forward_gt_score, v.holdout_gt_score,
       v.final_status, v.torture_flags, v.tested_at,
       e.r12, e.sharpe, e.maxdd, e.inmkt, e.tot_return, e.decay_status,
       e.entries_in_window, e.near_miss,
       l.start_date, l.current_signal, l.current_position, l.current_gt_score
FROM strategies s
LEFT JOIN validation_results v ON v.strategy_id = s.id
LEFT JOIN last_eval le ON le.strategy_id = s.id
LEFT JOIN evaluations e ON e.strategy_id = s.id AND e.run_at = le.run_at
LEFT JOIN live_status l ON l.strategy_id = s.id
WHERE s.status IN ('passed', 'passed_but_fragile', 'paper_trading', 'incubating')
ORDER BY e.sharpe DESC NULLS LAST
"""

COLS = [
    ("id", "sleeve", "t"),
    ("instrument", "instrument", "t"),
    ("tf", "tf", "t"),
    ("status", "status", "t"),
    ("gt_is", "GT IS", "n"),
    ("gt_wf", "GT WF", "n"),
    ("gt_ho", "GT HO", "n"),
    ("r12", "r12", "n"),
    ("sharpe", "sharpe", "n"),
    ("maxdd", "maxDD", "n"),
    ("inmkt", "in mkt", "n"),
    ("decay", "decay", "t"),
    ("final_status", "verdict", "t"),
    ("live", "live since", "t"),
    ("pos", "pos", "n"),
]


def _f(v, nd=3):
    """Round, but NaN/inf -> None so the JSON stays valid JS."""
    import math
    return None if v is None or not math.isfinite(v) else round(float(v), nd)


LIVE_INITIAL_EQUITY = 100_000.0
# Production carry policy (read from ds81 /srv/ctrader/env 2026-12-29). Env still
# wins so the dashboard can follow the next scope change without a code edit.
_LIVE_ROLL_FLAT = ("NAS100_USD,DE30_EUR,XAU_USD,XAG_USD,"
                   "SPX500_USD,WTICO_USD,LTC_USD")
_LIVE_WEEKEND_FLAT = ("NAS100_USD,DE30_EUR,XAU_USD,XAG_USD,AU200_AUD,"
                      "SPX500_USD,WTICO_USD")

def _live_config():
    """Sizing/carry config the prop account actually trades, not research defaults."""
    import oanda_book_simulator as S

    risk = float(os.getenv("BASE_RISK") or S.RISK)
    book_scale = float(os.getenv("BOOK_SCALE") or "1.0")
    max_risk = float(os.getenv("FIX_MAXRISK") or S.MAX_RISK)
    roll = (os.getenv("ROLL_FLAT_INSTRUMENTS") or _LIVE_ROLL_FLAT)
    if os.getenv("ROLL_FLAT", "1") in ("0", "false", "off"):
        roll = "off"
    weekend = (os.getenv("WEEKEND_FLAT_INSTRUMENTS") or _LIVE_WEEKEND_FLAT)
    if os.getenv("WEEKEND_FLAT", "1") in ("0", "false", "off"):
        weekend = "off"
    return risk * book_scale, max_risk, roll, weekend

def _live_state():
    """portfolio_state.json -> (weights, n, peers, decay_kelly_scale)."""
    import oanda_book_simulator as S

    try:
        return S._state(STATE)
    except (OSError, ValueError):
        return {}, 1, {}, {}

def _historical_crypto_swap():
    """Fraction-of-notional carry for crypto over 2015-2026.

    The simulator's measured BTC -60 USD/unit/day was taken at ~$80k in 2026;
    applying it to BTC at ~$500 in 2016 bills ~12%/day of notional and wipes the
    sleeve (-96% in 2016). Use pipeline_utils' fraction-of-notional rate instead.
    """
    import pipeline_utils as pu

    return {inst: pu.get_daily_swap(inst) for inst in ("BTC_USD", "ETH_USD", "LTC_USD")}

def _build_equity_curve(result, start, initial_equity=LIVE_INITIAL_EQUITY):
    """Downsampled weekly equity multiple anchored one day before the first bar."""
    import pandas as pd

    valid = result["equity"].dropna()
    eq = (valid / initial_equity).resample("W").last().dropna()
    first_ts = valid.index[0].normalize() if len(valid) else pd.Timestamp(start)
    anchor = first_ts - pd.Timedelta(days=1)
    eq = pd.concat([pd.Series([1.0], index=[anchor]), eq])
    step = max(1, len(eq) // 400)
    curve = [[d.strftime("%Y-%m-%d"), _f(v, 4)] for d, v in eq.iloc[::step].items()]
    curve = [p for p in curve if p[1] is not None]
    if curve and curve[-1][0] != eq.index[-1].strftime("%Y-%m-%d"):
        curve.append([eq.index[-1].strftime("%Y-%m-%d"), _f(eq.iloc[-1], 4)])
    return curve


def _replay_venue(instrument):
    """Use cTrader for routable instruments; fall back to OANDA for instruments
    not offered on cTrader (e.g. WHEAT_USD) so their equity curves still render."""
    import oanda_book_simulator as S

    return "ctrader" if instrument in S._ct_spec() else "oanda"


def backtest(sid, con=None):
    """Live-account replay of one sleeve, using oanda_book_simulator's sizing.

    Not evaluate_strategy's flat standalone return stream: this applies the book's
    portfolio weight, risk-budget sizing (incl. MAXRISK and fixed-$ if enabled),
    cTrader min/step lots and min-lot open skip (or OANDA sizing/costs for
    instruments absent from cTrader, such as WHEAT_USD), state decay,
    spread+commission, measured swap, and the live roll-flat / weekend-flat
    policy. Equity is the account-currency P&L expressed as a multiple of
    LIVE_INITIAL_EQUITY (starts at 1.0), sampled weekly.

    `con` lets a row be replayed from ANOTHER DB: deployed sleeves live in the book
    DB only, so their code is replayed from that same snapshot.
    """
    import numpy as np
    import pandas as pd
    import evaluate_strategy as E
    import oanda_book_simulator as S

    con = con or E._conn()
    st = E.load(sid, con)
    if not st:
        return None
    start = E.FULL_START
    end = E.FULL_END
    df = E.build_data(st)
    if df is None or len(df) == 0:
        return None
    if "date" in df.columns:
        data = df.reset_index(drop=True).copy()
        data["date"] = pd.to_datetime(data["date"])
    else:
        data = df.rename_axis("date").reset_index()
        data["date"] = pd.to_datetime(data["date"])
    data = S._drop_stale_flat_bars(data)
    data = S._add_quote_to_usd(data, st["inst"], start, end, st["tf"])
    raw_sig = E.create_strategy_function(st["code"])(data.copy(), st["params"])
    if isinstance(raw_sig, tuple):
        raw_sig = raw_sig[0]
    sig = pd.Series(np.asarray(raw_sig), index=data.index).fillna(0).astype(int)

    weights, n, peers, state_decay = _live_state()
    weight_scale = (min(float(weights[sid]) * n, 3.0) if sid in weights and n else 1.0)
    sleeve = S.Sleeve(
        sid=sid, instrument=st["inst"], frame=data, signal=sig,
        atr=S.atr(data, int(st["params"].get("atr_window", 14))),
        weight_scale=weight_scale, peers=set(peers.get(sid, set())),
        stop_mult=float(st["params"].get("stop_mult", 2.0)),
        quote_to_usd=data["quote_to_usd"],
        state_decay=float(state_decay.get(sid, 1.0)),
    )
    risk, max_risk, roll, weekend = _live_config()
    venue = _replay_venue(st["inst"])
    result = S.simulate(
        [sleeve], start, end, initial_equity=LIVE_INITIAL_EQUITY,
        risk=risk, max_risk=max_risk, venue=venue,
        skip_min_lot=(venue == "ctrader"),
        charge_swap=True, weekend_flat=weekend, monday_reentry=True,
        charge_spread=True, roll_flat=roll, respect_state_decay=True,
        swap_pct_override=_historical_crypto_swap(),
    )
    if result is None or result.empty:
        return None
    net = result["pnl"] / result["equity"].shift(1).fillna(LIVE_INITIAL_EQUITY)
    mask = (data["date"] >= pd.Timestamp(start)) & (data["date"] <= pd.Timestamp(end))
    sig_eval = sig[mask].reset_index(drop=True)
    m = E.metrics(sig_eval, net)
    m["inmkt"] = (sleeve.bars_held / sleeve.bars_seen) if sleeve.bars_seen else 0.0

    curve = _build_equity_curve(result, start, LIVE_INITIAL_EQUITY)
    years = {str(y): _f((1 + g).prod() - 1, 4) for y, g in net.groupby(net.index.year)}
    return {
        "venue": venue,
        "sharpe": _f(m["sharpe"]),
        "tot": _f(m["tot"]),
        "maxdd": _f(m["maxdd"]),
        "inmkt": _f(m["inmkt"]),
        "vol": _f(m["vol"]),
        "conc": _f(m.get("conc")),
        "r12": _f(m["r12"]),
        "longs": int(m["longs"]),
        "shorts": int(m["shorts"]),
        "entries": int(sleeve.entries),
        "params": st["params"],
        "curve": curve,
        "years": years,
    }


def fill_from_bt(r):
    """Show the replay's numbers when the row has none of its own.

    The deploy tab reads a `build_deploy_db.py` cut, which carries no `evaluations`
    rows, so r12/sharpe/maxDD/in mkt are NULL there and the columns read as "no
    backtest". The replay already recomputed them, so use those. `decay` has no
    backtest equivalent and stays "—".
    """
    b = r.get("bt")
    if r.get("sharpe") is None and b and "error" not in b:
        for k, bk in (("sharpe", "sharpe"), ("maxdd", "maxdd"), ("inmkt", "inmkt"),
                      ("r12", "r12"), ("tot_return", "tot")):
            r[k] = b[bk]
    return r


def live_weights():
    """Sleeves actually in the running book — portfolio_state.json, not the DB status."""
    try:
        return json.loads(STATE.read_text()).get("weights", {}) or {}
    except (OSError, ValueError):
        return {}


def classify(data):
    """Assign each row its tab. Deployed sleeves (live in book weights) always
    belong to deploy, even if their research status still says passed. The done
    marks are applied in the browser (localStorage), so `recent` here means "not
    in the book" — the page moves a marked row from recent to passed client-side."""
    for r in data:
        r["tab"] = ("deploy" if r.get("runtime") or
                    r["status"] in ("paper_trading", "incubating") else "recent")
    return data

def rows(con, with_bt=True, src="research"):
    book = live_weights()
    out = []
    # Schema drift: the research DB never got strategies.refine_depth (only the
    # full book DB has it). Select a NULL placeholder rather than crashing.
    cols = {c[1] for c in con.execute("PRAGMA table_info(strategies)")}
    sql = SQL if 'refine_depth' in cols else SQL.replace('s.refine_depth,', 'NULL AS refine_depth,')
    for r in con.execute(sql):
        (sid, instr, tf, status, archetype, created, anomaly, slot, depth,
         gt_is, gt_wf, gt_ho, final_status, torture, tested,
         r12, sharpe, maxdd, inmkt, tot_ret, decay, entries, near_miss,
         start, signal, position, cur_gt) = r
        out.append({
            "id": sid,
            "src": src,
            "instrument": instr or "—",
            "tf": tf or "—",
            "status": status,
            "archetype": archetype,
            "gt_is": gt_is,
            "gt_wf": gt_wf,
            "gt_ho": gt_ho,
            "r12": r12,
            "sharpe": sharpe,
            "maxdd": maxdd,
            "inmkt": inmkt,
            "tot_return": tot_ret,
            "decay": decay or "—",
            "final_status": final_status or "—",
            "torture": json.loads(torture) if torture else [],
            "tested_at": tested,
            "entries": entries,
            "near_miss": near_miss,
            "live": (start or "")[:10] or "—",
            "runtime": sid in book,
            "weight": book.get(sid),
            "pos": position if position is not None else 0,
            "slot": slot,
            "anomaly": anomaly,
            "refine_depth": depth,
            "created_at": created,
            "bt": None,
        })
    if with_bt:
        for i, r in enumerate(out, 1):
            print(f"  [bt {i}/{len(out)}] {r['id']}", flush=True)
            try:
                r["bt"] = backtest(r["id"])
            except Exception as exc:  # one broken sleeve must not kill the page
                r["bt"] = {"error": f"{type(exc).__name__}: {exc}"[:200]}
    return classify(out)


def summary(data):
    def med(key):
        vals = sorted(r.get(key) for r in data if r.get(key) is not None)
        if not vals:
            return None
        n = len(vals)
        return vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2

    return {
        "count": len(data),
        "running": sum(1 for r in data if r.get("runtime")),
        "fragile": sum(r.get("status") == "passed_but_fragile" for r in data),
        "decayed": sum(r.get("decay") == "DECAYED" for r in data),
        "deployed": sum(bool(r.get("live", "—") != "—") for r in data),
        "in_market": sum(1 for r in data if r.get("pos")),
        "med_sharpe": med("sharpe"),
        "med_maxdd": med("maxdd"),
        "med_r12": med("r12"),
    }


CSS = """
:root{--bg:#0f1216;--panel:#161b22;--line:#232a33;--fg:#e6edf3;--mut:#8b98a5;
--ok:#3fb950;--warn:#d29922;--bad:#f85149;--acc:#58a6ff}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:13px/1.45 ui-monospace,SFMono-Regular,Menlo,monospace}
header{padding:18px 22px 8px}
h1{margin:0 0 2px;font-size:17px;font-weight:600}
.sub{color:var(--mut);font-size:12px}
.tiles{display:flex;flex-wrap:wrap;gap:10px;padding:14px 22px}
.tile{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:10px 14px;min-width:120px}
.tile b{display:block;font-size:20px;font-weight:600}
.tile span{color:var(--mut);font-size:11px;text-transform:uppercase;letter-spacing:.04em}
.bar{display:flex;gap:8px;flex-wrap:wrap;padding:6px 22px 12px}
input,select{background:var(--panel);color:var(--fg);border:1px solid var(--line);border-radius:6px;padding:6px 8px;font:inherit}
input{min-width:260px}
.wrap{padding:0 22px 40px;overflow:auto}
table{border-collapse:collapse;width:100%;font-size:12px}
th,td{padding:6px 9px;border-bottom:1px solid var(--line);text-align:left;white-space:nowrap}
th{position:sticky;top:0;background:var(--bg);cursor:pointer;color:var(--mut);font-weight:600;z-index:1}
th:hover{color:var(--fg)}
td.num{text-align:right;font-variant-numeric:tabular-nums}
tbody tr:hover{background:#1b222c}
.passed{color:var(--ok)}.passed_but_fragile{color:var(--warn)}
.neg{color:var(--bad)}
.pill{border:1px solid var(--line);border-radius:10px;padding:0 6px;font-size:11px}
.muted{color:var(--mut)}
tr.row{cursor:pointer}
tr.detail>td{background:#12171e;border-bottom:2px solid var(--line);white-space:normal}
.dgrid{display:flex;gap:22px;flex-wrap:wrap;align-items:flex-start}
.stats{display:grid;grid-template-columns:repeat(3,minmax(110px,1fr));gap:6px 18px;min-width:340px}
.stats div{display:flex;justify-content:space-between;border-bottom:1px dotted #2a323d;padding:2px 0}
.stats b{font-weight:600}
.chart{flex:1;min-width:420px}
.years{display:flex;gap:10px;flex-wrap:wrap;margin-top:10px;color:var(--mut);font-size:11px}
.years i{font-style:normal;color:var(--fg)}
.dot{display:inline-block;width:7px;height:7px;border-radius:50%;background:var(--ok);margin-right:6px;vertical-align:middle;box-shadow:0 0 6px var(--ok)}
.params{margin-top:8px;color:var(--mut);font-size:11px;word-break:break-all}
footer{color:var(--mut);padding:0 22px 30px;font-size:11px}
.tabs{display:flex;gap:6px;padding:12px 22px 0}
.tab{background:var(--panel);color:var(--mut);border:1px solid var(--line);border-radius:7px 7px 0 0;padding:7px 14px;font:inherit;cursor:pointer}
.tab b{color:var(--fg);font-weight:600;margin-left:4px}
.tab.on{color:var(--fg);border-bottom-color:var(--bg);background:#1b222c}
button.done,button.undo{margin-left:8px;background:transparent;color:var(--mut);border:1px solid var(--line);border-radius:5px;padding:0 6px;font:inherit;font-size:11px;cursor:pointer}
button.done:hover{color:var(--ok);border-color:var(--ok)}
button.undo:hover{color:var(--warn);border-color:var(--warn)}
"""

JS = """
const DATA = __DATA__;
const DONE_KEY = 'passed_done_v1';
let DONE = (()=>{ try { return new Set(JSON.parse(localStorage.getItem(DONE_KEY)||'[]')); } catch(e){ return new Set(); } })();
const saveDone = () => { try { localStorage.setItem(DONE_KEY, JSON.stringify([...DONE])); } catch(e){} };
// passed = a recent row the reviewer marked done in this browser
const tabOf = r => (r.tab==='recent' && DONE.has(r.id)) ? 'passed' : r.tab;
const state = {tab:'recent', sort:'sharpe', dir:-1, q:'', status:'', tf:'', inst:'', deploy:''};
const fmt = (v, k) => v==null ? '<span class=muted>—</span>'
  : (k==='inmkt'||k==='maxdd') ? (v*100).toFixed(1)+'%'
  : (k==='r12') ? (v*100).toFixed(1)+'%'
  : (k==='pos') ? (v? 'long':'flat')
  : (typeof v==='number' ? v.toFixed(3) : v);
const sign = (v,k) => (typeof v==='number' && (k==='r12'||k==='sharpe') && v<0) ? ' class="num neg"' : ' class="num"';
function match(r){
  const q = state.q.toLowerCase();
  return (!q || (r.id+' '+r.instrument+' '+r.status+' '+(r.slot||'')+' '+(r.anomaly||'')).toLowerCase().includes(q))
    && (!state.status || r.status===state.status)
    && (!state.tf || r.tf===state.tf)
    && (!state.inst || r.instrument===state.inst)
    && (!state.deploy || (state.deploy==='live' ? r.runtime : !r.runtime));
}
function drawTabs(){
  const TABS=[['recent','recent'],['passed','passed'],['deploy','deploy']];
  document.getElementById('tabs').innerHTML = TABS.map(([k,l])=>{
    const n = DATA.filter(r=>tabOf(r)===k).length;
    return `<button class="tab${state.tab===k?' on':''}" data-tab="${k}">${l} <b>${n}</b></button>`;
  }).join('');
}
function draw(){
  drawTabs();
  const rs = DATA.filter(r=>tabOf(r)===state.tab && match(r)).sort((a,b)=>{
    const x=a[state.sort], y=b[state.sort];
    if(x==null) return 1; if(y==null) return -1;
    return (typeof x==='number' ? x-y : String(x).localeCompare(String(y))) * state.dir;
  });
  document.getElementById('rows').innerHTML = rs.map(r=>`<tr class="row" data-id="${r.id}">
    <td>${r.runtime?'<span class="dot" title="live in book"></span>':''}${r.id}${r.tab==='recent'?(DONE.has(r.id)?' <button class="undo" data-id="'+r.id+'" title="put back in the review queue">undo</button>':' <button class="done" data-id="'+r.id+'" title="mark reviewed and move to passed">done</button>'):''}</td>
    <td>${r.instrument}</td><td>${r.tf}</td>
    <td class="${r.status}">${r.status}</td>
    <td${sign(r.gt_is,'gt_is')}>${fmt(r.gt_is,'gt_is')}</td>
    <td${sign(r.gt_wf,'gt_wf')}>${fmt(r.gt_wf,'gt_wf')}</td>
    <td${sign(r.gt_ho,'gt_ho')}>${fmt(r.gt_ho,'gt_ho')}</td>
    <td${sign(r.r12,'r12')}>${fmt(r.r12,'r12')}</td>
    <td${sign(r.sharpe,'sharpe')}>${fmt(r.sharpe,'sharpe')}</td>
    <td class="num">${fmt(r.maxdd,'maxdd')}</td>
    <td class="num">${fmt(r.inmkt,'inmkt')}</td>
    <td class="${r.decay==='DECAYED'?'neg':r.decay==='OK'?'passed':'muted'}">${r.decay}</td>
    <td class="muted" title="${(r.torture||[]).join(' ')}">${r.final_status}</td>
    <td class="muted">${r.live}</td>
    <td class="num">${fmt(r.pos,'pos')}</td></tr>`).join('');
  document.getElementById('count').textContent = rs.length + ' / ' + DATA.length;
}
const pct = v => v==null ? '—' : (v*100).toFixed(1)+'%';
const num = v => v==null ? '—' : (+v).toFixed(3);
function chart(c){
  if(!c || c.length<2) return '<div class="muted">no curve</div>';
  const vs = c.map(p=>p[1]), mn = Math.min(...vs,1), mx = Math.max(...vs,1), span = (mx-mn)||1;
  const X = i => 10 + i/(c.length-1)*780, Y = v => 150 - (v-mn)/span*132;
  const d = c.map((p,i)=>`${i?'L':'M'}${X(i).toFixed(1)},${Y(p[1]).toFixed(1)}`).join(' ');
  const zero = (mn<1 && mx>1) ? `<line x1="10" y1="${Y(1).toFixed(1)}" x2="790" y2="${Y(1).toFixed(1)}" stroke="#39424d" stroke-dasharray="3 4"/>` : '';
  const up = vs[vs.length-1] >= 1;
  return `<svg viewBox="0 0 800 160" width="100%" height="160">
    ${zero}<path d="${d}" fill="none" stroke="${up?'#3fb950':'#f85149'}" stroke-width="1.5"/>
    <text x="10" y="12" fill="#8b98a5" font-size="10">${c[0][0]} → ${c[c.length-1][0]}</text>
    <text x="790" y="12" text-anchor="end" fill="#8b98a5" font-size="10">${mn.toFixed(2)}x – ${mx.toFixed(2)}x</text></svg>`;
}
function detail(r){
  const b = r.bt;
  if(!b) return `<tr class="detail"><td colspan="15" class="muted">${r.src==='book'?'no backtest — the code DB has no code for this sleeve (pass --code-db with a full-history DB)':'no backtest for this sleeve'}</td></tr>`;
  if(b.error) return `<tr class="detail"><td colspan="15" class="neg">backtest failed: ${b.error}</td></tr>`;
  const years = Object.entries(b.years).map(([k,v])=>`${k} <i class="${v<0?'neg':''}">${pct(v)}</i>`).join(' ');
  return `<tr class="detail"><td colspan="15"><div class="dgrid">
    <div class="stats">
      <div><span>sharpe</span><b>${num(b.sharpe)}</b></div>
      <div><span>total</span><b>${pct(b.tot)}</b></div>
      <div><span>maxDD</span><b>${pct(b.maxdd)}</b></div>
      <div><span>in mkt</span><b>${pct(b.inmkt)}</b></div>
      <div><span>vol</span><b>${pct(b.vol)}</b></div>
      <div><span>conc</span><b>${pct(b.conc)}</b></div>
      <div><span>r12</span><b>${pct(b.r12)}</b></div>
      <div><span>entries</span><b>${b.entries}</b></div>
      <div><span>L/S</span><b>${b.longs}/${b.shorts}</b></div>
      <div><span>deploy</span><b>${r.runtime?'LIVE'+(r.weight?' '+(r.weight*100).toFixed(1)+'%':''):'not live'}</b></div>
      <div><span>venue</span><b>${b.venue||'ctrader'}</b></div>
    </div>
    <div class="chart">${chart(b.curve)}</div></div>
    <div class="years">${years}</div>
    <div class="params">params ${JSON.stringify(b.params)}</div>
  </td></tr>`;
}
function toggle(el){
  const n = el.nextElementSibling;
  if(n && n.classList.contains('detail')){ n.remove(); return; }
  const r = DATA.find(x=>x.id===el.dataset.id);
  el.insertAdjacentHTML('afterend', detail(r));
}
document.getElementById('rows').addEventListener('click', e=>{
  const b = e.target.closest('button.done, button.undo');
  if(b){
    if(b.classList.contains('done')) DONE.add(b.dataset.id); else DONE.delete(b.dataset.id);
    saveDone(); draw(); return;      // re-tabs instantly; no reload, no server
  }
  const tr = e.target.closest('tr.row');
  if(tr) toggle(tr);
});
document.getElementById('tabs').addEventListener('click', e=>{
  const t = e.target.closest('button.tab');
  if(!t) return;
  state.tab = t.dataset.tab; draw();
});
document.querySelectorAll('th[data-k]').forEach(th=>th.onclick=()=>{
  const k=th.dataset.k;
  state.dir = state.sort===k ? -state.dir : (th.dataset.t==='n' ? -1 : 1);
  state.sort = k; draw();
});
document.getElementById('q').oninput = e => {state.q=e.target.value; draw();};
document.getElementById('fs').onchange = e => {state.status=e.target.value; draw();};
document.getElementById('fi').onchange = e => {state.inst=e.target.value; draw();};
document.getElementById('ft').onchange = e => {state.tf=e.target.value; draw();};
document.getElementById('fd').onchange = e => {state.deploy=e.target.value; draw();};
draw();
"""


def fmt_pct(v, nd, scale):
    return "—" if v is None else f"{v * scale:.{nd}f}%"


def render(data):
    head = "".join(
        f'<th data-k="{k}" data-t="{t}">{label}</th>' for k, label, t in COLS
    )
    insts = sorted({r["instrument"] for r in data})
    tfs = sorted({r["tf"] for r in data})
    s = summary(data)

    def tile(key, label, val):
        return f'<div class="tile"><b>{val}</b><span>{label}</span></div>'


    tiles = "".join([
        tile("count", "sleeves", s["count"]),
        tile("fragile", "fragile", s["fragile"]),
        tile("decayed", "decayed", s["decayed"]),
        tile("running", "live now", s["running"]),
        tile("in_market", "in market", s["in_market"]),
        tile("med_sharpe", "median sharpe",
             "—" if s["med_sharpe"] is None else f'{s["med_sharpe"]:.2f}'),
        tile("med_maxdd", "median maxDD", fmt_pct(s["med_maxdd"], 1, 100)),
        tile("med_r12", "median r12", fmt_pct(s["med_r12"], 1, 100)),
    ])

    js = JS.replace("__DATA__", json.dumps(data))
    html = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Passed sleeves — deepseek-oanda-trading</title>
<style>{CSS}</style></head><body>
<header><h1>Passed sleeves</h1>
<div class="sub">deepseek-oanda-trading · recent = passed, unreviewed (click a row for the live-account replay) · passed = marked done, undo returns it · deploy = book · book membership from portfolio_state.json · replay = book sizing/weights, cTrader min lots (OANDA fallback for unroutable), swap+spread, roll/weekend-flat · <span id="count"></span></div></header>
<div class="tiles">{tiles}</div>
<div class="tabs" id="tabs"></div>
<div class="bar">
<input id="q" placeholder="filter id / instrument / status / anomaly">
<select id="fs"><option value="">all statuses</option><option>passed</option><option>passed_but_fragile</option><option>paper_trading</option><option>incubating</option></select>
<select id="fd"><option value="">all deploy states</option><option value="live">live now (in book)</option><option value="notlive">not live</option></select>
<select id="fi"><option value="">all instruments</option>{''.join(f'<option>{i}</option>' for i in insts)}</select>
<select id="ft"><option value="">all TFs</option>{''.join(f'<option>{t}</option>' for t in tfs)}</select>
</div>
<div class="wrap"><table><thead><tr>{head}</tr></thead><tbody id="rows"></tbody></table></div>
<footer>Read-only view of pipeline.db. Regenerate: <code>python scripts/passed_dashboard.py</code>. Reviews are stored in this browser (localStorage <code>passed_done_v1</code>) — no DB status change; <code>undo</code> returns a row to recent. Not deployed to the pod.</footer>
<script>{js}</script></body></html>"""
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(html)
    return OUT


def check(data, html):
    assert all(r["status"] in ("passed", "passed_but_fragile", "paper_trading",
                               "incubating") for r in data), "retired is off the page"
    assert all(r["tab"] in ("deploy", "recent") for r in data)
    assert all(r["tab"] == "deploy" for r in data
               if r.get("runtime") or r["status"] in ("paper_trading", "incubating"))
    assert all(r["tab"] == "recent" for r in data
               if not r.get("runtime") and r["status"] not in
               ("paper_trading", "incubating"))
    assert summary(data)["running"] == sum(1 for r in data if r["runtime"])
    assert len({r["id"] for r in data}) == len(data)
    assert summary([{"sharpe": 1.0, "maxdd": -0.2, "r12": 0.1},
                    {"sharpe": 3.0, "maxdd": -0.4, "r12": 0.3}])["med_sharpe"] == 2.0
    assert summary([{"sharpe": None}])["med_sharpe"] is None
    bt = {"sharpe": 1.0, "maxdd": -0.1, "inmkt": 0.2, "r12": 0.3, "tot": 0.4}
    got = fill_from_bt({"sharpe": None, "bt": bt})
    assert (got["sharpe"], got["r12"], got["tot_return"]) == (1.0, 0.3, 0.4)
    assert fill_from_bt({"sharpe": 9.0, "bt": bt})["sharpe"] == 9.0, "own metric wins"
    assert fill_from_bt({"sharpe": None, "bt": {"error": "x"}})["sharpe"] is None
    assert all(r["id"] in html for r in data), "row missing from rendered HTML"
    for r in data:
        if r["bt"] and "error" not in r["bt"]:
            assert len(r["bt"]["curve"]) >= 2 and r["bt"]["years"]
    assert "NaN" not in html and "Infinity" not in html
    fake = classify([{"id": "x", "status": "passed"},
                     {"id": "y", "status": "paper_trading"},
                     {"id": "z", "status": "incubating"},
                     {"id": "n", "status": "passed_but_fragile"},
                     {"id": "d", "status": "passed", "runtime": True}])
    assert [r["tab"] for r in fake] == ["recent", "deploy", "deploy", "recent", "deploy"]
    print(f"check ok ({len(data)} sleeves)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--open", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--no-backtest", action="store_true",
                    help="skip per-sleeve reconstruction (fast, no click-through)")
    ap.add_argument("--book-db", metavar="PATH",
                    help="read-only DB that supplies the deploy tab (e.g. a copy of ds81's "
                         "/srv/ctrader/data/pipeline.db); default: $BOOK_DB")
    ap.add_argument("--code-db", metavar="PATH",
                    help="full-history DB supplying code for sleeves the book DB lacks; "
                         "default: the --book-db snapshot, which carries the book's own code")
    ap.add_argument("--state", metavar="PATH",
                    help="portfolio_state.json supplying live book weights/membership "
                         "(e.g. a copy of ds81's /srv/ctrader/data/portfolio_state.json); "
                         "default: $BOOK_STATE or portfolio_state.json")
    args = ap.parse_args()
    global STATE
    state_path = args.state or os.getenv("BOOK_STATE")
    if state_path:
        STATE = Path(state_path)
    con = sqlite3.connect(DB)
    data = rows(con, with_bt=not args.no_backtest)
    book_path = args.book_db or os.getenv("BOOK_DB")
    if book_path:
        bcon = sqlite3.connect(f"file:{book_path}?mode=ro", uri=True)
        try:
            known = {r["id"] for r in data}
            data += [r for r in rows(bcon, with_bt=False, src="book")
                     if r["id"] not in known]
        finally:
            bcon.close()
        data = classify(data)     # book rows change the deploy/recent split

    # The book DB carries the deployed sleeves' code (build_deploy_db copies
    # `strategies` verbatim, best_params ride along in validation_results), so it
    # is also the code DB for its own rows. --code-db/$CODE_DB is only for a
    # fuller history. One connection for all rows; failures stay per-row.
    code_db = args.code_db or os.getenv("CODE_DB") or (book_path if book_path
                                                       and not args.no_backtest else None)
    if code_db and not args.no_backtest:
        if not os.path.exists(code_db):
            print(f"  [code-db] {code_db} not found — deploy rows get no curve")
        else:
            ccon = sqlite3.connect(f"file:{code_db}?mode=ro", uri=True)
            ccon.row_factory = sqlite3.Row
            try:
                for r in data:
                    if r["bt"] is not None:
                        continue
                    try:
                        r["bt"] = backtest(r["id"], ccon)
                    except Exception as exc:
                        r["bt"] = {"error": f"{type(exc).__name__}: {exc}"[:200]}
                    fill_from_bt(r)
            finally:
                ccon.close()
    path = render(data)
    tabs = {t: sum(1 for r in data if r["tab"] == t) for t in ("deploy", "recent")}
    print(f"{len(data)} sleeves ({tabs['deploy']} deploy / {tabs['recent']} recent; "
          f"done marks move recent -> passed in the browser) -> {path}")
    if args.check:
        check(data, path.read_text())
    if args.open:
        import webbrowser
        webbrowser.open(path.as_uri())


if __name__ == "__main__":
    main()
