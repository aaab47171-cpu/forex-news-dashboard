"""Pre-news spike radar: T-10m → T-10s momentum analysis.

The cockpit's post-release engine intentionally refuses to signal before an
actual is published. This module is the separate, explicitly pre-release view:
it measures the move that has already happened in the last ten minutes and
gates it against the pre-release fundamental expectation (forecast vs
previous). It never places an order.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from risk_engine import _number, calculate_position_size, paper_contract

RADAR_SYMBOLS = ("GOLD", "EURUSD", "USDJPY", "USDCAD")

# How a USD-bullish expectation maps onto each instrument.
USD_BULLISH_CALL = {"GOLD": "bearish", "EURUSD": "bearish", "USDJPY": "bullish", "USDCAD": "bullish"}

WINDOW_OPEN = timedelta(minutes=10)
WINDOW_CLOSE = timedelta(seconds=10)
PANEL_LEAD = timedelta(minutes=30)

# A credible pre-news spike, deliberately strict so noise does not signal.
MIN_MOVE_PCT = 0.15
MIN_ATR_MOVE = 0.75

INVERTED_TITLES = ("UNEMPLOYMENT", "JOBLESS", "CLAIMS", "JOBLESS CLAIMS")


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(timezone.utc).isoformat() if value else None


def radar_window(event: dict[str, Any] | None, now: datetime) -> dict[str, Any]:
    """Describe where ``now`` sits relative to the event's radar window."""
    now = now.astimezone(timezone.utc)
    event_dt = event.get("_dt_utc") if event else None
    if not isinstance(event_dt, datetime):
        return {
            "status": "NO_EVENT",
            "show": False,
            "active": False,
            "event_time_utc": None,
            "opens_at": None,
            "closes_at": None,
            "seconds_to_event": None,
            "seconds_to_open": None,
            "seconds_to_close": None,
            "label": "No high-impact event selected",
        }

    event_dt = event_dt.astimezone(timezone.utc)
    opens_at = event_dt - WINDOW_OPEN
    closes_at = event_dt - WINDOW_CLOSE
    seconds_to_event = (event_dt - now).total_seconds()
    seconds_to_open = (opens_at - now).total_seconds()
    seconds_to_close = (closes_at - now).total_seconds()
    has_actual = bool(str(event.get("actual", "")).strip())

    if has_actual or seconds_to_close <= 0:
        status = "CLOSED"
    elif seconds_to_open > 0:
        status = "ARMED"
    else:
        status = "LIVE"

    show = status == "LIVE" or (status == "ARMED" and seconds_to_open <= PANEL_LEAD.total_seconds())
    if status == "LIVE":
        label = "LIVE — measure the move, no order is sent"
    elif status == "ARMED":
        label = "Armed — waiting for the T-10m window"
    elif status == "CLOSED":
        label = "Window closed — back to post-release analysis"
    else:
        label = "No high-impact event selected"

    return {
        "status": status,
        "show": show,
        "active": status == "LIVE",
        "event_time_utc": _iso(event_dt),
        "opens_at": _iso(opens_at),
        "closes_at": _iso(closes_at),
        "seconds_to_event": round(seconds_to_event, 1),
        "seconds_to_open": round(seconds_to_open, 1),
        "seconds_to_close": round(seconds_to_close, 1),
        "label": label,
    }


def expected_usd_bias(
    country: str,
    title: str,
    forecast: Any,
    previous: Any,
) -> dict[str, Any]:
    """Pre-release expectation from forecast vs previous, expressed as USD bias."""
    country = str(country or "USD").upper()
    fc = _number(forecast)
    prv = _number(previous)
    if fc is None or prv is None:
        return {
            "bias": "unavailable",
            "currency_bias": "unavailable",
            "source": "forecast_vs_previous",
            "detail": "Forecast and previous are both required for a pre-release expectation.",
            "forecast": forecast,
            "previous": previous,
        }

    diff = fc - prv
    inverted = any(key in str(title).upper() for key in INVERTED_TITLES)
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

    direction_word = "above" if fc > prv else "below" if fc < prv else "equal to"
    detail = (
        f"{country} forecast {forecast} is {direction_word} previous {previous}"
        + (" (inverted metric)" if inverted else "")
        + f" → {country} {currency_bias}, USD {usd_bias}."
    )
    return {
        "bias": usd_bias,
        "currency_bias": currency_bias,
        "source": "forecast_vs_previous",
        "detail": detail,
        "forecast": forecast,
        "previous": previous,
    }


def symbol_expected(usd_bias: str, symbol: str) -> str:
    """Expected trade direction for one instrument under a USD bias."""
    if usd_bias not in {"bullish", "bearish"}:
        return "neutral"
    if usd_bias == "bullish":
        return USD_BULLISH_CALL.get(symbol, "neutral")
    return {"bearish": "bullish", "bullish": "bearish"}.get(USD_BULLISH_CALL.get(symbol, "neutral"), "neutral")


def _fmt(value: float | None, decimals: int) -> float | None:
    return round(value, decimals) if value is not None else None


def _analyze_instrument(
    symbol: str,
    *,
    price: float,
    atr: float | None,
    move_pct: float | None,
    expected: str,
    technical_bias: str,
    daily_chg: float,
    price_vs_vwap: str | None,
    usd_bias: str,
    dxy_1h: str,
    dxy_4h: str,
    balance: float,
) -> dict[str, Any]:
    decimals = 2 if symbol in ("GOLD", "USDJPY") else 4

    result: dict[str, Any] = {
        "symbol": symbol,
        "price": _fmt(price, decimals),
        "move_pct": None,
        "atr": _fmt(atr, decimals if symbol != "EURUSD" else 5),
        "atr_move": None,
        "expected": expected,
        "spike": "none",
        "signal": "WAIT",
        "score": 0,
        "entry": None,
        "sl": None,
        "tp": None,
        "lots": None,
        "risk_amount": None,
        "reasons": [],
        "aligned": False,
    }

    if price <= 0:
        result["reasons"].append("Live quote is unavailable.")
        return result
    if move_pct is None:
        result["reasons"].append("Ten-minute move is unavailable; the 1m feed has not warmed up.")
        return result

    atr_move = abs(price * move_pct / 100.0) / atr if atr and atr > 0 else None
    result["move_pct"] = round(move_pct, 4)
    result["atr_move"] = round(atr_move, 2) if atr_move is not None else None
    spike = "up" if move_pct > 0 else "down" if move_pct < 0 else "none"
    result["spike"] = spike

    if usd_bias not in {"bullish", "bearish"}:
        result["reasons"].append("Pre-release expectation is unavailable or neutral.")
        return result
    if expected == "neutral":
        result["reasons"].append("This instrument has no mapped direction for the event currency.")
        return result

    big_enough = abs(move_pct) >= MIN_MOVE_PCT and (atr_move is None or atr_move >= MIN_ATR_MOVE)
    if not big_enough:
        result["reasons"].append(
            f"Move of {abs(move_pct):.2f}% is below the pre-news spike threshold "
            f"({MIN_MOVE_PCT:.2f}% and {MIN_ATR_MOVE:.2f} ATR)."
        )
        return result

    spike_bias = "bullish" if spike == "up" else "bearish"
    if spike_bias != expected:
        result["reasons"].append(
            f"Spike is {spike_bias} but the forecast-vs-previous expectation is {expected}; wait."
        )
        return result

    score = 50.0
    score += min(30.0, abs(move_pct) / MIN_MOVE_PCT * 15.0)
    if atr_move is not None:
        score += min(10.0, atr_move * 4.0)
    if expected.upper() in (technical_bias or "").upper():
        score += 8.0
        result["reasons"].append("15m technical bias agrees with the spike.")
    if daily_chg and (daily_chg > 0) == (expected == "bullish"):
        score += 4.0
    if price_vs_vwap:
        if (expected == "bullish" and price_vs_vwap == "above") or (expected == "bearish" and price_vs_vwap == "below"):
            score += 4.0
            result["reasons"].append("Price is positioned with the spike relative to VWAP.")
    if usd_bias == "bullish" and dxy_1h == "bullish" and dxy_4h == "bullish":
        score += 4.0
    elif usd_bias == "bearish" and dxy_1h == "bearish" and dxy_4h == "bearish":
        score += 4.0

    result["score"] = int(round(min(95.0, score)))
    result["aligned"] = True
    result["signal"] = "BUY" if expected == "bullish" else "SELL"

    if not atr or atr <= 0:
        result["reasons"].append("ATR is unavailable, so no entry/SL/TP is published.")
        return result

    sign = 1.0 if result["signal"] == "BUY" else -1.0
    entry = price
    sl = price - sign * atr
    tp = price + sign * 1.8 * atr
    result["entry"] = _fmt(entry, decimals)
    result["sl"] = _fmt(sl, decimals)
    result["tp"] = _fmt(tp, decimals)

    try:
        pip_size, pip_value, contract_size = paper_contract(symbol, price)
        notional_per_lot = contract_size * entry if symbol in {"EURUSD", "GOLD"} else contract_size
        sizing = calculate_position_size(
            balance=balance,
            entry=entry,
            stop_loss=sl,
            pip_size=pip_size,
            pip_value_per_lot=pip_value,
            risk_fraction=0.005,
            notional_per_lot=notional_per_lot,
            max_leverage=1.0,
        )
        result["lots"] = sizing["lots"]
        result["risk_amount"] = sizing["modeled_risk"]
    except (ValueError, ZeroDivisionError) as error:
        result["reasons"].append(f"Risk-sized lots unavailable: {error}")

    return result


def compute_spike_radar(
    event: dict[str, Any] | None,
    now: datetime,
    *,
    prices: dict[str, float],
    atrs: dict[str, float],
    window_moves: dict[str, float | None],
    slopes: dict[str, float] | None = None,
    daily_chg: dict[str, float] | None = None,
    technicals: dict[str, dict[str, Any]] | None = None,
    liquidity: dict[str, dict[str, Any]] | None = None,
    dxy_trends: dict[str, dict[str, Any]] | None = None,
    balance: float = 10_000.0,
) -> dict[str, Any]:
    """Build the full pre-news radar payload from cached market state."""
    slopes = slopes or {}
    daily_chg = daily_chg or {}
    technicals = technicals or {}
    liquidity = liquidity or {}
    dxy_trends = dxy_trends or {}

    window = radar_window(event, now)
    event = event or {}
    country = str(event.get("country", "USD")).upper()
    title = str(event.get("title", ""))
    expectation = expected_usd_bias(country, title, event.get("forecast"), event.get("previous"))

    dxy_1h = str((dxy_trends.get("1h") or {}).get("trend", "unavailable"))
    dxy_4h = str((dxy_trends.get("4h") or {}).get("trend", "unavailable"))

    instruments = [
        _analyze_instrument(
            symbol,
            price=float(prices.get(symbol, 0.0) or 0.0),
            atr=float(atrs.get(symbol, 0.0) or 0.0) or None,
            move_pct=window_moves.get(symbol),
            expected=symbol_expected(expectation["bias"], symbol),
            technical_bias=str((technicals.get(symbol) or {}).get("tech_bias", "NEUTRAL")),
            daily_chg=float(daily_chg.get(symbol, 0.0) or 0.0),
            price_vs_vwap=(liquidity.get(symbol) or {}).get("price_vs_vwap"),
            usd_bias=expectation["bias"],
            dxy_1h=dxy_1h,
            dxy_4h=dxy_4h,
            balance=balance,
        )
        for symbol in RADAR_SYMBOLS
    ]

    ranked = [row for row in instruments if row["move_pct"] is not None]
    biggest = max(ranked, key=lambda row: abs(row["move_pct"]))["symbol"] if ranked else None
    actionable = [
        row for row in instruments if row["signal"] in {"BUY", "SELL"} and row["symbol"] == biggest
    ]

    return {
        "window": window,
        "status": window["status"],
        "show": window["show"],
        "active": window["active"],
        "label": window["label"],
        "event": {
            "title": title,
            "country": country,
            "impact": event.get("impact"),
            "forecast": event.get("forecast"),
            "previous": event.get("previous"),
        },
        "expectation": expectation,
        "instruments": instruments,
        "biggest_move": biggest,
        "primary": actionable[0] if actionable else None,
        "note": (
            "Pre-release measurement only. No order is sent. "
            "Yahoo 1-minute bars are delayed and FX volume is not used."
        ),
    }
