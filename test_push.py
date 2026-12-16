import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import push


class KeyTests(unittest.TestCase):
    def test_env_private_key_is_used_without_disk(self):
        generated = push.generate_vapid_keys()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "push_keys.json"
            with mock.patch.dict(os.environ, {"VAPID_PRIVATE_KEY": generated["private_pem"]}, clear=False):
                os.environ.pop("VAPID_PUBLIC_KEY", None)
                keys = push.ensure_keys(path)
            self.assertEqual(keys["public_key"], generated["public_key"])
            self.assertFalse(path.exists())

    def test_literal_newlines_in_env_key_are_decoded(self):
        generated = push.generate_vapid_keys()
        escaped = generated["private_pem"].replace("\n", "\\n")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "push_keys.json"
            with mock.patch.dict(os.environ, {"VAPID_PRIVATE_KEY": escaped}, clear=False):
                os.environ.pop("VAPID_PUBLIC_KEY", None)
                keys = push.ensure_keys(path)
            self.assertEqual(keys["public_key"], generated["public_key"])

    def test_generated_keys_are_persisted_and_reused(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "push_keys.json"
            env = {k: v for k, v in os.environ.items() if k not in {"VAPID_PRIVATE_KEY", "VAPID_PUBLIC_KEY"}}
            with mock.patch.dict(os.environ, env, clear=True):
                first = push.ensure_keys(path)
                second = push.ensure_keys(path)
            self.assertTrue(path.exists())
            self.assertEqual(first, second)
            self.assertTrue(first["public_key"])


class SubscriptionTests(unittest.TestCase):
    def test_add_update_remove_and_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "push_subscriptions.json"
            sub = {
                "endpoint": "https://push.example/abc",
                "keys": {"p256dh": "key1", "auth": "auth1"},
                "user_agent": "test",
            }
            first = push.add_subscription(path, sub)
            self.assertTrue(first["ok"])
            self.assertEqual(first["count"], 1)
            self.assertFalse(first["updated"])

            updated = push.add_subscription(
                path,
                {"endpoint": sub["endpoint"], "keys": {"p256dh": "key2", "auth": "auth2"}},
            )
            self.assertTrue(updated["updated"])
            self.assertEqual(updated["count"], 1)
            stored = push.load_subscriptions(path)
            self.assertEqual(stored[0]["keys"]["p256dh"], "key2")

            removed = push.remove_subscription(path, sub["endpoint"])
            self.assertEqual(removed["removed"], 1)
            self.assertEqual(removed["count"], 0)

    def test_validation_rejects_bad_subscriptions(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "push_subscriptions.json"
            self.assertFalse(push.add_subscription(path, "not-a-dict")["ok"])
            self.assertFalse(push.add_subscription(path, {"endpoint": "http://insecure.example"})["ok"])
            self.assertFalse(push.add_subscription(path, {"endpoint": "https://x.example"})["ok"])

    def test_notify_without_subscriptions_reports_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = push.notify_all(
                Path(tmp) / "subs.json",
                Path(tmp) / "keys.json",
                {"title": "t", "body": "b"},
            )
            if push.PUSH_AVAILABLE:
                self.assertEqual(result["sent"], 0)
                self.assertIn("No push subscriptions", result["error"])
            else:
                self.assertEqual(result["sent"], 0)


if __name__ == "__main__":
    unittest.main()
