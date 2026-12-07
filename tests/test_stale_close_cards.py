"""Tests for the stale close-card fix (7 Dec 2026, runs #85/#86).

Run #86 fired ~10.5h late, after the close, and sent Session Closed +
Post-Market Playbook cards on startup values (spot = previous close
25,698.90, CVD 0). Run #85 pushed no usable snapshot to the terminal
in 6 hours, so the close job found nothing. These tests pin the four
guards that prevent a repeat: no EOD cards without live data, the
close never rendered from the previous close, periodic terminal
snapshots, and no session when a run starts after the close.
"""

import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from config import JevConfig
from lag_neutralized_engine import FastBar
from main_jev_orchestrator import (LiveSessionTracker, choose_eod_close,
                                   is_after_market_close)
from terminal_push import run_periodic_snapshot_push

IST = timezone(timedelta(hours=5, minutes=30))
PDC = 25698.90  # Friday 4 Dec 2026 close — the value run #86 reported
REAL_CLOSE = 25921.20  # Monday 7 Dec 2026 close (Yahoo daily bars)


def _bar(close, hour=15, minute=25):
    return FastBar(f"{hour:02d}:{minute:02d}", 25700.0, 25921.20, 25677.00,
                   close, 100, 300)


def _at(hour, minute):
    return datetime(2026, 12, 7, hour, minute, tzinfo=IST)


class TestLiveSessionTracker(unittest.TestCase):
    def test_fresh_tracker_has_no_live_data(self):
        tracker = LiveSessionTracker()
        self.assertFalse(tracker.saw_live_data)
        self.assertEqual(tracker.live_tick_count, 0)
        self.assertEqual(tracker.live_bars_completed, 0)

    def test_spot_tick_marks_live_data(self):
        tracker = LiveSessionTracker()
        tracker.note_spot_tick()
        self.assertTrue(tracker.saw_live_data)
        self.assertEqual(tracker.live_tick_count, 1)

    def test_completed_bar_marks_live_data(self):
        tracker = LiveSessionTracker()
        tracker.note_bar_completed()
        self.assertTrue(tracker.saw_live_data)
        self.assertEqual(tracker.live_bars_completed, 1)

    def test_counts_accumulate(self):
        tracker = LiveSessionTracker()
        for _ in range(3):
            tracker.note_spot_tick()
        tracker.note_bar_completed()
        self.assertEqual(tracker.live_tick_count, 3)
        self.assertEqual(tracker.live_bars_completed, 1)
        self.assertTrue(tracker.saw_live_data)


class TestChooseEodClose(unittest.TestCase):
    def test_no_live_tick_skips_card_even_with_history(self):
        # Run #86: latest_ltp was still PDC and history bars existed
        # (seeded). The answer must still be "skip", never PDC.
        close, source = choose_eod_close(
            latest_ltp=PDC, pdc=PDC, live_tick_seen=False,
            history_bars=[_bar(REAL_CLOSE)])
        self.assertIsNone(close)
        self.assertIsNone(source)

    def test_no_live_tick_skips_card_without_history(self):
        close, source = choose_eod_close(
            latest_ltp=PDC, pdc=PDC, live_tick_seen=False,
            history_bars=[])
        self.assertIsNone(close)
        self.assertIsNone(source)

    def test_live_tick_with_history_uses_last_bar_close(self):
        # The socket died mid-session: the last live tick is stale,
        # but Fyers history has the real closing bar.
        close, source = choose_eod_close(
            latest_ltp=25800.0, pdc=PDC, live_tick_seen=True,
            history_bars=[_bar(25850.0, 15, 20), _bar(REAL_CLOSE)])
        self.assertEqual(close, REAL_CLOSE)
        self.assertEqual(source, "history")

    def test_live_tick_without_history_uses_last_tick(self):
        close, source = choose_eod_close(
            latest_ltp=REAL_CLOSE, pdc=PDC, live_tick_seen=True,
            history_bars=[])
        self.assertEqual(close, REAL_CLOSE)
        self.assertEqual(source, "live")

    def test_pdc_is_never_used_as_the_close(self):
        # The failure mode itself: latest_ltp == PDC with no tick.
        close, _ = choose_eod_close(
            latest_ltp=PDC, pdc=PDC, live_tick_seen=False,
            history_bars=[])
        self.assertIsNot(close, PDC)
        self.assertIsNone(close)


class TestIsAfterMarketClose(unittest.TestCase):
    def test_late_run_after_close(self):
        # Run #86 started 19:46 IST.
        self.assertTrue(is_after_market_close(_at(19, 46), "15:31"))

    def test_exactly_at_close(self):
        self.assertTrue(is_after_market_close(_at(15, 31), "15:31"))

    def test_one_minute_before_close_is_not_after(self):
        self.assertFalse(is_after_market_close(_at(15, 30), "15:31"))

    def test_morning_run_is_not_after(self):
        self.assertFalse(is_after_market_close(_at(9, 15), "15:31"))

    def test_bad_config_never_blocks_a_run(self):
        self.assertFalse(is_after_market_close(_at(19, 46), "garbage"))
        self.assertFalse(is_after_market_close(_at(19, 46), ""))
        self.assertFalse(is_after_market_close(_at(19, 46), None))


class FakeEvent:
    """threading.Event stand-in: wait() returns queued booleans."""

    def __init__(self, waits):
        self._waits = list(waits)
        self._set = False
        self.wait_calls = []

    def is_set(self):
        return self._set

    def wait(self, timeout):
        self.wait_calls.append(timeout)
        result = self._waits.pop(0) if self._waits else True
        if result:
            self._set = True
        return result


class TestPeriodicSnapshotPush(unittest.TestCase):
    def test_pushes_once_per_interval_then_stops(self):
        calls = []
        event = FakeEvent([False, True])
        run_periodic_snapshot_push(event, lambda: calls.append(1), 300)
        self.assertEqual(calls, [1])
        self.assertEqual(event.wait_calls, [300, 300])

    def test_no_push_when_already_shut_down(self):
        calls = []
        event = FakeEvent([])
        event._set = True
        run_periodic_snapshot_push(event, lambda: calls.append(1), 300)
        self.assertEqual(calls, [])
        self.assertEqual(event.wait_calls, [])

    def test_push_failure_does_not_kill_the_loop(self):
        attempts = []

        def flaky_push():
            attempts.append(1)
            if len(attempts) == 1:
                raise RuntimeError("terminal down")

        event = FakeEvent([False, False, True])
        run_periodic_snapshot_push(event, flaky_push, 300)
        self.assertEqual(len(attempts), 2)

    def test_config_default_push_interval(self):
        self.assertEqual(JevConfig().terminal_push_seconds, 300)

    def test_config_push_interval_from_env(self):
        with mock.patch.dict(os.environ, {"TERMINAL_PUSH_SECONDS": "120"}):
            self.assertEqual(JevConfig.from_env().terminal_push_seconds,
                             120)


if __name__ == "__main__":
    unittest.main()
