import unittest
from datetime import datetime, timedelta, timezone

from manipulation import (
    VERDICT_BREAKDOWN,
    VERDICT_BREAKOUT,
    VERDICT_INSIDE,
    VERDICT_NO_DATA,
    VERDICT_PRE,
    VERDICT_SWEEP,
    VERDICT_WAITING,
    VERDICT_WHIPSAW,
    analyze_symbol,
    compute_manipulation_watch,
)

EVENT_TIME = datetime(2026, 12, 16, 13, 30, tzinfo=timezone.utc)


def bar(minutes, high, low, close, open_=None):
    return {
        "time": EVENT_TIME + timedelta(minutes=minutes),
        "open": close if open_ is None else open_,
        "high": high,
        "low": low,
        "close": close,
    }


def pre_candles():
    """15 one-minute bars before the release: range 1.0800 - 1.0850."""
    return [bar(m, 1.0850, 1.0800, 1.0825, 1.0825) for m in range(-15, 0)]


def analyze(**overrides):
    kwargs = {
        "candles": pre_candles(),
        "event_dt": EVENT_TIME,
        "now": EVENT_TIME + timedelta(minutes=2),
        "direction": "BUY",
        "price": 1.0830,
        "atr": 0.0003,
    }
    kwargs.update(overrides)
    return analyze_symbol("EURUSD", **kwargs)


class AnalyzeTests(unittest.TestCase):
    def test_sweep_high_and_close_back_inside_is_fakeout(self):
        candles = pre_candles() + [
            bar(0, 1.0870, 1.0820, 1.0840, 1.0825),
            bar(1, 1.0855, 1.0820, 1.0830, 1.0840),
        ]
        row = analyze(candles=candles, price=1.0830)
        self.assertTrue(row["sweep_up"])
        self.assertFalse(row["sweep_down"])
        self.assertEqual(row["position"], "INSIDE_RANGE")
        self.assertEqual(row["verdict"], VERDICT_SWEEP)
        self.assertEqual(row["chase_risk"], "HIGH")
        self.assertGreaterEqual(row["manipulation_score"], 60)
        self.assertEqual(row["manipulation_label"], "HIGH")
        self.assertEqual(row["retrace_pct"], 80.0)
        self.assertEqual(row["spike_pips"], 50.0)

    def test_breakout_hold_above_pre_high(self):
        candles = pre_candles() + [
            bar(0, 1.0870, 1.0820, 1.0860, 1.0825),
            bar(1, 1.0875, 1.0855, 1.0870, 1.0860),
        ]
        row = analyze(candles=candles, price=1.0870)
        self.assertEqual(row["position"], "ABOVE_RANGE")
        self.assertEqual(row["verdict"], VERDICT_BREAKOUT)
        self.assertEqual(row["chase_risk"], "LOW")
        self.assertLess(row["manipulation_score"], 40)

    def test_breakdown_hold_below_pre_low(self):
        candles = pre_candles() + [
            bar(0, 1.0830, 1.0780, 1.0790, 1.0825),
            bar(1, 1.0795, 1.0775, 1.0780, 1.0790),
        ]
        row = analyze(candles=candles, price=1.0780)
        self.assertTrue(row["sweep_down"])
        self.assertEqual(row["position"], "BELOW_RANGE")
        self.assertEqual(row["verdict"], VERDICT_BREAKDOWN)

    def test_both_sides_swept_and_inside_is_whipsaw_fakeout(self):
        candles = pre_candles() + [
            bar(0, 1.0870, 1.0780, 1.0835, 1.0825),
        ]
        row = analyze(candles=candles, price=1.0835)
        self.assertTrue(row["both_swept"])
        self.assertEqual(row["verdict"], VERDICT_SWEEP)
        self.assertGreaterEqual(row["manipulation_score"], 70)

    def test_both_sides_swept_but_outside_is_whipsaw(self):
        candles = pre_candles() + [
            bar(0, 1.0870, 1.0780, 1.0860, 1.0825),
        ]
        row = analyze(candles=candles, price=1.0860)
        self.assertEqual(row["verdict"], VERDICT_WHIPSAW)

    def test_inside_range_without_sweep(self):
        candles = pre_candles() + [
            bar(0, 1.0840, 1.0810, 1.0830, 1.0825),
        ]
        row = analyze(candles=candles, price=1.0830)
        self.assertFalse(row["sweep_up"])
        self.assertFalse(row["sweep_down"])
        self.assertEqual(row["verdict"], VERDICT_INSIDE)
        self.assertEqual(row["chase_risk"], "MEDIUM")

    def test_waiting_for_first_candle(self):
        row = analyze(now=EVENT_TIME + timedelta(seconds=5), price=1.0830)
        self.assertEqual(row["verdict"], VERDICT_WAITING)
        self.assertEqual(row["phase"], "WAITING")

    def test_pre_release_liquidity_pools(self):
        candles = [b for b in pre_candles() if b["time"] <= EVENT_TIME - timedelta(minutes=10)]
        row = analyze(
            candles=candles,
            now=EVENT_TIME - timedelta(minutes=10),
            price=1.0825,
        )
        self.assertEqual(row["verdict"], VERDICT_PRE)
        self.assertEqual(row["pre_high"], 1.0850)
        self.assertEqual(row["pre_low"], 1.0800)
        self.assertEqual(row["liquidity_above_pips"], 25.0)
        self.assertEqual(row["liquidity_below_pips"], 25.0)

    def test_no_candles(self):
        row = analyze(candles=[])
        self.assertEqual(row["verdict"], VERDICT_NO_DATA)
        self.assertIsNone(row["manipulation_score"])

    def test_alignment_with_plan(self):
        candles = pre_candles() + [bar(0, 1.0840, 1.0810, 1.0830, 1.0825)]
        buy = analyze(candles=candles, price=1.0835, direction="BUY")
        sell = analyze(candles=candles, price=1.0835, direction="SELL")
        self.assertTrue(buy["aligned_with_plan"])
        self.assertFalse(sell["aligned_with_plan"])


class WatchTests(unittest.TestCase):
    def build(self, now, candles=None):
        return compute_manipulation_watch(
            {"event_id": "EUR|CPI|2026-12-16T13:30:00+00:00", "_dt_utc": EVENT_TIME},
            now,
            candles={"EURUSD": pre_candles() if candles is None else candles},
            prices={"EURUSD": 1.0830},
            atrs={"EURUSD": 0.0003},
            directions={"EURUSD": "BUY"},
        )

    def test_status_phases(self):
        planning = self.build(EVENT_TIME - timedelta(minutes=20))
        self.assertEqual(planning["status"], "PLANNING")
        self.assertFalse(planning["show"])

        pre = self.build(EVENT_TIME - timedelta(minutes=5))
        self.assertEqual(pre["status"], "PRE")
        self.assertTrue(pre["show"])
        self.assertIn("liquidity", pre["headline"].lower())

        live = self.build(
            EVENT_TIME + timedelta(minutes=2),
            pre_candles() + [bar(0, 1.0870, 1.0820, 1.0840, 1.0825)],
        )
        self.assertEqual(live["status"], "LIVE")
        self.assertTrue(live["show"])
        self.assertIn("Sweep & reject", live["headline"])

        closed = self.build(EVENT_TIME + timedelta(minutes=50))
        self.assertEqual(closed["status"], "CLOSED")
        self.assertFalse(closed["show"])

    def test_no_event(self):
        result = compute_manipulation_watch(None, EVENT_TIME)
        self.assertEqual(result["status"], "NO_EVENT")
        self.assertFalse(result["show"])
        self.assertEqual(result["symbols"], [])

    def test_all_four_symbols_present(self):
        result = self.build(EVENT_TIME - timedelta(minutes=5))
        self.assertEqual(
            [row["symbol"] for row in result["symbols"]],
            ["GOLD", "EURUSD", "USDJPY", "USDCAD"],
        )


if __name__ == "__main__":
    unittest.main()
