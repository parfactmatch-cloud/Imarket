"""
main_jev_orchestrator.py
Production Entry Point linking Ingestion, Auction Footprint, Multi-Timeframe Context, and Execution.

Fixes applied over v3.6 (see README "What was fixed"):
- 5-minute bars are accumulated and passed to the lag engine, so its
  trend/boundary checks can actually fire (previously it was always
  called with an empty history and could only return HOLD).
- The authenticated Fyers client is wired into the ExecutionRouter
  after login (previously it stayed None, so live execution was
  unreachable).
- Orders are priced off the *option premium* fetched from Fyers, not
  the NIFTY spot; stop-loss/targets are premium levels.
- Dealer gamma comes from IndiaGEXEngine on the live option chain,
  not a hardcoded constant; if the chain cannot be fetched, no
  signal is generated.
- Option symbols use the computed weekly (Tuesday) expiry, not a
  hardcoded "26NOV".
- A position monitor exits on stop-loss / targets and squares off
  before the close; /panic exits at the current market price.
- Risk controls (max daily loss, max trades/day, one open position,
  cash/balance checks) are enforced by the router.
- If historical levels cannot be fetched, trading is paused and an
  alert is sent instead of trading on stale hardcoded defaults.
- Shutdown is graceful: the state store is checkpointed and closed
  instead of os._exit(0).
"""

import logging
import os
import threading
import time
from dataclasses import asdict
from datetime import datetime, timedelta, timezone

from fyers_apiv3 import fyersModel
from fyers_apiv3.FyersWebsocket import data_ws

from config import (
    BAR_SECONDS,
    EARLY_TRIGGER_SECONDS,
    MONITOR_CHECK_SECONDS,
    SL_FRACTION,
    T1_FRACTION,
    T2_FRACTION,
    JevConfig,
    setup_logging,
)
from engine_state_store import EngineStateStore
from execution_broker_interface import ExecutionRouter
from expiry import next_weekly_expiry, option_symbol
from fyers_auth_automation import FyersAuthManager
from lag_neutralized_engine import LagNeutralizedEngine, FastBar
from advanced_auction_footprint_engine import AdvancedAuctionFootprintEngine
from market_data import (INDIA_VIX_SYMBOL, check_market_open,
                         compute_gex_snapshot, fetch_option_history,
                         get_batch_quotes, get_market_depth,
                         get_option_quote, spread_blocks_trade,
                         validate_weekly_symbol)
from position_monitor import PositionMonitor
from fii_dii import fetch_prev_day_fii_dii, format_fii_dii_line
from bull_score import compute_bull_score, format_bull_score_line
from rolling_cvd import (format_cvd_line, format_rolling_cvd_value,
                         summarise_cvd)
from telegram_remote_controller import TelegramController
from terminal_push import (build_engine_payload, push_engine_snapshot,
                           run_periodic_snapshot_push)

try:
    from mtf_profile_context_builder import MTFProfileContextBuilder, ProfileLevels
    MTF_AVAILABLE = True
except ImportError:
    MTF_AVAILABLE = False

logger = logging.getLogger(__name__)

# IST Timezone (UTC + 5:30)
IST = timezone(timedelta(hours=5, minutes=30))


def get_ist_now() -> datetime:
    return datetime.now(IST)


class LiveSessionTracker:
    """Whether this process ever observed the live session.

    Run #86 (7 Dec 2026) started at 19:46 IST, after the close, and
    ran its end-of-day sequence 8 seconds in on startup values: spot
    still the previous close, session CVD still 0. The market-close
    watcher is purely wall-clock driven, so it cannot tell a live
    session from a process that never saw one — this tracker can.
    """

    def __init__(self):
        self.live_tick_count = 0
        self.live_bars_completed = 0

    def note_spot_tick(self):
        self.live_tick_count += 1

    def note_bar_completed(self):
        self.live_bars_completed += 1

    @property
    def saw_live_data(self) -> bool:
        """True once at least one live spot tick or bar was observed."""
        return self.live_tick_count > 0 or self.live_bars_completed > 0


def is_after_market_close(now_ist: datetime, market_close_time: str) -> bool:
    """True when ``now_ist`` is at or past the configured close (HH:MM).

    A run that starts after the close — e.g. a schedule that fired
    hours late — has no session to run: it must exit before sending a
    System Online card or any end-of-day card. Unparseable config
    never blocks a run; it returns False.
    """
    try:
        hour, minute = (int(part) for part in market_close_time.split(":"))
    except (AttributeError, ValueError):
        return False
    return (now_ist.hour, now_ist.minute) >= (hour, minute)


def choose_eod_close(*, latest_ltp, pdc, live_tick_seen, history_bars):
    """Pick the close price for the end-of-day cards — or None to skip.

    Returns (close, source) where source is "history" (the last
    completed 5-minute bar from Fyers history), "live" (the last
    observed live tick), or None when there is no live data at all.
    The previous close is never a candidate: rendering PDC as the
    day's close is exactly how run #86 reported 25,698.90 (+0.00) on
    7 Dec 2026. A live tick at exactly PDC is a real observed price,
    so it may still be returned as "live" — the guard is the lack of
    any tick, not the value.
    """
    if not live_tick_seen:
        return None, None
    if history_bars:
        return float(history_bars[-1].close), "history"
    return float(latest_ltp), "live"


def sanitize_tg_text(text: str) -> str:
    """Removes Markdown characters that break Telegram API entity parsing."""
    return str(text).replace("_", " ").replace("*", "").replace("`", "")


def _fmt_level(value) -> str:
    """Format a price level for Telegram: whole strikes as ints, else 2dp."""
    if value is None:
        return "n/a"
    value = float(value)
    return f"{value:.0f}" if value == int(value) else f"{value:.2f}"


def _signal_alert_details(*, spot, imb_tag, ctx_tag, bar_delta, strike,
                          option_type, premium, expiry, sl, t1, t2, qty,
                          call_wall=None, put_wall=None, week_poc=None,
                          lot_size=75):
    """Rows for the NIFTY BUY/SELL SIGNAL Telegram card.

    Includes the stop-loss and targets, not just the premium, so the
    risk on the trade is visible in the message itself, plus the call
    wall, put wall and weekly POC the engine checked before signalling
    -- so the levels can be cross-checked against the live chain.
    Missing values print as "n/a" rather than being guessed.
    """
    lots = qty // lot_size if lot_size else 0
    qty_text = f"{qty} ({lots} lot{'s' if lots != 1 else ''})" if lots else str(qty)
    return [
        ("NIFTY Spot", f"{spot:,.2f}"),
        ("Setup", imb_tag),
        ("Context", ctx_tag),
        ("Bar Delta", f"{bar_delta:,}"),
        ("Strike", f"NIFTY {strike} {option_type}"),
        ("Premium", f"₹{premium:.2f}"),
        ("Expiry", expiry.strftime("%a %d %b %Y")),
        ("SL / T1 / T2", f"₹{sl:.2f} / ₹{t1:.2f} / ₹{t2:.2f}"),
        ("Qty", qty_text),
        ("Walls", f"C {_fmt_level(call_wall)} / P {_fmt_level(put_wall)}"),
        ("Week POC", _fmt_level(week_poc)),
    ]


def _profile_from_candles(candles):
    """Crude value-area proxy from a candle window (see README limits).

    This is NOT a volume-derived value area: VAH/VAL are the high/low
    inset by 15% of the range and POC is the midpoint. It is kept only
    because the MTF builder consumes it; do not treat it as a real
    volume profile.
    """
    high = max(float(c[2]) for c in candles)
    low = min(float(c[3]) for c in candles)
    rng = high - low
    return {
        "vah": round(high - (0.15 * rng), 2),
        "val": round(low + (0.15 * rng), 2),
        "poc": round((high + low) / 2.0, 2),
    }


def fetch_historical_levels(fyers_client):
    """
    Fetches actual PDH, PDL, PDC and Weekly/Monthly profile levels.

    Returns (levels, ok). ``ok`` is False when the history call fails
    or returns too few candles -- callers must NOT trade on the
    defaults in that case (see start_system).
    """
    levels = {
        "pdh": 24000.0, "pdl": 23800.0, "pdc": 23900.0,
        "week_vah": 24100.0, "week_val": 23750.0, "week_poc": 23920.0,
        "prev_week_vah": 24100.0, "prev_week_val": 23750.0, "prev_week_poc": 23920.0,
        "month_vah": 24300.0, "month_val": 23600.0, "month_poc": 23950.0,
        "prev_month_vah": 24300.0, "prev_month_val": 23600.0, "prev_month_poc": 23950.0,
    }
    try:
        today = get_ist_now()
        range_from = (today - timedelta(days=42)).strftime("%Y-%m-%d")
        range_to = today.strftime("%Y-%m-%d")
        data = {
            "symbol": "NSE:NIFTY50-INDEX",
            "resolution": "D",
            "date_format": "1",
            "range_from": range_from,
            "range_to": range_to,
            "cont_flag": "1",
        }
        response = fyers_client.history(data=data)
        candles = response.get("candles", [])
        # Fyers' daily history returns completed bars only until
        # today's bar exists (there is none before the 09:15 open, and
        # it may not appear mid-session either). The last candle is
        # "today" only when its date is today; otherwise it IS the last
        # completed day, and taking candles[-2] would silently use the
        # day before that -- 26 Nov 2026 ran all day on Mon 23 Nov's
        # levels this way (PDC 25,349.65 instead of 25,819.25).
        completed = candles
        if completed:
            try:
                last_date = datetime.fromtimestamp(
                    completed[-1][0], tz=IST).date()
            except (TypeError, ValueError, OverflowError, OSError):
                last_date = None
            if last_date == today.date():
                completed = completed[:-1]
        if len(completed) < 1:
            logger.error("Historical fetch returned only %d candles; levels unusable", len(candles))
            return levels, False

        prev_candle = completed[-1]
        levels["pdh"] = float(prev_candle[2])
        levels["pdl"] = float(prev_candle[3])
        levels["pdc"] = float(prev_candle[4])

        recent_week = completed[-5:] if len(completed) >= 5 else completed
        prev_week = completed[-10:-5] if len(completed) >= 10 else recent_week
        recent_month = completed[-20:] if len(completed) >= 20 else completed
        prev_month = completed[-41:-20] if len(completed) >= 41 else recent_month

        week = _profile_from_candles(recent_week)
        pweek = _profile_from_candles(prev_week)
        month = _profile_from_candles(recent_month)
        pmonth = _profile_from_candles(prev_month)
        for prefix, prof in (("week", week), ("prev_week", pweek),
                             ("month", month), ("prev_month", pmonth)):
            levels[f"{prefix}_vah"] = prof["vah"]
            levels[f"{prefix}_val"] = prof["val"]
            levels[f"{prefix}_poc"] = prof["poc"]

        logger.info("[Levels] Real Nifty Levels -> PDH: %s, PDL: %s, Week POC: %s",
                    levels["pdh"], levels["pdl"], levels["week_poc"])
        return levels, True
    except Exception as exc:
        logger.error("[Levels] Historical fetch failed: %s", exc)
        return levels, False


def fetch_5m_history(fyers_client):
    """Seed today's completed 5-minute bars from Fyers history.

    Returns a list of FastBar (possibly empty). An empty list is a
    safe outcome: the lag engine then returns HOLD until 12 bars have
    accumulated live.
    """
    bars = []
    try:
        today = get_ist_now().strftime("%Y-%m-%d")
        response = fyers_client.history(data={
            "symbol": "NSE:NIFTY50-INDEX",
            "resolution": "5",
            "date_format": "1",
            "range_from": today,
            "range_to": today,
            "cont_flag": "1",
        })
        for candle in response.get("candles", []):
            ts, open_p, high_p, low_p, close_p, volume = candle[:6]
            ts_str = datetime.fromtimestamp(ts, tz=IST).strftime("%H:%M")
            bars.append(FastBar(ts_str, float(open_p), float(high_p), float(low_p),
                                float(close_p), int(volume), BAR_SECONDS))
        logger.info("Seeded %d completed 5-minute bars from history", len(bars))
    except Exception as exc:
        logger.warning("5-minute history seed failed (starting empty): %s", exc)
    return bars


def _wait_for_shutdown(shutdown_event, poll_seconds=5):
    """Block until the market-close watcher signals shutdown.

    ``FyersDataSocket.connect()`` returns immediately after spawning the
    socket thread, so without this wait the main thread falls through to
    the ``finally`` that closes the state store — about a second after
    starting — while ticks are still arriving. Waiting here keeps the
    session (and the database) alive until 15:30 IST.
    """
    while not shutdown_event.is_set():
        shutdown_event.wait(poll_seconds)


def _close_fyers_socket(ws):
    """Close a FyersDataSocket with the method fyers-apiv3 actually has.

    The socket has no ``close`` method — its shutdown method is
    ``close_connection`` (fyers-apiv3 3.2.1), which closes the WebSocket,
    joins the socket/message/ping threads and stops the keep-alive loop.
    The old code looked up ``close``, found nothing, and silently closed
    nothing, so the job never exited. Falls back to ``close`` for other
    socket objects, and never raises.
    """
    if ws is None:
        return
    for name in ("close_connection", "close"):
        close_fn = getattr(ws, name, None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception as exc:
                logger.warning("WebSocket close failed: %s", exc)
            return


def _is_closed_database_error(msg):
    """True when a socket error means the state store is already closed.

    sqlite3 raises "Cannot operate on a closed database" when a tick
    arrives after the store was closed. Nothing can be salvaged from that
    session, so the caller shuts down instead of looping on it.
    """
    return "closed database" in str(msg).lower()


class LegTickTracker:
    """Latest price + current-bar ticks for subscribed option legs.

    The Data Socket carries no OI/IV/Greeks, so legs are tracked for
    pricing only: the latest LTP feeds the quote path, and each
    5-minute bar closes into a per-leg FastBar. The REST chain poll
    stays the source for GEX (step 2, 25 Nov 2026).
    """

    def __init__(self):
        self.state = {}  # symbol -> {"ltp","bid","ask","at","ticks"}
        self.bars = {}   # symbol -> [FastBar] (last 100 each)

    def track(self, symbol, ltp, bid, ask, qty, now=None):
        """Record one leg tick. Unknown symbols are ignored: only legs
        the engine subscribed to are tracked."""
        state = self.state.setdefault(
            symbol, {"ltp": ltp, "bid": ltp, "ask": ltp,
                     "at": 0.0, "ticks": []})
        state["ltp"] = float(ltp)
        state["bid"] = float(bid)
        state["ask"] = float(ask)
        state["at"] = time.time() if now is None else now
        state["ticks"].append((float(ltp), int(qty)))
        if len(state["ticks"]) > 1000:
            del state["ticks"][:-1000]

    def latest_ltp(self, symbol, max_age_seconds=120, now=None):
        """Fresh socket LTP for ``symbol``, or None when absent/stale.

        Staleness matters: a socket that dropped mid-session must not
        keep serving its last price. Callers fall back to REST quotes.
        """
        state = self.state.get(symbol)
        if not state:
            return None
        at = state["at"]
        now = time.time() if now is None else now
        if now - at > max_age_seconds:
            return None
        return state["ltp"]

    def flush_bar(self, fast_bar: FastBar):
        """Close one 5-minute bar per leg that ticked; clears tick lists."""
        for symbol, state in self.state.items():
            ticks = state["ticks"]
            if not ticks:
                continue
            prices = [t[0] for t in ticks]
            bars = self.bars.setdefault(symbol, [])
            bars.append(FastBar(
                timestamp=fast_bar.timestamp, open=prices[0],
                high=max(prices), low=min(prices), close=prices[-1],
                volume=sum(t[1] for t in ticks),
                elapsed_seconds=fast_bar.elapsed_seconds))
            if len(bars) > 100:
                del bars[:-100]
            state["ticks"] = []
            logger.debug("Leg bar %s: %d ticks, close %.2f",
                         symbol, len(prices), prices[-1])


def _run_streaming_session(ws, shutdown_event, state_store):
    """Run the live socket session until the close watcher shuts it down.

    ``connect()`` spawns the socket thread and returns at once; the wait
    below is what keeps the process (and the state store) alive for the
    session instead of ending about a second after starting.
    """
    # The SDK only marks its socket thread a daemon when write_to_file is
    # set, which we do not use — so mark it daemon here. Then the process
    # can exit even if the socket's own close ever fails to stop it.
    ws.background_flag = True
    try:
        ws.connect()
        _wait_for_shutdown(shutdown_event)
    finally:
        # Close the socket first so no more ticks arrive, then the store.
        # (The close watcher does the same at 15:30 IST; this covers a
        # shutdown triggered another way, e.g. the closed-database guard
        # in on_error. A second close is a no-op.)
        _close_fyers_socket(ws)
        # Graceful shutdown: flush/close the DB instead of os._exit(0).
        shutdown_event.set()
        state_store.close()
        logger.info(">>> Jev Engine lifecycle finished.")


def start_system():
    config = JevConfig.from_env()
    setup_logging(config.log_level)
    logger.info("=" * 60)
    logger.info(">>> Jev Engine (Auction + Footprint + MTF Live) Starting...")
    logger.info("=" * 60)
    logger.info("Mode: %s", "Paper Mode" if config.paper_mode else "Live Real Funds")

    # 1. Fetch Credentials from Environment Variables / GitHub Secrets
    fyers_client_id = os.environ.get("FYERS_APP_ID", "").strip()
    fyers_secret_key = os.environ.get("FYERS_SECRET_KEY", "").strip()
    fyers_id = os.environ.get("FYERS_ID", "").strip()
    fyers_pin = os.environ.get("FYERS_PIN", "").strip()
    fyers_totp_key = os.environ.get("FYERS_TOTP_KEY", "").strip()

    telegram_bot_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    telegram_chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

    # 2. Initialize State Store & Execution Router
    state_store = EngineStateStore("engine_state.db")
    router = ExecutionRouter(
        fyers_client=None, state_store=state_store,
        paper_mode=config.paper_mode, config=config,
    )
    shutdown_event = threading.Event()

    # 3. Setup Telegram Controller
    tg = TelegramController(
        bot_token=telegram_bot_token,
        chat_id=telegram_chat_id,
        state_store=state_store,
        router=router,
    )
    if tg.bot:
        tg_thread = threading.Thread(target=tg.run_polling, daemon=True)
        tg_thread.start()

    mode_label = "Paper Mode" if config.paper_mode else "Live Real Funds"

    # 4. Generate/Retrieve Daily Fyers Access Token
    token = os.environ.get("FYERS_ACCESS_TOKEN", "").strip()
    if not token and fyers_client_id and fyers_totp_key:
        try:
            auth_mgr = FyersAuthManager(
                client_id=fyers_client_id,
                secret_key=fyers_secret_key,
                redirect_uri="https://trade.fyers.in/api-login/redirect-uri/index.html",
                fyers_id=fyers_id,
                pin=fyers_pin,
                totp_key=fyers_totp_key,
            )
            token = auth_mgr.get_valid_token()
            logger.info("[Auth] Fyers access token secured successfully.")
        except Exception as exc:
            clean_err = sanitize_tg_text(str(exc))[:140]
            logger.error("[Auth Error] Failed to generate token: %s", exc)
            tg.send_alert("Auth Error", f"Token generation failed: {clean_err}")

    # 5. Connect Live Stream if Token is Available
    if token:
        fyers = fyersModel.FyersModel(client_id=fyers_client_id, token=token, is_async=False, log_path="")
        # Wire the authenticated client into the router (fix: it used
        # to stay None forever, making live execution unreachable).
        router.set_fyers_client(fyers)
        # Quote path (steps 2+3): the live socket's leg tick first
        # (fresh within 2 minutes), then one batch-quotes call for the
        # leg + spot + VIX, then the single-symbol quote. The leg
        # tracker is created below, after the expiry is known, so it
        # is reached through a holder filled in at that point.
        leg_holder = {"tracker": None}

        def quote_fn(sym: str):
            tracker = leg_holder["tracker"]
            if tracker is not None:
                fresh = tracker.latest_ltp(sym)
                if fresh is not None:
                    return fresh
            batch = get_batch_quotes(
                fyers, [sym, "NSE:NIFTY50-INDEX", INDIA_VIX_SYMBOL])
            if sym in batch:
                logger.debug("Quote for %s from batch quotes (socket stale)", sym)
                return batch[sym]
            return get_option_quote(fyers, sym)

        router.set_quote_fn(quote_fn)
        # Pre-trade depth check (step 5): the broker asks the live
        # order book for the exact leg at signal time.
        router.set_depth_fn(lambda sym: get_market_depth(fyers, sym))

        # Market-status gate (step 6): do not start a session when
        # Fyers positively reports the market closed (a late-scheduled
        # run, a holiday the cron did not skip). Unknown status never
        # blocks a run — it only warns.
        status, detail = check_market_open(fyers)
        if status == "closed":
            logger.error("Market is closed (%s); engine idle", detail)
            tg.send_alert("Market Closed -- Engine Idle",
                          f"Fyers reports the market closed ({detail}). "
                          "No trades today.")
            state_store.close()
            return
        if status == "unknown":
            logger.warning("Market status unknown (%s); proceeding", detail)
        else:
            logger.info("Market status: %s", detail)

        # Post-close startup guard: a run that starts after the close
        # has no session to run. The market-status gate above cannot
        # catch this — at 19:46 on 7 Dec 2026 it returned "unknown"
        # (no NSE NORMAL session row exists after the close) and run
        # #86 proceeded, then ran its end-of-day sequence 8 seconds
        # later on startup values. Exit before the System Online card
        # and before the close watcher can send any end-of-day card.
        if is_after_market_close(get_ist_now(), config.market_close_time):
            logger.error("Started after market close (%s IST); exiting "
                         "without a session", config.market_close_time)
            tg.send_alert(
                "Late Start -- No Session",
                f"Engine started after the {config.market_close_time} IST "
                "market close (late schedule); no session was run and no "
                "end-of-day cards were sent.")
            state_store.close()
            return

        levels, levels_ok = fetch_historical_levels(fyers)
        if not levels_ok:
            # Never trade on stale hardcoded defaults. Pause and alert.
            state_store.set_system_flag("SYSTEM_PAUSED", "1")
            tg.send_alert(
                "Levels Unavailable -- Trading Paused",
                "Historical levels could not be fetched from Fyers. "
                "No trades will be placed on stale defaults.",
            )
            logger.error("Historical levels unavailable; trading paused, shutting down")
            state_store.close()
            return
        pdh, pdl, pdc = levels["pdh"], levels["pdl"], levels["pdc"]

        mtf_builder = None
        if MTF_AVAILABLE:
            mtf_builder = MTFProfileContextBuilder(
                prev_month=ProfileLevels(levels["prev_month_vah"], levels["prev_month_val"], levels["prev_month_poc"], []),
                current_month=ProfileLevels(levels["month_vah"], levels["month_val"], levels["month_poc"], []),
                prev_week=ProfileLevels(levels["prev_week_vah"], levels["prev_week_val"], levels["prev_week_poc"], []),
                current_week=ProfileLevels(levels["week_vah"], levels["week_val"], levels["week_poc"], []),
                daily_profile=ProfileLevels(pdh, pdl, pdc, []),
            )

        # Expiry is computed before the startup card so the card can show it.
        expiry = next_weekly_expiry(now=get_ist_now(), override=config.expiry_override)
        logger.info("Weekly expiry in use: %s", expiry.isoformat())

        # FII/DII morning bias (display-only, fail-open): one fetch at
        # startup, never inside the trading loop. NSE first, NSDL FPI
        # as fallback; if both fail the card shows unknown.
        fii_dii = None
        try:
            fii_dii = fetch_prev_day_fii_dii()
        except Exception as exc:  # never block startup on a bias label
            logger.warning("FII/DII fetch failed: %s", exc)
        if fii_dii is not None:
            logger.info("FII/DII (prev day): FII %s Cr / DII %s Cr",
                        fii_dii["fii_net_cr"], fii_dii["dii_net_cr"])
        else:
            logger.info("FII/DII unavailable; card will show unknown")

        # Bull Score (morning, display-only, fail-open): one GEX
        # snapshot at startup — the same live chain the loop polls
        # every 60 s, so one extra call on the 5,000/day budget —
        # scored from the levels, FII/DII and that snapshot. Spot
        # here is the prev close, so the spot-range component reads
        # where the prev close sat in yesterday's range. The score
        # is frozen for the day, like the FII/DII morning bias; it
        # never influences a signal. No GEX -> components drop out
        # and the score reads unknown (never a mid value).
        bull_score = None
        try:
            _morning_gex = compute_gex_snapshot(fyers, pdc, expiry,
                                                archive=True)
        except Exception as exc:  # never block startup on a label
            logger.warning("Morning GEX fetch failed: %s", exc)
            _morning_gex = None
        try:
            bull_score = compute_bull_score(
                spot=pdc, pdh=pdh, pdl=pdl,
                gex_snapshot=_morning_gex, fii_dii=fii_dii)
        except Exception as exc:  # never block startup on a label
            logger.warning("Bull Score failed: %s", exc)
            bull_score = None
        if bull_score is not None:
            logger.info("Bull Score (morning): %s/100 %s",
                        bull_score["score"], bull_score["label"])
        else:
            logger.info("Bull Score unavailable; card will show unknown")

        tg.send_card(
            "System Online (Live Feed)",
            [
                ("Prev close", f"{pdc:,.2f}"),
                ("PDH / PDL", f"{pdh:,.2f} / {pdl:,.2f}"),
                ("Week POC", _fmt_level(levels["week_poc"])),
                ("FII/DII (prev day)", format_fii_dii_line(fii_dii)),
                ("Bull Score (morning)", format_bull_score_line(bull_score)),
                # No bars have completed at startup: session CVD is 0
                # (a real measured zero) and the 60m rolling value is
                # unknown, never 0.
                ("CVD — session / 60m", format_cvd_line(0, [])),
                ("Mode", mode_label),
                ("Expiry", expiry.strftime("%a %d %b %Y")),
            ],
        )

        lag_engine = LagNeutralizedEngine(pdh=pdh, pdl=pdl, pdc=pdc)
        fp_engine = AdvancedAuctionFootprintEngine(tick_size=0.05, imbalance_ratio=3.0, stacked_count=3)
        monitor = PositionMonitor(state_store, router, quote_fn=quote_fn, config=config)

        # Step 2: leg subscriptions. The ATM CE/PE legs are subscribed
        # at session start; the traded leg is added when a position
        # opens (see _buy_option). Spot + 2 ATM legs + 1 traded leg
        # stays far under the 100-symbol Standard socket cap.
        atm_strike_start = round(pdc / 50) * 50
        subscribed_legs = {
            option_symbol("NIFTY", expiry, atm_strike_start, "CE"),
            option_symbol("NIFTY", expiry, atm_strike_start, "PE"),
        }
        leg_tracker = LegTickTracker()
        leg_holder["tracker"] = leg_tracker

        # Step 4: seed option-premium bars for the ATM legs (history
        # with oi_flag=1) and compute premium VWAP/ATR. A failure here
        # only loses the seed stats — the spot bars still seed.
        option_seed = {}
        for leg_sym in sorted(subscribed_legs):
            seed = fetch_option_history(fyers, leg_sym)
            if seed is not None:
                option_seed[leg_sym] = seed


        bar_ticks = []
        bars_5m_history = fetch_5m_history(fyers)
        bar_start_time = time.time()
        last_heartbeat_time = time.time()
        last_monitor_time = time.time()
        latest_ltp = pdc
        # Live-session tracker: the end-of-day sequence is gated on
        # this (see market_close_watcher). Without it, a process that
        # never saw a tick reports the previous close as the close.
        session_tracker = LiveSessionTracker()
        early_triggered_this_bar = False
        ws_holder = {"ws": None}
        gex_cache = {"value": None, "at": 0.0}  # caches the GEXSnapshot

        def get_gex_snapshot(spot: float):
            """Cached GEX snapshot; None when the chain cannot be fetched.

            Re-fetched every config.gex_poll_seconds (60 s): ~375
            calls/day on the Standard plan's 5,000/day data budget.
            Every fetched chain is archived (step 4).
            """
            if time.time() - gex_cache["at"] < config.gex_poll_seconds and gex_cache["at"] != 0.0:
                return gex_cache["value"]
            value = compute_gex_snapshot(fyers, spot, expiry, archive=True)
            gex_cache["value"] = value
            gex_cache["at"] = time.time()
            if value is None:
                logger.warning("Dealer gamma unavailable; signals will be HOLD until it is")
            return value

        wide_gex_cache = {"value": None, "at": 0.0}

        def get_wide_gex_snapshot(spot: float):
            """Second, slower poll (step 7): strikecount=50, next expiry.

            ~75 calls/day on top of the narrow poll — inside the
            Standard 5,000/day budget. Context only: it never gates a
            signal; it is logged and shown on the playbook card.
            """
            if time.time() - wide_gex_cache["at"] < 300 and wide_gex_cache["at"] != 0.0:
                return wide_gex_cache["value"]
            next_expiry = next_weekly_expiry(now=expiry + timedelta(days=1))
            value = compute_gex_snapshot(fyers, spot, next_expiry,
                                         strikecount=50, archive=True)
            wide_gex_cache["value"] = value
            wide_gex_cache["at"] = time.time()
            if value is not None:
                logger.info("Wide GEX (expiry %s): net_dex=%.2f call_wall=%.0f "
                            "put_wall=%.0f max_pain=%.0f pcr=%.2f",
                            next_expiry.isoformat(), value.net_gex,
                            value.call_wall, value.put_wall,
                            value.max_pain, value.pcr)
            return value

        def get_dealer_net_dex(spot: float):
            """Cached GEX; None when the chain cannot be fetched (no signal)."""
            snapshot = get_gex_snapshot(spot)
            return float(snapshot.net_gex) if snapshot is not None else None

        def _push_to_terminal(spot: float) -> None:
            """Send this bar's Fyers snapshot to the Jev Terminal.

            Silent no-op unless JEV_TERMINAL_URL is set. A failed push
            never interrupts the run: it logs a warning and the terminal
            keeps its last snapshot (its Yahoo fallback).
            """
            if not config.terminal_url:
                return
            try:
                gex = get_gex_snapshot(spot)
                # Rolling CVD is recomputed fresh on every push from
                # the footprint engine's completed bars; the Bull
                # Score is the frozen morning value. Both display-only.
                cvd_summary = summarise_cvd(
                    session_cvd=fp_engine.running_cvd,
                    bars=fp_engine.historical_bars)
                payload = build_engine_payload(
                    spot=spot, pdh=pdh, pdl=pdl, pdc=pdc,
                    week_poc=levels.get("week_poc"),
                    gex_snapshot=gex, expiry=expiry,
                    bars=bars_5m_history, trading_date=get_ist_now().date(),
                    fii_dii=fii_dii, bull_score=bull_score,
                    cvd=cvd_summary,
                    # The close job reads open positions from this
                    # snapshot: the engine's SQLite store does not
                    # survive to the next Actions job.
                    positions=[asdict(p) for p in
                               state_store.load_open_positions().values()],
                )
                ok, err = push_engine_snapshot(
                    config.terminal_url, config.terminal_token, payload)
                if ok:
                    # INFO, not DEBUG: on 7 Dec 2026 the run log could
                    # not show whether run #85 ever pushed — the only
                    # success line was a debug line, invisible at the
                    # workflow's INFO level. One line per push is the
                    # audit trail the close job's lifeline needs.
                    logger.info("Pushed engine snapshot to terminal (spot %s)", spot)
                else:
                    logger.warning("Terminal push failed: %s", err)
            except Exception as exc:  # never break the live loop for the terminal
                logger.warning("Terminal push failed: %s", exc)

        def finish_bar(fast_bar: FastBar):
            nonlocal bar_ticks, bar_start_time, early_triggered_this_bar
            bars_5m_history.append(fast_bar)
            if len(bars_5m_history) > 100:
                del bars_5m_history[:-100]
            bar_ticks.clear()
            bar_start_time = time.time()
            early_triggered_this_bar = False
            session_tracker.note_bar_completed()
            leg_tracker.flush_bar(fast_bar)
            # Wide-chain poll (step 7): cached at 5 min, so this call
            # is a no-op on most bars.
            get_wide_gex_snapshot(fast_bar.close)
            _push_to_terminal(fast_bar.close)

        def _premium_levels(premium: float):
            sl = round(premium * SL_FRACTION, 2)
            t1 = round(premium * T1_FRACTION, 2)
            t2 = round(premium * T2_FRACTION, 2)
            return sl, t1, t2

        def _buy_option(option_type: str, fast_bar: FastBar, fp_bar, mtf_context, tag: str):
            nonlocal early_triggered_this_bar
            atm_strike = round(fast_bar.close / 50) * 50
            symbol = option_symbol("NIFTY", expiry, atm_strike, option_type)
            # Price off the OPTION premium, never the NIFTY spot: the
            # socket's live leg tick first, batch quotes, then a single
            # REST quote (see quote_fn above).
            premium = quote_fn(symbol)
            if premium is None:
                logger.error("No option quote for %s; trade skipped", symbol)
                tg.send_alert("Quote Unavailable", f"No quote for {symbol}; trade skipped.")
                return
            sl, t1, t2 = _premium_levels(premium)
            imb_tag = tag
            ctx_tag = mtf_context.get("bias", "BREAKOUT")
            # Same cached snapshot the signal decision used, so the walls
            # printed are the walls the trade was judged against.
            snapshot = get_gex_snapshot(fast_bar.close)
            # Spread filter (step 1): the chain's own bid/ask on the ATM
            # leg. A spread wider than the config threshold means the
            # quote cannot be trusted for an entry; skip the trade.
            # A 0.0 spread means the chain carried no bid/ask -- unknown,
            # not a zero spread -- so it never blocks here; the broker's
            # live depth check (step 5) is the guard for that case.
            spread = 0.0
            if snapshot is not None:
                spread = (snapshot.atm_call_spread if option_type == "CE"
                          else snapshot.atm_put_spread)
            if spread_blocks_trade(spread, config.max_option_spread_rs):
                logger.warning("[Veto] %s spread Rs %.2f > max Rs %.2f; trade skipped",
                              symbol, spread, config.max_option_spread_rs)
                tg.send_alert("Spread Too Wide",
                              f"{symbol} spread Rs {spread:.2f} > "
                              f"Rs {config.max_option_spread_rs:.2f}; trade skipped.")
                return
            # Symbol validation (step 6): the built symbol must match
            # an expiry Fyers lists and a strike on the fetched chain.
            # The formatted symbol stands when there is nothing to
            # check against (no snapshot), so this never blocks on a
            # missing feed — only on a positive mismatch.
            ok, why = validate_weekly_symbol(snapshot, symbol, expiry, atm_strike)
            if not ok:
                logger.error("Symbol validation failed for %s: %s; trade skipped",
                             symbol, why)
                tg.send_alert("Symbol Validation Failed",
                              f"{symbol}: {sanitize_tg_text(why)}; trade skipped.")
                return
            tg.send_card(
                f"NIFTY {'BUY' if option_type == 'CE' else 'SELL'} SIGNAL",
                _signal_alert_details(
                    spot=fast_bar.close, imb_tag=imb_tag, ctx_tag=ctx_tag,
                    bar_delta=fp_bar.bar_delta, strike=atm_strike,
                    option_type=option_type, premium=premium,
                    expiry=expiry, sl=sl, t1=t1, t2=t2,
                    qty=config.lot_size,
                    call_wall=snapshot.call_wall if snapshot else None,
                    put_wall=snapshot.put_wall if snapshot else None,
                    week_poc=mtf_context.get("poc"),
                ),
                footer_extra=mode_label,
            )
            result = router.execute_buy(
                symbol=symbol, qty=config.lot_size, ltp=premium, sl=sl, t1=t1, t2=t2,
            )
            if result.status == "REJECTED":
                logger.warning("Buy rejected for %s: %s", symbol, result.reason)
                tg.send_alert("Order Rejected", f"{symbol}: {sanitize_tg_text(result.reason)}")
            else:
                early_triggered_this_bar = True
                _subscribe_leg(symbol)
                logger.info("Buy %s x%d @ premium %.2f status=%s",
                            symbol, config.lot_size, premium, result.status)

        def _subscribe_leg(symbol: str) -> None:
            """Subscribe one option leg on the live socket (step 2).

            Best-effort: a failed subscribe never blocks trading — the
            REST quote path still prices the leg.
            """
            if symbol in subscribed_legs:
                return
            subscribed_legs.add(symbol)
            ws = ws_holder["ws"]
            if ws is None:
                return
            try:
                ws.subscribe(symbols=[symbol], data_type="symbolUpdate")
                logger.info("[WS] Subscribed traded leg %s", symbol)
            except Exception as exc:
                logger.warning("[WS] Leg subscribe failed for %s: %s", symbol, exc)

        def evaluate_and_execute(elapsed_sec: int, is_early: bool):
            nonlocal bar_ticks, bar_start_time, early_triggered_this_bar

            if not bar_ticks:
                return

            prices = [t["ltp"] for t in bar_ticks]
            total_vol = sum(t["qty"] for t in bar_ticks)
            ts_str = get_ist_now().strftime("%H:%M")

            fast_bar = FastBar(
                timestamp=ts_str,
                open=prices[0], high=max(prices), low=min(prices),
                close=prices[-1], volume=total_vol, elapsed_seconds=elapsed_sec,
            )
            fp_bar = fp_engine.evaluate_bar(
                timestamp=ts_str, open_p=fast_bar.open, high_p=fast_bar.high,
                low_p=fast_bar.low, close_p=fast_bar.close, volume=total_vol,
            )

            if state_store.get_system_flag("SYSTEM_PAUSED", "0") == "1":
                if not is_early:
                    finish_bar(fast_bar)
                return

            # Check MTF Context & Chop Filter
            mtf_context = {}
            if mtf_builder:
                mtf_context = mtf_builder.evaluate_auction_context(fast_bar.close, get_ist_now())
                if mtf_context.get("is_chop_risk"):
                    logger.info("[Veto] Price %s is inside Weekly POC Chop Zone. Trade skipped.",
                                fast_bar.close)
                    if not is_early:
                        finish_bar(fast_bar)
                    return

            decision = lag_engine.evaluate_lag_free_execution(
                current_5m=fast_bar,
                bars_5m_history=bars_5m_history,
                dealer_net_dex=get_dealer_net_dex(fast_bar.close),
                cvd_delta=fp_bar.cumulative_delta,
            )

            # Bullish Breakout + Footprint Confirmation
            if decision["signal"] == "EARLY_BUY" and not early_triggered_this_bar:
                if fp_bar.is_buying_absorption:
                    logger.info("[Veto] Buying Absorption at %s. Fake breakout blocked.", fast_bar.high)
                elif fp_engine.is_single_time_framing(3, "DOWN"):
                    logger.info("[Veto] Active Single Time-Framing DOWN. Counter-buy blocked.")
                else:
                    imb_tag = (f"Stacked Buy: {len(fp_bar.stacked_buy_imbalances)} lvls"
                               if fp_bar.stacked_buy_imbalances else "CVD Confirmed")
                    _buy_option("CE", fast_bar, fp_bar, mtf_context, imb_tag)

            # Bearish Breakdown + Footprint Confirmation
            elif decision["signal"] == "EARLY_SELL" and not early_triggered_this_bar:
                if fp_bar.is_selling_absorption:
                    logger.info("[Veto] Selling Absorption at %s. Fake breakdown blocked.", fast_bar.low)
                elif fp_engine.is_single_time_framing(3, "UP"):
                    logger.info("[Veto] Active Single Time-Framing UP. Counter-sell blocked.")
                else:
                    imb_tag = (f"Stacked Sell: {len(fp_bar.stacked_sell_imbalances)} lvls"
                               if fp_bar.stacked_sell_imbalances else "CVD Confirmed")
                    _buy_option("PE", fast_bar, fp_bar, mtf_context, imb_tag)

            if not is_early:
                finish_bar(fast_bar)

        def on_message(message):
            nonlocal latest_ltp, last_heartbeat_time, last_monitor_time

            if not isinstance(message, dict):
                return
            ltp = message.get("ltp")
            if not ltp:
                return
            ltp = float(ltp)
            # Leg ticks are routed by symbol: they price the legs, and
            # must never feed the spot bars or CVD. A message without a
            # symbol is treated as the spot tick (the old behaviour).
            sym = message.get("symbol") or "NSE:NIFTY50-INDEX"
            if sym != "NSE:NIFTY50-INDEX":
                if sym in subscribed_legs:
                    leg_tracker.track(
                        sym, ltp,
                        message.get("bid", ltp), message.get("ask", ltp),
                        message.get("last_traded_qty", 1))
                return
            latest_ltp = ltp
            session_tracker.note_spot_tick()
            qty = int(message.get("last_traded_qty", 1))
            bid = float(message.get("bid", ltp))
            ask = float(message.get("ask", ltp))

            fp_engine.process_tick(ltp=ltp, qty=qty, best_bid=bid, best_ask=ask)
            bar_ticks.append({"ltp": ltp, "qty": qty})

            now_ts = time.time()
            elapsed = int(now_ts - bar_start_time)

            # Exit management: re-price open positions about once a minute.
            if (now_ts - last_monitor_time) >= MONITOR_CHECK_SECONDS:
                last_monitor_time = now_ts
                for action in monitor.check_positions():
                    tg.send_alert("Position Update", sanitize_tg_text(action))

            # 30-Minute Live Heartbeat Telemetry
            if (now_ts - last_heartbeat_time) >= 1800:
                last_heartbeat_time = now_ts
                change = latest_ltp - pdc
                tg.send_card(
                    "Engine Heartbeat",
                    [
                        ("NIFTY Spot", f"{latest_ltp:,.2f} ({change:+,.2f} vs prev close)"),
                        ("Running CVD", f"{fp_engine.running_cvd:,}"),
                        # Display-only rolling flow; the signal gate
                        # still reads the session CVD above, unchanged.
                        ("Rolling CVD (60m)", format_rolling_cvd_value(
                            summarise_cvd(session_cvd=fp_engine.running_cvd,
                                          bars=fp_engine.historical_bars))),
                        ("Status", "Active & Scanning"),
                    ],
                    footer_extra=mode_label,
                )

            if elapsed >= BAR_SECONDS:
                evaluate_and_execute(elapsed, is_early=False)
            elif elapsed >= EARLY_TRIGGER_SECONDS and not early_triggered_this_bar:
                evaluate_and_execute(elapsed, is_early=True)

        def on_error(msg):
            logger.error("[WS Error] %s", msg)
            # A closed database means the session is already over — the
            # store is only closed at shutdown. Stop here instead of
            # logging the same error forever: run #49 looped this
            # ~3x/second until GitHub's 6-hour timeout.
            if _is_closed_database_error(msg):
                shutdown_event.set()

        def on_close(msg):
            logger.info("[WS Closed] %s", msg)

        def on_open():
            logger.info("[WS Connected] Subscribing to NSE:NIFTY50-INDEX + ATM legs...")
            ws = ws_holder["ws"]
            if ws is not None:
                ws.subscribe(symbols=["NSE:NIFTY50-INDEX"] + sorted(subscribed_legs),
                             data_type="symbolUpdate")
                ws.keep_running()

        def _parse_hhmm(value: str):
            hour, minute = value.split(":")
            return int(hour), int(minute)

        def _send_playbook_card():
            """Post-market playbook: today's levels and tomorrow's plan, on Telegram.

            Run #56 (23 Nov 2026) ended with no levels and no playbook
            anywhere: GEX was zero so the terminal showed walls / max pain /
            PCR as n/a, and the only close message was Session Closed with
            spot and CVD. This card is the record of the day that survives
            even if the terminal restarts. It never raises: a failed card
            must not block shutdown.

            Run #86 (7 Dec 2026) is the opposite failure: the card was
            sent on startup values — the previous close rendered as
            "NIFTY Close" (+0.00) with session CVD 0. So this card is
            skipped outright when the session saw no live data, and its
            close comes from Fyers history (last completed 5-minute
            bar) when that is available, not from the startup value.
            """
            # No live session, no playbook: a card built on startup
            # values is worse than no card (see the docstring above).
            if not session_tracker.saw_live_data:
                logger.warning("No live session data; skipping Post-Market Playbook")
                return
            try:
                # Refresh the day from Fyers history: the last completed
                # 5-minute bar is the closest thing to the real close,
                # and it stays honest even if the socket died
                # mid-session. Falls back to the in-memory bars, then
                # to the last live tick — never to the previous close.
                fresh_bars = fetch_5m_history(fyers)
                day_bars = fresh_bars or bars_5m_history
                close, close_source = choose_eod_close(
                    latest_ltp=latest_ltp, pdc=pdc,
                    live_tick_seen=session_tracker.saw_live_data,
                    history_bars=day_bars)
                if close is None:
                    logger.warning("No live session data; skipping Post-Market Playbook")
                    return
                logger.info("Playbook close %.2f from %s", close, close_source)
                if day_bars:
                    today_high = max(b.high for b in day_bars)
                    today_low = min(b.low for b in day_bars)
                else:
                    today_high, today_low = pdh, pdl
                gex = None
                try:
                    gex = get_gex_snapshot(latest_ltp)
                except Exception as exc:
                    logger.warning("Playbook GEX read failed: %s", exc)
                change = close - pdc
                bias = "Bullish" if close >= pdc else "Bearish"
                if gex is not None:
                    walls = f"{gex.call_wall:,.0f} / {gex.put_wall:,.0f}"
                    pain = f"{gex.max_pain:,.0f} / {gex.pcr:.2f}"
                    flip = f"{gex.gamma_flip_level:,.2f} / {gex.market_regime}"
                    vix = (f"{gex.india_vix:.2f}" if gex.india_vix
                           else "n/a — not carried")
                else:
                    walls = pain = flip = "n/a — GEX unavailable"
                    vix = "n/a — GEX unavailable"
                # Next-week walls from the wide chain (step 7) and the
                # ATM premium VWAP/ATR seeded at the open (step 4).
                wide = None
                try:
                    wide = get_wide_gex_snapshot(latest_ltp)
                except Exception as exc:
                    logger.warning("Playbook wide-GEX read failed: %s", exc)
                if wide is not None:
                    next_expiry = next_weekly_expiry(now=expiry + timedelta(days=1))
                    wide_walls = (f"C {wide.call_wall:,.0f} / P {wide.put_wall:,.0f} "
                                  f"({next_expiry.strftime('%d %b')})")
                else:
                    wide_walls = "n/a — wide chain unavailable"
                vwap_parts = []
                for opt in ("CE", "PE"):
                    sym = option_symbol("NIFTY", expiry, atm_strike_start, opt)
                    seed = option_seed.get(sym)
                    if seed and seed.get("vwap") is not None:
                        part = f"{opt} ₹{seed['vwap']:.2f}"
                        if seed.get("atr") is not None:
                            part += f" (ATR ₹{seed['atr']:.2f})"
                        vwap_parts.append(part)
                vwap_row = (" / ".join(vwap_parts) if vwap_parts
                            else "n/a — no option history")
                playbook_rows = [
                    ("NIFTY Close", f"{close:,.2f} ({change:+,.2f} vs prev close)"),
                    ("Day range", f"{today_low:,.2f} - {today_high:,.2f}"),
                    ("Call wall / Put wall", walls),
                    ("Max pain / PCR", pain),
                    ("Gamma flip / Regime", flip),
                    ("India VIX", vix),
                    ("Next week walls", wide_walls),
                    ("ATM premium VWAP", vwap_row),
                    ("Tomorrow PDH / PDL", f"{today_high:,.2f} / {today_low:,.2f}"),
                    ("Tomorrow PDC / Bias", f"{close:,.2f} / {bias}"),
                    ("Next expiry", expiry.strftime("%a %d %b %Y")),
                ]
                if fii_dii is not None:
                    # Display-only morning bias, kept on the record card.
                    playbook_rows.append(
                        ("FII/DII (prev day)", format_fii_dii_line(fii_dii)))
                # Same frozen morning Bull Score as the System Online
                # card, plus the day's session vs 60m rolling CVD.
                # Both display-only; neither touched any signal.
                playbook_rows.append(
                    ("Bull Score (morning)",
                     format_bull_score_line(bull_score)))
                playbook_rows.append(
                    ("CVD — session / 60m",
                     format_cvd_line(fp_engine.running_cvd,
                                     fp_engine.historical_bars)))
                tg.send_card(
                    "Post-Market Playbook",
                    playbook_rows,
                    footer_extra=mode_label,
                )
            except Exception as exc:
                logger.warning("Post-market playbook failed: %s", exc)

        # Market Close Watcher: square off, then shut down gracefully.
        def market_close_watcher():
            sq_hour, sq_min = _parse_hhmm(config.square_off_time)
            cl_hour, cl_min = _parse_hhmm(config.market_close_time)
            squared_off = False
            no_live_logged = False
            while not shutdown_event.is_set():
                now_ist = get_ist_now()
                if not squared_off and (now_ist.hour, now_ist.minute) >= (sq_hour, sq_min):
                    squared_off = True
                    if not session_tracker.saw_live_data:
                        # Run #86: started after the close, never saw a
                        # tick. A square-off card from a process that
                        # never traded is noise, not information.
                        if not no_live_logged:
                            logger.warning("No live session data; skipping "
                                           "end-of-day square-off card")
                            no_live_logged = True
                    else:
                        actions = monitor.square_off_all()
                        if actions:
                            rows = [("Status", "All open positions closed at market")]
                            rows += [("Closed", a) for a in actions]
                        else:
                            rows = [("Positions", "No open positions to square off")]
                        tg.send_card("End-of-Day Square-Off", rows, footer_extra=mode_label)
                        logger.info("End-of-day square-off done: %s", actions)
                if (now_ist.hour, now_ist.minute) >= (cl_hour, cl_min):
                    if not session_tracker.saw_live_data:
                        # Run #86: the watcher is purely wall-clock
                        # driven, so a process that started after the
                        # close would send Session Closed + Playbook on
                        # startup values (spot = previous close, CVD
                        # 0). Skip both cards and shut down quietly.
                        logger.warning("No live session data; skipping end-of-day cards")
                        try:
                            _close_fyers_socket(ws_holder["ws"])
                        finally:
                            shutdown_event.set()
                        break
                    tg.send_card(
                        "Session Closed",
                        [
                            ("Final NIFTY Spot", f"{latest_ltp:,.2f}"),
                            ("Session CVD", f"{fp_engine.running_cvd:,}"),
                            ("Rolling CVD (60m)", format_rolling_cvd_value(
                                summarise_cvd(
                                    session_cvd=fp_engine.running_cvd,
                                    bars=fp_engine.historical_bars))),
                            ("Market close", "3:30 PM IST"),
                        ],
                        footer_extra=mode_label,
                    )
                    # Playbook + one final terminal push, so the day's
                    # levels reach the user and the terminal even when
                    # the session had no signals: run #56 ended with
                    # neither. Neither step may block shutdown.
                    _send_playbook_card()
                    _push_to_terminal(latest_ltp)
                    # Close the socket BEFORE signalling shutdown: no more
                    # ticks may arrive once the main thread closes the
                    # state store. (The old code set the event first and
                    # then called ws.close(), which does not exist on
                    # FyersDataSocket, so the database was closed under a
                    # live socket and nothing ever shut the job down.)
                    try:
                        _close_fyers_socket(ws_holder["ws"])
                    finally:
                        shutdown_event.set()
                    break
                shutdown_event.wait(30)
            # If the loop ended without the close block above (shutdown was
            # requested another way), still try to close the socket. A
            # second close is a no-op: close_connection returns at once
            # once the socket is already closed.
            _close_fyers_socket(ws_holder["ws"])

        threading.Thread(target=market_close_watcher, daemon=True).start()

        # Periodic terminal snapshots: the close job reads the engine's
        # open positions from the terminal, and the engine used to push
        # only at startup and on completed bars — run #85 pushed
        # nothing usable in 6 hours, so the 15:13 close job found no
        # snapshot at all. A timer push every few minutes keeps a fresh
        # snapshot on the terminal even when the socket is quiet; a
        # process killed by the 6-hour cap cannot push at shutdown, so
        # the snapshot must already be there.
        threading.Thread(
            target=run_periodic_snapshot_push,
            args=(shutdown_event,
                  lambda: _push_to_terminal(latest_ltp),
                  config.terminal_push_seconds),
            daemon=True,
        ).start()

        logger.info("[Streaming] Connecting to live Fyers WebSocket feed...")
        full_token = f"{fyers_client_id}:{token}"
        ws = data_ws.FyersDataSocket(
            access_token=full_token,
            log_path="",
            litemode=False,
            write_to_file=False,
            on_connect=on_open,
            on_close=on_close,
            on_error=on_error,
            on_message=on_message,
        )
        ws_holder["ws"] = ws
        # First terminal push: seeded bars + last known spot, so the
        # terminal shows Fyers data from the start of the session.
        _push_to_terminal(bars_5m_history[-1].close if bars_5m_history else latest_ltp)
        _run_streaming_session(ws, shutdown_event, state_store)

    else:
        # No live token: do NOT trade. The old fallback loop ran mock
        # bars and could send genuine-looking Telegram "Signal Triggered"
        # alerts and paper trades from fake data. Now it only waits,
        # alerting once that the engine is idle.
        tg.send_alert(
            "System Online (No Live Token)",
            f"Jev Engine started in {mode_label} with no Fyers token. "
            "Engine is idle: no signals, no trades.",
        )
        logger.warning("[Fallback] No live token; engine idle (no mock trading)")
        try:
            max_iterations = int(os.environ.get("MAX_ITERATIONS", "10"))
            for _ in range(max_iterations):
                if shutdown_event.is_set():
                    break
                time.sleep(1)
        except KeyboardInterrupt:
            tg.send_alert("System Shutdown", "Jev Engine manually terminated.")
        finally:
            state_store.close()
            logger.info(">>> Jev Engine lifecycle finished.")


if __name__ == "__main__":
    start_system()
