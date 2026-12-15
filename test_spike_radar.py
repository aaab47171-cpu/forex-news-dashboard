import unittest
from datetime import datetime, timedelta, timezone

from risk_engine import paper_contract
from spike_radar import (
    MIN_MOVE_PCT,
    compute_spike_radar,
    expected_usd_bias,
    radar_window,
    symbol_expected,
)


EVENT_TIME = datetime(2026, 12, 15, 13, 30, tzinfo=timezone.utc)


def make_event(**overrides):
    event = {
        "event_id": "USD|Core PPI m/m|2026-12-15T13:30:00+00:00",
        "title": "Core PPI m/m",
        "country": "USD",
        "impact": "High",
        "forecast": "0.4%",
        "previous": "0.3%",
        "actual": "",
        "_dt_utc": EVENT_TIME,
    }
    event.update(overrides)
    return event


class SpikeRadarWindowTests(unittest.TestCase):
    def test_window_phases(self):
        event = make_event()
        armed_soon = radar_window(event, EVENT_TIME - timedelta(minutes=25))
        self.assertEqual(armed_soon["status"], "ARMED")
        self.assertTrue(armed_soon["show"])

        armed_far = radar_window(event, EVENT_TIME - timedelta(minutes=45))
        self.assertEqual(armed_far["status"], "ARMED")
        self.assertFalse(armed_far["show"])

        live = radar_window(event, EVENT_TIME - timedelta(minutes=5))
        self.assertEqual(live["status"], "LIVE")
        self.assertTrue(live["active"])
        self.assertEqual(live["seconds_to_close"], 290.0)

        closed = radar_window(event, EVENT_TIME - timedelta(seconds=5))
        self.assertEqual(closed["status"], "CLOSED")
        self.assertFalse(closed["show"])

        released = radar_window(make_event(actual="0.5%"), EVENT_TIME - timedelta(minutes=5))
        self.assertEqual(released["status"], "CLOSED")

        missing = radar_window(None, EVENT_TIME)
        self.assertEqual(missing["status"], "NO_EVENT")
        self.assertFalse(missing["show"])


class SpikeRadarExpectationTests(unittest.TestCase):
    def test_usd_forecast_above_previous_is_usd_bullish(self):
        result = expected_usd_bias("USD", "Core PPI m/m", "0.4%", "0.3%")
        self.assertEqual(result["bias"], "bullish")
        self.assertEqual(result["currency_bias"], "bullish")

    def test_usd_forecast_below_previous_is_usd_bearish(self):
        self.assertEqual(expected_usd_bias("USD", "Core PPI m/m", "0.2%", "0.3%")["bias"], "bearish")

    def test_inverted_metric_flips_the_bias(self):
        result = expected_usd_bias("USD", "Unemployment Claims", "240K", "220K")
        self.assertEqual(result["currency_bias"], "bearish")
        self.assertEqual(result["bias"], "bearish")

    def test_non_usd_forecast_maps_to_inverse_usd_bias(self):
        result = expected_usd_bias("CAD", "CPI m/m", "0.5%", "0.2%")
        self.assertEqual(result["currency_bias"], "bullish")
        self.assertEqual(result["bias"], "bearish")

    def test_missing_or_equal_inputs_are_not_directional(self):
        self.assertEqual(expected_usd_bias("USD", "CPI", "", "0.3%")["bias"], "unavailable")
        self.assertEqual(expected_usd_bias("USD", "CPI", "0.3%", "0.3%")["bias"], "neutral")

    def test_symbol_expected_direction(self):
        self.assertEqual(symbol_expected("bullish", "GOLD"), "bearish")
        self.assertEqual(symbol_expected("bullish", "EURUSD"), "bearish")
        self.assertEqual(symbol_expected("bullish", "USDJPY"), "bullish")
        self.assertEqual(symbol_expected("bullish", "USDCAD"), "bullish")
        self.assertEqual(symbol_expected("bearish", "GOLD"), "bullish")
        self.assertEqual(symbol_expected("neutral", "GOLD"), "neutral")


class SpikeRadarEngineTests(unittest.TestCase):
    def setUp(self):
        self.now = EVENT_TIME - timedelta(minutes=5)
        self.prices = {"GOLD": 3700.0, "EURUSD": 1.0733, "USDJPY": 161.90, "USDCAD": 1.4431}
        self.atrs = {"GOLD": 2.0, "EURUSD": 0.00025, "USDJPY": 0.04, "USDCAD": 0.0004}
        self.technicals = {name: {"tech_bias": "NEUTRAL"} for name in self.prices}
        self.dxy = {"1h": {"trend": "bullish"}, "4h": {"trend": "bullish"}}

    def run_radar(self, moves, **overrides):
        kwargs = {
            "event": make_event(),
            "now": self.now,
            "prices": self.prices,
            "atrs": self.atrs,
            "window_moves": moves,
            "daily_chg": {},
            "technicals": self.technicals,
            "liquidity": {},
            "dxy_trends": self.dxy,
            "balance": 10_000.0,
        }
        kwargs.update(overrides)
        return compute_spike_radar(**kwargs)

    def rows(self, radar):
        return {row["symbol"]: row for row in radar["instruments"]}

    def test_spike_in_expected_direction_signals_with_levels(self):
        radar = self.run_radar({"GOLD": -0.5, "EURUSD": 0.3, "USDJPY": 0.3, "USDCAD": 0.05})
        rows = self.rows(radar)

        self.assertEqual(radar["status"], "LIVE")
        self.assertEqual(rows["GOLD"]["signal"], "SELL")
        self.assertGreaterEqual(rows["GOLD"]["score"], 50)
        self.assertIsNotNone(rows["GOLD"]["entry"])
        self.assertGreater(rows["GOLD"]["sl"], rows["GOLD"]["entry"])
        self.assertLess(rows["GOLD"]["tp"], rows["GOLD"]["entry"])
        self.assertGreater(rows["GOLD"]["lots"], 0)
        self.assertEqual(rows["USDJPY"]["signal"], "BUY")

    def test_spike_against_expectation_waits(self):
        radar = self.run_radar({"GOLD": 0.6, "EURUSD": -0.3, "USDJPY": 0.3, "USDCAD": 0.3})
        rows = self.rows(radar)
        self.assertEqual(rows["GOLD"]["signal"], "WAIT")
        self.assertIn("expectation", " ".join(rows["GOLD"]["reasons"]).lower())

    def test_small_move_stays_below_threshold(self):
        tiny = MIN_MOVE_PCT / 3
        radar = self.run_radar({"GOLD": -tiny, "EURUSD": tiny, "USDJPY": tiny, "USDCAD": tiny})
        for symbol in ("GOLD", "EURUSD", "USDJPY", "USDCAD"):
            self.assertEqual(self.rows(radar)[symbol]["signal"], "WAIT")

    def test_biggest_move_is_highlighted_and_primary(self):
        radar = self.run_radar({"GOLD": -0.5, "EURUSD": 0.2, "USDJPY": 0.25, "USDCAD": 0.05})
        self.assertEqual(radar["biggest_move"], "GOLD")
        self.assertEqual(radar["primary"]["symbol"], "GOLD")

    def test_cad_event_flips_usdcad_expectation(self):
        event = make_event(title="CPI m/m", country="CAD", forecast="0.5%", previous="0.2%")
        radar = self.run_radar(
            {"GOLD": -0.5, "EURUSD": 0.3, "USDJPY": 0.1, "USDCAD": 0.4},
            event=event,
        )
        rows = self.rows(radar)
        self.assertEqual(radar["expectation"]["bias"], "bearish")
        self.assertEqual(rows["USDCAD"]["expected"], "bearish")
        self.assertEqual(rows["USDCAD"]["signal"], "WAIT")

    def test_missing_expectation_keeps_everything_waiting(self):
        event = make_event(forecast="")
        radar = self.run_radar({"GOLD": -0.5, "EURUSD": 0.5, "USDJPY": 0.5, "USDCAD": 0.5}, event=event)
        self.assertEqual(radar["expectation"]["bias"], "unavailable")
        self.assertEqual(radar["biggest_move"], "GOLD")
        for row in radar["instruments"]:
            self.assertEqual(row["signal"], "WAIT")

    def test_technical_bias_label_alignment_adds_confidence(self):
        moves = {"GOLD": -0.2, "EURUSD": 0.2, "USDJPY": 0.2, "USDCAD": 0.2}
        base = self.rows(self.run_radar(moves))["GOLD"]
        aligned = self.rows(
            self.run_radar(
                moves,
                technicals={**self.technicals, "GOLD": {"tech_bias": "SELL ▼ (BEARISH)"}},
            )
        )["GOLD"]
        self.assertEqual(aligned["signal"], "SELL")
        self.assertGreater(aligned["score"], base["score"])

    def test_paper_contract_values_match_the_execution_module(self):
        self.assertEqual(paper_contract("USDCAD", 1.36)[1], 10.0 / 1.36)
        self.assertEqual(paper_contract("GOLD", 3700.0), (0.01, 1.0, 100.0))


if __name__ == "__main__":
    unittest.main()
