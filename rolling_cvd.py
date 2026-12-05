"""Rolling CVD (60 minutes) — display-only, alongside session CVD.

The audit (``~/workspace/Imarket-math-audit/report.md`` §1.5 #4 and
§1.6) found the live signal gate reads the SESSION cumulative CVD
(``fp_bar.cumulative_delta`` / ``fp_engine.running_cvd``): once the
session's running CVD goes negative, no BUY can fire for the rest of
the day no matter how strong the current bar's buying is, and vice
versa for sells. That gate is left byte-identical by this PR — this
module only ADDS a display value, it never feeds a decision.

What is shown here is the sum of the last 12 completed 5-minute
bars' ``bar_delta`` (12 x 5 min = 60 min) from the footprint
engine's ``historical_bars``. This is NOT a proxy: every bar delta
is built from the same tick-classified volumes as the session CVD
(Lee-Ready quote rule, then tick rule, in
``advanced_auction_footprint_engine.py::process_tick``) — the
rolling value is a window sum of the exact same classified ticks,
not a different feed and not an estimate from bar closes.

    rolling_60m = sum(bar.bar_delta for bar in last 12 bars)

If fewer than 12 bars have completed, the sum covers the bars that
exist and ``bars_used`` says how many — never padded with zeros.
With no completed bars the rolling value is unknown (None), never 0:
0 would read as "balanced flow" when nothing has been measured yet.
A measured 0 (bars exist and their deltas net to 0) is a real 0.

Nothing in this module raises, and nothing in it is read by the
signal gate: ``lag_neutralized_engine.evaluate_lag_free_execution``
still receives ``cvd_delta=fp_bar.cumulative_delta`` (session CVD)
exactly as before — see ``tests/test_rolling_cvd.py`` for the
behavioural proof.
"""

from __future__ import annotations

import logging
from typing import Optional

logger = logging.getLogger(__name__)

# 12 completed 5-minute bars = 60 minutes of flow.
ROLLING_WINDOW_BARS = 12


def _bar_delta(bar) -> Optional[int]:
    """One bar's tick-classified delta, or None if it has none."""
    try:
        if isinstance(bar, dict):
            value = bar.get("bar_delta")
        elif isinstance(bar, (int, float)) and not isinstance(bar, bool):
            value = bar
        else:
            value = getattr(bar, "bar_delta", None)
        if value is None or isinstance(value, bool):
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def rolling_cvd(bars) -> Optional[dict]:
    """Sum of the last 12 bars' deltas, or None with no usable bars.

    Returns ``{"rolling_60m": int, "bars_used": int}``. Never raises.
    """
    try:
        if not bars:
            return None
        deltas = [_bar_delta(b) for b in list(bars)[-ROLLING_WINDOW_BARS:]]
        deltas = [d for d in deltas if d is not None]
        if not deltas:
            return None
        return {"rolling_60m": sum(deltas), "bars_used": len(deltas)}
    except Exception as exc:  # noqa: BLE001 — display-only, fail open
        logger.warning("Rolling CVD failed: %s", exc)
        return None


def summarise_cvd(*, session_cvd, bars) -> Optional[dict]:
    """Session + rolling CVD in one display record, or None.

    ``session_cvd`` is ``fp_engine.running_cvd`` (an int; 0 at the
    open is a real measured zero — no ticks yet — not unknown).
    Returns ``{"session_cvd": int, "rolling_60m": int|None,
    "bars_used": int}``; ``rolling_60m`` is None until the first bar
    completes. Never raises.
    """
    try:
        if session_cvd is None or isinstance(session_cvd, bool):
            return None
        session_cvd = int(session_cvd)
    except (TypeError, ValueError):
        return None
    rolled = rolling_cvd(bars)
    return {"session_cvd": session_cvd,
            "rolling_60m": rolled["rolling_60m"] if rolled else None,
            "bars_used": rolled["bars_used"] if rolled else 0}


def _fmt_signed(value: int) -> str:
    # A measured zero reads as "0", not "+0".
    return "0" if value == 0 else f"{value:+,}"


def format_cvd_line(session_cvd, bars) -> str:
    """One-line card text: session CVD and the 60-minute rolling sum.

    E.g. "CVD — session +12,345 / 60m (12 bars) -3,210", or with no
    bars yet "CVD — session 0 / 60m unknown (no bars yet)".
    """
    summary = summarise_cvd(session_cvd=session_cvd, bars=bars)
    if summary is None:
        return "CVD — session unknown / 60m unknown"
    session_text = _fmt_signed(summary["session_cvd"])
    if summary["rolling_60m"] is None:
        return (f"CVD — session {session_text} / "
                "60m unknown (no bars yet)")
    return (f"CVD — session {session_text} / 60m "
            f"({summary['bars_used']} bars) "
            f"{_fmt_signed(summary['rolling_60m'])}")


def format_rolling_cvd_value(summary: Optional[dict]) -> str:
    """Just the rolling part, for the Heartbeat / Session Closed rows."""
    if summary is None or summary.get("rolling_60m") is None:
        return "unknown — no bars yet"
    return (f"{_fmt_signed(summary['rolling_60m'])} "
            f"({summary['bars_used']} bars)")
