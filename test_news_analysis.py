import unittest
from datetime import datetime, timedelta, timezone

import server
from server import compute_institutional_quant


class NewsAnalysisTests(unittest.TestCase):
    def setUp(self):
        self.prices = {"VIX": 18.0, "DXY": 100.0, "US10Y": 4.0, "GOLD": 2000.0}
        self.slopes = {"DXY": 0.0, "EURUSD": 0.0, "GOLD": 0.0, "USDJPY": 0.0}
        self.daily_changes = {"DXY": 1.0, "US10Y": 2.0, "GOLD": -1.0}
        self.atrs = {}

    def test_paper_scope_includes_usdcad_with_correct_contract_math(self):
        self.assertIn("USDCAD", server.PAPER_SYMBOLS)
        pip_size, pip_value, contract_size = server._paper_contract("USDCAD", 1.36)
        self.assertEqual(pip_size, 0.0001)
        self.assertAlmostEqual(pip_value, 10.0 / 1.36)
        self.assertEqual(contract_size, 100000.0)

    def test_missing_actual_does_not_create_directional_news_signal(self):
        result = compute_institutional_quant(
            {"title": "CPI m/m", "country": "USD", "forecast": "0.2%", "actual": ""},
            self.prices,
            self.slopes,
            self.daily_changes,
            self.atrs,
        )

        self.assertEqual(result["usd_verdict"], "AWAITING RELEASE DATA")
        self.assertEqual(result["usd_score"], 0.0)
        self.assertTrue(all("No trade bias" in signal for signal in result["signals"].values()))

    def test_missing_forecast_does_not_create_directional_news_signal(self):
        result = compute_institutional_quant(
            {"title": "CPI m/m", "country": "USD", "forecast": "", "actual": "0.5%"},
            self.prices,
            self.slopes,
            self.daily_changes,
            self.atrs,
        )

        self.assertEqual(result["usd_verdict"], "AWAITING RELEASE DATA")
        self.assertEqual(result["usd_score"], 0.0)
        self.assertTrue(all("No trade bias" in signal for signal in result["signals"].values()))

    def test_upcoming_event_can_show_a_fresh_provisional_market_bias(self):
        event = {
            "title": "CPI m/m",
            "country": "USD",
            "forecast": "0.2%",
            "actual": "",
            "_dt_utc": datetime.now(timezone.utc) + timedelta(hours=1),
        }
        result = compute_institutional_quant(
            event,
            self.prices,
            self.slopes,
            self.daily_changes,
            self.atrs,
            market_data_fresh=True,
        )

        self.assertEqual(result["usd_verdict"], "PROVISIONAL MARKET BIAS: USD STRONG")
        self.assertIn("does not predict", result["macro_note"])
        self.assertEqual(result["signals"]["GOLD"], "Bearish bias (provisional)")

    def test_upcoming_event_with_stale_market_data_still_waits(self):
        event = {
            "title": "CPI m/m",
            "country": "USD",
            "forecast": "0.2%",
            "actual": "",
            "_dt_utc": datetime.now(timezone.utc) + timedelta(hours=1),
        }
        result = compute_institutional_quant(
            event,
            self.prices,
            self.slopes,
            self.daily_changes,
            self.atrs,
            market_data_fresh=False,
        )

        self.assertEqual(result["usd_verdict"], "AWAITING RELEASE DATA")
        self.assertTrue(all("No trade bias" in signal for signal in result["signals"].values()))

    def test_released_surprise_can_produce_directional_news_signal(self):
        result = compute_institutional_quant(
            {"title": "CPI m/m", "country": "USD", "forecast": "0.2%", "actual": "0.5%"},
            self.prices,
            self.slopes,
            self.daily_changes,
            self.atrs,
        )

        self.assertEqual(result["usd_verdict"], "USD STRONG")
        self.assertGreater(result["z_score"], 0)
        self.assertEqual(result["signals"]["GOLD"], "Bearish bias")


if __name__ == "__main__":
    unittest.main()
