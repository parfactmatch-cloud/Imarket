"""Tests for the display-only FII/DII morning bias (fii_dii.py).

Pure unit tests — NSE is never called: the HTTP session is faked.
"""

import unittest
from datetime import date
from unittest import mock

import requests

from fii_dii import (_parse_nsdl_fpi_equity_net, bias_label,
                     fetch_prev_day_fii_dii, format_fii_dii_line)
from terminal_push import build_engine_payload


class _FakeResponse:
    def __init__(self, status_code=200, payload=None, json_raises=False,
                 text=""):
        self.status_code = status_code
        self._payload = payload
        self._json_raises = json_raises
        self.text = text

    def json(self):
        if self._json_raises:
            raise ValueError("not json")
        return self._payload


class _FakeSession:
    """Scripted session: substring -> ordered results (response or
    exception); the last result repeats once the list is exhausted."""

    def __init__(self, script):
        self.script = {k: list(v) for k, v in script.items()}
        self.calls = []
        self.headers = {}

    def get(self, url, timeout=None):
        self.calls.append(url)
        for substr, results in self.script.items():
            if substr in url:
                result = results.pop(0) if len(results) > 1 else results[0]
                if isinstance(result, Exception):
                    raise result
                return result
        raise AssertionError(f"unexpected URL {url}")


_ROWS = [
    {"category": "FII", "buyValue": 12000.5, "sellValue": 14500.25,
     "netValue": -2499.75, "date": "04-Dec-2026"},
    {"category": "DII", "buyValue": 9800.0, "sellValue": 7200.0,
     "netValue": 2600.0, "date": "04-Dec-2026"},
]

_OK = _FakeResponse(200, _ROWS)


class TestFetchPrevDayFiiDii(unittest.TestCase):
    def test_successful_parse(self):
        session = _FakeSession({"option-chain": [_OK],
                                "fiidiiTradeReact": [_OK]})
        got = fetch_prev_day_fii_dii(session=session)
        self.assertEqual(got, {"date": "04-Dec-2026",
                               "fii_net_cr": -2499.75,
                               "dii_net_cr": 2600.0,
                               "source": "NSE"})

    def test_fpi_category_accepted(self):
        rows = [dict(_ROWS[0], category="FPI"), _ROWS[1]]
        session = _FakeSession({"option-chain": [_OK],
                                "fiidiiTradeReact": [_FakeResponse(200, rows)]})
        got = fetch_prev_day_fii_dii(session=session)
        self.assertEqual(got["fii_net_cr"], -2499.75)

    def test_403_returns_none(self):
        session = _FakeSession({
            "option-chain": [_FakeResponse(200)],
            "fiidiiTradeReact": [_FakeResponse(403), _FakeResponse(403)]})
        self.assertIsNone(fetch_prev_day_fii_dii(session=session))

    def test_connection_error_returns_none(self):
        session = _FakeSession({
            "option-chain": [_FakeResponse(200)],
            "fiidiiTradeReact": [requests.exceptions.ConnectionError("down")]})
        self.assertIsNone(fetch_prev_day_fii_dii(session=session))

    def test_session_that_always_raises_returns_none(self):
        session = _FakeSession({
            "option-chain": [RuntimeError("boom")],
            "fiidiiTradeReact": [RuntimeError("boom")]})
        self.assertIsNone(fetch_prev_day_fii_dii(session=session))

    def test_non_json_returns_none(self):
        session = _FakeSession({
            "option-chain": [_OK],
            "fiidiiTradeReact": [_FakeResponse(200, json_raises=True)]})
        self.assertIsNone(fetch_prev_day_fii_dii(session=session))

    def test_non_list_returns_none(self):
        session = _FakeSession({
            "option-chain": [_OK],
            "fiidiiTradeReact": [_FakeResponse(200, {"foo": 1})]})
        self.assertIsNone(fetch_prev_day_fii_dii(session=session))

    def test_missing_net_is_unknown_not_zero(self):
        # A missing netValue must read as unknown, never as 0 flow.
        for bad in (None, "", "n/a"):
            rows = [dict(_ROWS[0], netValue=bad), _ROWS[1]]
            session = _FakeSession({
                "option-chain": [_OK],
                "fiidiiTradeReact": [_FakeResponse(200, rows)]})
            self.assertIsNone(fetch_prev_day_fii_dii(session=session),
                              f"netValue={bad!r} must be unknown, not 0")

    def test_missing_dii_row_is_unknown(self):
        session = _FakeSession({
            "option-chain": [_OK],
            "fiidiiTradeReact": [_FakeResponse(200, [_ROWS[0]])]})
        self.assertIsNone(fetch_prev_day_fii_dii(session=session))

    def test_warmup_failure_still_fetches(self):
        session = _FakeSession({
            "option-chain": [RuntimeError("warm-up down")],
            "fiidiiTradeReact": [_OK]})
        got = fetch_prev_day_fii_dii(session=session)
        self.assertEqual(got["dii_net_cr"], 2600.0)


class TestBiasLabel(unittest.TestCase):
    def test_both_buying(self):
        self.assertEqual(bias_label(100.0, 200.0), "FII+DII buying")

    def test_both_selling(self):
        self.assertEqual(bias_label(-100.0, -200.0), "FII+DII selling")

    def test_mixed(self):
        self.assertEqual(bias_label(-100.0, 200.0),
                         "FII selling, DII buying")
        self.assertEqual(bias_label(100.0, -200.0),
                         "FII buying, DII selling")

    def test_both_unknown(self):
        self.assertEqual(bias_label(None, None), "unknown")

    def test_one_unknown(self):
        self.assertEqual(bias_label(None, 200.0), "DII buying (FII unknown)")
        self.assertEqual(bias_label(-100.0, None),
                         "FII selling (DII unknown)")

    def test_flat(self):
        self.assertEqual(bias_label(0.0, 0.0), "flat")
        self.assertEqual(bias_label(0.0, 200.0), "DII buying")


class TestFormatFiiDiiLine(unittest.TestCase):
    def test_none_is_unknown(self):
        self.assertEqual(format_fii_dii_line(None),
                         "unknown — NSE/NSDL unavailable")

    def test_nse_line(self):
        line = format_fii_dii_line({"date": "04-Dec-2026",
                                    "fii_net_cr": -2499.75,
                                    "dii_net_cr": 2600.0,
                                    "source": "NSE"})
        self.assertEqual(
            line,
            "FII -₹2,500 Cr / DII +₹2,600 Cr — FII selling, DII buying [NSE]")

    def test_nsdl_line_shows_dii_unknown_not_zero(self):
        line = format_fii_dii_line({"date": "04-Dec-2026",
                                    "fii_net_cr": 447.49,
                                    "dii_net_cr": None,
                                    "source": "NSDL"})
        self.assertEqual(
            line,
            "FII +₹447 Cr / DII unknown — FII buying (DII unknown) [NSDL]")


class TestPayloadCarriesFiiDii(unittest.TestCase):
    def _payload(self, fii_dii):
        return build_engine_payload(
            spot=25400.0, pdh=25337.6, pdl=25172.1, pdc=25291.1,
            week_poc=25131.55, gex_snapshot=None, expiry=date(2026, 12, 8),
            bars=[], trading_date=date(2026, 12, 4), fii_dii=fii_dii)

    def test_fii_dii_carried_when_present(self):
        payload = self._payload({"date": "04-Dec-2026",
                                 "fii_net_cr": -2499.75,
                                 "dii_net_cr": 2600.0,
                                 "source": "NSE"})
        self.assertEqual(payload["fiiDii"],
                         {"fiiNetCr": -2499.75, "diiNetCr": 2600.0,
                          "date": "04-Dec-2026", "source": "NSE"})

    def test_nsdl_leg_carries_no_dii(self):
        # NSDL is FPI-only: the payload must omit diiNetCr, never send 0.
        payload = self._payload({"date": "04-Dec-2026",
                                 "fii_net_cr": 447.49,
                                 "dii_net_cr": None,
                                 "source": "NSDL"})
        self.assertEqual(payload["fiiDii"],
                         {"fiiNetCr": 447.49, "date": "04-Dec-2026",
                          "source": "NSDL"})
        self.assertNotIn("diiNetCr", payload["fiiDii"])

    def test_fii_dii_absent_when_none(self):
        payload = self._payload(None)
        self.assertNotIn("fiiDii", payload)


_NSDL_HTML = """
<html><body><table class='tbls01'>
<tr><th>Daily Trends in FPI Investments on 04-Dec-2026</th></tr>
<tr><th>Reporting Date</th><th>Debt/Debt-VRR/Equity/Hybrid</th><th>Investment Route</th><th>Gross Purchases(Rs. Crore)</th><th>Gross Sales (Rs. Crore)</th><th>Net Investment (Rs. Crore)</th><th>Net Investment US($) million</th><th>Conversion (1 USD TO INR)*</th></tr>
<tr><td>04-Dec-2026</td><td>Equity</td><td>Stock Exchange</td><td>15691.23</td><td>15243.06</td><td>448.17</td><td>48.26</td><td>Rs.92.8649</td></tr>
<tr><td>Primary market &amp; others</td><td>0.00</td><td>0.68</td><td>(0.68)</td><td>(0.07)</td></tr>
<tr><td>Sub-total</td><td>15691.23</td><td>15243.74</td><td>447.49</td><td>48.19</td></tr>
<tr><td>Debt-General Limit</td><td>Stock Exchange</td><td>5.39</td><td>1069.49</td><td>(1064.10)</td><td>(114.59)</td></tr>
</table></body></html>
"""


class TestNsdlParse(unittest.TestCase):
    def test_equity_subtotal(self):
        # Sub-total (447.49), not the Stock Exchange row alone (448.17).
        self.assertEqual(_parse_nsdl_fpi_equity_net(_NSDL_HTML),
                         ("04-Dec-2026", 447.49))

    def test_parenthesised_negative(self):
        html = _NSDL_HTML.replace("<td>447.49</td>", "<td>(1,072.71)</td>")
        self.assertEqual(_parse_nsdl_fpi_equity_net(html),
                         ("04-Dec-2026", -1072.71))

    def test_no_equity_group_is_none(self):
        html = _NSDL_HTML.replace("<td>Equity</td>", "<td>Hybrid</td>")
        self.assertIsNone(_parse_nsdl_fpi_equity_net(html))

    def test_garbage_is_none(self):
        self.assertIsNone(_parse_nsdl_fpi_equity_net(""))
        self.assertIsNone(_parse_nsdl_fpi_equity_net("<html></html>"))
        self.assertIsNone(_parse_nsdl_fpi_equity_net("not html at all"))

    def test_malformed_unclosed_cell_still_parses(self):
        # The live page has rows with an unclosed <td> before </tr>;
        # the parser must not crash and must still find the sub-total.
        html = _NSDL_HTML.replace(
            "<td>447.49</td>", "<td>447.49</tr></td>")
        self.assertEqual(_parse_nsdl_fpi_equity_net(html),
                         ("04-Dec-2026", 447.49))


class TestFallbackChain(unittest.TestCase):
    def _nsdl_ok(self):
        return _FakeResponse(200, text=_NSDL_HTML)

    def test_nse_blocked_falls_back_to_nsdl(self):
        session = _FakeSession({
            "option-chain": [_FakeResponse(200)],
            "fiidiiTradeReact": [_FakeResponse(403), _FakeResponse(403)],
            "fpi.nsdl.co.in": [self._nsdl_ok()]})
        got = fetch_prev_day_fii_dii(session=session)
        self.assertEqual(got, {"date": "04-Dec-2026",
                               "fii_net_cr": 447.49,
                               "dii_net_cr": None,
                               "source": "NSDL"})
        self.assertTrue(any("fpi.nsdl" in u for u in session.calls))

    def test_nse_ok_never_calls_nsdl(self):
        session = _FakeSession({"option-chain": [_OK],
                                "fiidiiTradeReact": [_OK]})
        got = fetch_prev_day_fii_dii(session=session)
        self.assertEqual(got["source"], "NSE")
        self.assertFalse(any("fpi.nsdl" in u for u in session.calls))

    def test_both_fail_is_none(self):
        session = _FakeSession({
            "option-chain": [_FakeResponse(200)],
            "fiidiiTradeReact": [_FakeResponse(403), _FakeResponse(403)],
            "fpi.nsdl.co.in": [_FakeResponse(403)]})
        self.assertIsNone(fetch_prev_day_fii_dii(session=session))

    def test_nsdl_unparseable_is_none(self):
        session = _FakeSession({
            "option-chain": [_FakeResponse(200)],
            "fiidiiTradeReact": [_FakeResponse(403), _FakeResponse(403)],
            "fpi.nsdl.co.in": [_FakeResponse(200, text="<html></html>")]})
        self.assertIsNone(fetch_prev_day_fii_dii(session=session))


if __name__ == "__main__":
    unittest.main()
