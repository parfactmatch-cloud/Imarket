"""Previous-day FII/DII cash flow — display-only morning bias for the Jev Engine.

Fallback chain, both fail-open:

1. Primary: NSE's public ``fiidiiTradeReact`` endpoint, the same
   endpoint the standalone nse-institutional-flow tracker uses. NSE
   blocks many cloud/datacentre IPs (HTTP 403), and even on a
   residential IP the fetch is flaky (~20% success in the tracker's
   own history).
2. Fallback: NSDL's FPI page (``fpi.nsdl.co.in/web/Reports/
   Latest.aspx``), which does NOT block this VM. NSDL publishes FPI
   (foreign) flows only — no DII — so a fallback hit returns the FPI
   equity net with ``dii_net_cr`` None and the card shows DII as
   unknown, never 0.

Any failure at any step returns None and the engine carries on with
the cards showing "unknown". Missing or empty values are unknown
(None), never 0 — a failed fetch must never read as neutral flow.

Nothing in this module influences a signal, an entry, an exit or a
risk check. It is a morning-bias label for the Telegram cards only.
"""

from __future__ import annotations

import logging
import time
from html.parser import HTMLParser
from typing import Optional

import requests

logger = logging.getLogger(__name__)

NSE_BASE = "https://www.nseindia.com"
NSE_OPTION_CHAIN_PAGE = f"{NSE_BASE}/option-chain"
NSE_FII_DII_URL = f"{NSE_BASE}/api/fiidiiTradeReact"
NSDL_FPI_URL = "https://www.fpi.nsdl.co.in/web/Reports/Latest.aspx"

# Browser-like headers: NSE requires a session warmed by a page visit
# before its JSON APIs answer. The /option-chain page (not the
# homepage, which 403s bots) sets the cookies the APIs need.
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate, br",
    "Referer": NSE_BASE,
    "Connection": "keep-alive",
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-origin",
}

_TIMEOUT_SECONDS = 10


class _NsdlTableParser(HTMLParser):
    """Collects tables as lists of rows (each row a list of cell texts)."""

    def __init__(self):
        super().__init__()
        self.tables = []
        self._table = None
        self._row = None
        self._cell = None

    def handle_starttag(self, tag, attrs):
        if tag == "table" and self._table is None:
            self._table = []
        elif tag == "tr" and self._table is not None:
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = ""

    def handle_endtag(self, tag):
        # Real pages are messy (e.g. an unclosed <td> before </tr>):
        # never crash, just drop the dangling cell.
        if tag == "table" and self._table is not None:
            self.tables.append(self._table)
            self._table = None
        elif tag == "tr" and self._row is not None:
            # Flush an unclosed cell first, so its value survives.
            if self._cell is not None:
                self._row.append(self._cell.strip())
                self._cell = None
            if self._table is not None:
                self._table.append(self._row)
            self._row = None
        elif tag in ("td", "th") and self._cell is not None:
            if self._row is not None:
                self._row.append(self._cell.strip())
            self._cell = None

    def handle_data(self, data):
        if self._cell is not None:
            self._cell += data


def _parse_nsdl_number(text) -> Optional[float]:
    """'1,234.56' -> 1234.56; '(1,234.56)' -> -1234.56; else None.

    NSDL writes negatives in parentheses.
    """
    if text is None:
        return None
    text = str(text).strip()
    if not text:
        return None
    negative = text.startswith("(") and text.endswith(")")
    if negative:
        text = text[1:-1]
    text = text.replace(",", "").strip()
    try:
        value = float(text)
    except ValueError:
        return None
    return -value if negative else value


def _parse_nsdl_fpi_equity_net(html: str) -> Optional[tuple]:
    """Daily FPI equity net (Rs crore) from the NSDL Latest page.

    Returns (reporting_date, net_cr) from the Equity 'Sub-total' row
    of the 'Daily Trends in FPI Investments' table, or None when the
    page shape is unexpected. The sub-total is the day's total equity
    net (stock exchange + primary market). A full row carries
    [date, category, route, ...]; continuation rows omit date/category
    and shift two columns left.
    """
    try:
        parser = _NsdlTableParser()
        parser.feed(html)
    except Exception:
        return None
    for table in parser.tables:
        title_idx = None
        for i, row in enumerate(table):
            if row and "Daily Trends in FPI Investments" in row[0]:
                title_idx = i
                break
        if title_idx is None:
            continue
        header_idx = None
        net_col = None
        for i in range(title_idx + 1, len(table)):
            for j, cell in enumerate(table[i]):
                if "Net Investment (Rs. Crore)" in cell:
                    header_idx = i
                    net_col = j
                    break
            if header_idx is not None:
                break
        if header_idx is None:
            return None
        cur_date = None
        cur_category = None
        for row in table[header_idx + 1:]:
            if not row:
                continue
            if len(row) >= 8:
                cur_date = row[0].strip() or cur_date
                cur_category = row[1].strip() or cur_category
                route = row[2].strip()
                net = (_parse_nsdl_number(row[net_col])
                       if len(row) > net_col else None)
            elif len(row) >= 4:
                route = row[0].strip()
                idx = net_col - 2
                net = (_parse_nsdl_number(row[idx])
                       if 0 <= idx < len(row) else None)
            else:
                continue
            if cur_category == "Equity" and route == "Sub-total":
                if net is None:
                    return None
                return (cur_date, net)
        return None
    return None


def _safe_float(value) -> Optional[float]:
    """Parse a number; None for missing, empty or non-numeric values."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.strip().replace(",", "")
        if not value:
            return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _warm_session(session) -> None:
    """Visit the option-chain page so NSE sets its session cookies.

    Any failure is tolerated — the API call may still succeed.
    """
    try:
        session.get(NSE_OPTION_CHAIN_PAGE, timeout=_TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001 — warm-up must never raise
        logger.debug("NSE session warm-up failed: %s", exc)


def _fetch_rows(session) -> Optional[list]:
    """GET the FII/DII endpoint once, with one cookie re-warm on 401/403."""
    try:
        response = session.get(NSE_FII_DII_URL, timeout=_TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001 — network failure is "unknown"
        logger.warning("FII/DII fetch failed: %s", exc)
        return None
    if response.status_code in (401, 403):
        # Cookies expired. Re-warm once and retry once.
        logger.debug("FII/DII got HTTP %s; re-warming session once",
                     response.status_code)
        _warm_session(session)
        time.sleep(2)
        try:
            response = session.get(NSE_FII_DII_URL, timeout=_TIMEOUT_SECONDS)
        except Exception as exc:  # noqa: BLE001
            logger.warning("FII/DII retry failed: %s", exc)
            return None
    if response.status_code != 200:
        logger.warning("FII/DII got HTTP %s", response.status_code)
        return None
    try:
        data = response.json()
    except Exception as exc:  # noqa: BLE001 — non-JSON body is "unknown"
        logger.warning("FII/DII returned non-JSON: %s", exc)
        return None
    if not isinstance(data, list):
        logger.warning("FII/DII returned unexpected shape: %s", type(data))
        return None
    return data


def _fetch_nse_fii_dii(session) -> Optional[dict]:
    """Primary leg: NSE ``fiidiiTradeReact``. None on any failure."""
    _warm_session(session)
    rows = _fetch_rows(session)
    if not rows:
        return None
    fii_net = dii_net = None
    data_date = None
    for row in rows:
        if not isinstance(row, dict):
            continue
        category = str(row.get("category", "")).upper()
        net = _safe_float(row.get("netValue"))
        if data_date is None and row.get("date"):
            data_date = str(row["date"])
        if "FII" in category or "FPI" in category:
            fii_net = net
        elif "DII" in category:
            dii_net = net
    if fii_net is None or dii_net is None:
        logger.warning("NSE FII/DII incomplete (FII=%s, DII=%s); treating "
                       "as unknown", fii_net, dii_net)
        return None
    return {"date": data_date, "fii_net_cr": fii_net,
            "dii_net_cr": dii_net, "source": "NSE"}


def _fetch_nsdl_fpi(session) -> Optional[dict]:
    """Fallback leg: NSDL FPI page. FPI equity net only — no DII.

    Returns the FPI net with ``dii_net_cr`` None (DII is unknown,
    never 0) and source "NSDL".
    """
    try:
        response = session.get(NSDL_FPI_URL, timeout=15)
    except Exception as exc:  # noqa: BLE001 — network failure is "unknown"
        logger.warning("NSDL FPI fetch failed: %s", exc)
        return None
    if response.status_code != 200:
        logger.warning("NSDL FPI got HTTP %s", response.status_code)
        return None
    try:
        parsed = _parse_nsdl_fpi_equity_net(response.text)
    except Exception as exc:  # noqa: BLE001 — parse failure is "unknown"
        logger.warning("NSDL FPI parse failed: %s", exc)
        return None
    if parsed is None:
        logger.warning("NSDL FPI page had no Equity sub-total")
        return None
    date_str, net = parsed
    return {"date": date_str, "fii_net_cr": net,
            "dii_net_cr": None, "source": "NSDL"}


def fetch_prev_day_fii_dii(session=None) -> Optional[dict]:
    """Fetch the previous trading day's FII/DII cash net (Rs crore).

    NSE first, NSDL FPI as fallback. Returns ``{"date", "fii_net_cr",
    "dii_net_cr", "source"}`` — ``source`` is "NSE" or "NSDL", and
    ``dii_net_cr`` is None on the NSDL leg (FPI only). Returns None
    when both legs fail. Never raises. ``session`` is injectable for
    tests; when omitted a fresh browser-like requests session is
    created.
    """
    try:
        if session is None:
            session = requests.Session()
            session.headers.update(_HEADERS)
        nse = _fetch_nse_fii_dii(session)
        if nse is not None:
            return nse
        logger.info("NSE FII/DII unavailable; trying NSDL FPI fallback")
        return _fetch_nsdl_fpi(session)
    except Exception as exc:  # noqa: BLE001 — fail open, always
        logger.warning("FII/DII fetch failed: %s", exc)
        return None


def _side(value: Optional[float]) -> Optional[str]:
    """'buying' / 'selling' / 'flat' for one net value; None if unknown."""
    if value is None:
        return None
    if value > 0:
        return "buying"
    if value < 0:
        return "selling"
    return "flat"


def bias_label(fii_net_cr: Optional[float],
               dii_net_cr: Optional[float]) -> str:
    """Short plain-English label for a FII/DII pair. Display-only.

    Both unknown -> "unknown". One unknown -> the known side plus
    "(other unknown)". Both known -> "FII+DII buying", "FII+DII
    selling", "FII selling, DII buying", "FII buying, DII selling",
    or "flat" when both are exactly zero.
    """
    fii = _side(fii_net_cr)
    dii = _side(dii_net_cr)
    if fii is None and dii is None:
        return "unknown"
    if fii is None:
        return f"DII {dii} (FII unknown)"
    if dii is None:
        return f"FII {fii} (DII unknown)"
    if fii == "flat" and dii == "flat":
        return "flat"
    if fii == "flat":
        return f"DII {dii}"
    if dii == "flat":
        return f"FII {fii}"
    if fii == dii:
        return f"FII+DII {fii}"
    return f"FII {fii}, DII {dii}"


def _fmt_cr(value: float) -> str:
    """'+₹1,234 Cr' / '-₹567 Cr' / '₹0 Cr'."""
    sign = "+" if value > 0 else "-" if value < 0 else ""
    return f"{sign}₹{abs(value):,.0f} Cr"


def format_fii_dii_line(data: Optional[dict]) -> str:
    """One-line card text for a fetched dict, or the unknown fallback.

    The source ("NSE" or "NSDL") is shown in brackets. On the NSDL
    leg DII is unknown, never 0.
    """
    if data is None:
        return "unknown — NSE/NSDL unavailable"
    label = bias_label(data.get("fii_net_cr"), data.get("dii_net_cr"))
    dii = data.get("dii_net_cr")
    dii_text = _fmt_cr(dii) if dii is not None else "unknown"
    source = data.get("source") or ""
    suffix = f" [{source}]" if source else ""
    return (f"FII {_fmt_cr(data['fii_net_cr'])} / "
            f"DII {dii_text} — {label}{suffix}")
