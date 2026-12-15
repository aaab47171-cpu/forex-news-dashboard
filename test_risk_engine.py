import unittest
from datetime import datetime, timedelta, timezone

from risk_engine import (
    _news_currencies,
    _number,
    calculate_position_size,
    assess_direction_confirmation,
    classify_dxy_trend,
    economic_surprise,
    evaluate_preflight,
    in_london_new_york_overlap,
    in_news_blackout,
    ledger_gate,
    manage_paper_positions,
    market_holiday_reason,
    new_ledger,
    open_paper_position,
    record_closed_trade,
    latest_news_surprise,
)


class RiskEngineTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 11, 13, 14, 15, tzinfo=timezone.utc)

    def test_number_parser_handles_suffixes_commas_and_negatives(self):
        self.assertEqual(_number("1.2K"), 1200)
        self.assertEqual(_number("1,234K"), 1234000)
        self.assertEqual(_number("-0.3%"), -0.3)
        self.assertEqual(_number("194K"), 194000)

    def test_fx_volume_gate_is_neutral_but_gold_requires_volume(self):
        common = dict(balance=10000, events=[], now=self.now, max_spread_pips=1.5, max_leverage=1.0)
        eur = evaluate_preflight(
            symbol="EURUSD", side="short", entry=1.1, stop_loss=1.102, take_profit=1.096,
            pip_size=0.0001, pip_value_per_lot=10, spread_pips=0.5,
            dxy_1h="bullish", dxy_4h="bullish", volume_ratio=None,
            price_vs_vwap="at", notional_per_lot=110000, **common,
        )
        self.assertTrue(eur["allowed"], eur["reasons"])

        gold = evaluate_preflight(
            symbol="GOLD", side="short", entry=2000, stop_loss=2005, take_profit=1990,
            pip_size=0.01, pip_value_per_lot=1, spread_pips=0.5,
            dxy_1h="bullish", dxy_4h="bullish", volume_ratio=None,
            price_vs_vwap="at", notional_per_lot=200000, **common,
        )
        self.assertFalse(gold["allowed"])
        self.assertTrue(any("Liquidity" in reason for reason in gold["reasons"]))

    def test_usdcad_is_supported_with_neutral_fx_volume(self):
        result = evaluate_preflight(
            symbol="USDCAD", side="long", entry=1.36, stop_loss=1.358, take_profit=1.364,
            balance=10000, pip_size=0.0001, pip_value_per_lot=7.35, spread_pips=0.5,
            dxy_1h="bullish", dxy_4h="bullish", volume_ratio=None,
            price_vs_vwap="above", events=[], now=self.now, notional_per_lot=100000,
        )
        self.assertTrue(result["allowed"], result["reasons"])

    def test_position_size_respects_risk_and_leverage(self):
        sizing = calculate_position_size(10000, 1.1, 1.098, 0.0001, 10, notional_per_lot=110000)
        self.assertEqual(sizing["lots"], 0.09)
        self.assertLessEqual(sizing["modeled_risk"], 100)
        self.assertLessEqual(sizing["modeled_leverage"], 1)

    def test_position_size_rejects_risk_above_two_percent(self):
        with self.assertRaises(ValueError):
            calculate_position_size(10000, 1.1, 1.098, 0.0001, 10, risk_fraction=0.03)

    def test_dxy_and_actual_forecast_surprise(self):
        self.assertEqual(classify_dxy_trend([100, 100.2])["trend"], "bullish")
        self.assertEqual(economic_surprise({"title": "PPI m/m", "actual": "0.4%", "forecast": "0.3%"})["bias"], "bullish")
        self.assertEqual(economic_surprise({"title": "Unemployment Claims", "actual": "190K", "forecast": "200K"})["bias"], "bullish")

    def test_direction_confirmation_requires_aligned_dxy_and_cross_assets(self):
        changes = {"EURUSD": -0.2, "GOLD": -0.3, "US10Y": 0.5}
        confirmed = assess_direction_confirmation("USD STRONG", "bullish", "bullish", changes)
        self.assertEqual(confirmed["status"], "CONFIRMED")

        mixed = assess_direction_confirmation("USD STRONG", "neutral", "bullish", changes)
        self.assertEqual(mixed["status"], "NOT CONFIRMED")

        pending = assess_direction_confirmation("USD STRONG", "bullish", "bullish", changes, event_actual_pending=True)
        self.assertEqual(pending["status"], "WAITING FOR RELEASE DATA")

    def test_direction_mapping_covers_cad_cluster_and_provisional_labels(self):
        changes = {"EURUSD": -0.2, "GOLD": -0.3, "US10Y": 0.5}
        cases = {
            "CAD STRONG (USDCAD BEARISH)": "USD bearish",
            "CAD WEAK (USDCAD BULLISH)": "USD bullish",
            "CLUSTER CAD BULLISH (58%)": "USD bearish",
            "CLUSTER CAD BEARISH (58%)": "USD bullish",
            "PROVISIONAL MARKET BIAS: USD STRONG": "USD bullish",
            "PROVISIONAL MARKET BIAS: USD WEAK": "USD bearish",
            "PROVISIONAL MARKET BIAS: NEUTRAL": "No clear direction",
        }
        for verdict, expected in cases.items():
            with self.subTest(verdict=verdict):
                result = assess_direction_confirmation(verdict, "neutral", "neutral", changes)
                self.assertEqual(result["direction"], expected)

    def test_latest_news_surprise_filters_by_trade_currency(self):
        cad_event = {
            "title": "CAD CPI m/m",
            "impact": "High",
            "country": "CAD",
            "date": (self.now - timedelta(minutes=30)).isoformat(),
            "actual": "0.5%",
            "forecast": "0.2%",
        }
        self.assertIsNone(latest_news_surprise([cad_event], self.now, currencies={"USD"}))
        self.assertEqual(latest_news_surprise([cad_event], self.now, currencies={"USD", "CAD"})["country"], "CAD")
        self.assertEqual(_news_currencies("EURUSD"), {"USD", "EUR"})
        self.assertEqual(_news_currencies("USDCAD"), {"USD", "CAD"})
        self.assertEqual(_news_currencies("GOLD"), {"USD"})

    def test_cad_surprise_blocks_wrong_usdcad_side(self):
        event = {
            "title": "CAD CPI m/m",
            "impact": "High",
            "country": "CAD",
            "date": (self.now - timedelta(minutes=30)).isoformat(),
            "actual": "0.5%",
            "forecast": "0.2%",
        }
        result = evaluate_preflight(
            symbol="USDCAD", side="long", entry=1.36, stop_loss=1.358, take_profit=1.364,
            balance=10000, pip_size=0.0001, pip_value_per_lot=7.35, spread_pips=0.5,
            dxy_1h="bullish", dxy_4h="bullish", volume_ratio=None,
            price_vs_vwap="above", events=[event], now=self.now, notional_per_lot=100000,
        )
        self.assertFalse(result["allowed"])
        self.assertTrue(any("actual-vs-forecast" in reason for reason in result["reasons"]))

    def test_news_blackout_and_overlap_session(self):
        event = {"title": "CPI m/m", "impact": "High", "date": (self.now + timedelta(minutes=15)).isoformat()}
        self.assertIsNotNone(in_news_blackout([event], self.now))
        self.assertTrue(in_london_new_york_overlap(self.now))
        dead_hour = datetime(2026, 11, 13, 2, 0, tzinfo=timezone.utc)
        self.assertFalse(in_london_new_york_overlap(dead_hour))

    def test_calendar_holiday_blocks_same_new_york_day(self):
        event = {"title": "US Bank Holiday", "date": "2026-11-13T05:00:00Z"}
        self.assertIsNotNone(market_holiday_reason([event], self.now))

    def test_preflight_blocks_missing_spread_and_conflicting_release(self):
        event = {
            "title": "PPI m/m",
            "impact": "High",
            "country": "USD",
            "date": (self.now - timedelta(minutes=15)).isoformat(),
            "actual": "0.4%",
            "forecast": "0.3%",
        }
        result = evaluate_preflight(
            symbol="EURUSD",
            side="long",
            entry=1.1,
            stop_loss=1.098,
            take_profit=1.104,
            balance=10000,
            pip_size=0.0001,
            pip_value_per_lot=10,
            spread_pips=None,
            dxy_1h="bearish",
            dxy_4h="bearish",
            volume_ratio=1.0,
            price_vs_vwap="above",
            events=[event],
            now=self.now,
            notional_per_lot=110000,
        )
        self.assertFalse(result["allowed"])
        self.assertTrue(any("spread is required" in reason for reason in result["reasons"]))
        self.assertTrue(any("actual-vs-forecast" in reason for reason in result["reasons"]))

    def test_closed_trade_persists_signal_metadata(self):
        ledger = new_ledger(10000, self.now)
        record_closed_trade(
            ledger, 50.0, self.now, stopped_out=False,
            symbol="USDCAD", side="long", entry=1.36, exit_price=1.365,
            reason="target", z_score=1.2,
            verdict="CAD WEAK (USDCAD BULLISH)",
            signal_id="CAD|CPI m/m|2026-11-13T13:30:00+00:00",
        )
        trade = ledger["closed_trades"][-1]
        self.assertEqual(trade["symbol"], "USDCAD")
        self.assertEqual(trade["side"], "long")
        self.assertEqual(trade["entry"], 1.36)
        self.assertEqual(trade["exit"], 1.365)
        self.assertEqual(trade["reason"], "target")
        self.assertEqual(trade["z_score"], 1.2)
        self.assertEqual(trade["verdict"], "CAD WEAK (USDCAD BULLISH)")
        self.assertEqual(trade["signal_id"], "CAD|CPI m/m|2026-11-13T13:30:00+00:00")

    def test_break_even_trailing_stop_and_stop_cooldown(self):
        ledger = new_ledger(10000, self.now)
        open_paper_position(
            ledger,
            symbol="EURUSD",
            side="long",
            entry=1.1,
            stop_loss=1.098,
            take_profit=1.104,
            pip_size=0.0001,
            pip_value_per_lot=10,
            spread_pips=0.5,
            now=self.now,
            notional_per_lot=110000,
        )
        manage_paper_positions(ledger, {"EURUSD": 1.102}, self.now + timedelta(minutes=1))
        self.assertEqual(ledger["positions"][0]["stop_loss"], 1.1)
        manage_paper_positions(ledger, {"EURUSD": 1.103}, self.now + timedelta(minutes=2))
        self.assertEqual(ledger["positions"][0]["stop_loss"], 1.101)
        closed = manage_paper_positions(ledger, {"EURUSD": 1.1005}, self.now + timedelta(minutes=3))
        self.assertEqual(closed[0]["exit_reason"], "stop")
        self.assertIsNotNone(ledger["cooldown_until"])
        self.assertIn("cooldown is active", " ".join(ledger_gate(ledger, self.now + timedelta(minutes=30), ledger["balance"])))

    def test_daily_limits_and_three_loss_lockout(self):
        loss_ledger = new_ledger(10000, self.now)
        loss_ledger["balance"] = 9700
        manage_paper_positions(loss_ledger, {}, self.now)
        self.assertIsNotNone(loss_ledger["halt_until"])
        self.assertTrue(any("Daily loss limit" in reason for reason in ledger_gate(loss_ledger, self.now, 9700)))

        profit_ledger = new_ledger(10000, self.now)
        profit_ledger["balance"] = 10500
        manage_paper_positions(profit_ledger, {}, self.now)
        self.assertIsNotNone(profit_ledger["halt_until"])
        self.assertTrue(any("Daily profit target" in reason for reason in ledger_gate(profit_ledger, self.now, 10500)))

        loss_streak = new_ledger(10000, self.now)
        for count in range(3):
            record_closed_trade(loss_streak, -10, self.now + timedelta(hours=count), stopped_out=True)
        lockout = datetime.fromisoformat(loss_streak["halt_until"])
        self.assertEqual(lockout, self.now + timedelta(hours=26))


if __name__ == "__main__":
    unittest.main()