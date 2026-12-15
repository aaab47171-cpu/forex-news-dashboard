"""Canonical append-only schema for signal_log.jsonl."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1

SCHEMA_FIELDS = (
    "schema_version",
    "timestamp",
    "event_id",
    "event",
    "country",
    "release_time",
    "forecast",
    "previous",
    "actual",
    "z_score",
    "usd_score",
    "verdict",
    "signals",
    "vix",
    "vol_regime",
)


def build_signal_entry(
    *,
    event_id: str | None,
    title: Any = "",
    country: Any = "",
    release_time: Any = "",
    forecast: Any = "",
    previous: Any = "",
    actual: Any = "",
    z_score: float | None = None,
    usd_score: float | None = None,
    verdict: Any = None,
    signals: dict[str, Any] | None = None,
    vix: float | None = None,
    vol_regime: Any = None,
    timestamp: datetime | None = None,
) -> dict[str, Any]:
    """Build one log row; event_id is required so writers can dedupe."""
    if not event_id:
        raise ValueError("event_id is required for signal log entries.")
    return {
        "schema_version": SCHEMA_VERSION,
        "timestamp": (timestamp or datetime.now(timezone.utc)).isoformat(),
        "event_id": event_id,
        "event": title,
        "country": str(country).upper(),
        "release_time": release_time,
        "forecast": forecast,
        "previous": previous,
        "actual": actual,
        "z_score": z_score,
        "usd_score": usd_score,
        "verdict": verdict,
        "signals": signals,
        "vix": vix,
        "vol_regime": vol_regime,
    }


def append_signal_entry(path: Path, entry: dict[str, Any]) -> None:
    """Append one row without touching earlier history."""
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
