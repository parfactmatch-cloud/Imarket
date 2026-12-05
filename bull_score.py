"""Morning Bull Score — display-only composite for the Jev Engine.

A 0-100 composite built ONLY from data the engine already fetches:
yesterday's levels, the previous day's FII/DII (``fii_dii.py``) and
one startup GEX snapshot (the same live chain the loop polls every
60 s; one extra call on the 5,000/day Standard budget).

WEIGHTS — these are the author's stated choice, not a secret formula
and not a measured edge. Nothing here has been backtested; the score
is a morning label for the Telegram cards, exactly like the FII/DII
bias in PR #30. It never influences a signal, an entry, an exit or
a risk check.

    Component                    Weight   Scoring (0-100)
    ---------------------------  ------   ------------------------------
    Spot position in prev-day     20%     (spot - PDL) / (PDH - PDL),
    range (PDH/PDL)                        clamped to 0-100. At startup
                                           spot IS the prev close, so
                                           this reads where the prev
                                           close sat in yesterday's
                                           range — a morning value, not
                                           a live one.
    Spot vs gamma flip            20%     50 + 50 * clamp((spot-flip)
                                           / (0.5% of spot), -1, 1).
                                           Above the flip scores high.
    PCR (total put OI / call OI)  15%     Banded: <0.70 -> 80, <1.00
                                           -> 60, <1.30 -> 40, else 20.
                                           Low PCR is call-heavy.
    India VIX                     15%     Banded: <14 -> 80, <17 -> 60,
                                           <20 -> 40, else 20. High VIX
                                           is fear, so it scores low.
    FII/DII bias (prev day)       15%     Both buying -> 90, both
                                           selling -> 10, mixed -> 65
                                           (net buying) / 35 (net
                                           selling), one side known ->
                                           75 / 25, both unknown ->
                                           component unknown.
    OI sentiment (bullish share   15%     Share of the day's signed
    of signed OI change)                   OI change that is bullish
                                           positioning (calls added +
                                           puts closed), 0-100. See
                                           ``india_gex_engine``: the
                                           chain rows carry no per-leg
                                           price change, so the classic
                                           price-vs-OI quadrants cannot
                                           be computed leg by leg; this
                                           is the OI-change-direction
                                           version of that idea, and it
                                           is labelled as such wherever
                                           it is shown.

Labels: score >= 65 "Bullish", >= 45 "Neutral", else "Bearish".

Missing data is unknown (None), never 0: a missing component is
excluded and the remaining weights are renormalised. A measured
zero (e.g. FII net exactly 0) is a real 50, not unknown. If fewer
than half the components are available (< 3 of 6) the score itself
is unknown — never a mid value like 50.

Nothing in this module raises: any bad input returns None.
"""

from __future__ import annotations

import logging
from typing import Optional

logger = logging.getLogger(__name__)

# Component weights; must sum to 1.0. Stated choice, see docstring.
WEIGHTS = {
    "spot_range": 0.20,
    "gamma_flip": 0.20,
    "pcr": 0.15,
    "vix": 0.15,
    "fii_dii": 0.15,
    "oi_sentiment": 0.15,
}

# At least half the components must be present, else unknown.
MIN_COMPONENTS = 3

BULLISH_AT = 65.0
NEUTRAL_AT = 45.0


def _safe_float(value) -> Optional[float]:
    """Parse a number; None for missing, empty or non-numeric values."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _clamp(value: float, lo: float = 0.0, hi: float = 100.0) -> float:
    return max(lo, min(hi, value))


def _score_spot_range(spot, pdh, pdl) -> Optional[float]:
    spot, pdh, pdl = _safe_float(spot), _safe_float(pdh), _safe_float(pdl)
    if spot is None or pdh is None or pdl is None or pdh <= pdl:
        return None
    return _clamp((spot - pdl) / (pdh - pdl) * 100.0)


def _score_gamma_flip(spot, flip) -> Optional[float]:
    spot, flip = _safe_float(spot), _safe_float(flip)
    if spot is None or flip is None or spot <= 0:
        return None
    scaled = (spot - flip) / (0.005 * spot)
    scaled = max(-1.0, min(1.0, scaled))
    return _clamp(50.0 + 50.0 * scaled)


def _score_pcr(pcr) -> Optional[float]:
    pcr = _safe_float(pcr)
    if pcr is None or pcr < 0:
        return None
    if pcr < 0.70:
        return 80.0
    if pcr < 1.00:
        return 60.0
    if pcr < 1.30:
        return 40.0
    return 20.0


def _score_vix(vix) -> Optional[float]:
    vix = _safe_float(vix)
    if vix is None or vix < 0:
        return None
    if vix < 14.0:
        return 80.0
    if vix < 17.0:
        return 60.0
    if vix < 20.0:
        return 40.0
    return 20.0


def _score_fii_dii(fii_dii) -> Optional[float]:
    """FII/DII component from a fii_dii.py dict (or None)."""
    if not isinstance(fii_dii, dict):
        return None
    fii = _safe_float(fii_dii.get("fii_net_cr"))
    dii = _safe_float(fii_dii.get("dii_net_cr"))
    if fii is None and dii is None:
        return None
    if fii is None:
        return 75.0 if dii > 0 else 25.0 if dii < 0 else 50.0
    if dii is None:
        return 75.0 if fii > 0 else 25.0 if fii < 0 else 50.0
    if fii > 0 and dii > 0:
        return 90.0
    if fii < 0 and dii < 0:
        return 10.0
    if fii == 0 and dii == 0:
        return 50.0
    return 65.0 if (fii + dii) > 0 else 35.0


def _score_oi_sentiment(oi_bullish_pct) -> Optional[float]:
    pct = _safe_float(oi_bullish_pct)
    if pct is None:
        return None
    return _clamp(pct)


def _label(score: float) -> str:
    if score >= BULLISH_AT:
        return "Bullish"
    if score >= NEUTRAL_AT:
        return "Neutral"
    return "Bearish"


def compute_bull_score(*, spot, pdh, pdl, gex_snapshot=None,
                       fii_dii=None) -> Optional[dict]:
    """Morning Bull Score, or None when too little is known.

    ``gex_snapshot`` is a GEXSnapshot (or any object with
    ``gamma_flip_level``, ``pcr``, ``india_vix`` and
    ``oi_bullish_pct`` attributes); missing attributes read as
    unknown, never 0. Returns ``{"score": int, "label": str,
    "components": {name: float|None}, "components_used": int}``.
    Never raises.
    """
    try:
        components = {
            "spot_range": _score_spot_range(spot, pdh, pdl),
            "gamma_flip": None,
            "pcr": None,
            "vix": None,
            "fii_dii": _score_fii_dii(fii_dii),
            "oi_sentiment": None,
        }
        if gex_snapshot is not None:
            components["gamma_flip"] = _score_gamma_flip(
                spot, getattr(gex_snapshot, "gamma_flip_level", None))
            components["pcr"] = _score_pcr(
                getattr(gex_snapshot, "pcr", None))
            components["vix"] = _score_vix(
                getattr(gex_snapshot, "india_vix", None))
            components["oi_sentiment"] = _score_oi_sentiment(
                getattr(gex_snapshot, "oi_bullish_pct", None))
        used = {k: v for k, v in components.items() if v is not None}
        if len(used) < MIN_COMPONENTS:
            return None
        total_weight = sum(WEIGHTS[k] for k in used)
        score = sum(WEIGHTS[k] * v for k, v in used.items()) / total_weight
        return {"score": int(round(score)), "label": _label(score),
                "components": components,
                "components_used": len(used)}
    except Exception as exc:  # noqa: BLE001 — display-only, fail open
        logger.warning("Bull Score failed: %s", exc)
        return None


def format_bull_score_line(result: Optional[dict]) -> str:
    """One-line card text, or the unknown fallback.

    The line always says "(morning)": the score is frozen at startup
    (spot is the prev close then), it is not a live intraday score.
    """
    if result is None or result.get("score") is None:
        return ("Bull Score (morning): unknown — not enough inputs "
                "(need at least 3 of 6)")
    return (f"Bull Score (morning): {result['score']}/100 — "
            f"{result['label']} ({result['components_used']} of 6 inputs)")
