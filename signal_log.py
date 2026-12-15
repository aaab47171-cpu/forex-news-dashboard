"""Canonical append-only schema for signal_log.jsonl."""

from __future__ import annotations

import json
import math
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
    "ev",
    "p_win",
    "trap_detected",
    "spot_prices",
    "daily_chg",
    "atrs",
)

SPOT_PRICE_FIELDS = {
    "GOLD (GC=F)": ("GOLD", 2),
    "DXY (DX-Y.NYB)": ("DXY", 2),
    "EURUSD": ("EURUSD", 4),
    "USDJPY": ("USDJPY", 2),
    "US10Y": ("US10Y", 2),
    "VIX": ("VIX", 2),
}


def build_spot_prices(prices: dict[str, Any] | None) -> dict[str, float | None] | None:
    """Format the shared spot-price block; missing quotes stay unknown (None)."""
    if prices is None:
        return None
    block: dict[str, float | None] = {}
    for label, (name, digits) in SPOT_PRICE_FIELDS.items():
        try:
            number = float(prices.get(name))
        except (TypeError, ValueError):
            block[label] = None
            continue
        block[label] = round(number, digits) if math.isfinite(number) else None
    return block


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
    ev: float | None = None,
    p_win: float | None = None,
    trap_detected: bool | None = None,
    spot_prices: dict[str, float | None] | None = None,
    daily_chg: dict[str, Any] | None = None,
    atrs: dict[str, Any] | None = None,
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
        "ev": ev,
        "p_win": p_win,
        "trap_detected": trap_detected,
        "spot_prices": spot_prices,
        "daily_chg": daily_chg,
        "atrs": atrs,
    }


def append_signal_entry(path: Path, entry: dict[str, Any]) -> None:
    """Append one row without touching earlier history."""
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
