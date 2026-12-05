"""Tests for the display-only rolling CVD (rolling_cvd.py).

Pure unit tests — no network, no Fyers, no Telegram. Two things are
pinned here:

1. The rolling maths: the last 12 completed 5-minute bars' deltas,
   summed exactly (same tick-classified bar deltas as the session
   CVD — this is a window sum, not a proxy and not a new feed).
2. The signal gate is UNCHANGED: ``LagNeutralizedEngine`` still
   decides on the session CVD (``cvd_delta``) alone. A strongly
   negative rolling CVD must not block a BUY whose session CVD is
   positive, and a strongly positive rolling CVD must not create a
   BUY whose session CVD is negative.
"""

import unittest
from datetime import date
from types import SimpleNamespace

from advanced_auction_footprint_engine import FootprintBar
from lag_neutralized_engine import FastBar, LagNeutralizedEngine
from rolling_cvd import (ROLLING_WINDOW_BARS, format_cvd_line,
                         format_rolling_cvd_value, rolling_cvd,
                         summarise_cvd)
from terminal_push import build_engine_payload


def _bars(deltas):
    return [FootprintBar(timestamp=f"09:{15 + i * 5:02d}", open=25000.0,
                         high=25010.0, low=24990.0, close=25000.0,
                         volume=100, bar_delta=d) for i, d in enumerate(deltas)]


def _rising_history(n=14, start=24000.0, step=10.0):
    return [FastBar(f"09:{15 + i * 5:02d}", c - 2, c + 5, c - 5, c, 1000, 300)
            for i, c in enumerate([start + j * step for j in range(n)])]


class TestRollingCvdMaths(unittest.TestCase):
    def test_last_twelve_bars_only(self):
        # Deltas 1..15: the window is the last 12 (4..15), sum 114.
        got = rolling_cvd(_bars(list(range(1, 16))))
        self.assertEqual(got, {"rolling_60m": 114, "bars_used": 12})
        self.assertEqual(ROLLING_WINDOW_BARS, 12)

    def test_fewer_than_twelve_bars_uses_what_exists(self):
        got = rolling_cvd(_bars([100, -50, 25, -25]))
        self.assertEqual(got, {"rolling_60m": 50, "bars_used": 4})

    def test_no_bars_is_unknown_not_zero(self):
        self.assertIsNone(rolling_cvd([]))
        self.assertIsNone(rolling_cvd(None))

    def test_bars_without_a_delta_are_unknown(self):
        self.assertIsNone(rolling_cvd([SimpleNamespace()]))
        self.assertIsNone(rolling_cvd([{"no_delta": 1}]))

    def test_measured_zero_is_a_real_zero(self):
        # Bars exist and their deltas net to exactly 0: that is a
        # measured balanced hour, not missing data.
        got = rolling_cvd(_bars([100, -100]))
        self.assertEqual(got, {"rolling_60m": 0, "bars_used": 2})

    def test_dict_and_int_bars_accepted(self):
        self.assertEqual(rolling_cvd([{"bar_delta": 5}, {"bar_delta": -2}]),
                         {"rolling_60m": 3, "bars_used": 2})
        self.assertEqual(rolling_cvd([5, -2]), {"rolling_60m": 3,
                                                "bars_used": 2})

    def test_bad_bars_never_raise(self):
        self.assertIsNone(rolling_cvd([object(), None, "garbage"]))


class TestSummariseAndFormat(unittest.TestCase):
    def test_summary_carries_both_values(self):
        got = summarise_cvd(session_cvd=12345, bars=_bars([10] * 15))
        self.assertEqual(got, {"session_cvd": 12345, "rolling_60m": 120,
                               "bars_used": 12})

    def test_session_zero_at_open_is_real_not_unknown(self):
        got = summarise_cvd(session_cvd=0, bars=[])
        self.assertEqual(got, {"session_cvd": 0, "rolling_60m": None,
                               "bars_used": 0})

    def test_format_line_with_bars(self):
        line = format_cvd_line(12345, _bars([10] * 15))
        self.assertEqual(line, "CVD — session +12,345 / 60m (12 bars) +120")

    def test_format_line_no_bars_yet(self):
        self.assertEqual(format_cvd_line(0, []),
                         "CVD — session 0 / 60m unknown (no bars yet)")

    def test_format_rolling_value(self):
        summary = summarise_cvd(session_cvd=-500, bars=_bars([-100] * 3))
        self.assertEqual(format_rolling_cvd_value(summary), "-300 (3 bars)")
        self.assertEqual(format_rolling_cvd_value(None),
                         "unknown — no bars yet")
        self.assertEqual(format_rolling_cvd_value(
            {"session_cvd": 0, "rolling_60m": None, "bars_used": 0}),
            "unknown — no bars yet")


class TestPayloadCarriesCvd(unittest.TestCase):
    def _payload(self, cvd):
        return build_engine_payload(
            spot=25400.0, pdh=25337.6, pdl=25172.1, pdc=25291.1,
            week_poc=25131.55, gex_snapshot=None, expiry=date(2026, 12, 8),
            bars=[], trading_date=date(2026, 12, 4), cvd=cvd)

    def test_cvd_carried_when_present(self):
        payload = self._payload({"session_cvd": 12345, "rolling_60m": 120,
                                 "bars_used": 12})
        self.assertEqual(payload["cvd"],
                         {"sessionCvd": 12345, "rolling60m": 120,
                          "barsUsed": 12})

    def test_rolling_unknown_still_carries_session(self):
        payload = self._payload({"session_cvd": 0, "rolling_60m": None,
                                 "bars_used": 0})
        self.assertEqual(payload["cvd"], {"sessionCvd": 0})

    def test_cvd_absent_when_none(self):
        self.assertNotIn("cvd", self._payload(None))


class TestSignalGateUnchanged(unittest.TestCase):
    """The gate reads session CVD only — rolling CVD cannot change it.

    Setup mirrors tests/test_jev_engine.py: rising history, close
    above the 6-bar ceiling, mature sub-bar, positive dealer gamma.
    With session CVD +500 the gate fires EARLY_BUY even when the
    rolling 60m CVD is strongly negative; with session CVD -500 it
    HOLDs even when the rolling 60m CVD is strongly positive.
    """

    def _decision(self, session_cvd):
        engine = LagNeutralizedEngine(pdh=24200.0, pdl=23900.0,
                                      pdc=24000.0)
        history = _rising_history()
        ceiling = max(b.high for b in history[-6:])
        current = FastBar("11:00", 24120, 24140, 24110, ceiling + 10,
                          1000, 270)
        return engine.evaluate_lag_free_execution(
            current, history, dealer_net_dex=125000.0,
            cvd_delta=session_cvd)

    def test_negative_rolling_does_not_veto_a_buy(self):
        # Rolling 60m CVD is -10,000 (last 12 bars all -833 or so),
        # session CVD is +500: the gate must still fire.
        rolled = rolling_cvd(_bars([-1000] * 12))
        self.assertEqual(rolled["rolling_60m"], -12000)
        self.assertEqual(self._decision(session_cvd=500)["signal"],
                         "EARLY_BUY")

    def test_positive_rolling_does_not_create_a_buy(self):
        rolled = rolling_cvd(_bars([1000] * 12))
        self.assertEqual(rolled["rolling_60m"], 12000)
        self.assertEqual(self._decision(session_cvd=-500)["signal"],
                         "HOLD")

    def test_gate_still_uses_the_passed_cvd_delta(self):
        # The gate's only CVD input is its cvd_delta argument: flip
        # that argument and the signal flips, with everything else
        # identical.
        self.assertEqual(self._decision(500)["signal"], "EARLY_BUY")
        self.assertEqual(self._decision(-500)["signal"], "HOLD")
        self.assertEqual(self._decision(0)["signal"], "HOLD")


if __name__ == "__main__":
    unittest.main()
