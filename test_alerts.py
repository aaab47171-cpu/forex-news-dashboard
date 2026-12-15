import unittest
from datetime import datetime, timezone

import alerts


def make_playbook(**overrides):
    book = {
        "event_id": "USD|Core PPI m/m|2026-12-15T13:30:00+00:00",
        "status": "PLANNING",
        "seconds_to_event": 1700.0,
        "event": {"title": "Core PPI m/m", "country": "USD"},
        "expectation": {"bias": "bearish", "detail": "USD forecast 0.2% vs previous 0.3% → USD bearish."},
        "direction_summary": "USD BEARISH",
        "confidence": 70,
        "confidence_label": "MODERATE",
        "spike_chance": 65,
        "spike_label": "MODERATE",
        "primary": {"symbol": "GOLD", "direction": "BUY", "confidence": 81},
        "symbols": [
            {
                "symbol": "GOLD",
                "direction": "BUY",
                "confidence": 81,
                "unit": "cents",
                "sl": {"price": 3719.4, "units": 656.0},
                "tp": {"price": 3737.8, "units": 1180.0},
                "sweep_risk": {"level": "MEDIUM"},
                "binary": {
                    "entry_at": "2026-12-15T13:29:30+00:00",
                    "expiry_at": "2026-12-15T13:30:30+00:00",
                },
            }
        ],
    }
    book.update(overrides)
    return book


class MilestoneTests(unittest.TestCase):
    def test_crossing_detects_each_offset_once(self):
        self.assertEqual(
            alerts.crossed_milestones(1900, 590),
            ["T-30m", "T-10m"],
        )
        self.assertEqual(alerts.crossed_milestones(605, 595), ["T-10m"])
        self.assertEqual(alerts.crossed_milestones(595, 590), [])
        self.assertEqual(alerts.crossed_milestones(None, 590), [])

    def test_negative_countdown_does_not_fire(self):
        self.assertEqual(alerts.crossed_milestones(20, -20), [])


class TrackerTests(unittest.TestCase):
    def test_first_sample_posts_and_then_waits(self):
        tracker = {}
        book = make_playbook()
        self.assertEqual(alerts.update_tracker(tracker, book, 1000.0), ["new event"])
        self.assertEqual(alerts.update_tracker(tracker, book, 1010.0), [])

    def test_material_confidence_change_has_cooldown(self):
        tracker = {}
        alerts.update_tracker(tracker, make_playbook(confidence=70), 1000.0)

        changed = make_playbook(confidence=78)
        self.assertEqual(alerts.update_tracker(tracker, changed, 1130.0), ["material change"])

        bigger = make_playbook(confidence=84)
        self.assertEqual(alerts.update_tracker(tracker, bigger, 1160.0), [])

        self.assertEqual(
            alerts.update_tracker(tracker, make_playbook(confidence=60), 1300.0),
            ["material change"],
        )

    def test_direction_change_is_material(self):
        tracker = {}
        alerts.update_tracker(tracker, make_playbook(), 1000.0)
        flipped = make_playbook(
            expectation={"bias": "bullish", "detail": "USD forecast 0.4% vs previous 0.2%."},
            direction_summary="USD BULLISH",
            primary={"symbol": "GOLD", "direction": "SELL", "confidence": 72},
        )
        self.assertIn("material change", alerts.update_tracker(tracker, flipped, 1200.0))

    def test_confidence_below_step_change_is_not_material(self):
        tracker = {}
        alerts.update_tracker(tracker, make_playbook(confidence=70), 1000.0)
        self.assertEqual(
            alerts.update_tracker(tracker, make_playbook(confidence=73), 1100.0),
            [],
        )

    def test_milestone_posts_even_inside_cooldown(self):
        tracker = {}
        alerts.update_tracker(tracker, make_playbook(seconds_to_event=1900.0), 1000.0)
        reasons = alerts.update_tracker(tracker, make_playbook(seconds_to_event=590.0), 1100.0)
        self.assertIn("T-30m", reasons)
        self.assertIn("T-10m", reasons)

    def test_closed_window_posts_once(self):
        tracker = {}
        alerts.update_tracker(tracker, make_playbook(), 1000.0)
        closed = make_playbook(status="CLOSED", seconds_to_event=-30.0)
        self.assertIn("window closed", alerts.update_tracker(tracker, closed, 1100.0))
        self.assertEqual(alerts.update_tracker(tracker, closed, 1110.0), [])


class PayloadTests(unittest.TestCase):
    def test_discord_payload_shape_and_limits(self):
        payload = alerts.build_discord_payload(make_playbook(), ["material change"])
        self.assertEqual(payload["username"], alerts.DISCORD_USERNAME)
        embed = payload["embeds"][0]
        self.assertIn("PLANNING", embed["title"])
        self.assertLessEqual(len(embed["fields"]), 25)
        names = [f["name"] for f in embed["fields"]]
        self.assertIn("Direction", names)
        self.assertIn("Binary 1m", names)
        self.assertIn("material change", embed["footer"]["text"])

    def test_wait_plan_is_reported(self):
        payload = alerts.build_discord_payload(make_playbook(primary=None), ["window closed"])
        plan = next(f for f in payload["embeds"][0]["fields"] if f["name"] == "Plan")
        self.assertIn("WAIT", plan["value"])

    def test_push_payload_is_small_and_has_plan(self):
        payload = alerts.build_push_payload(make_playbook(), ["material change"])
        self.assertLessEqual(len(payload["body"]), 400)
        self.assertIn("GOLD BUY 81%", payload["body"])
        self.assertIn("SL 3719.4", payload["body"])
        self.assertEqual(payload["url"], "/")
        self.assertIn("playbook:", payload["tag"])


class NotifierTests(unittest.TestCase):
    def test_configured_requires_https_webhook(self):
        self.assertFalse(alerts.DiscordNotifier("").configured)
        self.assertFalse(alerts.DiscordNotifier("http://discord.com/api/webhooks/x").configured)
        self.assertTrue(alerts.DiscordNotifier("https://discord.com/api/webhooks/1/abc").configured)

    def test_unconfigured_send_is_false(self):
        self.assertFalse(alerts.DiscordNotifier("").send({"content": "x"}))


if __name__ == "__main__":
    unittest.main()
