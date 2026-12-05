"""Tests for the display-only morning Bull Score (bull_score.py).

Pure unit tests — no network, no Fyers, no Telegram. The weights are
the author's stated choice (see bull_score.py); these tests pin the
arithmetic, the missing-data rules and the payload wiring, not an
edge: the score has never been backtested and must never gate a trade.
"""

import unittest
from datetime import date
from types import SimpleNamespace

from bull_score import compute_bull_score, format_bull_score_line
from india_gex_engine import IndiaGEXEngine, OptionStrikeData
from terminal_push import build_engine_payload


def _gex(flip=25500.0, pcr=0.85, vix=15.5, oi=70.0):
    return SimpleNamespace(gamma_flip_level=flip, pcr=pcr,
                           india_vix=vix, oi_bullish_pct=oi)


def _full_inputs():
    return dict(spot=25600.0, pdh=25700.0, pdl=25400.0,
                gex_snapshot=_gex(),
                fii_dii={"fii_net_cr": 1000.0, "dii_net_cr": 500.0,
                         "source": "NSE"})


class TestComputeBullScore(unittest.TestCase):
    def test_hand_checked_full_score(self):
        # spot_range 66.67*0.20=13.33; flip 89.06*0.20=17.81;
        # pcr 60*0.15=9; vix 60*0.15=9; fii/dii 90*0.15=13.5;
        # oi 70*0.15=10.5 -> 73.15 -> 73 Bullish.
        got = compute_bull_score(**_full_inputs())
        self.assertEqual(got["score"], 73)
        self.assertEqual(got["label"], "Bullish")
        self.assertEqual(got["components_used"], 6)

    def test_weight_renormalisation_when_fii_dii_unknown(self):
        # Same inputs, FII/DII dropped: the other five components
        # are renormalised over 0.85 of weight, not scored over 1.0.
        # (13.33+17.81+9+9+10.5)/0.85 = 70.17 -> 70.
        inputs = _full_inputs()
        inputs["fii_dii"] = None
        got = compute_bull_score(**inputs)
        self.assertEqual(got["score"], 70)
        self.assertEqual(got["components_used"], 5)
        self.assertIsNone(got["components"]["fii_dii"])

    def test_fewer_than_half_components_is_unknown_not_mid(self):
        # Only the spot-range component: 1 of 6 -> unknown, never 50.
        got = compute_bull_score(spot=25600.0, pdh=25700.0, pdl=25400.0,
                                 gex_snapshot=None, fii_dii=None)
        self.assertIsNone(got)
        # Two components is still fewer than half -> unknown.
        got = compute_bull_score(
            spot=25600.0, pdh=25700.0, pdl=25400.0, gex_snapshot=None,
            fii_dii={"fii_net_cr": 1000.0, "dii_net_cr": 500.0})
        self.assertIsNone(got)

    def test_missing_is_unknown_never_zero(self):
        # A GEX snapshot carrying no VIX / PCR / flip / OI must drop
        # those components, not score them 0 (bearish).
        gex = SimpleNamespace(gamma_flip_level=None, pcr=None,
                              india_vix=None, oi_bullish_pct=None)
        got = compute_bull_score(spot=25600.0, pdh=25700.0, pdl=25400.0,
                                 gex_snapshot=gex,
                                 fii_dii={"fii_net_cr": -1000.0,
                                          "dii_net_cr": -500.0})
        # Only spot_range (66.67) and fii/dii (10) survive: 2 of 6.
        self.assertIsNone(got)

    def test_measured_zero_is_not_unknown(self):
        # FII and DII both exactly 0 is a measured flat, scored 50 —
        # and with the other five components the score still computes.
        inputs = _full_inputs()
        inputs["fii_dii"] = {"fii_net_cr": 0.0, "dii_net_cr": 0.0}
        got = compute_bull_score(**inputs)
        self.assertEqual(got["components"]["fii_dii"], 50.0)
        self.assertEqual(got["components_used"], 6)
        # (13.33+17.81+9+9+7.5+10.5)/1.0 = 67.15 -> 67 Neutral/Bullish.
        self.assertEqual(got["score"], 67)
        self.assertEqual(got["label"], "Bullish")

    def test_bearish_and_neutral_labels(self):
        bearish = compute_bull_score(
            spot=25450.0, pdh=25700.0, pdl=25400.0,
            gex_snapshot=_gex(flip=25800.0, pcr=1.50, vix=22.0, oi=10.0),
            fii_dii={"fii_net_cr": -1000.0, "dii_net_cr": -500.0})
        # spot 16.67, flip ~13, pcr 20, vix 20, fii 10, oi 10 -> ~15.
        self.assertEqual(bearish["label"], "Bearish")
        self.assertLess(bearish["score"], 45)

    def test_spot_range_clamps_outside_the_day_range(self):
        got = compute_bull_score(spot=26000.0, pdh=25700.0, pdl=25400.0,
                                 gex_snapshot=_gex(),
                                 fii_dii={"fii_net_cr": 1.0,
                                          "dii_net_cr": 1.0})
        self.assertEqual(got["components"]["spot_range"], 100.0)
        got = compute_bull_score(spot=25000.0, pdh=25700.0, pdl=25400.0,
                                 gex_snapshot=_gex(),
                                 fii_dii={"fii_net_cr": 1.0,
                                          "dii_net_cr": 1.0})
        self.assertEqual(got["components"]["spot_range"], 0.0)

    def test_bad_inputs_never_raise(self):
        self.assertIsNone(compute_bull_score(
            spot="n/a", pdh=None, pdl=None, gex_snapshot=object(),
            fii_dii="garbage"))
        # Inverted day range drops that component (None), and with
        # no GEX and no FII/DII there is nothing left to score on.
        self.assertIsNone(compute_bull_score(
            spot=25600.0, pdh=25400.0, pdl=25700.0,  # inverted range
            gex_snapshot=None, fii_dii=None))

    def test_one_sided_fii_dii_uses_known_side(self):
        inputs = _full_inputs()
        inputs["fii_dii"] = {"fii_net_cr": 1000.0, "dii_net_cr": None,
                             "source": "NSDL"}
        got = compute_bull_score(**inputs)
        self.assertEqual(got["components"]["fii_dii"], 75.0)


class TestFormatBullScoreLine(unittest.TestCase):
    def test_scored_line(self):
        line = format_bull_score_line(compute_bull_score(**_full_inputs()))
        self.assertEqual(line, "Bull Score (morning): 73/100 — Bullish "
                               "(6 of 6 inputs)")

    def test_unknown_line(self):
        self.assertEqual(
            format_bull_score_line(None),
            "Bull Score (morning): unknown — not enough inputs "
            "(need at least 3 of 6)")


class TestOiSentimentFromChain(unittest.TestCase):
    def _chain(self, oich_pairs):
        rows = []
        for i, (strike, c_oich, p_oich) in enumerate(oich_pairs):
            rows.append(OptionStrikeData(
                strike=float(strike), call_oi=100000, put_oi=100000,
                call_iv=0.13, put_iv=0.13, call_ltp=100.0, put_ltp=100.0,
                call_oich=c_oich, put_oich=p_oich))
        return rows

    def test_bullish_oi_share_is_100_when_only_bullish_flow(self):
        snap = IndiaGEXEngine().process_chain(
            "NIFTY", 25450.0, 0.01, self._chain(
                [(25400, 100, -50), (25500, 200, 0)]))
        self.assertEqual(snap.total_call_oich, 300.0)
        self.assertEqual(snap.total_put_oich, -50.0)
        self.assertEqual(snap.oi_bullish_pct, 100.0)

    def test_bearish_oi_share_is_zero_not_none(self):
        snap = IndiaGEXEngine().process_chain(
            "NIFTY", 25450.0, 0.01, self._chain([(25400, -100, 100)]))
        self.assertEqual(snap.oi_bullish_pct, 0.0)

    def test_no_oi_change_is_unknown_not_50(self):
        snap = IndiaGEXEngine().process_chain(
            "NIFTY", 25450.0, 0.01, self._chain([(25400, 0, 0)]))
        self.assertIsNone(snap.oi_bullish_pct)


class TestPayloadCarriesBullScore(unittest.TestCase):
    def _payload(self, bull_score):
        return build_engine_payload(
            spot=25400.0, pdh=25337.6, pdl=25172.1, pdc=25291.1,
            week_poc=25131.55, gex_snapshot=None, expiry=date(2026, 12, 8),
            bars=[], trading_date=date(2026, 12, 4),
            bull_score=bull_score)

    def test_bull_score_carried_when_scored(self):
        payload = self._payload({"score": 73, "label": "Bullish",
                                 "components_used": 6, "components": {}})
        self.assertEqual(payload["bullScore"],
                         {"score": 73, "label": "Bullish",
                          "componentsUsed": 6})

    def test_unknown_score_leaves_field_out(self):
        self.assertNotIn("bullScore", self._payload(None))
        self.assertNotIn(
            "bullScore", self._payload({"score": None, "label": "unknown",
                                        "components_used": 0}))


if __name__ == "__main__":
    unittest.main()
