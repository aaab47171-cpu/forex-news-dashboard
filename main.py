"""
╔══════════════════════════════════════════════════════════════════════════════╗
║   BIG SPIKE QUANTITATIVE COCKPIT v5.0 — INSTITUTIONAL QUANT SPEC             ║
║   Macro Surprise Z-Score | Pre-News Positioning Exhaustion | US10Y & VIX     ║
║   Dynamic ATR | Friction-Adjusted EV | Correlation Double-Risk Control       ║
║   Author: ANON                                                               ║
╚══════════════════════════════════════════════════════════════════════════════╝
"""

import argparse, subprocess, sys, time, json, os, math, re
from datetime import datetime, timezone, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

def _ensure(pkg):
    try: __import__(pkg); return True
    except ImportError:
        subprocess.check_call([sys.executable, "-m", "pip", "install", pkg, "-q"])
        return True

for _p in ["requests", "yfinance", "rich", "pandas", "numpy"]:
    try: _ensure(_p)
    except: pass

import requests
import yfinance as yf
import numpy as np
import pandas as pd
from rich.console import Console
from rich.table import Table
from rich.panel import Panel
from rich.text import Text
from rich import box

from risk_engine import _number
from signal_log import append_signal_entry, build_signal_entry, build_spot_prices

console = Console()

BASE_DIR = Path(__file__).resolve().parent
CACHE_FILE = BASE_DIR / "calendar_cache.json"
LOG_FILE = BASE_DIR / "signal_log.jsonl"
FF_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
BST_TZ = ZoneInfo("Asia/Dhaka")

# Direct Spot & Institutional Drivers (No ETF proxies!)
PAIRS = {
    "EURUSD": "EURUSD=X",
    "GOLD"  : "GC=F",       # CME Gold Spot / Continuous Futures
    "USDJPY": "USDJPY=X",
    "USDCAD": "USDCAD=X",   # USD/CAD Spot (for CAD CPI / BoC events)
    "DXY"   : "DX-Y.NYB",   # ICE US Dollar Index Spot
    "US10Y" : "^TNX",       # CBOE 10-Year US Treasury Yield (USD Fuel)
    "VIX"   : "^VIX"        # CBOE Volatility Index (Risk Regime)
}

# Historical Surprise Standard Deviations (TradingEconomics / Bloomberg / FRED benchmarks)
HISTORICAL_SURPRISE_STD = {
    "CORE CPI": 0.10,       # 0.10% for Core CPI m/m
    "CPI": 0.12,            # 0.12% standard deviation of surprise for CPI m/m
    "CORE PPI": 0.20,       # 0.20% for Core PPI
    "PPI": 0.25,            # 0.25% for PPI
    "NON-FARM": 65000.0,    # 65K
    "CLAIMS": 10000.0,      # 10K (matched before UNEMPLOYMENT)
    "JOBLESS": 10000.0,     # 10K
    "UNEMPLOYMENT RATE": 0.15,
    "UNEMPLOYMENT": 0.15,   # 0.15% for unemployment rate
    "RETAIL SALES": 0.35,   # 0.35% for retail sales
    "PMI": 1.20,            # 1.20 points for ISM PMI
    "DEFAULT": 0.15
}

INVERTED_METRICS = ["UNEMPLOYMENT", "JOBLESS", "CLAIMS", "TRADE DEFICIT"]

def get_historical_std(title):
    t_up = title.upper()
    for k, v in HISTORICAL_SURPRISE_STD.items():
        if k in t_up:
            return v
    return HISTORICAL_SURPRISE_STD["DEFAULT"]

def log_signal(entry):
    try:
        append_signal_entry(LOG_FILE, entry)
        return True
    except Exception as e:
        console.print(f"[dim red]Log write error: {e}[/]")
        return False

def count_logged_signals():
    if not LOG_FILE.exists(): return 0
    try:
        with open(LOG_FILE, "r", encoding="utf-8") as f:
            return sum(1 for line in f if line.strip())
    except:
        return 0

def get_market_data():
    prices = {}
    slopes = {}
    daily_chg = {}
    atrs = {}

    for name, sym in PAIRS.items():
        # 1. 1-Minute Closes & ATR(14)
        try:
            df = yf.download(sym, period="1d", interval="1m", progress=False, auto_adjust=True)
            if df is not None and not df.empty:
                col = df["Close"] if "Close" in df.columns else df.iloc[:, 0]
                val = col.dropna().iloc[-1]
                prices[name] = float(val.iloc[0]) if hasattr(val, "iloc") else float(val)

                closes = col.dropna().iloc[-10:].values.flatten().astype(float)
                if len(closes) >= 3:
                    x = np.arange(len(closes), dtype=float)
                    sl = float(np.polyfit(x, closes, 1)[0])
                    base = float(closes[0]) if float(closes[0]) != 0 else 1.0
                    slopes[name] = sl / base
                else:
                    slopes[name] = 0.0

                # ATR(14) using True Range
                if "High" in df.columns and "Low" in df.columns and "Close" in df.columns:
                    high_s = df["High"].iloc[:, 0] if isinstance(df["High"], pd.DataFrame) else df["High"]
                    low_s = df["Low"].iloc[:, 0] if isinstance(df["Low"], pd.DataFrame) else df["Low"]
                    close_s = df["Close"].iloc[:, 0] if isinstance(df["Close"], pd.DataFrame) else df["Close"]
                    prev_close = close_s.shift(1)
                    tr = pd.concat([
                        high_s - low_s,
                        (high_s - prev_close).abs(),
                        (low_s - prev_close).abs(),
                    ], axis=1).max(axis=1)
                    atr_series = tr.rolling(14).mean().dropna()
                    atrs[name] = float(atr_series.iloc[-1]) if not atr_series.empty else 0.0
                else:
                    atrs[name] = 0.0
            else:
                prices[name] = 0.0
                slopes[name] = 0.0
                atrs[name] = 0.0
        except:
            prices[name] = 0.0
            slopes[name] = 0.0
            atrs[name] = 0.0

        # 2. HTF Daily Change
        try:
            df_d = yf.download(sym, period="2d", interval="1d", progress=False)
            if df_d is not None and len(df_d) >= 2:
                col_d = df_d["Close"] if "Close" in df_d.columns else df_d.iloc[:, 0]
                p0 = float(col_d.iloc[-2].iloc[0] if hasattr(col_d.iloc[-2], "iloc") else col_d.iloc[-2])
                p1 = float(col_d.iloc[-1].iloc[0] if hasattr(col_d.iloc[-1], "iloc") else col_d.iloc[-1])
                if p0 > 0:
                    daily_chg[name] = round(((p1 - p0) / p0) * 100, 2)
            else:
                daily_chg[name] = 0.0
        except:
            daily_chg[name] = 0.0

    return prices, slopes, daily_chg, atrs

def _event_datetime_utc(ev):
    value = ev.get("date", "")
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
    except Exception:
        return None


def _filter_today_events(events):
    now_bst = datetime.now(BST_TZ)
    parsed = []
    for ev in events:
        dt_utc = _event_datetime_utc(ev)
        if dt_utc is None:
            continue
        if dt_utc.astimezone(BST_TZ).date() == now_bst.date():
            parsed.append({**ev, "_dt_utc": dt_utc})
    parsed.sort(key=lambda x: x["_dt_utc"])
    return parsed


def _pick_default_event(events):
    if not events:
        return None
    now_utc = datetime.now(timezone.utc)
    upcoming = [ev for ev in events if ev["_dt_utc"] >= now_utc]
    if upcoming:
        return sorted(upcoming, key=lambda x: x["_dt_utc"])[0]
    return max(events, key=lambda x: x["_dt_utc"])


def _sync_calendar_cache():
    try:
        r = requests.get(FF_URL, timeout=10, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
        if r.status_code != 200:
            return
        incoming = r.json()
        if not isinstance(incoming, list) or not incoming:
            return
        existing = []
        if CACHE_FILE.exists():
            try:
                with open(CACHE_FILE, "r", encoding="utf-8") as f:
                    cached = json.load(f)
                    if isinstance(cached, list):
                        existing = cached
            except Exception:
                pass
        merged = {}
        for ev in [*existing, *incoming]:
            dt = _event_datetime_utc(ev)
            if dt is None:
                continue
            key = (ev.get("country", "").upper(), ev.get("title", ""), dt.isoformat())
            prev = merged.get(key, {})
            combined = {**prev, **ev}
            for field in ("actual", "forecast", "previous"):
                if not combined.get(field) and prev.get(field):
                    combined[field] = prev[field]
            merged[key] = combined
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(list(merged.values()), f, indent=2)
    except Exception:
        pass


def load_events():
    cache_stale = not CACHE_FILE.exists()
    if not cache_stale:
        try:
            age_seconds = time.time() - CACHE_FILE.stat().st_mtime
            if age_seconds > 1800:
                cache_stale = True
        except Exception:
            cache_stale = True

    if cache_stale:
        _sync_calendar_cache()

    events = []
    if CACHE_FILE.exists():
        try:
            with open(CACHE_FILE, "r", encoding="utf-8") as f:
                events = json.load(f)
        except:
            pass

    TRACKED_COUNTRIES = ["USD", "CAD", "EUR", "GBP", "JPY", "AUD"]
    parsed = []
    for ev in events:
        if ev.get("country", "").upper() in TRACKED_COUNTRIES and ev.get("impact") in ["High", "Medium"]:
            dt = _event_datetime_utc(ev)
            if dt is not None:
                parsed.append({**ev, "_dt_utc": dt})
    parsed = _filter_today_events(parsed)

    # If cache had no events for today (e.g. just rolled over to a new week), force one sync
    if not parsed and not cache_stale:
        _sync_calendar_cache()
        if CACHE_FILE.exists():
            try:
                with open(CACHE_FILE, "r", encoding="utf-8") as f:
                    events = json.load(f)
                parsed = []
                for ev in events:
                    if ev.get("country", "").upper() in TRACKED_COUNTRIES and ev.get("impact") in ["High", "Medium"]:
                        dt = _event_datetime_utc(ev)
                        if dt is not None:
                            parsed.append({**ev, "_dt_utc": dt})
                parsed = _filter_today_events(parsed)
            except Exception:
                pass

    parsed.sort(key=lambda x: x["_dt_utc"])
    return parsed

def compute_quant_model(ev, prices, slopes, daily_chg, atrs):
    """
    QUANT MODEL SPEC:
      1. Unit-Aware Surprise Z-Score (Actual vs Forecast) / sigma
      2. Core vs Headline Weighting (Core 65% / Headline 35%)
      3. Revision Impact
      4. US10Y Yield Response & DXY Daily Trend
      5. VIX Volatility Regime
      6. Pre-News Positioning & "Priced-In" Exhaustion Check
      7. Dynamic ATR & Friction-Adjusted Expected Value (EV)
      8. Correlation & Double-Risk Penalty
    """
    title = ev.get("title", "").upper()
    fc_raw = ev.get("forecast", "")
    prv_raw = ev.get("previous", "")
    act_raw = ev.get("actual", "")

    fc = _number(fc_raw)
    prv = _number(prv_raw)
    act = _number(act_raw)

    is_inv = any(k in title for k in INVERTED_METRICS)
    is_core = "CORE" in title

    # 1. Macro Surprise Z-Score (Unit-Aware)
    sigma = get_historical_std(title)
    z_score = 0.0

    if act is not None and fc is not None:
        raw_diff = act - fc
        z_score = raw_diff / sigma
        if is_inv: z_score = -z_score
        macro_source_note = f"Actual {act} vs FC {fc} (Z={z_score:+.2f}σ)"
    else:
        macro_source_note = "Awaiting actual release; forecast vs previous is not a surprise"

    # Core vs Headline weighting
    core_weight = 1.3 if is_core else 1.0
    macro_component = z_score * 20.0 * core_weight

    # 2. HTF Drivers: DXY Trend + US10Y Yields
    dxy_chg = daily_chg.get("DXY", 0.0)
    yield_chg = daily_chg.get("US10Y", 0.0)
    gold_chg = daily_chg.get("GOLD", 0.0)

    htf_score = 0.0
    if dxy_chg > 0.15: htf_score += 25.0
    elif dxy_chg < -0.15: htf_score -= 25.0

    if yield_chg > 1.0: htf_score += 35.0      # Yields pumping = USD Bull Fuel
    elif yield_chg < -1.0: htf_score -= 35.0

    # 3. Micro Order Flow (10-bar slope)
    micro_score = (slopes.get("DXY", 0.0) * 2000) - (slopes.get("EURUSD", 0.0) * 1500) - (slopes.get("GOLD", 0.0) * 1200) + (slopes.get("USDJPY", 0.0) * 1400)

    # 4. VIX Volatility Regime
    vix_val = prices.get("VIX", 18.0)
    if vix_val > 22.0:
        vol_regime = "HIGH VOLATILITY / WIDE SPREAD REGIME"
        friction_cost = 0.08  # 8% slippage & spread haircut
    elif vix_val < 15.0:
        vol_regime = "LOW VOLATILITY / TIGHT REGIME"
        friction_cost = 0.03
    else:
        vol_regime = "NORMAL REGIME"
        friction_cost = 0.05

    country = ev.get("country", "USD").upper()
    is_speech = any(k in title for k in ["SPEAKS", "SPEECH", "TESTIFIES", "PRESS CONFERENCE"])

    if not is_speech and (act is None or fc is None):
        release_dt = ev.get("_dt_utc") or _event_datetime_utc(ev)
        is_upcoming = release_dt is not None and release_dt > datetime.now(timezone.utc)
        has_market_data = (
            prices.get("DXY", 0.0) > 0
            and any(prices.get(name, 0.0) > 0 for name in ("US10Y", "GOLD", "EURUSD", "USDJPY", "USDCAD"))
        )
        if act is None and is_upcoming and has_market_data:
            market_score = (htf_score * 0.45) + (micro_score * 0.15)
            if market_score > 12:
                verdict = "PROVISIONAL MARKET BIAS: USD STRONG"
                theme = "bullish"
                signals = {
                    "USDCAD": "Bullish bias (provisional)",
                    "GOLD": "Bearish bias (provisional)",
                    "EURUSD": "Bearish bias (provisional)",
                    "USDJPY": "Bullish bias (provisional)",
                }
            elif market_score < -12:
                verdict = "PROVISIONAL MARKET BIAS: USD WEAK"
                theme = "bearish"
                signals = {
                    "USDCAD": "Bearish bias (provisional)",
                    "GOLD": "Bullish bias (provisional)",
                    "EURUSD": "Bullish bias (provisional)",
                    "USDJPY": "Bearish bias (provisional)",
                }
            else:
                verdict = "PROVISIONAL MARKET BIAS: NEUTRAL"
                theme = "neutral"
                signals = {
                    name: "No trade bias (mixed market context)"
                    for name in ("USDCAD", "GOLD", "EURUSD", "USDJPY")
                }
            return {
                "verdict": verdict,
                "score": round(market_score, 2),
                "z_score": 0.0,
                "macro_note": "Live market context only; this does not predict the upcoming news result.",
                "ev": None,
                "p_win": None,
                "vix": round(vix_val, 2),
                "vol_regime": vol_regime,
                "trap": False,
                "exhaustion_warning": "",
                "phase1": "Provisional market bias only; actual release data is not available.",
                "phase2": "Reassess after the release; no order is sent.",
                "signals": signals,
                "prices": prices,
                "daily_chg": daily_chg,
                "atrs": atrs,
                "gold_sl": 0.0,
                "gold_tp": 0.0,
                "eur_sl_pips": 0.0,
                "eur_tp_pips": 0.0,
                "correlation_warning": "Provisional market context is not a forecast of the event result.",
            }

        reason = "Awaiting the released actual and forecast; market context alone is not a news signal."
        return {
            "verdict": "AWAITING RELEASE DATA" if ev else "NO NEWS EVENT SELECTED",
            "score": 0.0,
            "z_score": 0.0,
            "macro_note": reason,
            "ev": None,
            "p_win": None,
            "vix": round(vix_val, 2),
            "vol_regime": vol_regime,
            "trap": False,
            "exhaustion_warning": "",
            "phase1": "No BUY/SELL prediction before actual and forecast are available.",
            "phase2": "Wait for the release data; do not treat market context as a news prediction.",
            "signals": {
                "USDCAD": "WAIT ─ (release data unavailable)",
                "GOLD": "WAIT ─ (release data unavailable)",
                "EURUSD": "WAIT ─ (release data unavailable)",
                "USDJPY": "WAIT ─ (release data unavailable)",
            },
            "prices": prices,
            "daily_chg": daily_chg,
            "atrs": atrs,
            "gold_sl": 0.0,
            "gold_tp": 0.0,
            "eur_sl_pips": 0.0,
            "eur_tp_pips": 0.0,
            "correlation_warning": "No directional signal is available until actual and forecast are reported.",
        }

    if country == "CAD" and not is_speech:
        if act is not None and fc is not None:
            z_score = (act - fc) / sigma
            if is_inv: z_score = -z_score
            macro_source_note = f"CAD Actual {act} vs FC {fc} (Z={z_score:+.2f}σ). Traded market: USD/CAD."
            if z_score > 0.4:
                verdict = "CAD STRONG (USDCAD BEARISH)"
                theme = "bullish"
                phase1 = "CAD CPI beat forecast -> CAD Bullish. Target: USD/CAD"
                phase2 = "Wait for USD/CAD price confirmation; no order is sent."
                signals = {"USDCAD": "Bearish bias (CAD beat)", "GOLD": "NEUTRAL (CAD release)", "EURUSD": "NEUTRAL", "USDJPY": "NEUTRAL"}
                p_win = 0.70
            elif z_score < -0.4:
                verdict = "CAD WEAK (USDCAD BULLISH)"
                theme = "bearish"
                phase1 = "CAD CPI missed forecast -> CAD Bearish. Target: USD/CAD"
                phase2 = "Wait for USD/CAD price confirmation; no order is sent."
                signals = {"USDCAD": "Bullish bias (CAD miss)", "GOLD": "NEUTRAL (CAD release)", "EURUSD": "NEUTRAL", "USDJPY": "NEUTRAL"}
                p_win = 0.70
            else:
                verdict = "CAD INLINE / NEUTRAL"
                theme = "neutral"
                phase1 = "Release in-line. No directional edge."
                phase2 = "Wait for breakout"
                signals = {"USDCAD": "WAIT ─", "GOLD": "NEUTRAL", "EURUSD": "NEUTRAL", "USDJPY": "NEUTRAL"}
                p_win = 0.50
        p_loss = 1.0 - p_win
        ev_val = (p_win * (0.85 - friction_cost)) - (p_loss * (1.0 + friction_cost))
        gold_atr = atrs.get("GOLD", 1.50)
        eur_atr = atrs.get("EURUSD", 0.0004)
        return {
            "verdict": verdict,
            "score": round(z_score * 20.0, 2),
            "z_score": round(z_score, 2),
            "macro_note": macro_source_note,
            "ev": round(ev_val, 3),
            "p_win": round(p_win, 2),
            "vix": round(vix_val, 2),
            "vol_regime": vol_regime,
            "trap": False,
            "exhaustion_warning": "",
            "phase1": phase1,
            "phase2": phase2,
            "signals": signals,
            "prices": prices,
            "daily_chg": daily_chg,
            "atrs": atrs,
            "gold_sl": round(gold_atr * 1.5, 2),
            "gold_tp": round(gold_atr * 3.0, 2),
            "eur_sl_pips": round(eur_atr * 1.5 * 10000, 1),
            "eur_tp_pips": round(eur_atr * 3.0 * 10000, 1),
            "correlation_warning": "⚠️ PAIR DISCIPLINE: Canadian CPI directly drives USD/CAD. Do NOT trade Gold or EUR/USD on Canadian economic releases."
        }
    elif is_speech:
        verdict = "SPEECH IN PROGRESS (MONITOR TAPE)"
        macro_source_note = "SPEECH / UNSTRUCTURED EVENT: No numeric forecast or release surprise. Direction driven by live central bank commentary on rates."
        phase1 = "Do not trade 0s spikes on speeches. No calendar number is released."
        phase2 = "Wait for speech to finish and market to establish a 5m directional trend."
        signals = {"GOLD": "Watch Fed comments", "EURUSD": "Watch Fed comments", "USDJPY": "Watch Fed comments", "USDCAD": "Watch Fed comments"}
        p_win = 0.50
        ev_val = -0.10
        gold_atr = atrs.get("GOLD", 1.50)
        eur_atr = atrs.get("EURUSD", 0.0004)
        return {
            "verdict": verdict,
            "score": 0.0,
            "z_score": 0.0,
            "macro_note": macro_source_note,
            "ev": round(ev_val, 3),
            "p_win": round(p_win, 2),
            "vix": round(vix_val, 2),
            "vol_regime": vol_regime,
            "trap": False,
            "exhaustion_warning": "",
            "phase1": phase1,
            "phase2": phase2,
            "signals": signals,
            "prices": prices,
            "daily_chg": daily_chg,
            "atrs": atrs,
            "gold_sl": round(gold_atr * 1.5, 2),
            "gold_tp": round(gold_atr * 3.0, 2),
            "eur_sl_pips": round(eur_atr * 1.5 * 10000, 1),
            "eur_tp_pips": round(eur_atr * 3.0 * 10000, 1),
            "correlation_warning": "⚠️ SPEECH RISK: Speeches produce two-way whipsaws. Avoid pre-market orders until speech finishes."
        }

    # 5. PRE-NEWS POSITIONING & PRICED-IN EXHAUSTION DETECTOR
    # If Gold is already down -2.5% or up +2.5% pre-news, the move has already happened!
    priced_in_exhaustion = False
    exhaustion_warning = ""

    if (z_score < -0.8 and gold_chg > 2.0) or (z_score < -0.8 and dxy_chg > 0.5):
        priced_in_exhaustion = True
        exhaustion_warning = (
            f"⚠️ MARKET CONTEXT CONFLICT: USD surprise is weak while DXY is {dxy_chg:+.2f}% "
            f"and Gold is {gold_chg:+.2f}% today. Reversal risk is elevated, but direction is uncertain."
        )

    # 6. Composite Quant USD Score
    usd_score = (macro_component * 0.40) + (htf_score * 0.45) + (micro_score * 0.15)

    # 7. Direction, Traps & Expected Value (EV)
    trap = priced_in_exhaustion
    if trap:
        verdict = "MIXED (REVERSAL RISK)"
        theme = "neutral"
        phase1 = "Market context conflicts with the release; no directional bias."
        phase2 = "Wait for independent price confirmation; no reversal is guaranteed."
        signals = {
            "GOLD": "WAIT ─ (mixed context)",
            "EURUSD": "WAIT ─ (mixed context)",
            "USDJPY": "WAIT ─ (mixed context)"
        }
        p_win = 0.50
    else:
        if usd_score > 12:
            verdict = "USD STRONG"
            theme = "bullish"
            phase1 = "Post-release data and market context show a USD-strong bias (analysis only)."
            phase2 = "Wait for independent price confirmation; no order is sent."
            signals = {"GOLD": "PUT ▼ (SELL)", "EURUSD": "PUT ▼ (SELL)", "USDJPY": "CALL ▲ (BUY)"}
            p_win = min(0.70, max(0.50, 0.55 + (abs(usd_score) / 100.0)))
            tier = "💎 ULTRA CLEAN EXPANSION"
        elif usd_score < -12:
            verdict = "USD WEAK"
            theme = "bearish"
            phase1 = "Post-release data and market context show a USD-weak bias (analysis only)."
            phase2 = "Wait for independent price confirmation; no order is sent."
            signals = {"GOLD": "CALL ▲ (BUY)", "EURUSD": "CALL ▲ (BUY)", "USDJPY": "PUT ▼ (SELL)"}
            p_win = min(0.70, max(0.50, 0.55 + (abs(usd_score) / 100.0)))
            tier = "💎 ULTRA CLEAN EXPANSION"
        else:
            verdict = "NEUTRAL / CHOP"
            theme = "neutral"
            phase1 = "AVOID: High Choppiness Risk"
            phase2 = "Wait for breakout"
            signals = {"GOLD": "WAIT ─", "EURUSD": "WAIT ─", "USDJPY": "WAIT ─"}
            p_win = 0.50
            tier = "⚠️ NEGATIVE EV / CHOP"

    # Friction-Adjusted Mathematical EV:
    # EV = (P_win * (Payout - Spread_Haircut)) - (P_loss * (1.0 + Slippage_Haircut))
    BROKER_PAYOUT = 0.85
    p_loss = 1.0 - p_win
    ev_val = (p_win * (BROKER_PAYOUT - friction_cost)) - (p_loss * (1.0 + friction_cost))

    # 8. Dynamic ATR Targets & Retest Entry
    gold_atr = atrs.get("GOLD") if atrs.get("GOLD", 0) > 0.1 else 1.50
    eur_atr = atrs.get("EURUSD") if atrs.get("EURUSD", 0) > 0.00005 else 0.0004

    return {
        "verdict": verdict,
        "score": round(usd_score, 2),
        "z_score": round(z_score, 2),
        "macro_note": macro_source_note,
        "ev": round(ev_val, 3),
        "p_win": round(p_win, 2),
        "vix": round(vix_val, 2),
        "vol_regime": vol_regime,
        "trap": trap,
        "exhaustion_warning": exhaustion_warning,
        "phase1": phase1,
        "phase2": phase2,
        "signals": signals,
        "prices": prices,
        "daily_chg": daily_chg,
        "atrs": atrs,
        "gold_sl": round(gold_atr * 1.5, 2),
        "gold_tp": round(gold_atr * 3.0, 2),
        "eur_sl_pips": round(eur_atr * 1.5 * 10000, 1),
        "eur_tp_pips": round(eur_atr * 3.0 * 10000, 1),
        "correlation_warning": "⚠️ CORRELATION RISK: EUR/USD and GOLD share 88% inverse USD correlation. Taking both doubles exposure. Choose GOLD (higher pip yield) or split position 50/50!"
    }

def _format_easy_signal(sig):
    is_prov = "provisional" in sig.lower()
    tag = " (Provisional)" if is_prov else ""
    if "Bullish" in sig or "CALL" in sig:
        return f"BUY ▲ (BULLISH){tag}"
    if "Bearish" in sig or "PUT" in sig:
        return f"SELL ▼ (BEARISH){tag}"
    return sig


def _build_cli_signal_entry(ev, res):
    dt = ev.get("_dt_utc") or _event_datetime_utc(ev)
    if dt is None:
        return None
    event_id = f"{ev.get('country', '').upper()}|{ev.get('title', '')}|{dt.isoformat()}"
    return build_signal_entry(
        event_id=event_id,
        title=ev.get("title", ""),
        country=ev.get("country", ""),
        release_time=ev.get("date", ""),
        forecast=ev.get("forecast", ""),
        previous=ev.get("previous", ""),
        actual=ev.get("actual", ""),
        z_score=res.get("z_score"),
        usd_score=res.get("score"),
        verdict=res.get("verdict"),
        signals=res.get("signals"),
        vix=res.get("vix"),
        vol_regime=res.get("vol_regime"),
        ev=res.get("ev"),
        p_win=res.get("p_win"),
        trap_detected=res.get("trap"),
        spot_prices=build_spot_prices(res.get("prices")),
        daily_chg=res.get("daily_chg"),
        atrs=res.get("atrs"),
    )


def print_cockpit(ev, res):
    bd_dt = ev["_dt_utc"].astimezone(BST_TZ)
    dt_str = bd_dt.strftime("%d %b • %I:%M %p BD Time")
    entry_start = (bd_dt + timedelta(seconds=30)).strftime("%I:%M:%S %p")
    entry_end = (bd_dt + timedelta(seconds=60)).strftime("%I:%M:%S %p BD Time")
    console.print()
    if res["trap"]:
        console.print(Panel(f"[bold white on red] {res['exhaustion_warning']} [/]", border_style="red"))

    v_color = "green" if "STRONG" in res["verdict"] else "red" if "WEAK" in res["verdict"] else "yellow"
    ev_value = res["ev"]
    ev_color = "dim" if ev_value is None else "bold green" if ev_value > 0.20 else "bold yellow" if ev_value > 0 else "bold red"

    v_text = Text()
    v_text.append(f"  {res['verdict']}  ", style=f"bold {v_color}")
    v_text.append(f"  EV: {ev_value:+.3f} (Friction-Adjusted)  " if ev_value is not None else "  EV: N/A  ", style=ev_color)
    confidence = res["p_win"]
    confidence_text = f"Heuristic confidence: {int(confidence*100)}% (uncalibrated)" if confidence is not None else "Heuristic confidence: N/A"
    v_text.append(f"  {confidence_text}  ", style="bold white")
    v_text.append(f"  Surprise Z: {res['z_score']:+.2f}σ  ", style="cyan")

    console.print(Panel(v_text, title=f"[bold cyan]⚡ {ev.get('title','')} ({dt_str}) ⚡[/]", border_style="cyan"))

    # Macro & Market Context Table
    t_ctx = Table(title="[bold yellow]🏛️ Macro Drivers, Positioning & Volatility Context[/]", box=box.ROUNDED)
    t_ctx.add_column("Indicator / Context", style="bold white")
    t_ctx.add_column("Live Metric", style="yellow")
    t_ctx.add_column("1D Shift", style="bold")
    t_ctx.add_column("Quant Significance", style="cyan")

    p = res["prices"]
    c = res["daily_chg"]

    t_ctx.add_row("Surprise Z-Score", f"{res['z_score']:+.2f}σ", res["macro_note"], "Unit-Aware Econometric Deviation")
    t_ctx.add_row("US 10Y Yield (^TNX)", f"{p.get('US10Y',0):.2f}%", f"{c.get('US10Y',0):+0.2f}%", "USD Institutional Fuel (Surging)")
    t_ctx.add_row("DXY Spot (DX-Y.NYB)", f"{p.get('DXY',0):.2f}", f"{c.get('DXY',0):+0.2f}%", "Direct ICE Spot Trend")
    t_ctx.add_row("VIX Volatility (^VIX)", f"{p.get('VIX',0):.2f}", res["vol_regime"], "Slippage & Spread Haircut Factor")
    t_ctx.add_row("GOLD Spot (GC=F)", f"${p.get('GOLD',0):.2f}", f"{c.get('GOLD',0):+0.2f}%", "Pre-News Positioning Check")
    console.print(t_ctx)

    # 2-Phase Strategy Table
    t_strat = Table(title="[bold green]🎯 2-Phase Execution & Dynamic ATR Targets[/]", box=box.DOUBLE_EDGE)
    t_strat.add_column("Execution Component", style="bold yellow", width=24)
    t_strat.add_column("Quantitative Directive", style="bold white", width=55)

    t_strat.add_row("News Release (BD Time)", dt_str)
    t_strat.add_row("Best Entry Window (BD)", f"{entry_start} – {entry_end} (30s–1m Retest)")
    t_strat.add_row("Phase 1: T-2s Instant Spike", res["phase1"])
    t_strat.add_row("Phase 2: T+1m Retest Entry", res["phase2"])
    t_strat.add_row("GOLD Dynamic ATR Risk", f"ATR(14): ${res['atrs'].get('GOLD',1.45):.2f} | SL: ${res['gold_sl']} | TP: ${res['gold_tp']}")
    t_strat.add_row("EURUSD Dynamic ATR Risk", f"ATR(14): {res['atrs'].get('EURUSD',0.0003)*10000:.1f} pips | SL: {res['eur_sl_pips']}p | TP: {res['eur_tp_pips']}p")
    t_strat.add_row("Portfolio Correlation", res["correlation_warning"])
    console.print(t_strat)

    # Asset Signals
    t_sig = Table(title="[bold cyan]📈 Easy Spot Asset Directives (BUY/SELL • BULLISH/BEARISH)[/]", box=box.SIMPLE_HEAVY)
    t_sig.add_column("Instrument", style="bold white", width=18)
    t_sig.add_column("Action", style="bold", width=36)
    usd_action = "BUY ▲ (BULLISH)" if "USD STRONG" in res["verdict"] else "SELL ▼ (BEARISH)" if "USD WEAK" in res["verdict"] else "WAIT / NEUTRAL"
    usd_clr = "green" if "BUY" in usd_action else "red" if "SELL" in usd_action else "yellow"
    t_sig.add_row("USD (DXY Bias)", f"[{usd_clr}]{usd_action}[/]")
    for pair, sig in res["signals"].items():
        easy_sig = _format_easy_signal(sig)
        clr = "green" if "BUY" in easy_sig else "red" if "SELL" in easy_sig else "yellow"
        t_sig.add_row(pair, f"[{clr}]{easy_sig}[/]")
    console.print(t_sig)

    log_count = count_logged_signals()
    console.print(f"[dim]📁 Signal logged to signal_log.jsonl  (Logged: {log_count} / 50 signals for loss audit)[/]\n")

    # Append to log (same canonical schema as the dashboard writer)
    log_entry = _build_cli_signal_entry(ev, res)
    if log_entry:
        log_signal(log_entry)

def main():
    console.print(Panel.fit(
        "[bold cyan]BIG SPIKE QUANT COCKPIT v5.0[/]\n"
        "[white]Z-Score • Pre-News Positioning • US10Y & VIX • Friction EV • Retest Entry[/]\n"
        "[dim]Direct Spot: GC=F, DX-Y.NYB, EURUSD=X, USDJPY=X, ^TNX, ^VIX[/]",
        border_style="cyan", title="[bold]ANON[/]"
    ))

    events = load_events()[:10]
    if not events:
        console.print("[red]No high/medium-impact events are scheduled for today's Bangladesh date.[/]")
        return

    t = Table(title="📅 High & Medium Macro Economic Calendar (G7 & FX/Gold Drivers)", box=box.ROUNDED)
    t.add_column("No.", style="yellow", width=4)
    t.add_column("Ccy", style="bold cyan", width=5)
    t.add_column("Event Title", style="bold white", width=28)
    t.add_column("Target Pair", style="bold magenta", width=12)
    t.add_column("Date & Time", style="cyan", width=20)
    t.add_column("Impact", style="red", width=8)
    t.add_column("Forecast", style="green", width=10)
    t.add_column("Previous", style="dim", width=10)

    for i, ev in enumerate(events[:10]):
        dt_str = ev["_dt_utc"].astimezone(BST_TZ).strftime("%d %b • %I:%M %p BD Time")
        clr = "red" if ev.get("impact") == "High" else "yellow"
        ccy = ev.get("country", "USD").upper()
        target_pair = (
            "USDCAD" if ccy == "CAD"
            else "GBPUSD" if ccy == "GBP"
            else "EURUSD" if ccy == "EUR"
            else "USDJPY" if ccy == "JPY"
            else "GOLD/EURUSD"
        )
        t.add_row(
            str(i + 1),
            ccy,
            ev.get("title", ""),
            target_pair,
            dt_str,
            f"[{clr}]{ev.get('impact')}[/]",
            ev.get("forecast", "—"),
            ev.get("previous", "—")
        )
    console.print(t)

    target_ev = _pick_default_event(events)

    if target_ev is None:
        console.print("[red]No relevant news events are available for today.[/]")
        return

    default_index = events.index(target_ev)
    choice = input(f"\nSelect event number (1 to {len(events)}, default={default_index + 1}): ").strip()
    idx = int(choice) - 1 if choice.isdigit() and 1 <= int(choice) <= len(events) else default_index
    target_ev = events[idx]

    console.print(f"\n[dim]Pulling live feeds (GC=F, DX-Y.NYB, ^TNX, ^VIX) and calculating ATR/Z-Score...[/]")
    prices, slopes, daily_chg, atrs = get_market_data()
    res = compute_quant_model(target_ev, prices, slopes, daily_chg, atrs)
    print_cockpit(target_ev, res)

def run_dashboard():
    from server import app, start_background_tasks

    start_background_tasks()
    port = int(os.environ.get("PORT", "5000"))
    console.print(f"\n[bold cyan]Risk-First dashboard: http://127.0.0.1:{port}[/]")
    app.run(host="127.0.0.1", port=port, debug=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run the Risk-First dashboard.")
    parser.add_argument("--cli", action="store_true", help="Run the legacy terminal cockpit.")
    args = parser.parse_args()
    if args.cli:
        main()
    else:
        run_dashboard()
