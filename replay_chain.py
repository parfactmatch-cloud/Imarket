"""
replay_chain.py — Backtest replay for the Jev Engine (read-only tool).

Replays one trading day from a retained chain archive
(``chain_archive/chain_YYYY-MM-DD.jsonl``, written by
``market_data.archive_chain_snapshot`` and kept as an Actions artifact
since PR #29) and measures what the live engine *would* have done:
how often the six signal conditions align, what the ATM leg did next,
and the expectancy of the exit rules.

This tool never touches live logic: it imports the engine's own
modules and re-runs them on archived data. It places no orders, makes
no network calls, and writes nothing except an optional JSON summary.

What the archive actually contains (read from
``market_data.archive_chain_snapshot`` — one JSON object per line,
~1-minute cadence from the 60 s GEX poll):

    ts, trading_date, expiry, spot, vix,
    call_wall, put_wall, max_pain, pcr, pcr_oi_change,
    strikes[]: strike, call_oi, put_oi, call_oich, put_oich,
        call_iv, put_iv, call_ltp, put_ltp, call_bid, put_bid,
        call_ask, put_ask, call_gamma, put_gamma, call_delta,
        put_delta, call_volume, put_volume

What the archive does NOT contain, and how the replay copes:

* No 5-minute spot bars — rebuilt from the per-minute ``spot``
  values (open/high/low/close per 5-minute window anchored 09:15 IST).
  Spot volume is not archived, so rebuilt bars carry volume 0.
* No tick / order-flow data — the CVD condition (session cumulative
  CVD) and the footprint vetoes (absorption, single time-framing)
  cannot be replayed. Signals reported here pass the five replayable
  conditions; they are CANDIDATE signals — the live engine would
  additionally require CVD in the same direction and no footprint
  veto, so the true live signal count is <= the count here. CVD and
  footprint vetoes are listed as "not measurable", never faked.
* No PDC / PDH / PDL / weekly POC — the archive holds only intraday
  snapshots. They are derived from PRIOR-DAY archive files passed
  with ``--prior`` (PDC = last spot of the prior day; PDH/PDL =
  that day's spot high/low; weekly POC = midpoint of the 5-day spot
  range, exactly as ``_profile_from_candles`` computes it), or given
  directly with ``--pdc`` / ``--poc``. With neither, bias and chop
  are reported "not evaluated" and no signal can fire.
* No per-symbol premium history — but the traded strike's LTP is in
  every snapshot, so exit monitoring follows the traded leg's own
  LTP series at 1-minute resolution, matching the live monitor's
  ~60 s checks.
* The wide-chain poll (strikecount=50, next expiry) archives too, so
  a real file mixes two expiries. The replay keeps only the expiry
  with the most records (the narrow 60 s poll) and ignores the rest.

Approximations, stated plainly (the live engine does these live):

* Timing: the live engine fires at elapsed >= 260 s of the 300 s
  bar. The archive is 1-minute snapshots, so the replay evaluates
  each bar once, at its closing snapshot (elapsed 300 s). A breakout
  that reverses in the last 40 s would still fire here.
* Entry premium: the live engine prices the ATM leg from a live
  quote; the replay uses that leg's LTP in the bar-close snapshot.
  The paper fill rule is applied exactly: entry fills at
  round(ltp * 1.005, 2); exits settle at the quoted LTP.
* Daily high/low/close used for levels come from 1-minute spot
  samples, so they miss intra-minute extremes.

Expectancy uses the maths audit's formula (``report.md`` §2):
with b = P(T2), c = P(T1-then-breakeven), a = 1 - b - c,
EV = 1.00*b - 0.50*a per trade (nominal % of quoted premium);
with the 0.5% paper entry slippage, EV = 0.995*b - 0.505*a.
Breakeven T2 rate = (1 - c) / 3.

Usage:
    python replay_chain.py chain_2026-12-07.jsonl \\
        --prior chain_2026-12-04.jsonl chain_2026-12-03.jsonl ... \\
        [--pdc 25607.20] [--poc 25548.70] [--json summary.json]
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Dict, List, Optional, Tuple

from config import (
    BAR_SECONDS,
    EARLY_TRIGGER_SECONDS,
    SL_FRACTION,
    T1_FRACTION,
    T2_FRACTION,
    JevConfig,
)
from expiry import time_to_expiry_years
from india_gex_engine import IndiaGEXEngine, OptionStrikeData
from lag_neutralized_engine import FastBar, LagNeutralizedEngine
from market_data import spread_blocks_trade
from mtf_profile_context_builder import (
    MTFProfileContextBuilder,
    ProfileLevels,
)

logger = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))
SESSION_OPEN = time(9, 15)
SQUARE_OFF = time(15, 20)
PAPER_ENTRY_SLIPPAGE = 1.005  # live paper fill: round(ltp * 1.005, 2)

# Conditions the archive cannot measure — listed, never faked.
NOT_MEASURABLE = ("cvd", "footprint_absorption", "footprint_single_time_framing")


# --------------------------------------------------------------------------
# Archive loading
# --------------------------------------------------------------------------

def parse_ts(value) -> Optional[datetime]:
    """Parse an archive timestamp (UTC ISO) to an aware datetime."""
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def load_archive(path: str) -> Tuple[List[dict], int]:
    """Load one chain_archive JSONL file, sorted by timestamp.

    Returns (records, skipped). A line is skipped (counted, warned)
    when it is not valid JSON or lacks ``ts`` / ``spot`` / ``strikes``.
    """
    records: List[dict] = []
    skipped = 0
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                skipped += 1
                continue
            if not isinstance(rec, dict):
                skipped += 1
                continue
            if parse_ts(rec.get("ts")) is None:
                skipped += 1
                continue
            try:
                float(rec["spot"])
            except (KeyError, TypeError, ValueError):
                skipped += 1
                continue
            if not isinstance(rec.get("strikes"), list) or not rec["strikes"]:
                skipped += 1
                continue
            records.append(rec)
    records.sort(key=lambda r: parse_ts(r["ts"]))
    if skipped:
        logger.warning("Skipped %d malformed lines in %s", skipped, path)
    return records, skipped


def detect_trading_expiry(records: List[dict]) -> Optional[str]:
    """The expiry with the most records (narrow 60 s poll beats the
    5-minute wide-chain poll, which archives the next expiry)."""
    counts = Counter(str(r.get("expiry")) for r in records if r.get("expiry"))
    if not counts:
        return None
    return counts.most_common(1)[0][0]


# --------------------------------------------------------------------------
# Archive -> engine structures (reuse of the engine's own modules)
# --------------------------------------------------------------------------

def record_to_chain(record: dict) -> List[OptionStrikeData]:
    """Rebuild the engine's per-strike chain rows from one archived
    snapshot. Every field the archive carries maps 1:1 onto
    ``OptionStrikeData``; the fields it does not carry (oichp,
    prev_oi, theta, vega) stay at their 0 defaults."""
    chain: List[OptionStrikeData] = []
    for s in record.get("strikes", []):
        try:
            chain.append(OptionStrikeData(
                strike=float(s["strike"]),
                call_oi=int(s.get("call_oi") or 0),
                put_oi=int(s.get("put_oi") or 0),
                call_iv=float(s.get("call_iv") or 0.0),
                put_iv=float(s.get("put_iv") or 0.0),
                call_ltp=float(s.get("call_ltp") or 0.0),
                put_ltp=float(s.get("put_ltp") or 0.0),
                call_oich=int(s.get("call_oich") or 0),
                put_oich=int(s.get("put_oich") or 0),
                call_volume=int(s.get("call_volume") or 0),
                put_volume=int(s.get("put_volume") or 0),
                call_bid=float(s.get("call_bid") or 0.0),
                put_bid=float(s.get("put_bid") or 0.0),
                call_ask=float(s.get("call_ask") or 0.0),
                put_ask=float(s.get("put_ask") or 0.0),
                call_delta=float(s.get("call_delta") or 0.0),
                put_delta=float(s.get("put_delta") or 0.0),
                call_gamma=float(s.get("call_gamma") or 0.0),
                put_gamma=float(s.get("put_gamma") or 0.0),
            ))
        except (KeyError, TypeError, ValueError):
            continue
    return chain


def snapshot_leg_prices(record: dict) -> Dict[Tuple[float, str], Tuple[float, float, float]]:
    """(strike, 'CE'/'PE') -> (ltp, bid, ask) for one snapshot."""
    out: Dict[Tuple[float, str], Tuple[float, float, float]] = {}
    for s in record.get("strikes", []):
        try:
            strike = float(s["strike"])
        except (KeyError, TypeError, ValueError):
            continue
        out[(strike, "CE")] = (
            float(s.get("call_ltp") or 0.0),
            float(s.get("call_bid") or 0.0),
            float(s.get("call_ask") or 0.0),
        )
        out[(strike, "PE")] = (
            float(s.get("put_ltp") or 0.0),
            float(s.get("put_bid") or 0.0),
            float(s.get("put_ask") or 0.0),
        )
    return out


def build_spot_bars(records: List[dict]) -> List[FastBar]:
    """Rebuild 5-minute spot bars from per-minute archived spots.

    Windows are anchored at 09:15 IST. A bar's close is the last
    snapshot in its window; ``elapsed_seconds`` is 300 by
    construction (the replay evaluates at bar close — see the module
    docstring on the 260 s vs 300 s approximation)."""
    if not records:
        return []
    day = parse_ts(records[0]["ts"]).astimezone(IST).date()
    open_dt = datetime.combine(day, SESSION_OPEN, tzinfo=IST)
    windows: Dict[int, List[Tuple[datetime, float]]] = {}
    for rec in records:
        ts = parse_ts(rec["ts"]).astimezone(IST)
        idx = int((ts - open_dt).total_seconds() // BAR_SECONDS)
        if idx < 0:
            continue
        windows.setdefault(idx, []).append((ts, float(rec["spot"])))
    bars: List[FastBar] = []
    for idx in sorted(windows):
        ticks = sorted(windows[idx])
        spots = [s for _, s in ticks]
        start = open_dt + timedelta(seconds=idx * BAR_SECONDS)
        bars.append(FastBar(
            timestamp=start.strftime("%H:%M"),
            open=spots[0], high=max(spots), low=min(spots),
            close=spots[-1], volume=0, elapsed_seconds=BAR_SECONDS,
        ))
    return bars


def _profile_from_range(high: float, low: float) -> ProfileLevels:
    """Same arithmetic as the engine's ``_profile_from_candles``:
    POC is the range midpoint, VAH/VAL a 15% inset. It is a range
    proxy, not a volume profile (audit §1.3) — reproduced here so
    the replay judges the chop filter the live engine actually uses."""
    rng = high - low
    return ProfileLevels(
        vah=round(high - 0.15 * rng, 2),
        val=round(low + 0.15 * rng, 2),
        poc=round((high + low) / 2.0, 2),
        single_prints=[],
    )


def derive_levels(prior_days: List[Tuple[str, List[dict]]]) -> Dict[str, object]:
    """Derive the morning levels from prior-day archives.

    ``prior_days`` is [(trading_date, records)] sorted oldest first.
    PDC/PDH/PDL come from the most recent prior day (last spot =
    close, spot high/low = range — 1-minute samples, so they miss
    intra-minute extremes). Weekly profiles mirror the engine:
    current week = last 5 completed days, prev week = the 5 before.
    Returns {} when no usable prior day exists.
    """
    daily_ranges: List[Tuple[float, float, float]] = []  # (high, low, close)
    for _day, recs in sorted(prior_days):
        spots = [float(r["spot"]) for r in recs if r.get("spot") is not None]
        if not spots:
            continue
        daily_ranges.append((max(spots), min(spots), spots[-1]))
    if not daily_ranges:
        return {}
    pdh, pdl, pdc = daily_ranges[-1]
    recent = daily_ranges[-5:]
    prev = daily_ranges[-10:-5] if len(daily_ranges) >= 10 else recent
    cur_high = max(h for h, _, _ in recent)
    cur_low = min(l for _, l, _ in recent)
    prev_high = max(h for h, _, _ in prev)
    prev_low = min(l for _, l, _ in prev)
    return {
        "pdc": round(pdc, 2),
        "pdh": round(pdh, 2),
        "pdl": round(pdl, 2),
        "current_week": _profile_from_range(cur_high, cur_low),
        "prev_week": _profile_from_range(prev_high, prev_low),
    }


# --------------------------------------------------------------------------
# Expectancy (maths audit §2)
# --------------------------------------------------------------------------

def expected_value(b: float, c: float) -> float:
    """EV per trade, % of quoted premium: EV = 1.00*b - 0.50*a,
    a = 1 - b - c. b = P(T2), c = P(T1-then-breakeven)."""
    a = 1.0 - b - c
    return 1.00 * b - 0.50 * a


def expected_value_with_slippage(b: float, c: float) -> float:
    """Same, with the 0.5% paper entry slippage: EV = 0.995*b - 0.505*a."""
    a = 1.0 - b - c
    return 0.995 * b - 0.505 * a


def breakeven_t2_rate(c: float) -> float:
    """T2 rate needed for EV = 0 at breakeven-save rate c: (1 - c) / 3."""
    return (1.0 - c) / 3.0


# --------------------------------------------------------------------------
# Replay
# --------------------------------------------------------------------------

@dataclass
class _OpenTrade:
    direction: str  # "BUY" (CE) or "SELL" (PE)
    strike: float
    option_type: str
    entry_time: str
    entry_quote: float
    entry_fill: float  # paper fill: round(quote * 1.005, 2)
    sl: float
    t1: float
    t2: float
    be_done: bool = False


@dataclass
class _Trade:
    direction: str
    strike: float
    option_type: str
    entry_time: str
    entry_quote: float
    entry_fill: float
    exit_time: str
    exit_price: float
    outcome: str  # TARGET_2 | STOP_LOSS | BREAKEVEN | SQUARE_OFF
    pnl_rs: float
    pnl_pct: float  # vs quoted entry premium


def _premium_levels(premium: float) -> Tuple[float, float, float]:
    """Same fractions as the live engine (config SL/T1/T2)."""
    return (
        round(premium * SL_FRACTION, 2),
        round(premium * T1_FRACTION, 2),
        round(premium * T2_FRACTION, 2),
    )


def replay_day(
    records: List[dict],
    *,
    levels: Optional[Dict[str, object]] = None,
    pdc: Optional[float] = None,
    poc: Optional[float] = None,
    config: Optional[JevConfig] = None,
    trading_date: Optional[str] = None,
) -> Dict[str, object]:
    """Replay one day's archived chain snapshots.

    ``levels`` (from ``derive_levels``) and/or the ``pdc`` / ``poc``
    overrides supply the morning levels. Returns a JSON-serialisable
    result dict; see ``format_summary`` for the human-readable form.
    """
    cfg = config or JevConfig()
    levels = dict(levels or {})
    if pdc is not None:
        levels["pdc"] = float(pdc)
    if poc is not None:
        # A single --poc stands in for both weekly profiles (the chop
        # filter only reads the active week's POC); flagged in the result.
        prof = ProfileLevels(vah=poc, val=poc, poc=float(poc), single_prints=[])
        levels["current_week"] = prof
        levels["prev_week"] = prof

    expiry = detect_trading_expiry(records)
    day_records = [r for r in records if str(r.get("expiry")) == expiry] if expiry else list(records)
    if not day_records:
        return {"error": "no usable snapshots for the trading expiry"}

    day = trading_date or str(day_records[0].get("trading_date") or "")
    expiry_date = date.fromisoformat(expiry) if expiry else None

    bars = build_spot_bars(day_records)
    # Bar-close snapshot per bar (last snapshot in the bar's window).
    bar_snapshots: List[Optional[dict]] = []
    open_dt = None
    if day_records:
        open_dt = datetime.combine(
            parse_ts(day_records[0]["ts"]).astimezone(IST).date(),
            SESSION_OPEN, tzinfo=IST)
    for bar in bars:
        start = datetime.strptime(bar.timestamp, "%H:%M").replace(
            year=open_dt.year, month=open_dt.month, day=open_dt.day, tzinfo=IST)
        end = start + timedelta(seconds=BAR_SECONDS)
        in_window = [r for r in day_records
                     if start <= parse_ts(r["ts"]).astimezone(IST) < end]
        bar_snapshots.append(in_window[-1] if in_window else None)

    # Dealer gamma per bar, from the engine's own GEX code on the
    # archived chain (net_dex == 0.0 means unavailable, as live).
    gex = IndiaGEXEngine()
    bar_dex: List[Optional[float]] = []
    for snap in bar_snapshots:
        if snap is None or expiry_date is None:
            bar_dex.append(None)
            continue
        try:
            snap_dt = parse_ts(snap["ts"]).astimezone(IST)
            snap_chain = record_to_chain(snap)
            if not snap_chain:
                bar_dex.append(None)
                continue
            result = gex.process_chain(
                underlying="NIFTY",
                spot_price=float(snap["spot"]),
                tte_years=time_to_expiry_years(expiry_date, now=snap_dt),
                chain=snap_chain,
                india_vix=snap.get("vix"),
            )
            bar_dex.append(float(result.net_gex) if result.net_gex != 0.0 else None)
        except Exception as exc:  # a bad snapshot must not kill the replay
            logger.warning("GEX failed for a snapshot: %s", exc)
            bar_dex.append(None)

    # Morning levels: PDC drives bias; weekly POC drives the chop filter.
    pdc_value = levels.get("pdc")
    mtf_builder = None
    if levels.get("current_week") is not None and levels.get("prev_week") is not None:
        mtf_builder = MTFProfileContextBuilder(
            prev_month=levels["current_week"],
            prev_week=levels["prev_week"],
            current_week=levels["current_week"],
            daily_profile=levels["current_week"],
            current_month=levels["current_week"],
        )
    lag_engine = LagNeutralizedEngine(
        pdh=float(levels.get("pdh") or 0.0),
        pdl=float(levels.get("pdl") or 0.0),
        pdc=float(pdc_value) if pdc_value is not None else 0.0,
    )
    day_dt = None
    if day:
        try:
            day_dt = datetime.strptime(day, "%Y-%m-%d")
        except ValueError:
            day_dt = None

    veto_counts: Counter = Counter()
    entry_veto_counts: Counter = Counter()
    bar_records: List[dict] = []
    trades: List[_Trade] = []
    candidate_signals = 0
    bars_skipped_open_position = 0
    realised_pnl_rs = 0.0
    trades_opened = 0
    open_trade: Optional[_OpenTrade] = None
    history: List[FastBar] = []

    def _leg_ltp(snap: dict, strike: float, option_type: str) -> Optional[Tuple[float, float, float]]:
        return snapshot_leg_prices(snap).get((strike, option_type))

    def _close_trade(trade: _OpenTrade, exit_time: str, exit_price: float,
                     outcome: str) -> None:
        nonlocal realised_pnl_rs
        pnl_rs = round((exit_price - trade.entry_fill) * cfg.lot_size, 2)
        realised_pnl_rs += pnl_rs
        trades.append(_Trade(
            direction=trade.direction, strike=trade.strike,
            option_type=trade.option_type, entry_time=trade.entry_time,
            entry_quote=trade.entry_quote, entry_fill=trade.entry_fill,
            exit_time=exit_time, exit_price=exit_price, outcome=outcome,
            pnl_rs=pnl_rs,
            pnl_pct=round((exit_price - trade.entry_fill) / trade.entry_quote * 100, 2)
            if trade.entry_quote else 0.0,
        ))

    # Snapshots grouped per bar window, so exit monitoring interleaves
    # with signal evaluation in time order (a position open at a bar's
    # close must suppress that bar's signal, as live).
    bar_windows: List[List[dict]] = []
    for bar in bars:
        start = datetime.strptime(bar.timestamp, "%H:%M").replace(
            year=open_dt.year, month=open_dt.month, day=open_dt.day, tzinfo=IST)
        end = start + timedelta(seconds=BAR_SECONDS)
        bar_windows.append([r for r in day_records
                            if start <= parse_ts(r["ts"]).astimezone(IST) < end])

    def _monitor(snap2: dict) -> Optional[str]:
        """One exit check on a later snapshot. Returns the outcome if
        the trade closed, else None. Mirrors
        PositionMonitor.check_positions order: SL, then T2, then T1
        -> stop to breakeven (1 lot, so T1 never banks a partial)."""
        nonlocal open_trade
        snap2_dt = parse_ts(snap2["ts"]).astimezone(IST)
        leg2 = _leg_ltp(snap2, open_trade.strike, open_trade.option_type)
        if leg2 is None or leg2[0] <= 0:
            return None  # no quote -> no exit decision, as live
        ltp = leg2[0]
        ts_str = snap2_dt.strftime("%H:%M")
        if snap2_dt.time() >= SQUARE_OFF:
            _close_trade(open_trade, ts_str, ltp, "SQUARE_OFF")
            open_trade = None
            return "SQUARE_OFF"
        if ltp <= open_trade.sl:
            outcome = "BREAKEVEN" if open_trade.be_done else "STOP_LOSS"
            _close_trade(open_trade, ts_str, ltp, outcome)
            open_trade = None
            return outcome
        if ltp >= open_trade.t2:
            _close_trade(open_trade, ts_str, ltp, "TARGET_2")
            open_trade = None
            return "TARGET_2"
        if ltp >= open_trade.t1 and not open_trade.be_done:
            open_trade.be_done = True
            open_trade.sl = open_trade.entry_fill  # stop to breakeven
        return None

    bars_skipped_session_over = 0
    entry_snap_ts: Optional[datetime] = None
    for i, bar in enumerate(bars):
        snap = bar_snapshots[i]
        bar_dt = None
        if day_dt is not None:
            h, m = map(int, bar.timestamp.split(":"))
            bar_dt = day_dt.replace(hour=h, minute=m)

        # 1. Exit monitoring on this bar's snapshots after the entry.
        if open_trade is not None:
            for snap2 in bar_windows[i]:
                if entry_snap_ts is not None and parse_ts(snap2["ts"]) <= entry_snap_ts:
                    continue
                if _monitor(snap2) is not None:
                    break
        if open_trade is not None:
            bars_skipped_open_position += 1
            history.append(bar)
            continue

        # 2. No new signals once the 15:20 square-off has passed.
        bar_start = datetime.strptime(bar.timestamp, "%H:%M").replace(
            year=open_dt.year, month=open_dt.month, day=open_dt.day, tzinfo=IST)
        if bar_start.time() >= SQUARE_OFF:
            bars_skipped_session_over += 1
            history.append(bar)
            continue

        # 3. Signal evaluation (first failing condition is the veto).
        veto = None
        bias = trend = None
        ceiling = base = None
        chop = None
        if mtf_builder is not None and bar_dt is not None:
            ctx = mtf_builder.evaluate_auction_context(bar.close, bar_dt)
            chop = bool(ctx.get("is_chop_risk"))
            if chop:
                veto = "chop"
        if veto is None:
            if pdc_value is None:
                veto = "bias_not_evaluated"
            else:
                bias = lag_engine.get_layer1_bias(bar.close)
                want = "UPTREND" if bias == "BULLISH" else "DOWNTREND"
                trend = lag_engine.get_layer2_synthetic_trend(history, bar_dex[i])
                if trend != want:
                    veto = "trend"
        if veto is None:
            bounds = lag_engine.get_layer3_rolling_boundaries(history)
            ceiling, base = bounds["ceiling"], bounds["base"]
            if bias == "BULLISH" and not bar.close > ceiling:
                veto = "breakout"
            elif bias == "BEARISH" and not bar.close < base:
                veto = "breakout"
        if veto is None and bar.elapsed_seconds < EARLY_TRIGGER_SECONDS:
            veto = "timing"
        # CVD and footprint vetoes are NOT measurable from the archive
        # (no ticks): a bar that passes everything above is a CANDIDATE
        # signal — the live engine could still veto it on CVD/footprint.

        bar_records.append({
            "bar": bar.timestamp, "close": bar.close,
            "bias": bias, "trend": trend, "dex": bar_dex[i],
            "ceiling": ceiling, "base": base, "chop": chop,
            "veto": veto,
        })
        if veto is not None:
            veto_counts[veto] += 1
            history.append(bar)
            continue

        candidate_signals += 1
        direction = "BUY" if bias == "BULLISH" else "SELL"
        option_type = "CE" if direction == "BUY" else "PE"

        # --- entry gates (live _buy_option order) ---
        if trades_opened >= cfg.max_trades_per_day:
            entry_veto_counts["max_trades"] += 1
            history.append(bar)
            continue
        if realised_pnl_rs <= -cfg.max_daily_loss_rs:
            entry_veto_counts["daily_loss_limit"] += 1
            history.append(bar)
            continue
        if snap is None:
            entry_veto_counts["no_quote"] += 1
            history.append(bar)
            continue
        atm_strike = round(bar.close / 50) * 50  # same banker's rounding as live
        leg = _leg_ltp(snap, float(atm_strike), option_type)
        if leg is None or leg[0] <= 0:
            entry_veto_counts["no_quote"] += 1
            history.append(bar)
            continue
        premium, bid, ask = leg
        spread = (ask - bid) if (ask and bid) else 0.0
        if spread_blocks_trade(spread, cfg.max_option_spread_rs):
            entry_veto_counts["spread"] += 1
            history.append(bar)
            continue

        sl, t1, t2 = _premium_levels(premium)
        open_trade = _OpenTrade(
            direction=direction, strike=float(atm_strike), option_type=option_type,
            entry_time=bar.timestamp, entry_quote=premium,
            entry_fill=round(premium * PAPER_ENTRY_SLIPPAGE, 2),
            sl=sl, t1=t1, t2=t2,
        )
        entry_snap_ts = parse_ts(snap["ts"])
        trades_opened += 1
        history.append(bar)

    if open_trade is not None and day_records:
        # Day ended with the trade still open: square off at the last
        # available snapshot (live: 15:20 close watcher).
        last = day_records[-1]
        leg_last = _leg_ltp(last, open_trade.strike, open_trade.option_type)
        if leg_last is not None and leg_last[0] > 0:
            _close_trade(open_trade,
                         parse_ts(last["ts"]).astimezone(IST).strftime("%H:%M"),
                         leg_last[0], "SQUARE_OFF")
        open_trade = None

    outcomes = Counter(t.outcome for t in trades)
    resolved = outcomes["TARGET_2"] + outcomes["BREAKEVEN"] + outcomes["STOP_LOSS"]
    b = outcomes["TARGET_2"] / resolved if resolved else 0.0
    c = outcomes["BREAKEVEN"] / resolved if resolved else 0.0
    a = outcomes["STOP_LOSS"] / resolved if resolved else 0.0

    return {
        "trading_date": day,
        "expiry": expiry,
        "snapshots": len(day_records),
        "bars": len(bars),
        "bars_evaluated": len(bar_records),
        "bars_skipped_open_position": bars_skipped_open_position,
        "bars_skipped_session_over": bars_skipped_session_over,
        "levels": {
            "pdc": levels.get("pdc"),
            "pdh": levels.get("pdh"),
            "pdl": levels.get("pdl"),
            "week_poc": (levels["current_week"].poc
                         if isinstance(levels.get("current_week"), ProfileLevels) else None),
            "source": ("cli_override" if pdc is not None or poc is not None
                       else "prior_day_archives" if levels.get("pdc") is not None
                       else "missing"),
            "poc_from_cli": poc is not None,
        },
        "candidate_signals": candidate_signals,
        "trades_opened": trades_opened,
        "trades": [
            {"direction": t.direction, "strike": t.strike, "option": t.option_type,
             "entry_time": t.entry_time, "entry_quote": t.entry_quote,
             "entry_fill": t.entry_fill, "exit_time": t.exit_time,
             "exit_price": t.exit_price, "outcome": t.outcome,
             "pnl_rs": t.pnl_rs, "pnl_pct": t.pnl_pct}
            for t in trades
        ],
        "outcomes": dict(outcomes),
        "rates": {"t2": round(b, 4), "breakeven": round(c, 4), "stop_loss": round(a, 4),
                  "resolved_trades": resolved},
        "ev_pct_of_premium": {
            "nominal": round(expected_value(b, c), 4) if resolved else None,
            "with_entry_slippage": round(expected_value_with_slippage(b, c), 4) if resolved else None,
            "breakeven_t2_rate": round(breakeven_t2_rate(c), 4) if resolved else None,
        },
        "realised_pnl_rs": round(realised_pnl_rs, 2),
        "veto_counts": dict(veto_counts),
        "entry_veto_counts": dict(entry_veto_counts),
        "not_measurable": list(NOT_MEASURABLE),
        "notes": [
            "Candidate signals pass the five replayable conditions only;"
            " live would additionally require CVD in the same direction"
            " and no footprint veto (absorption / single time-framing),"
            " so the live signal count is <= candidate signals.",
            "Bars are evaluated at bar close (elapsed 300 s); the live"
            " engine fires at elapsed >= 260 s, up to 40 s earlier.",
            "Daily high/low/close for levels come from 1-minute spot"
            " samples and miss intra-minute extremes.",
        ],
        "bar_records": bar_records,
    }


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def format_summary(result: Dict[str, object]) -> str:
    """Plain-text summary of a replay result."""
    if "error" in result:
        return f"Replay failed: {result['error']}"
    lines = [
        f"Backtest replay — {result['trading_date']} (expiry {result['expiry']})",
        f"Snapshots: {result['snapshots']}  Bars: {result['bars']}  "
        f"Evaluated: {result['bars_evaluated']}  "
        f"Skipped (position open): {result['bars_skipped_open_position']}  "
        f"Skipped (after 15:20): {result['bars_skipped_session_over']}",
        f"Levels: PDC {result['levels']['pdc']}  Week POC "
        f"{result['levels']['week_poc']}  (source: {result['levels']['source']})",
        "",
        f"Candidate signals: {result['candidate_signals']}  "
        f"Trades opened: {result['trades_opened']}",
    ]
    for t in result["trades"]:
        lines.append(
            f"  {t['entry_time']} {t['direction']} NIFTY {t['strike']:.0f} {t['option']} "
            f"@ {t['entry_quote']:.2f} (fill {t['entry_fill']:.2f}) -> "
            f"{t['outcome']} @ {t['exit_price']:.2f} {t['exit_time']} "
            f"({t['pnl_rs']:+.2f} Rs, {t['pnl_pct']:+.2f}%)")
    rates = result["rates"]
    ev = result["ev_pct_of_premium"]
    lines += [
        "",
        f"Outcomes: {result['outcomes'] or 'none'}",
        f"Resolved trades: {rates['resolved_trades']}  "
        f"T2 rate b={rates['t2']:.1%}  Breakeven rate c={rates['breakeven']:.1%}  "
        f"Stop-out rate a={rates['stop_loss']:.1%}",
        f"EV per trade: {ev['nominal'] if ev['nominal'] is None else f'{ev['nominal']:+.2%}'} of premium"
        f" (nominal)  |  "
        f"{ev['with_entry_slippage'] if ev['with_entry_slippage'] is None else f'{ev['with_entry_slippage']:+.2%}'}"
        f" (with 0.5% entry slippage)",
        f"Breakeven T2 rate at this c: "
        f"{ev['breakeven_t2_rate'] if ev['breakeven_t2_rate'] is None else f'{ev['breakeven_t2_rate']:.1%}'}",
        f"Realised P&L: {result['realised_pnl_rs']:+.2f} Rs",
        "",
        f"Veto counts (first failing condition per bar): {result['veto_counts'] or 'none'}",
        f"Entry veto counts: {result['entry_veto_counts'] or 'none'}",
        f"Not measurable from the archive (never faked): "
        f"{', '.join(result['not_measurable'])}",
        "",
        "Notes:",
    ]
    lines += [f"  - {n}" for n in result["notes"]]
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Replay the Jev Engine's six signal conditions on a "
                    "retained chain archive (read-only).")
    parser.add_argument("archive", help="chain_YYYY-MM-DD.jsonl for the day to replay")
    parser.add_argument("--prior", nargs="*", default=[],
                        help="prior-day archive files, for PDC/POC derivation")
    parser.add_argument("--pdc", type=float, default=None,
                        help="previous day close (overrides derived PDC)")
    parser.add_argument("--poc", type=float, default=None,
                        help="weekly POC (overrides derived POC)")
    parser.add_argument("--json", default=None,
                        help="also write the full result as JSON to this path")
    parser.add_argument("--quiet", action="store_true",
                        help="print only the JSON path / summary, less logging")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.WARNING if args.quiet else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    records, skipped = load_archive(args.archive)
    if not records:
        print(f"No usable snapshots in {args.archive} ({skipped} skipped)")
        return 1

    prior_days: List[Tuple[str, List[dict]]] = []
    for path in args.prior:
        precs, _ = load_archive(path)
        if precs:
            prior_days.append((str(precs[0].get("trading_date") or ""), precs))
    levels = derive_levels(prior_days) if prior_days else {}

    result = replay_day(records, levels=levels, pdc=args.pdc, poc=args.poc)
    print(format_summary(result))
    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(result, fh, indent=2, default=str)
        print(f"\nFull result written to {args.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
