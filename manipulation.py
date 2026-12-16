"""Post-release manipulation watch: liquidity sweeps, fakeouts and spikes.

The playbook plans *before* the release. This module looks at what the first
1-minute candles actually did around the release: did price take out the
pre-news high/low (stop-run liquidity), and did it close back inside the
pre-news range (fakeout), or hold outside (continuation)?

Everything is a transparent heuristic computed from 1m OHLC candles; it is a
warning/education layer, not a prediction engine and never places an order.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from risk_engine import paper_contract

WATCH_SYMBOLS = ("GOLD", "EURUSD", "USDJPY", "USDCAD")
WATCH_OPEN = timedelta(minutes=15)
WATCH_CLOSE = timedelta(minutes=45)
PRE_BARS = 15
POST_SWEEP_BARS = 5
MAX_POST_BARS = 40

VERDICT_SWEEP = "SWEEP & REJECT (FAKEOUT)"
VERDICT_BREAKOUT = "BREAKOUT HOLD"
VERDICT_BREAKDOWN = "BREAKDOWN HOLD"
VERDICT_WHIPSAW = "WHIPSAW / CHOP"
VERDICT_INSIDE = "INSIDE RANGE"
VERDICT_PRE = "PRE-RELEASE"
VERDICT_WAITING = "WAITING FOR FIRST 1m"
VERDICT_NO_DATA = "NO CANDLE DATA"

NOTE = (
    "Sweep/fakeout reading uses 1m OHLC candles (Yahoo data can lag). "
    "Heuristic warning only — not a guarantee that a move is manipulation."
)


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _iso(value: datetime | None) -> str | None:
    return _utc(value).isoformat() if isinstance(value, datetime) else None


def _clean_candles(candles: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    clean: list[dict[str, Any]] = []
    for candle in candles or []:
        time_value = candle.get("time")
        if not isinstance(time_value, datetime):
            continue
        try:
            clean.append(
                {
                    "time": _utc(time_value),
                    "open": float(candle["open"]),
                    "high": float(candle["high"]),
                    "low": float(candle["low"]),
                    "close": float(candle["close"]),
                }
            )
        except (KeyError, TypeError, ValueError):
            continue
    clean.sort(key=lambda item: item["time"])
    return clean


def _label(score: int) -> str:
    if score >= 65:
        return "HIGH"
    if score >= 40:
        return "MEDIUM"
    return "LOW"


def analyze_symbol(
    symbol: str,
    *,
    candles: list[dict[str, Any]] | None,
    event_dt: datetime,
    now: datetime,
    direction: str = "WAIT",
    price: float | None = None,
    atr: float | None = None,
) -> dict[str, Any]:
    """Read pre-news range and post-release candles for one instrument."""
    now = _utc(now)
    event_dt = _utc(event_dt)
    clean = _clean_candles(candles)

    pre_cutoff = event_dt if now >= event_dt else now
    pre = [c for c in clean if c["time"] < pre_cutoff][-PRE_BARS:]
    row: dict[str, Any] = {
        "symbol": symbol,
        "expected_direction": direction,
        "phase": "PRE" if now < event_dt else "LIVE",
        "pre_high": None,
        "pre_low": None,
        "pre_close": None,
        "liquidity_above_pips": None,
        "liquidity_below_pips": None,
        "spike_high": None,
        "spike_low": None,
        "spike_pips": None,
        "spike_atr": None,
        "price": None,
        "sweep_up": False,
        "sweep_down": False,
        "both_swept": False,
        "position": None,
        "retrace_pct": None,
        "wick_ratio": None,
        "verdict": VERDICT_NO_DATA,
        "manipulation_score": None,
        "manipulation_label": None,
        "chase_risk": None,
        "aligned_with_plan": None,
        "advice": "1m candles are not available yet for this instrument.",
    }

    if len(pre) < 3:
        return row

    pre_high = max(c["high"] for c in pre)
    pre_low = min(c["low"] for c in pre)
    pre_close = pre[-1]["close"]
    reference = float(price) if price and price > 0 else pre_close
    pip_size, _, _ = paper_contract(symbol, reference or pre_close)
    tol = pip_size * 0.5 if pip_size else 0.0
    row.update(
        {
            "pre_high": round(pre_high, 5),
            "pre_low": round(pre_low, 5),
            "pre_close": round(pre_close, 5),
            "price": round(reference, 5),
            "liquidity_above_pips": round((pre_high - reference) / pip_size, 1) if pip_size else None,
            "liquidity_below_pips": round((reference - pre_low) / pip_size, 1) if pip_size else None,
        }
    )

    if now < event_dt:
        row.update(
            {
                "phase": "PRE",
                "verdict": VERDICT_PRE,
                "chase_risk": None,
                "advice": (
                    f"Stop-run zones: above {row['pre_high']} and below {row['pre_low']}. "
                    "Avoid placing stops exactly at these obvious liquidity levels."
                ),
            }
        )
        return row

    post = [c for c in clean if event_dt <= c["time"] <= now + timedelta(seconds=60)][:MAX_POST_BARS]
    if not post:
        row.update(
            {
                "phase": "WAITING",
                "verdict": VERDICT_WAITING,
                "advice": "Release is out; waiting for the first 1m candle from the data feed.",
            }
        )
        return row

    sweep_bars = post[:POST_SWEEP_BARS]
    spike_high = max(c["high"] for c in sweep_bars)
    spike_low = min(c["low"] for c in sweep_bars)
    latest = float(price) if price and price > 0 else post[-1]["close"]
    spike_range = max(spike_high - spike_low, pip_size or 1e-9)

    sweep_up = spike_high > pre_high + tol
    sweep_down = spike_low < pre_low - tol
    both_swept = sweep_up and sweep_down

    if latest > pre_high + tol:
        position = "ABOVE_RANGE"
    elif latest < pre_low - tol:
        position = "BELOW_RANGE"
    else:
        position = "INSIDE_RANGE"

    up_spike = post[0]["close"] >= pre_close
    if up_spike:
        retrace_pct = (spike_high - latest) / spike_range * 100.0
        extreme_bar = max(sweep_bars, key=lambda c: c["high"])
        extreme_wick = extreme_bar["high"] - max(extreme_bar["open"], extreme_bar["close"])
    else:
        retrace_pct = (latest - spike_low) / spike_range * 100.0
        extreme_bar = min(sweep_bars, key=lambda c: c["low"])
        extreme_wick = min(extreme_bar["open"], extreme_bar["close"]) - extreme_bar["low"]
    retrace_pct = round(max(0.0, min(100.0, retrace_pct)), 1)
    bar_range = extreme_bar["high"] - extreme_bar["low"]
    wick_ratio = round(max(0.0, min(1.0, extreme_wick / bar_range)), 2) if bar_range > 0 else 0.0

    if both_swept and position == "INSIDE_RANGE":
        verdict = VERDICT_SWEEP
        advice = "Both sides swept and price closed back inside the range — whipsaw/fakeout. Skip chasing and skip the 1m binary."
        chase_risk = "HIGH"
    elif (sweep_up or sweep_down) and position == "INSIDE_RANGE":
        side = "high" if sweep_up else "low"
        verdict = VERDICT_SWEEP
        advice = f"Pre-news {side} was swept and price closed back inside the range. Do not chase; wait for a 1m close outside."
        chase_risk = "HIGH"
    elif both_swept:
        verdict = VERDICT_WHIPSAW
        advice = "Both sides swept — this is whipsaw territory. Stand aside until a 1m close holds outside the range."
        chase_risk = "HIGH"
    elif position == "ABOVE_RANGE" and sweep_up:
        verdict = VERDICT_BREAKOUT
        advice = "Holding above the pre-news high; continuation only while 1m closes stay above that level."
        chase_risk = "LOW"
    elif position == "BELOW_RANGE" and sweep_down:
        verdict = VERDICT_BREAKDOWN
        advice = "Holding below the pre-news low; continuation only while 1m closes stay below that level."
        chase_risk = "LOW"
    else:
        verdict = VERDICT_INSIDE
        advice = "No hold outside the pre-news range yet; both sides may still be swept. Wait for a 1m close outside."
        chase_risk = "MEDIUM"

    score = 5.0
    if sweep_up or sweep_down:
        score += 25.0
    if verdict == VERDICT_SWEEP:
        score += 30.0
    if both_swept:
        score += 10.0
    if wick_ratio >= 0.45:
        score += 15.0
    if retrace_pct >= 65.0:
        score += 15.0
    if verdict in (VERDICT_BREAKOUT, VERDICT_BREAKDOWN):
        score -= 10.0
    score_int = int(round(max(0.0, min(100.0, score))))

    aligned = None
    if direction == "BUY":
        aligned = latest > pre_close
    elif direction == "SELL":
        aligned = latest < pre_close

    row.update(
        {
            "phase": "LIVE",
            "spike_high": round(spike_high, 5),
            "spike_low": round(spike_low, 5),
            "spike_pips": round((spike_high - spike_low) / pip_size, 1) if pip_size else None,
            "spike_atr": round((spike_high - spike_low) / atr, 2) if atr and atr > 0 else None,
            "price": round(latest, 5),
            "sweep_up": sweep_up,
            "sweep_down": sweep_down,
            "both_swept": both_swept,
            "position": position,
            "retrace_pct": retrace_pct,
            "wick_ratio": wick_ratio,
            "verdict": verdict,
            "manipulation_score": score_int,
            "manipulation_label": _label(score_int),
            "chase_risk": chase_risk,
            "aligned_with_plan": aligned,
            "advice": advice,
        }
    )
    return row


def compute_manipulation_watch(
    event: dict[str, Any] | None,
    now: datetime,
    *,
    candles: dict[str, list[dict[str, Any]]] | None = None,
    prices: dict[str, float] | None = None,
    atrs: dict[str, float] | None = None,
    directions: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Build the post-release sweep/fakeout view for the four playbook symbols."""
    now = _utc(now)
    event = event or {}
    candles = candles or {}
    prices = prices or {}
    atrs = atrs or {}
    directions = directions or {}

    event_dt = event.get("_dt_utc")
    if not isinstance(event_dt, datetime):
        return {
            "status": "NO_EVENT",
            "show": False,
            "event_id": None,
            "event_time_utc": None,
            "seconds_to_event": None,
            "seconds_from_event": None,
            "headline": "No high-impact event selected.",
            "symbols": [],
            "note": NOTE,
        }

    event_dt = _utc(event_dt)
    seconds_to_event = (event_dt - now).total_seconds()
    if seconds_to_event > WATCH_OPEN.total_seconds():
        status = "PLANNING"
        show = False
    elif seconds_to_event > 0:
        status = "PRE"
        show = True
    elif seconds_to_event >= -WATCH_CLOSE.total_seconds():
        status = "LIVE"
        show = True
    else:
        status = "CLOSED"
        show = False

    rows = [
        analyze_symbol(
            symbol,
            candles=candles.get(symbol),
            event_dt=event_dt,
            now=now,
            direction=directions.get(symbol, "WAIT"),
            price=prices.get(symbol),
            atr=atrs.get(symbol),
        )
        for symbol in WATCH_SYMBOLS
    ]

    if status == "PRE":
        headline = (
            "Pre-news liquidity pools: a stop-run above the pre-news high or below the "
            "pre-news low is common before the real move. Keep stops away from those levels."
        )
    elif status == "LIVE":
        rejected = [row["symbol"] for row in rows if row["verdict"] == VERDICT_SWEEP]
        holding = [
            row["symbol"]
            for row in rows
            if row["verdict"] in (VERDICT_BREAKOUT, VERDICT_BREAKDOWN)
        ]
        if rejected:
            headline = "Sweep & reject detected: " + ", ".join(rejected) + " — spike was likely a stop-run, not a trend."
        elif holding:
            headline = "Range break holding: " + ", ".join(holding) + " — continuation only while 1m closes stay outside the pre-news range."
        else:
            headline = "No sweep-and-reject detected yet; wait for the 1m close to settle before trusting the spike."
    elif status == "PLANNING":
        headline = "Post-release sweep watch opens 15 minutes before the release."
    else:
        headline = "Post-release watch window closed."

    return {
        "status": status,
        "show": show,
        "event_id": event.get("event_id"),
        "event_time_utc": _iso(event_dt),
        "seconds_to_event": round(seconds_to_event, 1),
        "seconds_from_event": round(-seconds_to_event, 1),
        "headline": headline,
        "symbols": rows,
        "note": NOTE,
    }
