"""Tests for replay_chain.py — the read-only backtest replay.

All fixtures are synthetic archives built in-memory (no live Fyers
or NSE calls, no files read except through load_archive on temp
files). The fixture day is Monday 2026-12-07, expiry Tue 2026-12-08.
"""
import json
import math
import os
import tempfile
from datetime import date, datetime, time, timedelta, timezone

import pytest

from config import JevConfig
from replay_chain import (
    breakeven_t2_rate,
    build_spot_bars,
    derive_levels,
    detect_trading_expiry,
    expected_value,
    expected_value_with_slippage,
    load_archive,
    record_to_chain,
    replay_day,
)

IST = timezone(timedelta(hours=5, minutes=30))
DAY = "2026-12-07"
EXPIRY = "2026-12-08"
STRIKES = list(range(24800, 25401, 50))


def _spot_path(kind="rise"):
    """Per-minute spot (idx 0 = 09:15 IST) for the fixture day."""
    spots = []
    for idx in range(375):  # 09:15 .. 15:29
        if kind == "rise":
            if idx < 30:
                s = 25000.0
            elif idx < 60:
                s = 25000.0 + 2.0 * (idx - 29)
            else:
                s = 25100.0
        elif kind == "rise_twice":
            if idx < 30:
                s = 25000.0
            elif idx < 60:
                s = 25000.0 + 2.0 * (idx - 29)
            elif idx < 90:
                s = 25100.0
            else:
                s = 25180.0
        elif kind == "fall":
            # Falls early (bars 1-6) so the 12-bar slope is negative by
            # bar 13, then flat at 25000 so no bar breaks its base
            # before bar 13, which drops to 24900.
            if idx < 10:
                s = 25100.0
            elif idx < 30:
                s = 25100.0 - 5.0 * (idx - 9)
            elif idx < 60:
                s = 25000.0
            else:
                s = 24900.0
        else:  # flat
            s = 25000.0
        spots.append(s)
    return spots


def _default_premium(strike, side, spot, idx):
    if side == "CE":
        return round(max(5.0, 60.0 + (spot - strike) * 0.5), 2)
    return round(max(5.0, 60.0 + (strike - spot) * 0.5), 2)


def make_records(day=DAY, expiry=EXPIRY, spot_kind="rise",
                 call_oi=10000, put_oi=100000, iv=0.165,
                 premium_scripts=None, wide_spread=()):
    """One synthetic archive day: one record per minute, 09:15-15:29.

    ``premium_scripts`` maps (strike, side) -> {minute_idx: ltp} and
    overrides the default premium formula for those legs.
    ``wide_spread`` is a set of (strike, side) whose bid/ask is 3.0
    wide (over the 1.0 entry filter).
    """
    premium_scripts = premium_scripts or {}
    spots = _spot_path(spot_kind)
    day_date = date.fromisoformat(day)
    records = []
    for idx, spot in enumerate(spots):
        ts = datetime.combine(day_date, time(9, 15), tzinfo=IST) + timedelta(minutes=idx)
        strikes = []
        for strike in STRIKES:
            row = {"strike": strike,
                   "call_oi": call_oi, "put_oi": put_oi,
                   "call_oich": 0, "put_oich": 0,
                   "call_iv": iv, "put_iv": iv}
            for side, key in (("CE", "call"), ("PE", "put")):
                script = premium_scripts.get((strike, side), {})
                ltp = script.get(idx, _default_premium(strike, side, spot, idx))
                if (strike, side) in wide_spread:
                    bid, ask = round(ltp - 1.5, 2), round(ltp + 1.5, 2)
                else:
                    bid, ask = round(ltp - 0.25, 2), round(ltp + 0.25, 2)
                row[f"{key}_ltp"] = ltp
                row[f"{key}_bid"] = bid
                row[f"{key}_ask"] = ask
                row[f"{key}_gamma"] = 0.0
                row[f"{key}_delta"] = 0.0
                row[f"{key}_volume"] = 100
            strikes.append(row)
        records.append({
            "ts": ts.astimezone(timezone.utc).isoformat(),
            "trading_date": day,
            "expiry": expiry,
            "spot": spot,
            "vix": 16.5,
            "call_wall": 25200, "put_wall": 24800,
            "max_pain": 25000, "pcr": 1.0, "pcr_oi_change": 1.0,
            "strikes": strikes,
        })
    return records


def make_prior_days(n=5, spot=24500.0, days=None):
    """Prior-day archives: flat spot, so PDC = spot and POC = spot."""
    days = days or ["2026-11-30", "2026-12-01", "2026-12-02",
                    "2026-12-03", "2026-12-04"][:n]
    out = []
    for d in days:
        recs = []
        for idx in range(60):  # 09:15..10:14 is enough for levels
            ts = datetime.combine(date.fromisoformat(d), time(9, 15),
                                  tzinfo=IST) + timedelta(minutes=idx)
            recs.append({
                "ts": ts.astimezone(timezone.utc).isoformat(),
                "trading_date": d, "expiry": EXPIRY, "spot": spot,
                "vix": 16.5, "strikes": [{"strike": 25000, "call_oi": 1,
                                           "put_oi": 1}],
            })
        out.append((d, recs))
    return out


def _t2_script():
    # Entry snapshot is idx 64 (10:19, bar 13 close): 68. Then T1, then T2.
    return {(25100, "CE"): {64: 68.0, 65: 80.0, 66: 100.0, 67: 110.0,
                            68: 125.0, 69: 140.0}}


def _stop_script():
    return {(25100, "CE"): {64: 68.0, 65: 55.0, 66: 40.0, 67: 33.0}}


def _breakeven_script():
    # T1 at idx 66 (105 >= 102) moves the stop to breakeven (68.34);
    # idx 69 touches 68.34 exactly -> breakeven exit.
    return {(25100, "CE"): {64: 68.0, 65: 90.0, 66: 105.0, 67: 85.0,
                            68: 70.0, 69: 68.34}}


# --------------------------------------------------------------------------
# Archive loading / parsing
# --------------------------------------------------------------------------

def test_load_archive_skips_bad_lines_and_sorts():
    recs = make_records()
    lines = [json.dumps(r) for r in recs]
    lines.insert(5, "{not json")
    lines.insert(10, json.dumps({"ts": "2026-12-07T03:45:00+00:00"}))  # no spot
    lines = lines[::-1]  # reversed: loader must sort by ts
    with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as fh:
        fh.write("\n".join(lines))
        path = fh.name
    try:
        loaded, skipped = load_archive(path)
    finally:
        os.unlink(path)
    assert skipped == 2
    assert len(loaded) == len(recs)
    assert loaded[0]["spot"] == 25000.0
    assert loaded[-1]["spot"] == 25100.0


def test_detect_trading_expiry_ignores_wide_chain_records():
    recs = make_records()
    wide = make_records(expiry="2026-12-15", spot_kind="flat")
    wide = wide[::5]  # wide poll every 5 minutes
    assert detect_trading_expiry(recs + wide) == EXPIRY


def test_record_to_chain_maps_archived_fields():
    rec = make_records()[0]
    chain = record_to_chain(rec)
    assert len(chain) == len(STRIKES)
    atm = [d for d in chain if d.strike == 25000][0]
    assert atm.call_oi == 10000 and atm.put_oi == 100000
    assert atm.call_iv == pytest.approx(0.165)
    assert atm.call_ltp == pytest.approx(60.0)  # ATM, spot == strike
    assert atm.call_bid == pytest.approx(59.75)
    assert atm.call_ask == pytest.approx(60.25)


def test_build_spot_bars_from_minute_spots():
    bars = build_spot_bars(make_records())
    assert bars[0].timestamp == "09:15"
    assert bars[0].open == 25000.0 and bars[0].close == 25000.0
    assert bars[12].timestamp == "10:15"  # bar 13
    assert bars[12].close == 25100.0
    assert bars[12].elapsed_seconds == 300
    assert all(b.volume == 0 for b in bars)  # volume is not archived


def test_derive_levels_from_prior_days():
    levels = derive_levels(make_prior_days())
    assert levels["pdc"] == 24500.0
    assert levels["pdh"] == 24500.0 and levels["pdl"] == 24500.0
    assert levels["current_week"].poc == 24500.0
    assert levels["prev_week"].poc == 24500.0
    assert derive_levels([]) == {}


# --------------------------------------------------------------------------
# EV maths (audit §2)
# --------------------------------------------------------------------------

def test_expected_value_matches_audit_table():
    assert expected_value(0.30, 0.0) == pytest.approx(-0.05)
    assert expected_value(0.30, 0.15) == pytest.approx(0.025)
    assert expected_value(0.30, 0.30) == pytest.approx(0.10)
    assert expected_value_with_slippage(0.30, 0.15) == pytest.approx(0.021, abs=1e-3)
    assert breakeven_t2_rate(0.0) == pytest.approx(1 / 3)
    assert breakeven_t2_rate(0.15) == pytest.approx(0.2833, abs=1e-3)
    assert breakeven_t2_rate(0.30) == pytest.approx(0.2333, abs=1e-3)


# --------------------------------------------------------------------------
# Full-day replays
# --------------------------------------------------------------------------

def _replay(records, **kw):
    levels = derive_levels(make_prior_days())
    return replay_day(records, levels=levels, **kw)


def test_signal_fires_and_hits_t2():
    res = _replay(make_records(premium_scripts=_t2_script()))
    assert res["candidate_signals"] == 1
    assert res["trades_opened"] == 1
    assert len(res["trades"]) == 1
    t = res["trades"][0]
    assert t["direction"] == "BUY" and t["strike"] == 25100.0
    assert t["entry_quote"] == 68.0 and t["entry_fill"] == 68.34
    assert t["outcome"] == "TARGET_2"
    assert t["exit_price"] == 140.0
    assert t["pnl_rs"] == pytest.approx((140.0 - 68.34) * 75)
    assert res["rates"] == {"t2": 1.0, "breakeven": 0.0, "stop_loss": 0.0,
                            "resolved_trades": 1}
    assert res["ev_pct_of_premium"]["nominal"] == pytest.approx(1.0)
    assert res["not_measurable"] == ["cvd", "footprint_absorption",
                                     "footprint_single_time_framing"]


def test_signal_stops_out():
    res = _replay(make_records(premium_scripts=_stop_script()))
    assert res["trades_opened"] == 1
    t = res["trades"][0]
    assert t["outcome"] == "STOP_LOSS"
    assert t["exit_price"] == 33.0
    assert res["rates"]["stop_loss"] == 1.0
    assert res["ev_pct_of_premium"]["nominal"] == pytest.approx(-0.5)


def test_t1_then_breakeven():
    res = _replay(make_records(premium_scripts=_breakeven_script()))
    assert res["trades_opened"] == 1
    t = res["trades"][0]
    assert t["outcome"] == "BREAKEVEN"
    assert t["exit_price"] == 68.34  # the breakeven stop (= entry fill)
    assert t["pnl_rs"] == pytest.approx(0.0)
    assert res["rates"]["breakeven"] == 1.0
    assert res["ev_pct_of_premium"]["nominal"] == pytest.approx(0.0)


def test_open_trade_squares_off_at_1520():
    # Premium never reaches SL/T1/T2: the trade runs to 15:20.
    script = {(25100, "CE"): {64: 68.0}}
    res = _replay(make_records(premium_scripts=script))
    assert res["trades_opened"] == 1
    t = res["trades"][0]
    assert t["outcome"] == "SQUARE_OFF"
    assert t["exit_time"] == "15:20"
    # At 15:20 the spot is still 25100, so the 25100 CE default LTP is 60.
    assert t["exit_price"] == 60.0


def test_negative_dex_vetoes_trend():
    # Call-heavy OI -> net DEX negative -> a rising price can never be
    # an UPTREND, so every bar vetoes on trend (the audit's binding
    # constraint, §3.2).
    res = _replay(make_records(call_oi=100000, put_oi=10000,
                               premium_scripts=_t2_script()))
    assert res["candidate_signals"] == 0
    assert res["trades_opened"] == 0
    assert res["veto_counts"].get("trend", 0) > 0
    assert "breakout" not in res["veto_counts"]  # trend is checked first


def test_no_breakout_vetoes_on_breakout():
    # Flat spot all day: trend can never form (slope 0), so bars veto
    # on trend before breakout is ever reached.
    res = _replay(make_records(spot_kind="flat"))
    assert res["candidate_signals"] == 0
    assert res["veto_counts"].get("trend", 0) == res["bars_evaluated"]


def test_chop_filter_vetoes_near_poc():
    res = _replay(make_records(premium_scripts=_t2_script()), poc=25100.0)
    assert res["candidate_signals"] == 0
    assert res["veto_counts"].get("chop", 0) > 0


def test_missing_levels_means_no_signal():
    res = replay_day(make_records(premium_scripts=_t2_script()))
    assert res["levels"]["source"] == "missing"
    assert res["candidate_signals"] == 0
    assert res["veto_counts"].get("bias_not_evaluated", 0) > 0


def test_spread_blocks_entry():
    res = _replay(make_records(premium_scripts=_t2_script(),
                               wide_spread={(25100, "CE")}))
    assert res["candidate_signals"] == 1
    assert res["trades_opened"] == 0
    assert res["entry_veto_counts"].get("spread", 0) == 1


def test_max_trades_per_day_blocks_second_signal():
    cfg = JevConfig(max_trades_per_day=1)
    res = _replay(make_records(spot_kind="rise_twice",
                               premium_scripts=_t2_script()), config=cfg)
    assert res["trades_opened"] == 1
    assert res["entry_veto_counts"].get("max_trades", 0) == 1


def test_sell_signal_on_falling_day():
    # Falling spot, call-heavy OI -> DEX negative -> DOWNTREND; the
    # 24900 PE is the traded leg (ATM at the signal bar). PDC is
    # overridden to 25000 so the 24900 close reads BEARISH.
    script = {(24900, "PE"): {64: 68.0, 65: 80.0, 66: 100.0, 67: 110.0,
                              68: 125.0, 69: 140.0}}
    res = _replay(make_records(spot_kind="fall", call_oi=100000,
                               put_oi=10000, premium_scripts=script),
                  pdc=25000.0)
    assert res["candidate_signals"] == 1
    t = res["trades"][0]
    assert t["direction"] == "SELL" and t["option"] == "PE"
    assert t["outcome"] == "TARGET_2"
