# Jev Engine — Indian Equity Derivatives Edition

Paper-first automated intraday trading system for **NIFTY 50 weekly options** on the Fyers broker. Every weekday it logs in to Fyers, streams the NIFTY spot feed, watches 5-minute bars for a confirmed breakout or breakdown, and buys the at-the-money weekly option (1 lot = 75 qty) — a CE on a bullish breakout, a PE on a bearish breakdown — with premium-based stops and targets. It is controlled remotely via Telegram (`/status`, `/pause`, `/resume`, `/panic`) and runs as a scheduled GitHub Actions job.

> **Paper mode is the default.** Nothing here trades with real money unless you explicitly set `PAPER_MODE=False` *and* wire in a real Fyers account. Read [Paper vs live mode](#paper-vs-live-mode) before doing that.

## Overview

| | |
| --- | --- |
| Instrument | NIFTY 50 weekly options only |
| Venue / broker | Fyers (API v3) |
| Schedule | GitHub Actions, weekdays 09:15 IST (`45 3 * * 1-5` UTC), or manual dispatch |
| Mode | Paper by default. Virtual cash ₹200,000 |
| Position | 1 lot = 75 qty, max 1 open position |
| Risk limits | Max daily loss ₹10,000 · max 3 trades/day |
| Exits | Stop-loss, target 1, target 2, breakeven moves, square-off 15:20 IST |
| Expiry | Next Tuesday (holiday-aware; override `FYERS_EXPIRY_OVERRIDE`) |
| Control | Telegram `/status`, `/pause`, `/resume`, `/panic` |
| Dashboard | Jev Terminal (`terminal/`, Render) — see below |

## Key features

- **Six-condition signal gate** — bias, trend + dealer gamma, range break, order flow, bar maturity, and a chop filter. All six must align; unknown dealer gamma means HOLD, never a guess.
- **Live dealer gamma** — net DEX, call/put walls, max pain, PCR and India VIX computed from the live Fyers option chain (Greeks requested, `greeks=1`), with Fyers' own gamma when present.
- **Premium-based exits** — stops and targets are fractions of the option premium (50% / 150% / 200%), not NIFTY spot points.
- **Footprint vetoes** — absorption and single time-framing block fake breakouts after the gate fires.
- **Morning context, display-only** — previous-day FII/DII flows, a 0–100 Bull Score, and rolling 60-minute CVD on the Telegram cards. None of these change a signal.
- **Chain archive + replay** — every 1-minute chain snapshot is archived and kept as a workflow artifact, and `replay_chain.py` replays a day bar-by-bar to measure what the engine would have done.
- **Close job** — a second workflow job finishes what GitHub's 6-hour cap kills: square-off and the Post-Market Playbook.
- **Jev Terminal** — live dashboard fed by the engine once per 5-minute bar.
- **262 tests, no live calls** — the full suite runs on fakes and mocks only.

## How it works

Live path, in order:

1. `fyers_auth_automation.py` — daily login through Fyers' login APIs (no browser), TOTP + PIN. Tokens expire daily, so login happens every run.
2. `main_jev_orchestrator.py` — entry point. Fetches real PDH/PDL/PDC and weekly/monthly profile levels (taken from the last completed day, so a pre-open fetch never mistakes today's partial bar for yesterday), seeds today's completed 5-minute bars from history, then streams NIFTY spot ticks over WebSocket. Also subscribes the ATM option legs so leg ticks price the legs (leg ticks never feed the spot bars or CVD).
3. `advanced_auction_footprint_engine.py` — tick footprint: 3:1 diagonal imbalances, stacked levels, absorption, single time-framing, and session cumulative CVD (Lee-Ready quote rule, then tick rule).
4. `lag_neutralized_engine.py` — the signal engine. See the six conditions below.
5. `india_gex_engine.py` (via `market_data.py`) — dealer gamma from the live option chain. If the chain cannot be fetched, dealer gamma is unknown and the engine holds.
6. `execution_broker_interface.py` — order router (paper simulator or live Fyers orders) with risk checks.
7. `position_monitor.py` — exit management: stop-loss, target 1, target 2, breakeven moves, end-of-day square-off at 15:20 IST.
8. `telegram_remote_controller.py` — remote control and alerts (cards, not raw text).
9. `engine_state_store.py` — SQLite (WAL) persistence for positions, flags, and daily trading statistics.

### Signal conditions

All six must hold for a signal. A BUY needs the bullish side of each; a SELL the bearish side.

| # | Condition | Rule |
| --- | --- | --- |
| 1 | Bias vs previous close | Price ≥ PDC → bullish; price < PDC → bearish |
| 2 | 12-bar trend + dealer gamma | Slope of the last 12 bar closes and dealer net DEX in the same direction. Unknown DEX (chain unavailable) → NEUTRAL, never a signal |
| 3 | Range break | Close above the rolling 6-bar ceiling (BUY) or below the rolling 6-bar base (SELL) |
| 4 | Order flow | Session cumulative CVD in the same direction (> 0 for BUY, < 0 for SELL) |
| 5 | Bar maturity | Bar at least 260 seconds into its 300-second (5-minute) window |
| 6 | Chop filter | No trade within 0.1% of the weekly POC |

After the gate fires, two footprint vetoes can still block the trade: **absorption** at the breakout extreme (a fake breakout) and **single time-framing** (3 bars) against the direction.

### Risk controls

| Control | Value |
| --- | --- |
| Max daily loss | ₹10,000 — new entries blocked once realised daily loss passes it |
| Max trades per day | 3 |
| Max open positions | 1 |
| Lot size | 75 (NIFTY weekly option lot) |
| Stop-loss | 50% of entry premium |
| Target 1 | 150% of entry premium — partial exit for multi-lot positions, otherwise the stop moves to breakeven (live quantity is 1 lot, so in practice the stop moves to breakeven) |
| Target 2 | 200% of entry premium |
| Entry filter | Option-leg bid/ask spread wider than ₹1.00 blocks the trade (`MAX_OPTION_SPREAD_RS`) |
| Square-off | 15:20 IST; session ends 15:31 IST |

## Morning context — display-only

These appear on the System Online and Post-Market Playbook Telegram cards and in the terminal payload. **None of them changes a signal, an entry, an exit, or a risk check.** Missing data is shown as unknown, never as zero.

### FII/DII morning bias (`fii_dii.py`)

Previous trading day's FII/DII cash net, fetched once at startup. Fallback chain, both fail-open:

1. **NSE** — `fiidiiTradeReact` endpoint. NSE blocks many cloud/datacentre IPs (HTTP 403), so this often fails from an Actions runner.
2. **NSDL** — the FPI reports page (`fpi.nsdl.co.in`), which does not block. NSDL publishes FPI (foreign) flows only, so on this leg DII is shown as unknown, never 0.

If both fail, the card shows "unknown" and the engine runs normally.

### Bull Score (`bull_score.py`)

A 0–100 morning composite built only from data the engine already fetches: yesterday's levels, previous-day FII/DII, and one startup GEX snapshot. It is computed once at startup and frozen for the day.

| Component | Weight | Scoring (0–100) |
| --- | --- | --- |
| Spot position in prev-day range (PDH/PDL) | 20% | (spot − PDL) / (PDH − PDL), clamped. At startup spot is the prev close |
| Spot vs gamma flip | 20% | 50 + 50 × clamp((spot − flip) / (0.5% of spot), −1, 1) |
| PCR (total put OI / call OI) | 15% | Banded: < 0.70 → 80, < 1.00 → 60, < 1.30 → 40, else 20 |
| India VIX | 15% | Banded: < 14 → 80, < 17 → 60, < 20 → 40, else 20 |
| FII/DII bias (prev day) | 15% | Both buying → 90, both selling → 10, mixed → 65/35, one side known → 75/25 |
| OI sentiment (bullish share of signed OI change) | 15% | Calls added + puts closed, as a share of all signed OI change. The chain carries no per-leg price change, so classic price-vs-OI quadrants cannot be computed leg by leg — this is the OI-change-direction version |

Labels: ≥ 65 Bullish, ≥ 45 Neutral, else Bearish. A missing component is excluded and the remaining weights are renormalised; a measured zero is a real value, not unknown. If fewer than half the components are available (< 3 of 6), the score is unknown. The weights are the author's stated choice, **not a measured edge** — the score has never been backtested.

### Rolling CVD, 60 minutes (`rolling_cvd.py`)

The sum of the last 12 completed 5-minute bars' `bar_delta` (12 × 5 min = 60 min), shown next to the session CVD on the Playbook, Session Closed and Heartbeat cards. The live signal gate still reads **session cumulative CVD** — the rolling value is a display window over the same tick-classified volumes, not a different feed and not a proxy. With no completed bars it is unknown, never 0.

## Data & backtesting

The engine runs on the **Fyers Standard (free) plan** data APIs (5,000 calls/day). The narrow chain poll runs every 60 seconds (`GEX_POLL_SECONDS`, ~375 calls/day) and a wide chain poll (`strikecount=50`, next expiry) every 5 minutes. Each chain fetch carries OI, OI change, volume, bid/ask, full Greeks, and India VIX; the snapshot also carries an OI-change PCR and the ATM bid/ask spreads. A market-status gate runs at startup (and symbol validation against the chain's expiry list) — if the market-status call errors, the gate fails open with a warning.

### Chain archive

Every 1-minute chain snapshot is written to `chain_archive/chain_YYYY-MM-DD.jsonl` (`CHAIN_ARCHIVE_DIR` env var, default `chain_archive/`). The workflow uploads it as an artifact after every run (`jev-chain-archive-<run_id>`, 90-day retention), so the day's data survives the runner. Each line holds timestamp, expiry, spot, VIX, walls, max pain, PCR, and per-strike OI / OI change / IV / LTP / bid / ask / Greeks / volume.

### Replay (`replay_chain.py`)

Read-only CLI that replays one archived day bar-by-bar with the engine's own modules and reports what the live engine would have done: candidate signals with entry/exit prices, T2 / breakeven / stop-out rates, expectancy, and per-bar veto counts.

```bash
python replay_chain.py chain_2026-12-07.jsonl \
    --prior chain_2026-12-04.jsonl chain_2026-12-03.jsonl ... \
    [--pdc 25607.20] [--poc 25548.70] [--json summary.json]
```

Honest limits, stated in the tool itself: the archive has no tick data, so the CVD condition and footprint vetoes cannot be replayed — reported signals are **candidates** (the true live count is ≤ the replay count). PDC/POC come from `--prior` day files or the `--pdc` / `--poc` flags; without them, bias and chop are not evaluated and no signal can fire. 5-minute bars are rebuilt from per-minute spot values, and each bar is evaluated once, at its closing snapshot.

## Jev Terminal

`terminal/` is a standalone dashboard (Python standard library only, no dependencies) deployed on Render at `https://imarket-3.onrender.com` — see `terminal/README.md` for the full setup.

- While the engine runs, it POSTs its live Fyers snapshot to the terminal's `/api/engine` endpoint once per 5-minute bar (and once at session start). The header then reads **"Fyers engine feed"** while the push is fresh (under 10 minutes old).
- When the engine is not running, the page falls back to Yahoo Finance snapshots on the same cadence and the header reads **"snapshot"**.
- This is **not tick-level real time** in either mode.
- All terminal write endpoints require the `X-Jev-Token` header matching the `JEV_TERMINAL_TOKEN` env var on the Render service; the same token is stored as a GitHub repo secret and passed through the workflow. The free-tier Render disk is ephemeral, so runtime-written state is lost on a restart or redeploy.
- The close job reads the engine's open positions from the terminal snapshot — the engine's SQLite store is fresh on every Actions runner, so the snapshot is the only state the two jobs share.

## Operations

Workflow: `.github/workflows/jev_engine_workflow.yml` (two jobs).

- **Schedule** — cron `45 3 * * 1-5` UTC = weekdays 09:15 IST, plus manual `workflow_dispatch`. Runs in paper mode (`PAPER_MODE: "True"`).
- **6-hour cap** — the run-engine job has `timeout-minutes: 360`. GitHub-hosted runners are hard-capped at 6 hours, so the job is killed around 15:15 IST, before square-off (15:20), the close (15:31) and the Playbook. Raising the timeout cannot fix this.
- **Close job** (`close_jev_session.py`) — a second job (`needs: run-engine`, `if: always()`, 45-minute timeout) that does the close sequence the engine never reached: read the terminal snapshot, square off open positions at market, wait for the close, send the Post-Market Playbook, push a final snapshot. It retries slow terminal reads (30 seconds × 3 attempts) and is idempotent — it sends nothing at all when the snapshot has no open positions, so a playbook can never be sent twice. A flat day gets no playbook from either job.
- **Chain archive artifact** — uploaded after every run (`if: always()`), 90-day retention; see [Data & backtesting](#data--backtesting).
- **Expiry** — weekly options expire every Tuesday (NSE rule since 1 Sep 2025). Expiry is holiday-aware from the NSE 2026 holiday list in `expiry.py`; if the Tuesday is a holiday, expiry shifts to the previous trading day. `FYERS_EXPIRY_OVERRIDE` (YYYY-MM-DD) still wins when set, for cases the calendar does not cover.
- **Tests are not run in CI** — the workflow has no test job. Run the suite locally; see [Development & testing](#development--testing).

## Configuration

All settings are environment variables (see `.env.example`); in GitHub Actions they come from repository Secrets. No secrets are read from files, and credentials are never logged.

| Variable | Default | Notes |
| --- | --- | --- |
| `FYERS_APP_ID`, `FYERS_SECRET_KEY`, `FYERS_ID`, `FYERS_PIN`, `FYERS_TOTP_KEY` | — | Fyers credentials (Secrets) |
| `FYERS_ACCESS_TOKEN` | — | Optional pre-obtained token, skips the API login |
| `FYERS_EXPIRY_OVERRIDE` | — | `YYYY-MM-DD` override for the weekly expiry; wins when set |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | — | Telegram alerts / commands |
| `JEV_TERMINAL_URL`, `JEV_TERMINAL_TOKEN` | — | Terminal live feed; empty URL disables the push |
| `PAPER_MODE` | `True` | `False` only for live trading with real funds |
| `LOT_SIZE` | `75` | NIFTY option lot size |
| `MAX_DAILY_LOSS_RS` | `10000` | New entries blocked once realised daily loss passes this |
| `MAX_TRADES_PER_DAY` | `3` | |
| `MAX_OPEN_POSITIONS` | `1` | |
| `VIRTUAL_CASH_INITIAL` | `200000` | Paper-mode starting cash (₹) |
| `SQUARE_OFF_TIME` / `MARKET_CLOSE_TIME` | `15:20` / `15:31` | IST |
| `MAX_OPTION_SPREAD_RS` | `1.00` | Entry blocked when the option leg's spread is wider (₹) |
| `GEX_POLL_SECONDS` | `60` | Narrow chain re-fetch interval (seconds) |
| `CHAIN_ARCHIVE_DIR` | `chain_archive/` | Where 1-minute chain snapshots are written |
| `LOG_LEVEL` | `INFO` | |

## Telegram commands

- `/status` — mode, paused state, open positions, virtual balance
- `/pause` — block new entries
- `/resume` — allow entries again
- `/panic` — pause the engine and close all positions at the current market price. If a position has no available market price it is left open and reported, never booked at its entry price.

The engine also sends cards for System Online, Heartbeat, Signal, Square-off, Session Closed, and the Post-Market Playbook. See `PLAYBOOK.md` for the alert decoder — what each card means and what to do about it.

## Paper vs live mode

- **Paper (default):** fills are simulated at premium × 1.005, virtual cash is debited/credited, and every risk check still applies. No broker order is placed.
- **Live (`PAPER_MODE=False`):** the authenticated Fyers client is wired into the router. Orders are marketable limits (+2% ceiling). An order is only reported `FILLED` when the broker's order book confirms it; a placed-but-unconfirmed order is `PLACED` and the position stays open so it cannot be duplicated. A live buy is refused when the account balance cannot be determined.

Live-mode checklist, before setting `PAPER_MODE=False`:

1. A real Fyers account is wired in and the paper runs are clean.
2. You accept that fills are marketable limits and that an unconfirmed fill stays open as `PLACED`.
3. The risk caps (₹10,000/day, 3 trades/day, 1 open position) still apply in live mode.
4. The strategy has no live track record — see [Known limitations](#known-limitations).

## Development & testing

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # fill in your credentials; never commit .env
python main_jev_orchestrator.py
```

Python 3.10–3.12 (the workflow pins 3.10). Dependencies are pinned in `requirements.txt` (note `fyers-apiv3==3.2.1` pins `requests==2.31.0`). No browser is needed for the Fyers login; Playwright was removed with the browser login flow and nothing imports it.

Tests (no live API or Telegram calls — everything is faked or mocked):

```bash
pip install -r requirements-dev.txt
python -m pytest -q
```

**262 tests pass** (verified on main, 7 Dec 2026), with one pre-existing warning (a `pkg_resources` deprecation from the Fyers SDK). Tests live in `tests/` plus `terminal/tests/`.

## Known limitations

- **Weekly "value areas" are not volume-derived.** VAH/VAL are the high/low inset by 15% of the range and POC is the range midpoint. Do not treat them as a real volume profile — the chop filter guards a band around a range midpoint, not a traded level.
- **No live track record.** A December 2026 maths audit found the engine had placed zero trades in 12+ recorded sessions, and the execution chain (quote → spread check → validation → router → monitor exits) has never run end-to-end. The strategy's edge is **unmeasured**; nothing here is a backtested or proven edge.
- **GEX magnitudes are the engine's internal units**, not textbook dollar-GEX — do not compare them with published GEX figures.
- **The trend condition runs opposite to textbook gamma theory.** A buy breakout requires positive dealer gamma (the pinning regime, where breakouts usually fail), while breakouts run in short gamma, which the engine labels CHOPPY and refuses. This is an open question in the design, not a settled answer.
- **NIFTY only**, one symbol, one timeframe (5-minute bars from spot ticks), despite the repo title naming FINNIFTY/SENSEX. The engine does not trade them.
- **Not tick-level real time.** Bars are 5-minute snapshots; the terminal updates once per bar.
- **Option symbol format** follows Fyers' symbology docs (updated 14 Oct 2026): weekly `NSE:NIFTY26N1725300CE` (YYMdd, month code 1–9/O/N/D) and monthly `NSE:NIFTY26NOV23250CE` (YYMMM).
- **GEX parsing is defensive** and depends on the Fyers client's option-chain method/response shape; if it cannot be parsed, GEX is unavailable and the engine holds.
- **Live fill confirmation** depends on the broker's order-book response; an unconfirmed fill stays `PLACED`, not `FILLED`.
- **The market-status gate fails open** (with a warning) when the Fyers app lacks the needed permission or the call errors.
- **FII/DII fetching is unreliable by design** — NSE blocks many cloud IPs, so the morning bias is often "unknown". That is expected, not a bug.

## What is not in the live path

These modules are standalone library code, not called by the orchestrator:

- `greeks_structural_engine.py` — NR4/NR7 + Greeks confluence
- `gamma_blast_detector.py` — 0DTE 14:00–15:08 IST gamma-squeeze detector
- `time_price_multi_layer_engine.py` — 1D→2H→30M→15M→5M confluence
- `india_order_flow_engine.py` — Lee-Ready CVD (the footprint engine provides CVD in the live path instead)
- `fyers_live_feed.py` — standalone WebSocket streamer (the orchestrator streams inline)

## Further reading

- `PLAYBOOK.md` — operations runbook: a normal day, the alert decoder, and what to do when something fails.
- `MARKET_PLAYBOOK.md` — market reference: levels, walls, Greeks, and the gamma blast (illustrative Black–Scholes numbers, not quotes).
- `terminal/README.md` — Jev Terminal setup and the engine-feed wiring.

## History

Built November–December 2026 as a fix-up of an engine whose live path could not trade (no bars reaching the signal engine, no authenticated client in the router, spot-priced orders, hardcoded expiry). The fixes landed as PRs #1–#33 — Fyers API login, Tuesday expiry, flat-chain GEX parsing, holiday-aware expiry, terminal auth and feed, the close job, Fyers data additions, the chain archive, FII/DII bias, the backtest replay, and Bull Score + rolling CVD. Git history holds the detail; this README describes the system as it is now.
