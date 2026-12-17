"""Discord webhook and change detection for the news playbook.

The alert thread runs in the server, so messages arrive even when the dashboard
is closed. Discord is configured with the ``DISCORD_WEBHOOK_URL`` env var; the
webhook is never exposed to the browser.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import requests

from manipulation import VERDICT_BREAKDOWN, VERDICT_BREAKOUT, VERDICT_SWEEP

POST_NEWS_VERDICTS = (VERDICT_SWEEP, VERDICT_BREAKOUT, VERDICT_BREAKDOWN)

ALERT_OFFSETS = {
    1800: "T-30m",
    600: "T-10m",
    300: "T-5m",
    60: "T-1m",
    10: "T-10s",
}
CONFIDENCE_STEP = 5
MATERIAL_COOLDOWN_SECONDS = 120

DISCORD_USERNAME = "Risk-First Cockpit"
COLOR_GREEN = 0x34D399
COLOR_RED = 0xF87171
COLOR_GRAY = 0x94A3B8
COLOR_GOLD = 0xFBBF24


def snapshot(playbook: dict[str, Any]) -> dict[str, Any]:
    """Comparable view of everything that should trigger an alert."""
    levels = {}
    for row in playbook.get("symbols", []):
        levels[row.get("symbol")] = {
            "direction": row.get("direction"),
            "confidence": row.get("confidence"),
            "sl": (row.get("sl") or {}).get("price"),
            "tp": (row.get("tp") or {}).get("price"),
        }
    return {
        "status": playbook.get("status"),
        "usd": (playbook.get("expectation") or {}).get("bias"),
        "confidence": playbook.get("confidence"),
        "spike": playbook.get("spike_chance"),
        "primary": playbook.get("primary"),
        "levels": levels,
    }


def crossed_milestones(previous_seconds: Any, current_seconds: Any) -> list[str]:
    """Return the alert labels crossed between two countdown samples."""
    if previous_seconds is None or current_seconds is None:
        return []
    labels = []
    for offset, label in sorted(ALERT_OFFSETS.items(), reverse=True):
        if previous_seconds > offset >= current_seconds >= 0:
            labels.append(label)
    return labels


def update_tracker(tracker: dict[str, Any], playbook: dict[str, Any], now_ts: float) -> list[str]:
    """Update the alert tracker in place and return the reasons to post."""
    reasons: list[str] = []
    event_id = playbook.get("event_id")
    seconds = playbook.get("seconds_to_event")
    current = snapshot(playbook)

    if tracker.get("event_id") != event_id:
        reasons.append("new event")
        tracker.update({
            "event_id": event_id,
            "snapshot": current,
            "posted_at": now_ts,
            "last_seconds": seconds,
            "last_status": playbook.get("status"),
        })
        return reasons

    previous = tracker.get("snapshot") or {}
    direction_changed = current["usd"] != previous.get("usd") or current["primary"] != previous.get("primary")
    try:
        delta = abs(float(current["confidence"] or 0) - float(previous.get("confidence") or 0))
    except (TypeError, ValueError):
        delta = 0.0

    if (direction_changed or delta >= CONFIDENCE_STEP) and now_ts - float(tracker.get("posted_at") or 0) >= MATERIAL_COOLDOWN_SECONDS:
        reasons.append("material change")
        tracker["posted_at"] = now_ts
        tracker["snapshot"] = current

    milestones = crossed_milestones(tracker.get("last_seconds"), seconds)
    if milestones:
        reasons.extend(milestones)
        tracker["posted_at"] = now_ts
        tracker["snapshot"] = current

    if playbook.get("status") == "CLOSED" and tracker.get("last_status") != "CLOSED":
        reasons.append("window closed")
        tracker["snapshot"] = current

    tracker["last_seconds"] = seconds
    tracker["last_status"] = playbook.get("status")
    return reasons


def update_manipulation_tracker(tracker: dict[str, Any], watch: dict[str, Any] | None) -> list[str]:
    """Return reasons when a symbol newly shows a sweep/fakeout or range hold."""
    reasons: list[str] = []
    if not watch or watch.get("status") != "LIVE":
        return reasons
    event_id = watch.get("event_id")
    if tracker.get("manip_event_id") != event_id:
        tracker["manip_event_id"] = event_id
        tracker["manip_verdicts"] = {}
    seen = tracker.setdefault("manip_verdicts", {})
    for row in watch.get("symbols", []):
        if row.get("phase") != "LIVE":
            continue
        verdict = row.get("verdict")
        if verdict not in POST_NEWS_VERDICTS:
            continue
        symbol = row.get("symbol")
        if seen.get(symbol) == verdict:
            continue
        seen[symbol] = verdict
        if verdict == VERDICT_SWEEP:
            reasons.append(f"{symbol} sweep & reject (fakeout)")
        elif verdict == VERDICT_BREAKOUT:
            reasons.append(f"{symbol} breakout holding")
        elif verdict == VERDICT_BREAKDOWN:
            reasons.append(f"{symbol} breakdown holding")
    return reasons


def build_discord_manipulation_payload(
    playbook: dict[str, Any],
    watch: dict[str, Any],
    reasons: list[str],
) -> dict[str, Any]:
    """Discord alert for the post-release sweep/fakeout watch."""
    event = playbook.get("event") or {}
    rejected = any("sweep" in reason for reason in reasons)
    fields = [{"name": "Headline", "value": (watch.get("headline") or "Post-news watch")[:1024], "inline": False}]
    for row in watch.get("symbols", []):
        if row.get("verdict") not in POST_NEWS_VERDICTS:
            continue
        value = (
            f"{row.get('verdict')} • manip {row.get('manipulation_score')}/100 ({row.get('manipulation_label')}) "
            f"• chase {row.get('chase_risk')}\n{row.get('advice')}"
        )
        fields.append({"name": row.get("symbol", "?"), "value": value[:1024], "inline": False})
    return {
        "username": DISCORD_USERNAME,
        "embeds": [
            {
                "title": f"POST-NEWS WATCH • {event.get('country', 'USD')} {event.get('title', 'Event')}",
                "description": " | ".join(reasons)[:400],
                "color": COLOR_RED if rejected else COLOR_GOLD,
                "fields": fields[:25],
                "footer": {"text": "Sweep/fakeout heuristic from 1m candles, not financial advice"},
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        ],
    }


def build_push_manipulation_payload(
    playbook: dict[str, Any],
    watch: dict[str, Any],
    reasons: list[str],
) -> dict[str, Any]:
    """Small post-release push payload for the service worker."""
    event = playbook.get("event") or {}
    lines = [watch.get("headline") or ""]
    for row in watch.get("symbols", []):
        if row.get("verdict") not in POST_NEWS_VERDICTS:
            continue
        lines.append(f"{row.get('symbol')}: {row.get('verdict')} ({row.get('manipulation_score')}/100)")
    lines.append(" | ".join(reasons))
    body = "\n".join(line for line in lines if line)
    return {
        "title": f"POST-NEWS WATCH • {event.get('country', 'USD')} {event.get('title', 'News')}",
        "body": body[:400],
        "tag": f"manipulation:{watch.get('event_id') or event.get('title')}",
        "url": "/",
    }


def _color(playbook: dict[str, Any]) -> int:
    primary = playbook.get("primary")
    if not primary:
        return COLOR_GRAY
    return COLOR_GREEN if primary.get("direction") == "BUY" else COLOR_RED


def _symbol_line(row: dict[str, Any]) -> str:
    direction = row.get("direction", "WAIT")
    confidence = row.get("confidence", 0)
    sl = row.get("sl") or {}
    tp = row.get("tp") or {}
    unit = row.get("unit", "pips")
    sweep = (row.get("sweep_risk") or {}).get("level", "UNKNOWN")
    if sl.get("price") is None or tp.get("price") is None:
        return f"{direction} • {confidence}% • no levels • sweep {sweep}"
    return (
        f"{direction} • {confidence}% • "
        f"SL {sl['price']} ({sl.get('units')} {unit}) • "
        f"TP {tp['price']} ({tp.get('units')} {unit}) • sweep {sweep}"
    )


def build_discord_payload(playbook: dict[str, Any], reasons: list[str]) -> dict[str, Any]:
    """Build one Discord webhook message for the current playbook."""
    event = playbook.get("event") or {}
    primary = playbook.get("primary")
    plan = f"{primary['symbol']} {primary['direction']} ({primary['confidence']}%)" if primary else "WAIT — no qualifying plan"

    gate = playbook.get("trade_gate") or {}
    fields = [
        {
            "name": "Trade gate",
            "value": f"{gate.get('label', '—')} — {gate.get('reason', '')}"[:1024],
            "inline": False,
        },
        {"name": "Direction", "value": playbook.get("direction_summary") or "NO CLEAR DIRECTION", "inline": True},
        {"name": "Confidence", "value": f"{playbook.get('confidence', 0)}% ({playbook.get('confidence_label')})", "inline": True},
        {"name": "Spike chance", "value": f"{playbook.get('spike_chance', 0)}% ({playbook.get('spike_label')})", "inline": True},
        {"name": "Plan", "value": plan, "inline": False},
    ]
    for row in playbook.get("symbols", []):
        fields.append({
            "name": row.get("symbol", "?"),
            "value": _symbol_line(row),
            "inline": False,
        })

    binary = None
    for row in playbook.get("symbols", []):
        if row.get("binary", {}).get("entry_at"):
            binary = row["binary"]
            break
    if binary:
        binary_state = "ALLOWED" if binary.get("allowed") else "BLOCKED — " + str(binary.get("blocked_reason") or "rule not met")
        fields.append({
            "name": "Binary 1m",
            "value": f"entry {binary['entry_at']} → expiry {binary['expiry_at']} • {binary_state}",
            "inline": False,
        })

    gate_prefix = "" if gate.get("allow_trade", True) else "NO TRADE • "
    return {
        "username": DISCORD_USERNAME,
        "embeds": [
            {
                "title": f"{gate_prefix}{playbook.get('status', 'PLANNING')} • {event.get('country', 'USD')} {event.get('title', 'Event')}",
                "description": (playbook.get("expectation") or {}).get("detail") or "",
                "color": _color(playbook),
                "fields": fields[:25],
                "footer": {
                    "text": " | ".join(reasons)[:200] + " • heuristic scores, not financial advice"
                },
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        ],
    }


def build_push_payload(playbook: dict[str, Any], reasons: list[str]) -> dict[str, Any]:
    """Small payload consumed by the service worker."""
    event = playbook.get("event") or {}
    primary = playbook.get("primary")
    plan = f"{primary['symbol']} {primary['direction']} {primary['confidence']}%" if primary else "WAIT"

    gate = playbook.get("trade_gate") or {}
    gate_line = f"{'✅' if gate.get('allow_trade') else '⛔'} {gate.get('label', '—')}"
    lines = [
        gate_line,
        f"{playbook.get('direction_summary')} • conf {playbook.get('confidence')}% • spike {playbook.get('spike_chance')}%",
        f"Plan: {plan}",
    ]
    if primary:
        row = next((r for r in playbook.get("symbols", []) if r.get("symbol") == primary["symbol"]), None)
        if row and row.get("sl") and row.get("tp"):
            lines.append(f"SL {row['sl']['price']} • TP {row['tp']['price']}")
    for row in playbook.get("symbols", []):
        binary = row.get("binary") or {}
        if binary.get("entry_at"):
            state = "allowed" if binary.get("allowed") else "BLOCKED"
            lines.append(f"Binary {binary['entry_at'][11:16]}Z → {binary['expiry_at'][11:16]}Z ({state})")
            break
    lines.append(" | ".join(reasons))

    title_prefix = "" if gate.get("allow_trade", True) else "NO TRADE • "
    return {
        "title": f"{title_prefix}{playbook.get('status', 'PLANNING')} • {event.get('country', 'USD')} {event.get('title', 'News')}",
        "body": "\n".join(lines)[:400],
        "tag": f"playbook:{playbook.get('event_id') or event.get('title')}",
        "url": "/",
    }


class DiscordNotifier:
    """Minimal webhook sender; failures never break the alert loop."""

    def __init__(self, url: str | None, timeout: float = 8.0):
        self.url = (url or "").strip()
        self.timeout = timeout

    @property
    def configured(self) -> bool:
        return self.url.startswith("https://discord.com/api/webhooks/") or self.url.startswith(
            "https://discordapp.com/api/webhooks/"
        )

    def send(self, payload: dict[str, Any]) -> bool:
        if not self.configured:
            return False
        try:
            response = requests.post(self.url, json=payload, timeout=self.timeout)
            return 200 <= response.status_code < 300
        except requests.RequestException:
            return False
