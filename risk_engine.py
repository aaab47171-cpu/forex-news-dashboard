"""Deterministic pre-trade and account risk controls for paper trading."""

from __future__ import annotations

import math
from datetime import datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo


NEW_YORK = ZoneInfo("America/New_York")
LONDON = ZoneInfo("Europe/London")
USD_PAIRS = {"EURUSD", "GBPUSD", "AUDUSD", "NZDUSD", "USDCAD", "USDCHF", "USDJPY"}
INVERTED_NEWS = ("UNEMPLOYMENT", "JOBLESS", "CLAIMS")
NEWS_KEYWORDS = ("CPI", "PPI", "NON-FARM", "NONFARM", "PAYROLL", "FOMC")


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("Timestamps must include a timezone.")
    return value.astimezone(timezone.utc)


def paper_contract(symbol: str, price: float) -> tuple[float, float, float]:
    """Return (pip_size, pip_value_per_lot, contract_size) for a paper instrument."""
    if symbol == "EURUSD":
        return 0.0001, 10.0, 100_000.0
    if symbol == "USDJPY":
        return 0.01, (1000.0 / price if price > 0 else 0.0), 100_000.0
    if symbol == "USDCAD":
        return 0.0001, (10.0 / price if price > 0 else 0.0), 100_000.0
    if symbol == "GOLD":
        return 0.01, 1.0, 100.0
    return 0.0, 0.0, 0.0


def calculate_position_size(
    balance: float,
    entry: float,
    stop_loss: float,
    pip_size: float,
    pip_value_per_lot: float,
    risk_fraction: float = 0.01,
    lot_step: float = 0.01,
    notional_per_lot: float | None = None,
    max_leverage: float = 1.0,
) -> dict[str, float]:
    """Size a position so the modeled stop loss risks at most the configured balance fraction."""
    values = (balance, entry, stop_loss, pip_size, pip_value_per_lot, risk_fraction, lot_step, max_leverage)
    if not all(math.isfinite(value) for value in values):
        raise ValueError("Risk inputs must be finite numbers.")
    if balance <= 0 or entry <= 0 or stop_loss <= 0 or pip_size <= 0 or pip_value_per_lot <= 0 or lot_step <= 0:
        raise ValueError("Balance, prices, pip values, and lot step must be positive.")
    if entry == stop_loss:
        raise ValueError("Stop loss must differ from entry.")
    if not 0 < risk_fraction <= 0.02:
        raise ValueError("Risk per trade must be greater than zero and no more than 2%.")
    if not 0 < max_leverage <= 1.0:
        raise ValueError("Maximum leverage must be greater than zero and no more than 1x.")
    if notional_per_lot is not None and (not math.isfinite(notional_per_lot) or notional_per_lot <= 0):
        raise ValueError("Notional value per lot must be positive.")

    stop_pips = abs(entry - stop_loss) / pip_size
    risk_amount = balance * risk_fraction
    raw_lots = risk_amount / (stop_pips * pip_value_per_lot)
    if notional_per_lot is not None:
        raw_lots = min(raw_lots, balance * max_leverage / notional_per_lot)
    lots = math.floor((raw_lots + 1e-12) / lot_step) * lot_step
    lots = round(lots, 8)
    if lots < lot_step:
        raise ValueError("Risk budget is below the minimum position size.")

    modeled_risk = lots * stop_pips * pip_value_per_lot
    if modeled_risk > risk_amount + 1e-8:
        raise ValueError("Calculated position exceeds the risk budget.")
    return {
        "risk_amount": round(risk_amount, 2),
        "stop_pips": round(stop_pips, 2),
        "lots": lots,
        "modeled_risk": round(modeled_risk, 2),
        "risk_fraction": round(modeled_risk / balance, 6),
        "modeled_leverage": round(lots * notional_per_lot / balance, 4) if notional_per_lot is not None else None,
    }


def classify_dxy_trend(closes: list[float], threshold_percent: float = 0.08) -> dict[str, Any]:
    """Classify a sampled DXY window; pass hourly closes for 1H and 4H windows."""
    if len(closes) < 2 or any(not math.isfinite(value) or value <= 0 for value in closes):
        return {"trend": "unavailable", "change_percent": None}
    change_percent = (closes[-1] / closes[0] - 1.0) * 100.0
    if change_percent >= threshold_percent:
        trend = "bullish"
    elif change_percent <= -threshold_percent:
        trend = "bearish"
    else:
        trend = "neutral"
    return {"trend": trend, "change_percent": round(change_percent, 4)}


def economic_surprise(event: dict[str, Any]) -> dict[str, Any]:
    """Compare a released actual with forecast; previous values are not release surprises."""
    title = str(event.get("title", ""))
    actual = _number(event.get("actual"))
    forecast = _number(event.get("forecast"))
    if actual is None or forecast is None:
        return {"bias": "unavailable", "gap": None, "title": title}
    gap = actual - forecast
    if any(token in title.upper() for token in INVERTED_NEWS):
        gap = -gap
    bias = "bullish" if gap > 0 else "bearish" if gap < 0 else "neutral"
    return {"bias": bias, "gap": round(gap, 6), "title": title}


def assess_direction_confirmation(
    usd_verdict: str,
    dxy_1h: str,
    dxy_4h: str,
    daily_changes: dict[str, float],
    event_actual_pending: bool = False,
) -> dict[str, Any]:
    verdict = usd_verdict.upper()
    if "USD STRONG" in verdict:
        direction = "bullish"
    elif "USD WEAK" in verdict:
        direction = "bearish"
    elif "CAD STRONG" in verdict:
        direction = "bearish"
    elif "CAD WEAK" in verdict:
        direction = "bullish"
    elif "CAD BULLISH" in verdict:
        direction = "bearish"
    elif "CAD BEARISH" in verdict:
        direction = "bullish"
    else:
        direction = "neutral"
    checks = {
        "dxy_aligned": direction != "neutral" and dxy_1h.lower() == direction and dxy_4h.lower() == direction,
        "eurusd_confirms": daily_changes.get("EURUSD", 0.0) < -0.05 if direction == "bullish" else daily_changes.get("EURUSD", 0.0) > 0.05 if direction == "bearish" else False,
        "gold_confirms": daily_changes.get("GOLD", 0.0) < -0.05 if direction == "bullish" else daily_changes.get("GOLD", 0.0) > 0.05 if direction == "bearish" else False,
        "yields_confirm": daily_changes.get("US10Y", 0.0) > 0.1 if direction == "bullish" else daily_changes.get("US10Y", 0.0) < -0.1 if direction == "bearish" else False,
    }
    cross_asset_count = sum(checks[key] for key in ("eurusd_confirms", "gold_confirms", "yields_confirm"))

    if direction == "neutral":
        status = "NO CLEAR DIRECTION"
    elif event_actual_pending:
        status = "WAITING FOR RELEASE DATA"
    elif checks["dxy_aligned"] and cross_asset_count >= 2:
        status = "CONFIRMED"
    else:
        status = "NOT CONFIRMED"

    return {
        "direction": "USD bullish" if direction == "bullish" else "USD bearish" if direction == "bearish" else "No clear direction",
        "status": status,
        "checks": checks,
        "cross_asset_confirmations": cross_asset_count,
        "required_cross_asset_confirmations": 2,
    }


def _number(value: Any) -> float | None:
    if value is None or value == "":
        return None
    text = str(value).strip().replace(",", "").replace("%", "")
    multiplier = 1.0
    if text[-1:].upper() in {"K", "M", "B"}:
        suffix = text[-1].upper()
        multiplier = {"K": 1_000.0, "M": 1_000_000.0, "B": 1_000_000_000.0}[suffix]
        text = text[:-1]
    try:
        result = float(text) * multiplier
    except ValueError:
        return None
    return result if math.isfinite(result) else None


def in_news_blackout(events: list[dict[str, Any]], now: datetime, minutes: int = 30) -> str | None:
    now_utc = _aware(now)
    window = timedelta(minutes=minutes)
    for event in events:
        if str(event.get("impact", "")).lower() != "high":
            continue
        title = str(event.get("title", "")).upper()
        if not any(keyword in title for keyword in NEWS_KEYWORDS):
            continue
        raw_date = event.get("date", "")
        try:
            event_time = datetime.fromisoformat(str(raw_date).replace("Z", "+00:00")).astimezone(timezone.utc)
        except ValueError:
            continue
        if event_time - window <= now_utc <= event_time + window:
            return f"High-impact {event.get('title', 'news')} blackout window."
    return None


def latest_news_surprise(
    events: list[dict[str, Any]],
    now: datetime,
    max_age_hours: int = 4,
    currencies: set[str] | None = None,
) -> dict[str, Any] | None:
    now_utc = _aware(now)
    candidates = []
    for event in events:
        if str(event.get("impact", "")).lower() != "high":
            continue
        country = str(event.get("country", "")).upper()
        if currencies is not None and country not in currencies:
            continue
        try:
            event_time = datetime.fromisoformat(str(event.get("date", "")).replace("Z", "+00:00")).astimezone(timezone.utc)
        except ValueError:
            continue
        age = now_utc - event_time
        if timedelta(0) <= age <= timedelta(hours=max_age_hours):
            surprise = economic_surprise(event)
            if surprise["bias"] != "unavailable":
                candidates.append((event_time, {**surprise, "country": country, "event_time": event_time.isoformat()}))
    return max(candidates, key=lambda item: item[0])[1] if candidates else None


def _news_currencies(symbol: str) -> set[str]:
    """Currencies whose high-impact surprises can drive this instrument."""
    symbol = symbol.upper().replace("/", "")
    if symbol == "GOLD":
        return {"USD"}
    if symbol in USD_PAIRS:
        if symbol.startswith("USD"):
            return {"USD", symbol[3:]}
        return {"USD", symbol[:3]}
    return {"USD"}


def in_london_new_york_overlap(now: datetime) -> bool:
    now_utc = _aware(now)
    london_time = now_utc.astimezone(LONDON)
    new_york_time = now_utc.astimezone(NEW_YORK)
    if london_time.weekday() >= 5 or new_york_time.weekday() >= 5:
        return False
    return time(8, 0) <= london_time.time() <= time(17, 0) and time(8, 0) <= new_york_time.time() <= time(17, 0)


def market_holiday_reason(events: list[dict[str, Any]], now: datetime) -> str | None:
    new_york_date = _aware(now).astimezone(NEW_YORK).date()
    for event in events:
        if "HOLIDAY" not in str(event.get("title", "")).upper():
            continue
        try:
            event_date = datetime.fromisoformat(str(event.get("date", "")).replace("Z", "+00:00")).astimezone(NEW_YORK).date()
        except ValueError:
            continue
        if event_date == new_york_date:
            return f"Calendar holiday detected: {event.get('title', 'market holiday')}."
    return None


def usd_exposure(symbol: str, side: str) -> str | None:
    symbol = symbol.upper().replace("/", "")
    side = side.lower()
    if symbol == "GOLD":
        return "bearish" if side == "long" else "bullish"
    if symbol not in USD_PAIRS:
        return None
    if symbol.startswith("USD"):
        return "bullish" if side == "long" else "bearish"
    return "bearish" if side == "long" else "bullish"


def evaluate_preflight(
    *,
    symbol: str,
    side: str,
    entry: float,
    stop_loss: float,
    take_profit: float,
    balance: float,
    pip_size: float,
    pip_value_per_lot: float,
    spread_pips: float | None,
    dxy_1h: str,
    dxy_4h: str,
    volume_ratio: float | None,
    price_vs_vwap: str | None,
    events: list[dict[str, Any]],
    now: datetime,
    risk_fraction: float = 0.01,
    max_spread_pips: float = 1.5,
    notional_per_lot: float | None = None,
    max_leverage: float = 1.0,
) -> dict[str, Any]:
    """Return a fail-closed paper-trade decision and risk-sized lot amount."""
    reasons: list[str] = []
    symbol = symbol.upper().replace("/", "")
    side = side.lower()
    if side not in {"long", "short"}:
        reasons.append("Side must be long or short.")
    elif (side == "long" and not stop_loss < entry < take_profit) or (side == "short" and not take_profit < entry < stop_loss):
        reasons.append("Stop loss and take profit must be on the correct sides of entry.")

    try:
        sizing = calculate_position_size(
            balance,
            entry,
            stop_loss,
            pip_size,
            pip_value_per_lot,
            risk_fraction,
            notional_per_lot=notional_per_lot,
            max_leverage=max_leverage,
        )
        reward_risk = abs(take_profit - entry) / abs(entry - stop_loss)
        if reward_risk < 1.5:
            reasons.append("Minimum reward-to-risk is 1.5:1.")
    except (ValueError, ZeroDivisionError) as error:
        sizing = None
        reward_risk = None
        reasons.append(str(error))

    if spread_pips is None or not math.isfinite(spread_pips):
        reasons.append("Current spread is required; no trade without a measured spread.")
    elif spread_pips < 0:
        reasons.append("Spread cannot be negative.")
    elif spread_pips > max_spread_pips:
        reasons.append(f"Spread {spread_pips:.2f} pips exceeds the {max_spread_pips:.2f}-pip limit.")

    if symbol == "GOLD" and (volume_ratio is None or not math.isfinite(volume_ratio) or volume_ratio < 0.5):
        reasons.append("Liquidity is too low or volume data is unavailable (minimum volume ratio: 0.50).")
    if price_vs_vwap not in {"above", "below", "at"}:
        reasons.append("VWAP data is unavailable.")
    elif side == "long" and price_vs_vwap == "below":
        reasons.append("Long entry is below VWAP.")
    elif side == "short" and price_vs_vwap == "above":
        reasons.append("Short entry is above VWAP.")

    news_reason = in_news_blackout(events, now)
    if news_reason:
        reasons.append(news_reason)
    if not in_london_new_york_overlap(now):
        reasons.append("Outside the London/New York overlap session.")
    holiday_reason = market_holiday_reason(events, now)
    if holiday_reason:
        reasons.append(holiday_reason)

    exposure = usd_exposure(symbol, side)
    news_surprise = latest_news_surprise(events, now, currencies=_news_currencies(symbol))
    news_bias = None
    if news_surprise:
        news_bias = news_surprise["bias"]
        if news_surprise.get("country") != "USD":
            news_bias = {"bullish": "bearish", "bearish": "bullish"}.get(news_bias, news_bias)
    if exposure:
        trends = {dxy_1h.lower(), dxy_4h.lower()}
        if "unavailable" in trends or "neutral" in trends or len(trends) != 1:
            reasons.append("DXY 1H and 4H trends are unavailable or not aligned.")
        elif exposure != next(iter(trends)):
            reasons.append(f"Trade conflicts with the {next(iter(trends))} DXY trend.")
        if news_bias in {"bullish", "bearish"} and exposure != news_bias:
            reasons.append(f"Trade conflicts with the recent {news_surprise['title']} actual-vs-forecast surprise.")

    return {
        "allowed": not reasons,
        "mode": "paper",
        "reasons": reasons,
        "sizing": sizing,
        "reward_risk": round(reward_risk, 2) if reward_risk is not None else None,
        "usd_exposure": exposure,
        "news_surprise": news_surprise,
    }


def new_ledger(balance: float, now: datetime) -> dict[str, Any]:
    if not math.isfinite(balance) or balance <= 0:
        raise ValueError("Starting balance must be positive.")
    now_ny = _aware(now).astimezone(NEW_YORK)
    return {
        "balance": round(balance, 2),
        "day_key": now_ny.date().isoformat(),
        "day_start_balance": round(balance, 2),
        "daily_realized_pnl": 0.0,
        "consecutive_losses": 0,
        "cooldown_until": None,
        "halt_until": None,
        "positions": [],
        "closed_trades": [],
    }


def rollover_ledger(ledger: dict[str, Any], now: datetime, equity: float | None = None) -> None:
    now_ny = _aware(now).astimezone(NEW_YORK)
    day_key = now_ny.date().isoformat()
    if ledger.get("day_key") != day_key:
        ledger["day_key"] = day_key
        ledger["day_start_balance"] = round(equity if equity is not None else float(ledger.get("balance", 0.0)), 2)
        ledger["daily_realized_pnl"] = 0.0
        ledger["consecutive_losses"] = 0


def ledger_gate(ledger: dict[str, Any], now: datetime, equity: float) -> list[str]:
    rollover_ledger(ledger, now, equity)
    now_utc = _aware(now)
    reasons = []
    for field, label in (("cooldown_until", "Stop-loss cooldown is active."), ("halt_until", "Trading lockout is active.")):
        timestamp = ledger.get(field)
        if timestamp:
            until = datetime.fromisoformat(timestamp).astimezone(timezone.utc)
            if now_utc < until:
                reasons.append(label)

    start_balance = float(ledger.get("day_start_balance", ledger.get("balance", 0.0)))
    if start_balance > 0:
        daily_return = (equity - start_balance) / start_balance
        if daily_return <= -0.03:
            reasons.append("Daily loss limit reached (-3%).")
        if daily_return >= 0.05:
            reasons.append("Daily profit target reached (+5%).")
    if int(ledger.get("consecutive_losses", 0)) >= 3:
        reasons.append("Three consecutive losses: 24-hour lockout required.")
    return reasons


def record_closed_trade(
    ledger: dict[str, Any],
    pnl: float,
    now: datetime,
    stopped_out: bool,
    *,
    symbol: str | None = None,
    side: str | None = None,
    entry: float | None = None,
    exit_price: float | None = None,
    reason: str | None = None,
    z_score: float | None = None,
    verdict: str | None = None,
    signal_id: str | None = None,
) -> None:
    now_utc = _aware(now)
    rollover_ledger(ledger, now_utc)
    ledger["balance"] = round(float(ledger.get("balance", 0.0)) + pnl, 2)
    ledger["daily_realized_pnl"] = round(float(ledger.get("daily_realized_pnl", 0.0)) + pnl, 2)
    ledger.setdefault("closed_trades", []).append({
        "closed_at": now_utc.isoformat(),
        "pnl": round(pnl, 2),
        "stopped_out": stopped_out,
        "symbol": symbol,
        "side": side,
        "entry": entry,
        "exit": exit_price,
        "reason": reason,
        "z_score": z_score,
        "verdict": verdict,
        "signal_id": signal_id,
    })
    if stopped_out:
        ledger["cooldown_until"] = (now_utc + timedelta(hours=2)).isoformat()
    if pnl < 0:
        ledger["consecutive_losses"] = int(ledger.get("consecutive_losses", 0)) + 1
        if ledger["consecutive_losses"] >= 3:
            ledger["halt_until"] = (now_utc + timedelta(hours=24)).isoformat()
    else:
        ledger["consecutive_losses"] = 0


def open_paper_position(
    ledger: dict[str, Any],
    *,
    symbol: str,
    side: str,
    entry: float,
    stop_loss: float,
    take_profit: float,
    pip_size: float,
    pip_value_per_lot: float,
    spread_pips: float,
    now: datetime,
    risk_fraction: float = 0.01,
    notional_per_lot: float | None = None,
    max_leverage: float = 1.0,
    z_score: float | None = None,
    verdict: str | None = None,
    signal_id: str | None = None,
) -> dict[str, Any]:
    if ledger.get("positions"):
        raise ValueError("Only one open paper position is allowed at a time.")
    sizing = calculate_position_size(
        float(ledger["balance"]),
        entry,
        stop_loss,
        pip_size,
        pip_value_per_lot,
        risk_fraction,
        notional_per_lot=notional_per_lot,
        max_leverage=max_leverage,
    )
    position = {
        "id": f"{symbol.upper()}-{_aware(now).timestamp():.0f}",
        "symbol": symbol.upper().replace("/", ""),
        "side": side.lower(),
        "entry": entry,
        "stop_loss": stop_loss,
        "initial_stop_loss": stop_loss,
        "take_profit": take_profit,
        "pip_size": pip_size,
        "pip_value_per_lot": pip_value_per_lot,
        "lots": sizing["lots"],
        "risk_amount": sizing["modeled_risk"],
        "modeled_leverage": sizing["modeled_leverage"],
        "spread_pips": spread_pips,
        "opened_at": _aware(now).isoformat(),
        "best_price": entry,
        "z_score": z_score,
        "verdict": verdict,
        "signal_id": signal_id,
    }
    ledger.setdefault("positions", []).append(position)
    return position


def _position_pnl(position: dict[str, Any], mark_price: float) -> float:
    direction = 1.0 if position["side"] == "long" else -1.0
    pips = (mark_price - position["entry"]) * direction / position["pip_size"]
    gross = pips * position["lots"] * position["pip_value_per_lot"]
    spread_cost = position["spread_pips"] * position["lots"] * position["pip_value_per_lot"]
    return gross - spread_cost


def paper_equity(ledger: dict[str, Any], prices: dict[str, float]) -> float:
    unrealized = sum(
        _position_pnl(position, prices.get(position["symbol"], position["entry"]))
        for position in ledger.get("positions", [])
    )
    return round(float(ledger.get("balance", 0.0)) + unrealized, 2)


def _next_new_york_midnight(now: datetime) -> str:
    local_now = _aware(now).astimezone(NEW_YORK)
    next_day = local_now.date() + timedelta(days=1)
    midnight = datetime.combine(next_day, time.min, tzinfo=NEW_YORK)
    return midnight.astimezone(timezone.utc).isoformat()


def manage_paper_positions(ledger: dict[str, Any], prices: dict[str, float], now: datetime) -> list[dict[str, Any]]:
    """Apply immutable/tightening-only stops, targets, trailing rules, and daily flattening."""
    now_utc = _aware(now)
    closed: list[dict[str, Any]] = []
    remaining = []

    for position in ledger.get("positions", []):
        mark = prices.get(position["symbol"])
        if mark is None or not math.isfinite(mark) or mark <= 0:
            remaining.append(position)
            continue

        side = position["side"]
        entry = position["entry"]
        risk_distance = abs(entry - position["initial_stop_loss"])
        best = position["best_price"]
        position["best_price"] = max(best, mark) if side == "long" else min(best, mark)
        best = position["best_price"]

        if side == "long" and best >= entry + risk_distance:
            position["stop_loss"] = max(position["stop_loss"], entry, best - risk_distance)
        elif side == "short" and best <= entry - risk_distance:
            position["stop_loss"] = min(position["stop_loss"], entry, best + risk_distance)

        if side == "long" and mark <= position["stop_loss"]:
            exit_price, reason = position["stop_loss"], "stop"
        elif side == "short" and mark >= position["stop_loss"]:
            exit_price, reason = position["stop_loss"], "stop"
        elif side == "long" and mark >= position["take_profit"]:
            exit_price, reason = position["take_profit"], "target"
        elif side == "short" and mark <= position["take_profit"]:
            exit_price, reason = position["take_profit"], "target"
        else:
            remaining.append(position)
            continue

        pnl = round(_position_pnl(position, exit_price), 2)
        record_closed_trade(
            ledger,
            pnl,
            now_utc,
            stopped_out=reason == "stop",
            symbol=position["symbol"],
            side=side,
            entry=entry,
            exit_price=exit_price,
            reason=reason,
            z_score=position.get("z_score"),
            verdict=position.get("verdict"),
            signal_id=position.get("signal_id"),
        )
        closed.append({**position, "exit_price": exit_price, "exit_reason": reason, "pnl": pnl, "closed_at": now_utc.isoformat()})

    ledger["positions"] = remaining
    equity = float(ledger.get("balance", 0.0)) + sum(
        _position_pnl(position, prices.get(position["symbol"], position["entry"]))
        for position in remaining
    )
    reasons = ledger_gate(ledger, now_utc, equity)
    daily_limit = any(reason.startswith("Daily loss limit") or reason.startswith("Daily profit target") for reason in reasons)
    if daily_limit:
        daily_halt = _next_new_york_midnight(now_utc)
        current_halt = ledger.get("halt_until")
        if current_halt is None or datetime.fromisoformat(current_halt).astimezone(timezone.utc) < datetime.fromisoformat(daily_halt):
            ledger["halt_until"] = daily_halt
        for position in remaining:
            mark = prices.get(position["symbol"], position["entry"])
            pnl = round(_position_pnl(position, mark), 2)
            record_closed_trade(
                ledger,
                pnl,
                now_utc,
                stopped_out=False,
                symbol=position["symbol"],
                side=position["side"],
                entry=position["entry"],
                exit_price=mark,
                reason="daily_limit",
                z_score=position.get("z_score"),
                verdict=position.get("verdict"),
                signal_id=position.get("signal_id"),
            )
            closed.append({**position, "exit_price": mark, "exit_reason": "daily_limit", "pnl": pnl, "closed_at": now_utc.isoformat()})
        ledger["positions"] = []

    return closed
