import unittest
from unittest.mock import patch

import server


class CanonicalTitleTests(unittest.TestCase):
    def test_ff_and_tv_titles_share_keys(self):
        pairs = [
            ("Core PPI m/m", "Core PPI MoM"),
            ("PPI m/m", "PPI MoM"),
            ("Core Retail Sales m/m", "Retail Sales Ex Autos MoM"),
            ("Retail Sales m/m", "Retail Sales MoM"),
            ("CPI m/m", "Inflation Rate MoM"),
            ("Core CPI y/y", "Core Inflation Rate YoY"),
            ("Average Earnings Index 3m/y", "Average Earnings incl. Bonus (3Mo/Yr)"),
            ("Main Refinancing Rate", "ECB Interest Rate Decision"),
            ("Official Bank Rate", "Interest Rate"),
            ("Philly Fed Manufacturing Index", "Philadelphia Fed Manufacturing Index"),
            ("Flash Manufacturing PMI", "S&P Global Manufacturing PMI Flash"),
            ("Unemployment Rate", "Unemployment Rate"),
        ]
        for ff_title, tv_title in pairs:
            self.assertEqual(
                server._canonical_event_title(ff_title),
                server._canonical_event_title(tv_title),
                f"{ff_title!r} vs {tv_title!r}",
            )

    def test_distinct_events_do_not_collide(self):
        self.assertNotEqual(
            server._canonical_event_title("Core PPI m/m"),
            server._canonical_event_title("PPI m/m"),
        )
        self.assertNotEqual(
            server._canonical_event_title("CPI m/m"),
            server._canonical_event_title("Core CPI m/m"),
        )
        self.assertNotEqual(
            server._canonical_event_title("Retail Sales m/m"),
            server._canonical_event_title("Core Retail Sales m/m"),
        )


class TvActualTests(unittest.TestCase):
    def test_actual_formatting(self):
        self.assertEqual(
            server._tv_actual_text({"actual": 0.4, "unit": "%"}, {"forecast": "0.2%"}),
            "0.4%",
        )
        self.assertEqual(
            server._tv_actual_text(
                {"actual": 17.9, "forecast": 25, "previous": -43.9},
                {"forecast": "21.5K", "previous": "-43.5K"},
            ),
            "17.9K",
        )
        self.assertEqual(server._tv_actual_text({"actual": None, "unit": "%"}), "")

    def test_sync_fills_matching_events_only(self):
        events = [
            {
                "title": "Core PPI m/m",
                "country": "USD",
                "date": "2026-12-15T08:30:00-05:00",
                "forecast": "0.2%",
                "previous": "0.3%",
                "actual": "",
            },
            {
                "title": "Core Retail Sales m/m",
                "country": "USD",
                "date": "2026-12-16T08:30:00-05:00",
                "forecast": "-0.1%",
                "previous": "0.6%",
                "actual": "",
            },
            {
                "title": "PPI m/m",
                "country": "USD",
                "date": "2026-12-15T08:30:00-05:00",
                "forecast": "-0.1%",
                "previous": "0.3%",
                "actual": "5.0%",  # existing actual must not be overwritten
            },
        ]

        class FakeResponse:
            status_code = 200

            def json(self):
                return {
                    "status": "ok",
                    "result": [
                        {
                            "title": "Core PPI MoM",
                            "country": "US",
                            "date": "2026-12-15T13:30:00.000Z",
                            "actual": 0.4,
                            "forecast": 0.2,
                            "previous": 0.3,
                            "unit": "%",
                        },
                        {
                            "title": "Retail Sales Ex Autos MoM",
                            "country": "US",
                            "date": "2026-12-16T13:30:00.000Z",
                            "actual": 0,
                            "forecast": -0.1,
                            "previous": 0.6,
                            "unit": "%",
                        },
                        {
                            "title": "Core PPI MoM",
                            "country": "US",
                            "date": "2026-12-15T14:30:00.000Z",
                            "actual": 9.9,
                            "forecast": 0.2,
                            "previous": 0.3,
                            "unit": "%",
                        },
                        {
                            "title": "Core PPI MoM",
                            "country": "GB",
                            "date": "2026-12-15T13:30:00.000Z",
                            "actual": 7.7,
                            "forecast": 0.2,
                            "previous": 0.3,
                            "unit": "%",
                        },
                    ],
                }

        with patch.object(server.requests, "get", return_value=FakeResponse()):
            updated = server.sync_tradingview_actuals(events)

        self.assertEqual(updated, 2)
        self.assertEqual(events[0]["actual"], "0.4%")
        self.assertEqual(events[0]["actual_source"], "TradingView")
        self.assertEqual(events[1]["actual"], "0%")
        self.assertEqual(events[2]["actual"], "5.0%")


if __name__ == "__main__":
    unittest.main()
