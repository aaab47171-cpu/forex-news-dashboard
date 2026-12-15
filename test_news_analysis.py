import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import main
import server
import signal_log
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

    def test_signal_log_appends_once_per_event_id(self):
        original_file = server.LOG_FILE
        original_ids = server.g_logged_event_ids
        original_loaded = server.g_log_ids_loaded
        try:
            with tempfile.TemporaryDirectory() as tmp:
                server.LOG_FILE = Path(tmp) / "signal_log.jsonl"
                server.g_logged_event_ids = set()
                server.g_log_ids_loaded = False
                event = {
                    "event_id": "USD|CPI m/m|2026-12-15T13:30:00+00:00",
                    "title": "CPI m/m",
                    "country": "USD",
                    "date": "2026-12-15T13:30:00+00:00",
                    "forecast": "0.2%",
                    "previous": "0.3%",
                    "actual": "0.5%",
                }
                analysis = {
                    "z_score": 2.5,
                    "usd_score": 20.0,
                    "usd_verdict": "USD STRONG",
                    "signals": {"GOLD": "Bearish bias"},
                    "vix": 18.0,
                    "vol_regime": "NORMAL VOLATILITY REGIME",
                }
                self.assertTrue(server._log_new_actual(event, analysis))
                self.assertFalse(server._log_new_actual(event, analysis))
                lines = server.LOG_FILE.read_text(encoding="utf-8").splitlines()
                self.assertEqual(len(lines), 1)
                entry = json.loads(lines[0])
                self.assertEqual(entry["schema_version"], 1)
                self.assertEqual(entry["event_id"], event["event_id"])
                self.assertEqual(entry["actual"], "0.5%")
        finally:
            server.LOG_FILE = original_file
            server.g_logged_event_ids = original_ids
            server.g_log_ids_loaded = original_loaded

    def test_default_event_prefers_upcoming_then_latest_released_actual(self):
        now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
        past_without_actual = {"event_id": "A", "_dt_utc": now - timedelta(hours=2), "actual": ""}
        past_with_actual = {"event_id": "B", "_dt_utc": now - timedelta(hours=1), "actual": "0.3%"}
        future = {"event_id": "C", "_dt_utc": now + timedelta(hours=1)}

        self.assertEqual(
            server._pick_target_event([past_without_actual, past_with_actual, future], now)["event_id"],
            "C",
        )
        self.assertEqual(
            server._pick_target_event([past_without_actual, past_with_actual], now)["event_id"],
            "B",
        )
        self.assertIsNone(server._pick_target_event([past_without_actual], now))

    def test_cli_and_dashboard_writers_emit_identical_schema(self):
        now = datetime(2026, 12, 15, 13, 30, tzinfo=timezone.utc)
        event = {
            "event_id": "USD|CPI m/m|2026-12-15T13:30:00+00:00",
            "title": "CPI m/m",
            "country": "USD",
            "date": now.isoformat(),
            "_dt_utc": now,
            "forecast": "0.2%",
            "previous": "0.3%",
            "actual": "0.5%",
        }
        analysis = {
            "z_score": 2.5,
            "usd_score": 20.0,
            "usd_verdict": "USD STRONG",
            "signals": {"GOLD": "Bearish bias"},
            "vix": 18.0,
            "vol_regime": "NORMAL VOLATILITY REGIME",
        }
        prices = {"GOLD": 2000.0, "DXY": 100.0, "EURUSD": 1.1, "USDJPY": 150.0, "US10Y": 4.0, "VIX": 18.0}
        daily_chg = {"GOLD": -1.0, "DXY": 1.0}
        atrs = {"GOLD": 2.5}
        cli_result = {
            "z_score": 2.5,
            "score": 20.0,
            "verdict": "USD STRONG",
            "signals": {"GOLD": "Bearish bias"},
            "vix": 18.0,
            "vol_regime": "NORMAL VOLATILITY REGIME",
            "ev": 0.25,
            "p_win": 0.65,
            "trap": False,
            "prices": prices,
            "daily_chg": daily_chg,
            "atrs": atrs,
        }
        cli_entry = main._build_cli_signal_entry(event, cli_result)
        self.assertIsNotNone(cli_entry)
        self.assertEqual(set(cli_entry), set(signal_log.SCHEMA_FIELDS))
        self.assertEqual(cli_entry["schema_version"], 1)
        self.assertEqual(cli_entry["event_id"], event["event_id"])

        original_server_file = server.LOG_FILE
        original_cli_file = main.LOG_FILE
        original_ids = server.g_logged_event_ids
        original_loaded = server.g_log_ids_loaded
        try:
            with tempfile.TemporaryDirectory() as tmp:
                server.LOG_FILE = Path(tmp) / "server.jsonl"
                main.LOG_FILE = Path(tmp) / "cli.jsonl"
                server.g_logged_event_ids = set()
                server.g_log_ids_loaded = False

                self.assertTrue(server._log_new_actual(
                    event, analysis, prices=prices, daily_chg=daily_chg, atrs=atrs,
                ))
                self.assertTrue(main.log_signal(cli_entry))

                server_row = json.loads(server.LOG_FILE.read_text(encoding="utf-8").splitlines()[0])
                cli_row = json.loads(main.LOG_FILE.read_text(encoding="utf-8").splitlines()[0])
                self.assertEqual(set(server_row), set(signal_log.SCHEMA_FIELDS))
                self.assertEqual(set(cli_row), set(signal_log.SCHEMA_FIELDS))
                self.assertIsNone(server_row["ev"])
                self.assertIsNone(server_row["p_win"])
                self.assertIsNone(server_row["trap_detected"])
                self.assertEqual(cli_row["ev"], 0.25)
                self.assertEqual(cli_row["p_win"], 0.65)
                self.assertIs(cli_row["trap_detected"], False)
                for key in signal_log.SCHEMA_FIELDS:
                    if key in {"timestamp", "ev", "p_win", "trap_detected"}:
                        continue
                    self.assertEqual(server_row[key], cli_row[key], key)
                self.assertEqual(server_row["spot_prices"]["EURUSD"], 1.1)
                self.assertEqual(server_row["spot_prices"]["USDJPY"], 150.0)

                self.assertTrue(main.log_signal(cli_entry))
                lines = main.LOG_FILE.read_text(encoding="utf-8").splitlines()
                self.assertEqual(len(lines), 2)
                self.assertEqual(json.loads(lines[0]), cli_row)
        finally:
            server.LOG_FILE = original_server_file
            main.LOG_FILE = original_cli_file
            server.g_logged_event_ids = original_ids
            server.g_log_ids_loaded = original_loaded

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
