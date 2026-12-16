"""Web Push subscriptions and VAPID keys for the PWA.

The browser subscribes with its own keys; the server only stores the endpoint
and sends notifications. Everything degrades to a disabled state if the push
stack is not installed or no subscription exists.
"""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
from typing import Any

try:  # pragma: no cover - availability differs between environments
    from pywebpush import WebPushException, webpush

    PUSH_AVAILABLE = True
except Exception:  # pragma: no cover
    WebPushException = Exception  # type: ignore[assignment]
    webpush = None  # type: ignore[assignment]
    PUSH_AVAILABLE = False

MAX_SUBSCRIPTIONS = 50
DEFAULT_SUBJECT = "mailto:alerts@localhost"


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)


def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def generate_vapid_keys() -> dict[str, str]:
    """Create a P-256 key pair; the public key is the browser applicationServerKey."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    private_key = ec.generate_private_key(ec.SECP256R1())
    private_pem = private_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("ascii")
    public_point = private_key.public_key().public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint,
    )
    return {"private_pem": private_pem, "public_key": _b64url(public_point)}


def _public_from_private(private_pem: str) -> str | None:
    try:
        from cryptography.hazmat.primitives import serialization

        private_key = serialization.load_pem_private_key(private_pem.encode("ascii"), password=None)
        public_point = private_key.public_key().public_bytes(
            serialization.Encoding.X962,
            serialization.PublicFormat.UncompressedPoint,
        )
        return _b64url(public_point)
    except Exception:
        return None


def ensure_keys(path: Path) -> dict[str, str]:
    """Prefer env VAPID keys (needed on free hosts without a persistent disk)."""
    env_private = os.environ.get("VAPID_PRIVATE_KEY", "").strip().replace("\\n", "\n")
    env_public = os.environ.get("VAPID_PUBLIC_KEY", "").strip()
    if env_private:
        public_key = env_public or _public_from_private(env_private) or ""
        if public_key:
            return {"private_pem": env_private, "public_key": public_key}

    keys = _read_json(path, {})
    if not isinstance(keys, dict) or "private_pem" not in keys or "public_key" not in keys:
        keys = generate_vapid_keys()
        _write_json(path, keys)
    return keys


def load_subscriptions(path: Path) -> list[dict[str, Any]]:
    data = _read_json(path, [])
    if not isinstance(data, list):
        return []
    return [item for item in data if isinstance(item, dict) and item.get("endpoint")]


def _validate(subscription: Any) -> str | None:
    if not isinstance(subscription, dict):
        return "Subscription must be a JSON object."
    endpoint = str(subscription.get("endpoint", ""))
    if not endpoint.startswith("https://"):
        return "Subscription endpoint must be an https URL."
    keys = subscription.get("keys")
    if not isinstance(keys, dict) or not keys.get("p256dh") or not keys.get("auth"):
        return "Subscription is missing p256dh/auth keys."
    return None


def add_subscription(path: Path, subscription: Any) -> dict[str, Any]:
    error = _validate(subscription)
    if error:
        return {"ok": False, "error": error, "count": len(load_subscriptions(path))}

    subscriptions = load_subscriptions(path)
    endpoint = subscription["endpoint"]
    entry = {
        "endpoint": endpoint,
        "keys": {"p256dh": subscription["keys"]["p256dh"], "auth": subscription["keys"]["auth"]},
        "expirationTime": subscription.get("expirationTime"),
        "user_agent": str(subscription.get("user_agent", ""))[:200],
    }
    for index, existing in enumerate(subscriptions):
        if existing.get("endpoint") == endpoint:
            subscriptions[index] = entry
            _write_json(path, subscriptions)
            return {"ok": True, "count": len(subscriptions), "updated": True}

    if len(subscriptions) >= MAX_SUBSCRIPTIONS:
        return {"ok": False, "error": f"Subscription limit ({MAX_SUBSCRIPTIONS}) reached.", "count": len(subscriptions)}

    subscriptions.append(entry)
    _write_json(path, subscriptions)
    return {"ok": True, "count": len(subscriptions), "updated": False}


def remove_subscription(path: Path, endpoint: str) -> dict[str, Any]:
    subscriptions = load_subscriptions(path)
    kept = [item for item in subscriptions if item.get("endpoint") != endpoint]
    if len(kept) != len(subscriptions):
        _write_json(path, kept)
    return {"ok": True, "count": len(kept), "removed": len(subscriptions) - len(kept)}


def notify_all(path: Path, keys_path: Path, payload: dict[str, Any], subject: str | None = None) -> dict[str, Any]:
    """Send one notification to every stored subscription and prune dead ones."""
    if not PUSH_AVAILABLE or webpush is None:
        return {"sent": 0, "expired": 0, "failed": 0, "error": "pywebpush is not installed."}

    subscriptions = load_subscriptions(path)
    if not subscriptions:
        return {"sent": 0, "expired": 0, "failed": 0, "error": "No push subscriptions yet."}

    keys = ensure_keys(keys_path)
    subject = subject or os.environ.get("VAPID_SUBJECT", DEFAULT_SUBJECT)
    body = json.dumps(payload, ensure_ascii=False)
    sent = 0
    expired: list[str] = []
    failed = 0

    for subscription in subscriptions:
        try:
            webpush(
                subscription_info=subscription,
                data=body,
                vapid_private_key=keys["private_pem"],
                vapid_claims={"sub": subject},
                timeout=10,
            )
            sent += 1
        except WebPushException as error:  # type: ignore[misc]
            status = getattr(getattr(error, "response", None), "status_code", None)
            if status in (404, 410):
                expired.append(subscription["endpoint"])
            else:
                failed += 1
        except Exception:
            failed += 1

    if expired:
        kept = [item for item in subscriptions if item.get("endpoint") not in set(expired)]
        _write_json(path, kept)

    return {"sent": sent, "expired": len(expired), "failed": failed, "error": None}
