# File Structure

Overview of the repository layout. For agent instructions, production deploy, monitoring
on ds81, and sleeve operations see [`AGENTS.md`](AGENTS.md).

## Core Research & Validation

- `auto_research.py` — Automated thesis generation, batched codegen, steering, and remote/local validation loop
- `validator.py` — Multi-gate strategy validator (IS, walk-forward, holdout, torture, DD, look-ahead)
- `pipeline_utils.py` — GT-Score, walk-forward engine, strategy execution, and SQLite DB operations
- `meta_review.py` — Periodic research review, saturation divisors, and directive updates
- `steering.py` / `steering.md` — Generation slot weights, timeframe rotation, focus/avoid instruments
- `fingerprint.py`, `strategy_honesty.py`, `reason_codes.py`, `refine_codes.py` — Instrumentation, trials accounting, and taxonomy
- `jev_client.py`, `jev_candidates.py` — Similarity / duplicate triage client
- `categories/*.md`, `thesis.md`, `codegen.md`, `direct_codegen.md`, `reviewer.md`, `role_reviewer.md` — Active prompt templates

## Data Feeds

- `data_fetcher.py` — OANDA OHLC candle fetcher and local cache
- `macro_fetcher.py` — FRED macro series fetcher
- `fred_events.py` — Scheduled macro release calendar (FRED + BLS/BEA top-up)
- `supplementary_data.py` — Auxiliary series loaders
- `env_loader.py` — `.env` loader

## Portfolio, Risk & Evaluation

- `portfolio.py`, `portfolio_state.json` — Portfolio construction, cluster caps, equal/invvol weights
- `risk.py`, `kelly_policy.py`, `prop_risk_model.py` — Sizing, Kelly scaling, and prop risk model
- `oanda_book_simulator.py` — Real-sized book replay simulator (cTrader specs, carry, roll/weekend-flat)
- `evaluate_strategy.py`, `causal_audit.py`, `decay_scan.py`, `dd_salvage.py`, `final_holdout.py`, `stress_book.py` — Sleeve & book evaluation tools
- `book_equity_page.py`, `sleeve_health.py`, `sleeve_prop_pnl.py`, `sleeve_report.py`, `hourly_report.py` — Reporting & monitoring views

## Live Execution (Prop & Paper Books)

- `fix_runner.py` — Production prop runner (cTrader Open API default, roll-flat, weekend-flat, SIGHUP reload)
- `ctrader_client.py`, `ctrader_exec.py`, `ctrader_auth.py`, `ctrader_costs.py`, `ctrader_symbols.json` — cTrader Open API execution stack
- `ctrader_adapter.py` — `BrokerAdapter` ABC + `OandaAdapter` live price/order adapter
- `fix_adapter.py` — Legacy FIX execution adapter (rollback path)
- `prop_guard.py` — Daily and total drawdown guard / halt breaker
- `live_test.py`, `deploy_paper_trading.py`, `incubation.py`, `flatten_orphans.py` — OANDA paper book & incubation lifecycle
- `telegram_bot.py` — Telegram notifications and interactive deployment bot
- `Dockerfile`, `docker-compose.yml`, `docker-entrypoint.sh` — ds81 container runtime

## Directories

- `scripts/` — Deployment (`deploy_book_local.sh`, `build_deploy_db.py`), Monte Carlo sizing (`prop_*_mc.py`), monitoring (`prop_health.py`, `book_watch.py`, `decay_watch.py`), dashboard (`passed_dashboard.py`), and research utilities; see [`scripts/README.md`](scripts/README.md)
- `tests/` — Pytest suite (`pytest tests/ -v -n 4`)
- `migrations/` — SQLite schema migrations (`001`–`006`)
- `launchd/` — macOS LaunchAgent plists for local paper/research jobs
- `reports/` — Historical markdown reports (generated HTML/DB snapshots are gitignored)
- `.claude/skills/sleeve-ops/` — Sleeve evaluation, Monte Carlo, and deploy skill + references
- `.github/workflows/` — Repository hygiene CI checks

## Runtime-Generated (Gitignored)

- `pipeline.db`, `fix_runner_state.json`, `prop_guard_state*.json`, `.ctrader_tokens.json`
- `reports/passed_sleeves.html`, `reports/book_snapshot.db`, `reports/book_state.json`, `book_equity*.html`
- `.hermes-shared/`, `.ab_test/`, `.auto-research-logs/`, `.auto-research-candidates/`, `.auto-research-status.*`
