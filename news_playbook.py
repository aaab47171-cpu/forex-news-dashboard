"""Forward-looking news playbook: direction, confidence, levels and timing.

Unlike ``spike_radar`` (which measures a move that already happened), this
module publishes a planning view *before* the window so the desk can prepare
entries, stops and exits. The percentages are transparent heuristics, not
calibrated probabilities, and nothing here places an order.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from risk_engine import _number, calculate_position_size, paper_contract

PLAYBOOK_SYMBOLS = ("GOLD", "EURUSD", "USDJPY", "USDCAD")

RISK_MODES: dict[str, dict[str, float]] = {
    "conservative": {"sl_atr": 1.5, "tp_atr": 2.5, "risk_fraction": 0.005},
    "balanced": {"sl_atr": 1.0, "tp_atr": 1.8, "risk_fraction": 0.005},
    "aggressive": {"sl_atr": 0.8, "tp_atr": 2.5, "risk_fraction": 0.01},
}

DEFAULT_SETTINGS = {
    "risk_mode": "balanced",
    "max_lead_minutes": 15,
    "min_confidence": 70,
    "binary_expiry_seconds": 60,
    "binary_lead_seconds": 10,
    "safe_mode": True,
}

KEY_RELEASES = ("CPI", "PPI", "NON-FARM", "NONFARM", "PAYROLL", "FOMC", "RATE DECISION")
INVERTED_TITLES = ("UNEMPLOYMENT", "JOBLESS", "CLAIMS")

# g_atrs holds a 1-minute ATR. A news move is a 15-minute event, so scale the
# 1m volatility by sqrt(15) instead of publishing a stop that a normal spike
# would already have taken out.
NEWS_ATR_FACTOR = 15 ** 0.5

# A quiet 1m ATR still produces an unusably tight news stop. These floors are
# typical first-minute ranges; they are heuristics, not measured statistics.
NEWS_ATR_FLOOR = {"GOLD": 5.0, "EURUSD": 0.0012, "USDJPY": 0.15, "USDCAD": 0.0015}


def news_atr(symbol: str, atr: float) -> float:
    """Scaled 1m ATR with a per-instrument floor for release volatility."""
    return max(atr * NEWS_ATR_FACTOR, NEWS_ATR_FLOOR.get(symbol, 0.0))

# Instrument direction when USD is bullish.
USD_BULLISH_CALL = {"GOLD": "bearish", "EURUSD": "bearish", "USDJPY": "bullish", "USDCAD": "bullish"}


def parse_settings(args: Any = None) -> dict[str, Any]:
    """Read playbook settings from request args, clamped to safe ranges."""
    settings = dict(DEFAULT_SETTINGS)
    if args is None:
        return settings

    mode = str(args.get("risk_mode", settings["risk_mode"])).lower()
    if mode in RISK_MODES:
        settings["risk_mode"] = mode

    try:
        lead = int(args.get("lead", settings["max_lead_minutes"]))
    except (TypeError, ValueError):
        lead = settings["max_lead_minutes"]
    settings["max_lead_minutes"] = min(15, max(5, lead))

    try:
        minimum = int(args.get("min_confidence", settings["min_confidence"]))
    except (TypeError, ValueError):
        minimum = settings["min_confidence"]
    settings["min_confidence"] = min(90, max(30, minimum))

    try:
        expiry = int(args.get("expiry", settings["binary_expiry_seconds"]))
    except (TypeError, ValueError):
        expiry = settings["binary_expiry_seconds"]
    settings["binary_expiry_seconds"] = min(300, max(60, expiry))

    if "safe" in args:
        raw_safe = str(args.get("safe", "1")).strip().lower()
        settings["safe_mode"] = raw_safe not in {"0", "false", "off", "no"}

    return settings


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(timezone.utc).isoformat() if value else None


def usd_expectation(event: dict[str, Any]) -> dict[str, Any]:
    """Expectation expressed as a USD bias.

    Before a release only forecast-vs-previous is known: that is a weak,
    speculative guess because markets react to *actual minus forecast*. Once an
    actual number is present, the bias is computed from actual-vs-forecast.
    """
    country = str(event.get("country", "USD")).upper()
    title = str(event.get("title", ""))
    fc = _number(event.get("forecast"))
    prv = _number(event.get("previous"))
    act = _number(event.get("actual"))
    inverted = any(key in title.upper() for key in INVERTED_TITLES)

    actual_available = act is not None and fc is not None
    if actual_available:
        basis = "actual_vs_forecast"
        diff = act - fc
        relative = abs(act - fc) / max(abs(fc), 0.1) * 100.0
        reference = f"Actual {event.get('actual')} vs forecast {event.get('forecast')}"
    elif fc is not None and prv is not None:
        basis = "forecast_vs_previous"
        diff = fc - prv
        relative = abs(fc - prv) / max(abs(prv), 0.1) * 100.0
        reference = f"Forecast {event.get('forecast')} vs previous {event.get('previous')}"
    else:
        return {
            "bias": "unavailable",
            "currency": country,
            "currency_bias": "neutral",
            "strength": 0.0,
            "basis": "unavailable",
            "actual_available": act is not None,
            "speculative": False,
            "detail": "Forecast and previous (or actual and forecast) are required to plan a direction.",
        }

    if inverted:
        diff = -diff
    if diff > 0:
        currency_bias = "bullish"
    elif diff < 0:
        currency_bias = "bearish"
    else:
        currency_bias = "neutral"

    if currency_bias == "neutral":
        usd_bias = "neutral"
    elif country == "USD":
        usd_bias = currency_bias
    else:
        usd_bias = "bearish" if currency_bias == "bullish" else "bullish"

    if country == "USD":
        detail = f"USD {reference} → USD {usd_bias}."
    else:
        detail = (
            f"{country} {reference} → {country} {currency_bias}, USD {usd_bias}."
        )
    if basis == "forecast_vs_previous":
        detail += (
            " Forecast-only (actual not released yet): speculative bias, "
            "because price reacts to actual vs forecast."
        )
    return {
        "bias": usd_bias,
        "currency": country,
        "currency_bias": currency_bias,
        "strength": round(min(100.0, relative), 1),
        "basis": basis,
        "actual_available": actual_available,
        "speculative": basis == "forecast_vs_previous",
        "forecast": event.get("forecast"),
        "previous": event.get("previous"),
        "actual": event.get("actual", ""),
        "detail": detail,
    }


def instrument_direction(usd_bias: str, symbol: str) -> str:
    if usd_bias not in {"bullish", "bearish"}:
        return "WAIT"
    if usd_bias == "bullish":
        return "BUY" if USD_BULLISH_CALL.get(symbol) == "bullish" else "SELL"
    return "BUY" if USD_BULLISH_CALL.get(symbol) == "bearish" else "SELL"


def confidence_score(
    *,
    expectation: dict[str, Any],
    symbol: str,
    direction: str,
    technical_bias: str,
    daily_chg: float,
    dxy_aligned: bool,
    vix: float | None,
) -> int:
    """Transparent heuristic confidence (5-90), not a calibrated probability."""
    if direction == "WAIT":
        return 0
    score = 50.0
    score += min(20.0, expectation.get("strength", 0.0) * 0.45)
    if direction.upper() in (technical_bias or "").upper():
        score += 10.0
    if dxy_aligned:
        score += 8.0
    if daily_chg and (daily_chg > 0) == (direction == "BUY"):
        score += 6.0
    if vix is not None and 15.0 <= vix <= 25.0:
        score += 5.0
    elif vix is not None and vix > 30.0:
        score -= 6.0
    if not expectation.get("actual_available") and expectation.get("speculative"):
        # Forecast-only direction is a pre-release guess, not a confirmed edge.
        score = min(score - 10.0, 55.0)
    return int(round(max(5.0, min(85.0, score))))


def spike_chance(
    *,
    event: dict[str, Any],
    expectation: dict[str, Any],
    move_pct: float | None,
    atr_move: float | None,
    dxy_aligned: bool,
    vix: float | None,
) -> int:
    """Heuristic odds that this release produces a tradable spike (5-85)."""
    score = 35.0
    title = str(event.get("title", "")).upper()
    if any(key in title for key in KEY_RELEASES):
        score += 15.0
    strength = expectation.get("strength", 0.0)
    if strength >= 15.0:
        score += 15.0
    elif strength >= 8.0:
        score += 8.0
    if vix is not None:
        if vix >= 22.0:
            score += 10.0
        elif vix >= 15.0:
            score += 5.0
        else:
            score -= 5.0
    if atr_move is not None and atr_move >= 0.5:
        score += 10.0
    elif atr_move is not None and atr_move >= 0.25:
        score += 5.0
    if dxy_aligned:
        score += 5.0
    return int(round(max(5.0, min(85.0, score))))


def _label(value: int) -> str:
    if value >= 75:
        return "HIGH"
    if value >= 60:
        return "MODERATE"
    if value >= 45:
        return "LOW"
    return "VERY LOW"


def sweep_risk(
    *,
    symbol: str,
    price: float,
    direction: str,
    technicals: dict[str, Any],
    atr: float | None,
) -> dict[str, Any]:
    """Estimate whether the nearest 15m level will be swept before TP."""
    pip_size, _, _ = paper_contract(symbol, price)
    if direction not in {"BUY", "SELL"} or price <= 0 or not atr or atr <= 0:
        return {"level": "UNKNOWN", "distance_pips": None, "detail": "Direction or ATR is unavailable."}

    atr_news = news_atr(symbol, atr)
    level = technicals.get("resistance") if direction == "BUY" else technicals.get("support")
    try:
        level = float(level)
    except (TypeError, ValueError):
        return {"level": "UNKNOWN", "distance_pips": None, "detail": "15m support/resistance is unavailable."}
    distance = (level - price) if direction == "BUY" else (price - level)
    if distance <= 0:
        return {
            "level": "HIGH",
            "distance_pips": 0.0,
            "detail": "Price is already past the 15m level; the first move may be a stop run.",
        }

    distance_pips = round(distance / pip_size, 1) if pip_size else None
    if distance <= 0.5 * atr_news:
        level_risk = "HIGH"
        detail = "Nearest 15m level is inside 0.5 news-ATR; expect a sweep before continuation."
    elif distance <= 1.0 * atr_news:
        level_risk = "MEDIUM"
        detail = "Nearest 15m level is inside 1 news-ATR; take partials before it."
    else:
        level_risk = "LOW"
        detail = "Nearest 15m level is more than 1 news-ATR away."
    return {"level": level_risk, "distance_pips": distance_pips, "detail": detail}


def manipulation_risk(
    *,
    sweep: dict[str, Any],
    direction: str,
    technicals: dict[str, Any],
) -> dict[str, Any]:
    """Pre-release manipulation-risk score (heuristic) and confidence penalty.

    A stop-run is more likely when price sits close to an obvious 15m level
    and the oscillator is already stretched in the trade direction.
    """
    if direction not in {"BUY", "SELL"}:
        return {"score": 0, "label": "LOW", "penalty": 0, "flags": []}
    score = 20
    flags: list[str] = []
    level = str(sweep.get("level", "UNKNOWN"))
    if level == "HIGH":
        score += 45
        flags.append("Price is inside the sweep zone; expect a stop-run before continuation.")
    elif level == "MEDIUM":
        score += 25
        flags.append("Nearest 15m level is close; a sweep is possible before TP.")
    elif level == "UNKNOWN":
        score += 10
    try:
        rsi = float(technicals.get("rsi_14"))
    except (TypeError, ValueError):
        rsi = None
    if rsi is not None and ((direction == "BUY" and rsi >= 70.0) or (direction == "SELL" and rsi <= 30.0)):
        score += 15
        flags.append(f"RSI {rsi:.1f} is stretched in the trade direction; chasing a spike is risky.")
    score = int(min(95, score))
    if score >= 65:
        label, penalty = "HIGH", 10
    elif score >= 45:
        label, penalty = "MEDIUM", 5
    else:
        label, penalty = "LOW", 0
    return {"score": score, "label": label, "penalty": penalty, "flags": flags}


def _levels(
    *,
    symbol: str,
    price: float,
    direction: str,
    atr: float,
    risk_mode: str,
    balance: float,
) -> dict[str, Any]:
    mode = RISK_MODES.get(risk_mode, RISK_MODES["balanced"])
    pip_size, pip_value, contract_size = paper_contract(symbol, price)
    atr_news = news_atr(symbol, atr)
    sign = 1.0 if direction == "BUY" else -1.0
    sl = price - sign * mode["sl_atr"] * atr_news
    tp = price + sign * mode["tp_atr"] * atr_news
    decimals = 2 if symbol in ("GOLD", "USDJPY") else 4
    unit = "cents" if symbol == "GOLD" else "pips"
    sl_units = round(abs(price - sl) / pip_size, 1) if pip_size else None
    tp_units = round(abs(tp - price) / pip_size, 1) if pip_size else None

    lots = None
    risk_amount = None
    modeled_fraction = mode["risk_fraction"]
    try:
        notional_per_lot = contract_size * price if symbol in {"EURUSD", "GOLD"} else contract_size
        sizing = calculate_position_size(
            balance=balance,
            entry=price,
            stop_loss=sl,
            pip_size=pip_size,
            pip_value_per_lot=pip_value,
            risk_fraction=mode["risk_fraction"],
            notional_per_lot=notional_per_lot,
            max_leverage=1.0,
        )
        lots = sizing["lots"]
        risk_amount = sizing["modeled_risk"]
        modeled_fraction = sizing["risk_fraction"]
    except (ValueError, ZeroDivisionError):
        pass

    return {
        "sl": {"price": round(sl, decimals), "units": sl_units},
        "tp": {"price": round(tp, decimals), "units": tp_units},
        "unit": unit,
        "rr": round(mode["tp_atr"] / mode["sl_atr"], 2),
        "risk_fraction": modeled_fraction,
        "target_risk_fraction": mode["risk_fraction"],
        "atr_news": round(atr_news, 4),
        "lots": lots,
        "risk_amount": risk_amount,
    }


def _entry_windows(
    event_dt: datetime,
    settings: dict[str, Any],
    confidence: int,
    *,
    speculative: bool = False,
    now: datetime | None = None,
    released: bool = False,
) -> list[dict[str, Any]]:
    safe_block = bool(settings.get("safe_mode", True)) and speculative
    now = now.astimezone(timezone.utc) if now else None
    windows = []
    for lead in (15, 10, 5):
        if lead > settings["max_lead_minutes"]:
            continue
        required = settings["min_confidence"] + (10 if lead >= 10 else 0)
        window_dt = event_dt - timedelta(minutes=lead)
        window_passed = now is not None and now >= window_dt
        allowed = confidence >= required and not safe_block and not released and not window_passed
        blocked_reason = ""
        if released:
            blocked_reason = "event already released — pre-position window passed"
        elif window_passed:
            blocked_reason = "window time already passed"
        elif safe_block:
            blocked_reason = "safe mode: forecast-only — wait for actual release"
        elif confidence < required:
            blocked_reason = f"needs confidence ≥{required}%"
        windows.append(
            {
                "lead_minutes": lead,
                "at": _iso(window_dt),
                "action": "PRE-POSITION" if lead > 5 else "FINAL ENTRY",
                "allowed": allowed,
                "required_confidence": required,
                "blocked_reason": blocked_reason,
            }
        )
    return windows


def _binary_plan(
    event_dt: datetime,
    settings: dict[str, Any],
    direction: str,
    confidence: int,
    sweep_level: str = "UNKNOWN",
    *,
    speculative: bool = False,
    now: datetime | None = None,
    released: bool = False,
) -> dict[str, Any]:
    entry_at = event_dt - timedelta(seconds=settings["binary_lead_seconds"])
    expiry_at = event_dt + timedelta(seconds=settings["binary_expiry_seconds"])
    required = settings["min_confidence"] + 10
    now = now.astimezone(timezone.utc) if now else None
    entry_passed = released or (now is not None and now >= entry_at)
    blocked_reason = ""
    if direction not in {"BUY", "SELL"}:
        blocked_reason = "no clear direction"
    elif entry_passed:
        blocked_reason = (
            "event already released — entry window passed"
            if released
            else f"entry window passed (T-{settings['binary_lead_seconds']}s entry time already passed)"
        )
    elif sweep_level == "HIGH":
        blocked_reason = "sweep risk HIGH — first move may be a stop-run"
    elif settings.get("safe_mode", True) and speculative:
        blocked_reason = "safe mode: forecast-only — actual not released; 1m binary is a guess"
    elif confidence < required:
        blocked_reason = f"needs confidence ≥{required}%"
    allowed = not blocked_reason
    return {
        "entry_at": _iso(entry_at),
        "expiry_at": _iso(expiry_at),
        "expiry_seconds": settings["binary_expiry_seconds"],
        "lead_seconds": settings["binary_lead_seconds"],
        "direction": direction,
        "allowed": allowed,
        "required_confidence": required,
        "blocked_reason": blocked_reason,
        "note": (
            "Binary settles at expiry with no SL/TP. Skip if the platform blocks "
            "pre-news entries or cuts payout."
        ),
    }


def _timeline(event_dt: datetime, settings: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {"offset_seconds": -15 * 60, "at": _iso(event_dt - timedelta(minutes=15)), "label": "T-15m", "action": "Optional pre-position only if gate allows; otherwise prepare only."},
        {"offset_seconds": -10 * 60, "at": _iso(event_dt - timedelta(minutes=10)), "label": "T-10m", "action": "Forex Pre-News Entry Window opens (T-10m to T-5m)."},
        {"offset_seconds": -5 * 60, "at": _iso(event_dt - timedelta(minutes=5)), "label": "T-5m", "action": "Forex Pre-News Entry Window closes; max hold 30s-60s."},
        {"offset_seconds": -settings["binary_lead_seconds"], "at": _iso(event_dt - timedelta(seconds=settings["binary_lead_seconds"])), "label": f"T-{settings['binary_lead_seconds']}s", "action": "Binary Entry (29:50s) — expiry at :31:00 (T+60s)."},
        {"offset_seconds": 0, "at": _iso(event_dt), "label": "T+0", "action": "Release. Do not add during the first 30 seconds."},
        {"offset_seconds": 30, "at": _iso(event_dt + timedelta(seconds=30)), "label": "T+30s", "action": "Forex 30s scalp exit check."},
        {"offset_seconds": 60, "at": _iso(event_dt + timedelta(seconds=60)), "label": "T+60s", "action": "Forex 1m max hold exit & Binary Expiry (:31:00)."},
    ]


def playbook_status(event: dict[str, Any] | None, now: datetime) -> dict[str, Any]:
    now = now.astimezone(timezone.utc)
    event_dt = event.get("_dt_utc") if event else None
    if not isinstance(event_dt, datetime):
        return {"status": "NO_EVENT", "show": False, "event_time_utc": None, "seconds_to_event": None}
    event_dt = event_dt.astimezone(timezone.utc)
    seconds = (event_dt - now).total_seconds()
    has_actual = bool(str(event.get("actual", "")).strip())
    if has_actual and seconds >= -900:
        status = "POST-RELEASE"
    elif seconds <= -10:
        if seconds >= -900:
            status = "AWAITING ACTUAL"
        else:
            status = "CLOSED"
    elif seconds <= 600:
        status = "LIVE"
    elif seconds <= 1800:
        status = "ARMED"
    else:
        status = "PLANNING"
    return {
        "status": status,
        "show": status != "CLOSED",
        "event_time_utc": _iso(event_dt),
        "seconds_to_event": round(seconds, 1),
    }


def surprise_vs_consensus(event: dict[str, Any]) -> dict[str, Any]:
    """Compute normalized surprise vs. consensus score for an economic event."""
    actual = _number(event.get("actual"))
    forecast = _number(event.get("forecast"))
    previous = _number(event.get("previous"))
    if actual is not None and forecast is not None:
        diff = actual - forecast
        denom = abs(forecast) if abs(forecast) > 1e-9 else 1.0
        pct = round((diff / denom) * 100.0, 2)
        tier = "EXTREME" if abs(pct) >= 25.0 else "STRONG" if abs(pct) >= 10.0 else "MODERATE" if abs(pct) >= 2.0 else "INLINE"
        return {"has_actual": True, "diff": round(diff, 4), "surprise_pct": pct, "tier": tier}
    if forecast is not None and previous is not None:
        diff = forecast - previous
        denom = abs(previous) if abs(previous) > 1e-9 else 1.0
        pct = round((diff / denom) * 100.0, 2)
        return {"has_actual": False, "diff": round(diff, 4), "surprise_pct": pct, "tier": "FORECAST_ONLY"}
    return {"has_actual": False, "diff": 0.0, "surprise_pct": 0.0, "tier": "INLINE"}


def regime_filter(
    dxy_trends: dict[str, dict[str, Any]] | None,
    vix: float | None,
    usd_bias: str,
) -> dict[str, Any]:
    """Block or flag trades during extreme volatility or counter-trend DXY regimes."""
    if vix is None or dxy_trends is None:
        return {
            "regime": "DATA_UNAVAILABLE",
            "block_trade": False,
            "reason": "VIX or DXY data unavailable.",
            "flags": ["DATA_UNAVAILABLE"],
        }

    dxy_trends = dxy_trends or {}
    dxy_1h = str((dxy_trends.get("1h") or {}).get("trend", "unavailable"))
    dxy_4h = str((dxy_trends.get("4h") or {}).get("trend", "unavailable"))
    if vix is not None and vix > 30.0:
        return {"regime": "HIGH_VOL", "block_trade": True, "reason": f"VIX {vix:.1f} > 30 (extreme volatility)"}
    if usd_bias in ("bullish", "bearish"):
        opposite = "bearish" if usd_bias == "bullish" else "bullish"
        if dxy_1h == opposite and dxy_4h == opposite:
            return {"regime": "COUNTER_TREND", "block_trade": True, "reason": f"DXY 1H/4H both {opposite} against USD {usd_bias}"}
    return {"regime": "NORMAL", "block_trade": False, "reason": "Regime normal"}


def cross_asset_confirmation(
    usd_bias: str,
    us10y_change: float | None = None,
    gold_change: float | None = None,
) -> dict[str, Any]:
    """Validate USD signal against US10Y yields and Gold inverse correlation."""
    if us10y_change is None or gold_change is None:
        return {"conflicts": 0, "flag": "DATA_UNAVAILABLE"}

    confirmations = 0
    conflicts = 0
    if usd_bias == "bullish":
        if us10y_change is not None:
            confirmations += 1 if us10y_change > 0 else 0
            conflicts += 1 if us10y_change < 0 else 0
        if gold_change is not None:
            confirmations += 1 if gold_change < 0 else 0
            conflicts += 1 if gold_change > 0 else 0
    elif usd_bias == "bearish":
        if us10y_change is not None:
            confirmations += 1 if us10y_change < 0 else 0
            conflicts += 1 if us10y_change > 0 else 0
        if gold_change is not None:
            confirmations += 1 if gold_change > 0 else 0
            conflicts += 1 if gold_change < 0 else 0
    aligned = confirmations > 0 and conflicts == 0
    return {"aligned": aligned, "confirmations": confirmations, "conflicts": conflicts}


def compute_news_playbook(
    event: dict[str, Any] | None,
    now: datetime,
    *,
    prices: dict[str, float],
    atrs: dict[str, float],
    window_moves: dict[str, float | None],
    technicals: dict[str, dict[str, Any]] | None = None,
    daily_chg: dict[str, float] | None = None,
    dxy_trends: dict[str, dict[str, Any]] | None = None,
    vix: float | None = None,
    balance: float = 10_000.0,
    settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    settings = {**DEFAULT_SETTINGS, **(settings or {})}
    safe_mode = bool(settings.get("safe_mode", True))
    technicals = technicals or {}
    daily_chg = daily_chg or {}
    dxy_trends = dxy_trends or {}
    event = event or {}

    status = playbook_status(event, now)
    expectation = usd_expectation(event)
    surprise = surprise_vs_consensus(event)
    regime = regime_filter(dxy_trends, vix, expectation["bias"])
    cross_asset = cross_asset_confirmation(
        expectation["bias"],
        us10y_change=daily_chg.get("US10Y"),
        gold_change=daily_chg.get("GOLD"),
    )
    speculative = bool(expectation.get("speculative"))

    dxy_1h = str((dxy_trends.get("1h") or {}).get("trend", "unavailable"))
    dxy_4h = str((dxy_trends.get("4h") or {}).get("trend", "unavailable"))
    dxy_aligned = (
        expectation["bias"] == "bullish" and dxy_1h == "bullish" and dxy_4h == "bullish"
    ) or (
        expectation["bias"] == "bearish" and dxy_1h == "bearish" and dxy_4h == "bearish"
    )

    event_dt = event.get("_dt_utc") if isinstance(event.get("_dt_utc"), datetime) else None
    now_utc = now.astimezone(timezone.utc)
    released = event_dt is not None and now_utc >= event_dt
    symbols = []
    confidences = []
    chances = []

    for symbol in PLAYBOOK_SYMBOLS:
        price = float(prices.get(symbol, 0.0) or 0.0)
        atr = float(atrs.get(symbol, 0.0) or 0.0) or None
        direction = instrument_direction(expectation["bias"], symbol)
        tech = technicals.get(symbol) or {}
        technical_bias = str(tech.get("tech_bias", "NEUTRAL"))
        move_pct = window_moves.get(symbol)
        atr_move = abs(price * move_pct / 100.0) / atr if (price and move_pct is not None and atr) else None

        confidence = confidence_score(
            expectation=expectation,
            symbol=symbol,
            direction=direction,
            technical_bias=technical_bias,
            daily_chg=float(daily_chg.get(symbol, 0.0) or 0.0),
            dxy_aligned=dxy_aligned,
            vix=vix,
        )
        chance = spike_chance(
            event=event,
            expectation=expectation,
            move_pct=move_pct,
            atr_move=atr_move,
            dxy_aligned=dxy_aligned,
            vix=vix,
        )
        chances.append(chance)

        reasons = []
        if expectation["bias"] == "unavailable":
            reasons.append("No forecast/previous expectation; planning view is directionless.")
        elif expectation["bias"] == "neutral":
            reasons.append("Forecast equals previous; no directional edge.")
        else:
            reasons.append(expectation["detail"])
        if speculative:
            reasons.append(
                "Forecast-only (actual not released): confidence capped at 55% and new entries are blocked in safe mode."
            )
        if direction != "WAIT" and technical_bias.upper().find(direction) >= 0:
            reasons.append("15m technical bias agrees.")
        if dxy_aligned:
            reasons.append("DXY 1H and 4H are aligned with the expectation.")

        sweep = sweep_risk(
            symbol=symbol,
            price=price,
            direction=direction,
            technicals=tech,
            atr=atr,
        )
        if sweep["level"] == "HIGH":
            reasons.append(sweep["detail"])

        manip = manipulation_risk(sweep=sweep, direction=direction, technicals=tech)
        if manip["penalty"]:
            confidence = max(5, confidence - manip["penalty"])
        reasons.extend(manip["flags"])
        confidences.append(confidence)

        action = "WAIT"
        if direction in {"BUY", "SELL"}:
            if safe_mode and speculative:
                action = "NO_TRADE"
            elif released:
                action = "WAIT_CONFIRMATION"
            elif confidence < settings["min_confidence"]:
                action = "WAIT"
            elif sweep["level"] == "HIGH" or manip["label"] == "HIGH":
                action = "NO_TRADE"
            else:
                action = "CONDITIONAL"

        row: dict[str, Any] = {
            "symbol": symbol,
            "price": round(price, 2 if symbol in ("GOLD", "USDJPY") else 4) if price else None,
            "direction": direction,
            "action": action,
            "speculative": speculative,
            "data_basis": expectation.get("basis"),
            "confidence": confidence,
            "confidence_label": _label(confidence),
            "spike_chance": chance,
            "spike_label": _label(chance),
            "atr_move": round(atr_move, 2) if atr_move is not None else None,
            "sweep_risk": sweep,
            "manipulation_risk": manip,
            "sl": None,
            "tp": None,
            "unit": "pips",
            "rr": None,
            "lots": None,
            "risk_amount": None,
            "entry_windows": [],
            "binary": {},
            "reasons": reasons,
        }

        if direction in {"BUY", "SELL"} and price > 0 and atr:
            row.update(
                _levels(
                    symbol=symbol,
                    price=price,
                    direction=direction,
                    atr=atr,
                    risk_mode=settings["risk_mode"],
                    balance=balance,
                )
            )
            if sweep["level"] == "HIGH":
                reasons.append("Stop may sit inside a likely sweep; use conservative mode or half size.")
        elif direction in {"BUY", "SELL"}:
            reasons.append("ATR is unavailable; price levels are withheld.")

        if event_dt is not None:
            row["entry_windows"] = _entry_windows(
                event_dt,
                settings,
                confidence,
                speculative=speculative,
                now=now_utc,
                released=released,
            )
            row["binary"] = _binary_plan(
                event_dt,
                settings,
                direction,
                confidence,
                sweep.get("level", "UNKNOWN"),
                speculative=speculative,
                now=now_utc,
                released=released,
            )

        symbols.append(row)

    primary = max(symbols, key=lambda row: row["confidence"]) if symbols else None
    overall_confidence = int(round(sum(confidences) / len(confidences))) if confidences else 0
    overall_chance = int(round(sum(chances) / len(chances))) if chances else 0
    actionable = (
        primary is not None
        and primary["direction"] in {"BUY", "SELL"}
        and primary["confidence"] >= settings["min_confidence"]
        and primary.get("action") == "CONDITIONAL"
        and not (safe_mode and speculative)
    )

    if expectation.get("bias") == "unavailable":
        trade_gate = {
            "allow_trade": False,
            "label": "NO TRADE",
            "reason": "No forecast/actual data to estimate a direction.",
        }
    elif safe_mode and speculative:
        trade_gate = {
            "allow_trade": False,
            "label": "NO TRADE — FORECAST ONLY",
            "reason": (
                "Actual number is not released yet. Forecast-only direction is speculative; "
                "wait for actual vs forecast and a 1m close outside the pre-news range. "
                "Binary and pre-release entries are disabled in safe mode."
            ),
        }
    elif released and expectation.get("actual_available"):
        trade_gate = {
            "allow_trade": False,
            "label": "POST-RELEASE — CONFIRM ONLY",
            "reason": (
                "Actual vs forecast direction is known. Wait for the first 1m close outside the "
                "pre-news range with no sweep/fakeout before considering an entry. "
                "The T-30s binary entry time has already passed."
            ),
        }
    elif released:
        trade_gate = {
            "allow_trade": False,
            "label": "POST-RELEASE — AWAITING ACTUAL",
            "reason": (
                "The release time has passed but the actual number is not synced yet. "
                "Do not trade a forecast-only guess; wait for actual vs forecast and confirmation."
            ),
        }
    elif primary is None:
        trade_gate = {
            "allow_trade": False,
            "label": "WAIT — NO QUALIFYING SETUP",
            "reason": "Confidence, sweep-risk or direction rules are not met.",
        }
    elif primary.get("action") == "NO_TRADE":
        trade_gate = {
            "allow_trade": False,
            "label": "NO TRADE — HIGH RISK",
            "reason": "Sweep/manipulation risk is HIGH on the primary instrument.",
        }
    else:
        trade_gate = {
            "allow_trade": True,
            "label": "CONDITIONAL PLAN",
            "reason": "Actual-based plan; enter only if spread is normal and price confirms (no sweep/fakeout).",
        }

    was_actionable = bool(trade_gate.get("allow_trade"))
    if safe_mode and was_actionable and regime.get("block_trade"):
        trade_gate["allow_trade"] = False
        trade_gate["label"] = "NO TRADE / AVOID"
        trade_gate["block_reason"] = regime.get("reason", "Regime filter blocked trade.")
        actionable = False
    elif safe_mode and was_actionable and cross_asset.get("conflicts", 0) > 0:
        trade_gate["allow_trade"] = False
        trade_gate["label"] = "NO TRADE / AVOID"
        trade_gate["block_reason"] = "Cross-asset conflict (US10Y/Gold diverges from USD signal)."
        actionable = False

    return {
        **status,
        "event_id": event.get("event_id"),
        "settings": settings,
        "event": {
            "title": event.get("title"),
            "country": str(event.get("country", "USD")).upper(),
            "forecast": event.get("forecast"),
            "previous": event.get("previous"),
            "impact": event.get("impact"),
        },
        "expectation": expectation,
        "surprise": surprise,
        "regime": regime,
        "cross_asset": cross_asset,
        "direction_summary": (
            f"USD {expectation['bias'].upper()}" if expectation["bias"] in {"bullish", "bearish"} else "NO CLEAR DIRECTION"
        ),
        "confidence": overall_confidence,
        "confidence_label": _label(overall_confidence),
        "spike_chance": overall_chance,
        "spike_label": _label(overall_chance),
        "trade_gate": trade_gate,
        "primary": None if not actionable else {
            "symbol": primary["symbol"],
            "direction": primary["direction"],
            "confidence": primary["confidence"],
        },
        "symbols": symbols,
        "timeline": _timeline(event_dt, settings) if event_dt else [],
        "checklist": [
            "Quote age under 60s and spread normal before entry.",
            "One position only; never average into the spike.",
            "Forecast-only direction is speculative — wait for actual vs forecast before trusting it.",
            "Skip the trade if the first 1m candle closes back inside the pre-news range (sweep/fakeout).",
            "Binary: skip when blocked; never guess a 1m expiry without actual data.",
            "After T+15s manage the open trade only; do not open a second one.",
        ],
        "note": (
            "Confidence and spike chance are transparent heuristics, not calibrated probabilities. "
            "Safe mode treats forecast-vs-previous as speculative and blocks forecast-only entries. "
            "Before release only a forecast is known; markets react to actual vs forecast. "
            "After release, wait for the first 1m close outside the pre-news range (no sweep) before entry. "
            "Planning view only; no order is sent."
        ),
    }
