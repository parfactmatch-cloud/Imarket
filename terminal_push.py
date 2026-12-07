"""Push the engine's live Fyers snapshot to the Jev Terminal.

The terminal used to show Yahoo Finance snapshots only. The engine is the
one with the real feed — Fyers WebSocket ticks plus the live option chain —
so once per 5-minute bar (and once at session start) it POSTs its snapshot
to the terminal's ``/api/engine`` endpoint:

    {spot, asOf, tradingDate, pdh, pdl, pdc, weekPoc,
     callWall, putWall, gammaFlip, regime, maxPain, pcr, expiryDate,
     positions, bars: [{t, o, h, l, c}, ...]}

``positions`` is the engine's open positions (serialised
PositionState dicts, possibly empty). The close job reads them from
the terminal: the engine's SQLite state store is fresh on every
Actions runner, so the snapshot is the only state the close job can
see. An empty list means "already closed" — the close job then sends
nothing at all.

The terminal shows that data with a "Fyers engine feed" label while it is
fresh (under 10 minutes old) and falls back to its Yahoo snapshots when
the engine is not running. Nothing here is guessed: a missing GEX
snapshot simply leaves the walls out of the payload.

Setup (all three are needed before the feed goes live):
  * GitHub repo secret ``JEV_TERMINAL_URL`` — the terminal's public URL,
    e.g. https://imarket-3.onrender.com
  * GitHub repo secret ``JEV_TERMINAL_TOKEN`` — any long random string.
  * The same token as the ``JEV_TERMINAL_TOKEN`` env var on the Render
    service (Render redeploys when it changes).
  * The workflow's ``env:`` block must pass both through (see README).

A failed push never interrupts the run: ``push_engine_snapshot`` catches
everything and returns ``(False, reason)``; the caller logs a warning
and the terminal keeps its last snapshot.
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from datetime import datetime, time as dtime, timedelta, timezone
from typing import Optional

logger = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))
# Same 10s limit kept killing the engine's morning push to the
# terminal (Render free tier is slow to answer a cold request), so
# the push gets 30s too. push_engine_snapshot never raises, so a
# slow terminal only delays one 5-minute cycle, never the engine.
ENGINE_PUSH_TIMEOUT_SECONDS = 30
MAX_PUSH_BARS = 100


def bars_to_chart_bars(bars, trading_date) -> list:
    """Convert FastBar objects (timestamp 'HH:MM') to chart bars.

    Each bar becomes {"t": epoch seconds, "o", "h", "l", "c"} — the same
    shape the terminal's chart already uses. Bars with an unparseable
    timestamp are skipped, never fatal.
    """
    out = []
    for bar in bars or []:
        try:
            hour, minute = str(bar.timestamp).split(":")
            moment = datetime.combine(
                trading_date, dtime(int(hour), int(minute)), tzinfo=IST)
            out.append({
                "t": int(moment.timestamp()),
                "o": float(bar.open),
                "h": float(bar.high),
                "l": float(bar.low),
                "c": float(bar.close),
            })
        except (AttributeError, TypeError, ValueError):
            continue
    return out


def build_engine_payload(*, spot, pdh, pdl, pdc, week_poc,
                         gex_snapshot, expiry, bars,
                         trading_date, positions=None, fii_dii=None,
                         bull_score=None, cvd=None) -> dict:
    """Assemble the /api/engine payload. ``None`` values are omitted.

    ``positions`` is a list of serialised PositionState dicts (or
    None to leave the field out). An empty list is sent as-is: it is
    how the close job tells "already closed" from "field missing".
    ``fii_dii`` is the previous-day FII/DII dict from fii_dii.py (or
    None to leave the field out); it is display-only data.
    ``bull_score`` is the morning Bull Score dict from bull_score.py
    (or None); only a scored result is carried — an unknown score
    leaves the field out, never a 0 or 50. ``cvd`` is the rolling-CVD
    summary dict from rolling_cvd.py (or None); its session value is
    the live running CVD, its rolling value the last-12-bar sum.
    """
    payload = {
        "spot": round(float(spot), 2),
        "asOf": datetime.now(timezone.utc).isoformat(),
        "tradingDate": trading_date.isoformat(),
        "pdh": round(float(pdh), 2) if pdh is not None else None,
        "pdl": round(float(pdl), 2) if pdl is not None else None,
        "pdc": round(float(pdc), 2) if pdc is not None else None,
        "weekPoc": round(float(week_poc), 2) if week_poc is not None else None,
        "expiryDate": expiry.isoformat() if expiry is not None else None,
    }
    if positions is not None:
        payload["positions"] = [dict(p) for p in positions]
    if fii_dii is not None:
        fii_dii_record = {
            "fiiNetCr": round(float(fii_dii["fii_net_cr"]), 2),
        }
        if fii_dii.get("dii_net_cr") is not None:
            # Absent on the NSDL leg (FPI only): DII is unknown, never 0.
            fii_dii_record["diiNetCr"] = round(
                float(fii_dii["dii_net_cr"]), 2)
        if fii_dii.get("date"):
            fii_dii_record["date"] = str(fii_dii["date"])
        if fii_dii.get("source"):
            fii_dii_record["source"] = str(fii_dii["source"])
        payload["fiiDii"] = fii_dii_record
    if bull_score is not None and bull_score.get("score") is not None:
        # Morning score only; unknown leaves the field out entirely.
        payload["bullScore"] = {
            "score": int(bull_score["score"]),
            "label": str(bull_score.get("label", "")),
            "componentsUsed": int(bull_score.get("components_used", 0)),
        }
    if cvd is not None:
        cvd_record = {}
        try:
            if cvd.get("session_cvd") is not None:
                cvd_record["sessionCvd"] = int(cvd["session_cvd"])
            if cvd.get("rolling_60m") is not None:
                cvd_record["rolling60m"] = int(cvd["rolling_60m"])
                cvd_record["barsUsed"] = int(cvd.get("bars_used", 0))
        except (TypeError, ValueError):
            cvd_record = {}
        if cvd_record:
            payload["cvd"] = cvd_record
    if gex_snapshot is not None:
        payload["callWall"] = float(gex_snapshot.call_wall)
        payload["putWall"] = float(gex_snapshot.put_wall)
        payload["gammaFlip"] = float(gex_snapshot.gamma_flip_level)
        payload["regime"] = str(gex_snapshot.market_regime)
        payload["maxPain"] = float(getattr(gex_snapshot, "max_pain", 0.0) or 0.0)
        payload["pcr"] = round(float(getattr(gex_snapshot, "pcr", 0.0) or 0.0), 2)
    chart_bars = bars_to_chart_bars(bars, trading_date)[-MAX_PUSH_BARS:]
    if chart_bars:
        payload["bars"] = chart_bars
    return {k: v for k, v in payload.items() if v is not None}


def run_periodic_snapshot_push(shutdown_event, push_fn, interval_seconds):
    """Push a terminal snapshot every ``interval_seconds`` until shutdown.

    The close job reads the engine's open positions from the terminal,
    and the engine used to push only at startup and on completed bars:
    on 7 Dec 2026 run #85 pushed nothing usable in 6 hours, so the
    15:13 close job found no snapshot at all. A timer push keeps a
    fresh snapshot on the terminal even when the socket is quiet; a
    process killed by the 6-hour Actions cap cannot push at shutdown,
    so the snapshot must already be there when the close job reads it.

    ``push_fn`` takes no arguments (it closes over the current spot).
    Never raises: a failed push is logged and the next interval is
    tried anyway.
    """
    while not shutdown_event.is_set():
        if shutdown_event.wait(interval_seconds):
            break
        try:
            push_fn()
        except Exception as exc:  # never kill the session for the terminal
            logger.warning("Periodic terminal push failed: %s", exc)


def push_engine_snapshot(url: str, token: Optional[str], payload: dict,
                         timeout: int = ENGINE_PUSH_TIMEOUT_SECONDS):
    """POST ``payload`` to ``<url>/api/engine``.

    Returns (True, None) on a 2xx response, else (False, reason).
    Never raises — a push failure must never break the live engine.
    """
    if not url:
        return False, "no terminal URL configured"
    try:
        request = urllib.request.Request(
            url.rstrip("/") + "/api/engine",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json",
                     "X-Jev-Token": token or ""},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            resp.read()
        return True, None
    except Exception as exc:  # network, HTTP error, timeout — all non-fatal
        return False, str(exc)
