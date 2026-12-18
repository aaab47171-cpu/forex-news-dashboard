"""
╔══════════════════════════════════════════════════════════════════════════════╗
║   BIG SPIKE QUANTITATIVE PRO PORTAL v5.0 — WALL STREET SPEC                  ║
║   Surprise Z-Score | Pre-News Positioning Exhaustion | US10Y & VIX           ║
║   Friction-Adjusted EV | Dynamic ATR | Double-Risk Correlation Control       ║
║   Author: ANON                                                               ║
╚══════════════════════════════════════════════════════════════════════════════╝
"""

import os, sys, time, json, math, threading, hmac, re
from datetime import datetime, timezone, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
from flask import Flask, jsonify, render_template_string, request, send_file
import requests
import yfinance as yf
import numpy as np
import pandas as pd
from risk_engine import (
  _number,
  assess_direction_confirmation,
  calculate_position_size,
  classify_dxy_trend,
  evaluate_preflight,
  ledger_gate,
  manage_paper_positions,
  new_ledger,
  open_paper_position,
  paper_contract,
  paper_equity,
)
from market_intel import (
  combine_fundamental_technical,
  compute_technical_snapshot,
  fetch_live_news_feeds,
)
from signal_log import append_signal_entry, build_signal_entry, build_spot_prices
from spike_radar import compute_spike_radar
from news_playbook import DEFAULT_SETTINGS as PLAYBOOK_DEFAULT_SETTINGS, compute_news_playbook, parse_settings
from manipulation import compute_manipulation_watch
import alerts
import push


def load_local_env():
  """Read KEY=VALUE pairs from a local, git-ignored .env without overriding env vars."""
  env_file = Path(__file__).resolve().parent / ".env"
  try:
    lines = env_file.read_text(encoding="utf-8").splitlines()
  except OSError:
    return
  for raw in lines:
    line = raw.strip()
    if not line or line.startswith("#") or "=" not in line:
      continue
    key, value = line.split("=", 1)
    key = key.strip()
    value = value.strip().strip('"').strip("'")
    if key and key not in os.environ:
      os.environ[key] = value


load_local_env()

app = Flask(__name__)

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("APP_DATA_DIR", str(BASE_DIR)))
DATA_DIR.mkdir(parents=True, exist_ok=True)
CACHE_FILE = DATA_DIR / "calendar_cache.json"
LOG_FILE = DATA_DIR / "signal_log.jsonl"
PAPER_STATE_FILE = DATA_DIR / "paper_trading_state.json"
PUSH_KEYS_FILE = DATA_DIR / "push_keys.json"
PUSH_SUBS_FILE = DATA_DIR / "push_subscriptions.json"
DEFAULT_PAPER_BALANCE = 10_000.0
PAPER_SYMBOLS = {"EURUSD", "USDJPY", "GOLD", "USDCAD"}

FF_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
TV_CALENDAR_URL = "https://economic-calendar.tradingview.com/events"
TV_COUNTRY_TO_FF = {"US": "USD", "CA": "CAD", "EU": "EUR", "GB": "GBP", "JP": "JPY", "AU": "AUD"}
UK_TZ = ZoneInfo("Europe/London")
BST_TZ = ZoneInfo("Asia/Dhaka")

# Direct Spot & Institutional Drivers (No ETF proxies!)
PAIRS = {
    "EURUSD": "EURUSD=X",
    "GOLD"  : "GC=F",       # CME Gold Spot / Continuous Futures
    "USDJPY": "USDJPY=X",
    "USDCAD": "USDCAD=X",   # USD/CAD Spot (for CAD CPI / BoC events)
    "DXY"   : "DX-Y.NYB",   # ICE US Dollar Index Spot
    "US10Y" : "^TNX",       # CBOE 10-Year US Treasury Yield
    "VIX"   : "^VIX"        # CBOE Volatility Index
}

HISTORICAL_SURPRISE_STD = {
    "CORE CPI": 0.10,       # 0.10% for Core CPI m/m
    "CPI": 0.12,            # 0.12% surprise std dev for CPI m/m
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

# ── Global Cache State ──────────────────────────────────────────────────────
g_events = []
g_all_calendar = []
g_prices = {name: 0.0 for name in PAIRS}
g_slopes = {name: 0.0 for name in PAIRS}
g_window_moves = {name: None for name in PAIRS}
g_daily_chg = {name: 0.0 for name in PAIRS}
g_atrs = {"GOLD": 1.45, "EURUSD": 0.0003, "USDJPY": 0.04, "USDCAD": 0.0004}
g_liquidity = {name: {"volume_ratio": None, "vwap": None, "price_vs_vwap": None} for name in PAIRS}
g_candles = {name: [] for name in PAIRS}
g_price_updated_at = {name: None for name in PAIRS}
g_dxy_trends = {"1h": {"trend": "unavailable", "change_percent": None}, "4h": {"trend": "unavailable", "change_percent": None}}
g_dxy_updated_at = None
g_calendar_updated_at = None
g_last_price_fetch = 0
g_last_tech_fetch = 0
g_market_updated_at = None
g_technicals = {name: {"rsi_14": None, "ema_20": None, "ema_50": None, "support": None, "resistance": None, "tech_bias": "NEUTRAL", "summary": "Syncing 15m technicals..."} for name in PAIRS}
g_live_news = {"headlines": [], "feed_status": {}, "overall_sentiment": "SYNCING...", "updated_at": None}
g_cache_lock = threading.Lock()
g_calendar_file_lock = threading.Lock()
g_paper_lock = threading.RLock()
g_log_lock = threading.Lock()
g_logged_event_ids = set()
g_log_ids_loaded = False
g_paper_ledger = None
g_background_lock = threading.Lock()
g_background_started = False
g_alert_lock = threading.Lock()
g_alert_tracker = {}

def load_paper_ledger():
  try:
    with open(PAPER_STATE_FILE, "r", encoding="utf-8") as state_file:
      state = json.load(state_file)
    if isinstance(state, dict) and "balance" in state and "positions" in state:
      return state
  except (OSError, json.JSONDecodeError):
    pass
  return new_ledger(DEFAULT_PAPER_BALANCE, datetime.now(timezone.utc))

def ensure_paper_ledger():
  global g_paper_ledger
  if g_paper_ledger is None:
    g_paper_ledger = load_paper_ledger()
    if not PAPER_STATE_FILE.exists():
      save_paper_ledger()
  return g_paper_ledger

def save_paper_ledger():
  temporary_path = PAPER_STATE_FILE.with_suffix(".tmp")
  with open(temporary_path, "w", encoding="utf-8") as state_file:
    json.dump(g_paper_ledger, state_file, indent=2)
  os.replace(temporary_path, PAPER_STATE_FILE)

def _series_values(frame, column):
  values = frame[column]
  if isinstance(values, pd.DataFrame):
    values = values.iloc[:, 0]
  return values.dropna()

def fetch_dxy_trends():
  try:
    frame = yf.download(PAIRS["DXY"], period="5d", interval="1h", progress=False, auto_adjust=True)
    if frame is None or frame.empty:
      raise ValueError("DXY hourly data is unavailable.")
    closes = _series_values(frame, "Close").to_numpy(dtype=float)
    return {
      "1h": classify_dxy_trend(closes[-2:].tolist()),
      "4h": classify_dxy_trend(closes[-5:].tolist()),
    }
  except Exception:
    return {"1h": {"trend": "unavailable", "change_percent": None}, "4h": {"trend": "unavailable", "change_percent": None}}

def paper_status(now=None):
  now = now or datetime.now(timezone.utc)
  with g_paper_lock:
    ledger = ensure_paper_ledger()
    before = json.dumps(ledger, sort_keys=True)
    closed = manage_paper_positions(ledger, g_prices, now)
    equity = paper_equity(ledger, g_prices)
    blockers = ledger_gate(ledger, now, equity)
    if json.dumps(ledger, sort_keys=True) != before:
      save_paper_ledger()
    start_balance = float(ledger.get("day_start_balance", ledger["balance"]))
    daily_pnl = equity - start_balance
    return {
      "mode": "paper",
      "balance": round(float(ledger["balance"]), 2),
      "equity": round(equity, 2),
      "day_start_balance": round(start_balance, 2),
      "daily_pnl": round(daily_pnl, 2),
      "daily_return_percent": round(daily_pnl / start_balance * 100, 2) if start_balance else 0,
      "consecutive_losses": int(ledger.get("consecutive_losses", 0)),
      "cooldown_until": ledger.get("cooldown_until"),
      "halt_until": ledger.get("halt_until"),
      "gate_reasons": blockers,
      "positions": list(ledger.get("positions", [])),
      "closed_trades": list(ledger.get("closed_trades", []))[-20:],
      "recently_closed": closed,
    }

def background_paper_monitor():
  while True:
    try:
      refresh_prices_if_needed()
      paper_status()
    except Exception as error:
      print(f"[Paper monitor] {error}")
    time.sleep(5)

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
        print(f"[Log error] {e}")
        return False

def _load_logged_event_ids():
    ids = set()
    if not LOG_FILE.exists():
        return ids
    try:
        with open(LOG_FILE, "r", encoding="utf-8") as log_file:
            for line in log_file:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(entry, dict) and entry.get("event_id"):
                    ids.add(entry["event_id"])
    except OSError:
        pass
    return ids

def _ensure_logged_event_ids():
    global g_log_ids_loaded
    if g_log_ids_loaded:
        return
    with g_log_lock:
        if g_log_ids_loaded:
            return
        g_logged_event_ids.update(_load_logged_event_ids())
        g_log_ids_loaded = True

def _log_new_actual(ev, analysis, prices=None, daily_chg=None, atrs=None):
    """Append one signal entry the first time an event's actual release is seen."""
    if not ev or not str(ev.get("actual", "")).strip():
        return False
    event_id = ev.get("event_id")
    if not event_id:
        return False
    _ensure_logged_event_ids()
    with g_log_lock:
        if event_id in g_logged_event_ids:
            return False
        entry = build_signal_entry(
            event_id=event_id,
            title=ev.get("title", ""),
            country=ev.get("country", ""),
            release_time=ev.get("date", ""),
            forecast=ev.get("forecast", ""),
            previous=ev.get("previous", ""),
            actual=ev.get("actual", ""),
            z_score=analysis.get("z_score"),
            usd_score=analysis.get("usd_score"),
            verdict=analysis.get("usd_verdict"),
            signals=analysis.get("signals"),
            vix=analysis.get("vix"),
            vol_regime=analysis.get("vol_regime"),
            ev=analysis.get("ev"),
            p_win=analysis.get("p_win"),
            trap_detected=analysis.get("trap_detected"),
            spot_prices=build_spot_prices(prices),
            daily_chg=daily_chg,
            atrs=atrs,
        )
        if not log_signal(entry):
            return False
        g_logged_event_ids.add(event_id)
        return True

def count_logged_signals():
    if not LOG_FILE.exists(): return 0
    try:
        with open(LOG_FILE, "r", encoding="utf-8") as f:
            return sum(1 for line in f if line.strip())
    except:
        return 0

def _event_datetime(event):
      try:
          return datetime.fromisoformat(event.get("date", "").replace("Z", "+00:00")).astimezone(timezone.utc)
      except (AttributeError, ValueError):
          return None

def _event_key(event):
      event_time = _event_datetime(event)
      if event_time is None:
          return None
      return (event.get("country", "").upper(), event.get("title", ""), event_time.isoformat())

def _pick_target_event(events, now):
    """Default to the next upcoming event, else the latest released event with an actual."""
    upcoming = [ev for ev in events if ev["_dt_utc"] >= now]
    if upcoming:
        return upcoming[0]
    released = [
        ev for ev in events
        if ev["_dt_utc"] < now and str(ev.get("actual", "")).strip()
    ]
    if released:
        return max(released, key=lambda ev: ev["_dt_utc"])
    return None

def _canonical_event_title(title):
    """Normalize Forex Factory and TradingView titles to one comparison key."""
    raw = str(title or "").lower()
    raw = raw.replace("m/m", "mom").replace("y/y", "yoy").replace("q/q", "qoq")
    raw = raw.replace("3m/y", "3moy")
    raw = raw.replace("french", "france").replace("german", "germany")
    key = re.sub(r"[^a-z0-9]+", "", raw)
    if not key:
        return ""
    if "retail" in key and "sales" in key:
        if "core" in key or "exautos" in key:
            if "yoy" in key:
                return "coreretailsalesyoy"
            if "mom" in key:
                return "coreretailsalesmom"
    if "cpi" in key or "inflationrate" in key:
        period = "yoy" if "yoy" in key else ("mom" if "mom" in key else "")
        ignored = ("nsa", "seasonally", "cleveland", "real", "cpiw")
        if period and not any(word in key for word in ignored):
            return ("cpicore" if "core" in key else "cpi") + period
    if "averageearnings" in key:
        if "excluding" in key or "excl" in key:
            return "avgearningsexbonus"
        if "3m" in key:
            return "avgearnings3m"
    if "mainrefinancingrate" in key or "ecbinterestratedecision" in key:
        return "ecbmainrate"
    if key == "interestrate" or any(
        token in key
        for token in (
            "officialbankrate", "federalfundsrate", "overnightrate",
            "cashrate", "bojpolic", "policyrate",
        )
    ):
        return "policyrate"
    if "phillyfedmanufacturingindex" in key or "philadelphiafedmanufacturingindex" in key:
        return "phillyfedmfg"
    if "nonfarm" in key and ("employmentchange" in key or "payrolls" in key):
        return "nonfarmpayrolls"
    if "initialjoblessclaims" in key or "unemploymentclaims" in key:
        return "joblessclaims"
    if "pmi" in key:
        key = key.replace("spglobal", "").replace("flash", "")
        key = key.replace("prelim", "").replace("prel", "").replace("final", "")
    return key


def _tv_actual_text(tv_event, ff_event=None):
    """Format a TradingView actual value using the FF event's units/scale."""
    actual = tv_event.get("actual")
    if actual is None or actual == "":
        return ""
    if isinstance(actual, str):
        text = actual.strip()
        if text.endswith("%"):
            return text
        try:
            num = float(text.replace(",", ""))
        except ValueError:
            return text
    else:
        try:
            num = float(actual)
        except (TypeError, ValueError):
            return ""
    if not math.isfinite(num):
        return ""
    unit = str(tv_event.get("unit") or "").strip()
    if unit == "%":
        return f"{num:g}%"
    if unit in {"K", "M", "B"}:
        return f"{num:g}{unit}"
    suffix = ""
    ref = " ".join(str((ff_event or {}).get(k, "")) for k in ("forecast", "previous")).upper()
    if re.search(r"[KMB]\b", ref):
        ff_ref = _number((ff_event or {}).get("forecast") or (ff_event or {}).get("previous") or "")
        tv_ref = tv_event.get("forecast") or tv_event.get("previous")
        try:
            tv_ref_num = float(tv_ref) if tv_ref not in (None, "") else None
        except (TypeError, ValueError):
            tv_ref_num = None
        if ff_ref is not None and tv_ref_num:
            ratio = abs(ff_ref / tv_ref_num)
            if 100 <= ratio <= 1e4:
                suffix = "K"
            elif 1e5 <= ratio <= 1e7:
                suffix = "M"
            elif 1e8 <= ratio <= 1e10:
                suffix = "B"
    return f"{num:g}{suffix}"


def sync_tradingview_actuals(events, now=None):
    """Fill missing FF 'actual' values from TradingView's public calendar API."""
    now = now or datetime.now(timezone.utc)
    start = (now - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    end = (now + timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    try:
        response = requests.get(
            TV_CALENDAR_URL,
            params={"from": start, "to": end, "countries": "US,CA,EU,GB,JP,AU"},
            timeout=12,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                "Origin": "https://www.tradingview.com",
                "Referer": "https://www.tradingview.com/",
            },
        )
        if response.status_code != 200:
            return 0
        payload = response.json()
    except Exception:
        return 0
    rows = payload.get("result") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return 0
    index = {}
    for tv in rows:
        if not isinstance(tv, dict) or tv.get("actual") in (None, ""):
            continue
        country = TV_COUNTRY_TO_FF.get(str(tv.get("country", "")).upper())
        if not country:
            continue
        try:
            dt = datetime.fromisoformat(str(tv.get("date", "")).replace("Z", "+00:00")).astimezone(timezone.utc)
        except ValueError:
            continue
        canon = _canonical_event_title(tv.get("title"))
        if not canon:
            continue
        index[(country, dt.strftime("%Y-%m-%dT%H:%M"), canon)] = tv
    updated = 0
    for event in events:
        if str(event.get("actual", "")).strip():
            continue
        dt = _event_datetime(event)
        canon = _canonical_event_title(event.get("title"))
        if dt is None or not canon:
            continue
        key = (str(event.get("country", "")).upper(), dt.strftime("%Y-%m-%dT%H:%M"), canon)
        tv = index.get(key)
        if not tv:
            continue
        actual_text = _tv_actual_text(tv, event)
        if actual_text:
            event["actual"] = actual_text
            event["actual_source"] = "TradingView"
            updated += 1
    return updated


def _merge_calendar_events(existing, incoming):
      merged = {}
      for event in [*existing, *incoming]:
          key = _event_key(event)
          if key is None:
              continue
          previous = merged.get(key, {})
          combined = {**previous, **event}
          for field in ("actual", "forecast", "previous"):
              if not combined.get(field) and previous.get(field):
                  combined[field] = previous[field]
          merged[key] = combined
      return list(merged.values())

def load_cached_calendar():
    global g_events, g_all_calendar, g_calendar_updated_at
    events_raw = []
    calendar_updated_at = None

    if CACHE_FILE.exists():
        try:
            with open(CACHE_FILE, "r", encoding="utf-8") as f:
                cached_data = json.load(f)
                if isinstance(cached_data, list):
                    events_raw = cached_data
                    calendar_updated_at = datetime.fromtimestamp(CACHE_FILE.stat().st_mtime, timezone.utc)
        except Exception:
            pass

    now_bst = datetime.now(BST_TZ)
    parsed = []
    all_cal = []

    TRACKED_COUNTRIES = {"USD", "CAD", "EUR", "GBP", "JPY", "AUD"}

    for ev in events_raw:
        country = ev.get("country", "").upper()
        if country in TRACKED_COUNTRIES:
            try:
                dt = _event_datetime(ev)
                if dt is None:
                    continue
                item = {**ev, "country": country, "_dt_utc": dt, "event_id": f"{country}|{ev.get('title', '')}|{dt.isoformat()}"}
                all_cal.append(item)
                if ev.get("impact") in ["High", "Medium"]:
                    if dt.astimezone(BST_TZ).date() == now_bst.date():
                        parsed.append(item)
            except Exception:
                continue

    impact_rank = {"High": 0, "Medium": 1}
    parsed.sort(key=lambda x: (x["_dt_utc"], impact_rank.get(x.get("impact"), 2)))
    all_cal.sort(key=lambda x: x["_dt_utc"])

    with g_cache_lock:
        g_events = parsed
        g_all_calendar = all_cal
        g_calendar_updated_at = calendar_updated_at

def background_calendar_sync():
    while True:
        try:
            r = requests.get(FF_URL, timeout=10, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
            if r.status_code == 200:
                raw_data = r.json()
                if isinstance(raw_data, list) and raw_data:
                    with g_calendar_file_lock:
                        existing_data = []
                        if CACHE_FILE.exists():
                            try:
                                with open(CACHE_FILE, "r", encoding="utf-8") as f:
                                    cached_data = json.load(f)
                                    if isinstance(cached_data, list):
                                        existing_data = cached_data
                            except Exception:
                                pass
                        merged_data = _merge_calendar_events(existing_data, raw_data)
                        try:
                            sync_tradingview_actuals(merged_data)
                        except Exception:
                            pass
                        cutoff = datetime.now(timezone.utc) - timedelta(days=14)
                        pruned_data = [
                            ev for ev in merged_data
                            if (_event_datetime(ev) or cutoff) >= cutoff
                        ]
                        with open(CACHE_FILE, "w", encoding="utf-8") as f:
                            json.dump(pruned_data, f, indent=2)
                    load_cached_calendar()
        except Exception:
            pass
        time.sleep(900)


def background_actual_sync():
    """Refresh released actual numbers every minute for timely post-news plans."""
    while True:
        try:
            with g_calendar_file_lock:
                if CACHE_FILE.exists():
                    with open(CACHE_FILE, "r", encoding="utf-8") as f:
                        cached_data = json.load(f)
                    if isinstance(cached_data, list):
                        updated = sync_tradingview_actuals(cached_data)
                        if updated:
                            with open(CACHE_FILE, "w", encoding="utf-8") as f:
                                json.dump(cached_data, f, indent=2)
                            load_cached_calendar()
        except Exception:
            pass
        time.sleep(60)


def background_news_sync():
    global g_live_news
    while True:
        try:
            g_live_news = fetch_live_news_feeds(limit=12)
        except Exception:
            pass
        time.sleep(600)


def build_live_playbook(now=None, settings=None):
    """Compute the playbook outside a request so alerts can run headless."""
    now = now or datetime.now(timezone.utc)
    with g_cache_lock:
        events = list(g_events)
    target_ev = _pick_target_event(events, now)
    return compute_news_playbook(
        target_ev,
        now,
        prices=g_prices,
        atrs=g_atrs,
        window_moves=g_window_moves,
        technicals=g_technicals,
        daily_chg=g_daily_chg,
        dxy_trends=g_dxy_trends,
        vix=g_prices.get("VIX"),
        balance=DEFAULT_PAPER_BALANCE,
        settings=settings or dict(PLAYBOOK_DEFAULT_SETTINGS),
    )


def build_live_manipulation_watch(book, now=None):
    """Compute the post-release sweep/fakeout watch for the alert loop."""
    now = now or datetime.now(timezone.utc)
    event_dt = None
    event_time = book.get("event_time_utc")
    if event_time:
        try:
            event_dt = datetime.fromisoformat(event_time)
        except ValueError:
            event_dt = None
    event = {"event_id": book.get("event_id"), "_dt_utc": event_dt}
    directions = {row["symbol"]: row["direction"] for row in book.get("symbols", [])}
    return compute_manipulation_watch(
        event,
        now,
        candles=g_candles,
        prices=g_prices,
        atrs=g_atrs,
        directions=directions,
    )


def background_alert_loop():
    """Post to Discord and web push when the plan or the countdown changes."""
    notifier = alerts.DiscordNotifier(os.environ.get("DISCORD_WEBHOOK_URL"))
    while True:
        try:
            book = build_live_playbook()
            watch = build_live_manipulation_watch(book)
            reasons = []
            manip_reasons = []
            if book.get("event_id"):
                with g_alert_lock:
                    reasons = alerts.update_tracker(g_alert_tracker, book, time.time())
                    manip_reasons = alerts.update_manipulation_tracker(g_alert_tracker, watch)
            if reasons and (notifier.configured or push.PUSH_AVAILABLE):
                if notifier.configured:
                    notifier.send(alerts.build_discord_payload(book, reasons))
                push.notify_all(
                    PUSH_SUBS_FILE,
                    PUSH_KEYS_FILE,
                    alerts.build_push_payload(book, reasons),
                )
            if manip_reasons and (notifier.configured or push.PUSH_AVAILABLE):
                if notifier.configured:
                    notifier.send(alerts.build_discord_manipulation_payload(book, watch, manip_reasons))
                push.notify_all(
                    PUSH_SUBS_FILE,
                    PUSH_KEYS_FILE,
                    alerts.build_push_manipulation_payload(book, watch, manip_reasons),
                )
        except Exception:
            pass
        time.sleep(10)

def refresh_prices_if_needed():
    global g_prices, g_slopes, g_window_moves, g_daily_chg, g_atrs, g_liquidity, g_candles, g_price_updated_at, g_dxy_trends, g_dxy_updated_at, g_last_price_fetch, g_last_tech_fetch, g_market_updated_at, g_technicals
    now_ts = time.time()
    if now_ts - g_last_price_fetch < 30:
        return

    g_last_price_fetch = now_ts
    fetch_tech = (now_ts - g_last_tech_fetch) >= 120
    if fetch_tech:
        g_last_tech_fetch = now_ts
    updated = False
    for name, sym in PAIRS.items():
        try:
            df_1m = yf.download(sym, period="1d", interval="1m", progress=False, auto_adjust=True)
            if df_1m is not None and not df_1m.empty:
                col_1m = df_1m["Close"] if "Close" in df_1m.columns else df_1m.iloc[:, 0]
                val = col_1m.dropna().iloc[-1]
                g_prices[name] = float(val.iloc[0]) if hasattr(val, "iloc") else float(val)
                g_price_updated_at[name] = datetime.now(timezone.utc).isoformat()
                updated = True

                try:
                  close_values = _series_values(df_1m, "Close").astype(float)
                  volume_values = _series_values(df_1m, "Volume").astype(float)
                  high_values = _series_values(df_1m, "High").astype(float)
                  low_values = _series_values(df_1m, "Low").astype(float)
                  candles = pd.concat(
                    [close_values.rename("close"), volume_values.rename("volume"), high_values.rename("high"), low_values.rename("low")],
                    axis=1,
                  ).dropna()
                  typical = (candles["high"] + candles["low"] + candles["close"]) / 3.0
                  total_volume = float(candles["volume"].sum())
                  current_volume = float(candles["volume"].iloc[-1])
                  average_volume = float(candles["volume"].iloc[-21:-1].mean()) if len(candles) >= 7 else 0.0
                  volume_ratio = current_volume / average_volume if average_volume > 0 else None
                  vwap = float((typical * candles["volume"]).sum() / total_volume) if total_volume > 0 else None
                  last_price = float(candles["close"].iloc[-1])
                  price_vs_vwap = "at" if vwap and abs(last_price - vwap) / vwap < 0.00001 else "above" if vwap and last_price > vwap else "below" if vwap else None
                  g_liquidity[name] = {"volume_ratio": volume_ratio, "vwap": vwap, "price_vs_vwap": price_vs_vwap}
                except Exception:
                  g_liquidity[name] = {"volume_ratio": None, "vwap": None, "price_vs_vwap": None}

                closes = col_1m.dropna().iloc[-10:].values.flatten().astype(float)
                if len(closes) >= 3:
                    x = np.arange(len(closes), dtype=float)
                    sl = float(np.polyfit(x, closes, 1)[0])
                    base = float(closes[0]) if float(closes[0]) != 0 else 1.0
                    g_slopes[name] = sl / base

                window_closes = col_1m.dropna().values.flatten().astype(float)[-11:]
                if len(window_closes) >= 2 and window_closes[0]:
                    g_window_moves[name] = round(
                        ((window_closes[-1] - window_closes[0]) / window_closes[0]) * 100.0, 4
                    )

                try:
                    ohlc = pd.concat(
                        [
                            _series_values(df_1m, "Open").rename("open"),
                            _series_values(df_1m, "High").rename("high"),
                            _series_values(df_1m, "Low").rename("low"),
                            _series_values(df_1m, "Close").rename("close"),
                        ],
                        axis=1,
                    ).dropna().tail(90)
                    stamps = pd.to_datetime(ohlc.index, utc=True)
                    g_candles[name] = [
                        {
                            "time": stamp.to_pydatetime(),
                            "open": float(values.open),
                            "high": float(values.high),
                            "low": float(values.low),
                            "close": float(values.close),
                        }
                        for stamp, values in zip(stamps, ohlc.itertuples(index=False))
                    ]
                except Exception:
                    pass

                if "High" in df_1m.columns and "Low" in df_1m.columns and "Close" in df_1m.columns:
                    high_s = _series_values(df_1m, "High").astype(float)
                    low_s = _series_values(df_1m, "Low").astype(float)
                    close_s = _series_values(df_1m, "Close").astype(float)
                    prev_close = close_s.shift(1)
                    tr = pd.concat([
                        high_s - low_s,
                        (high_s - prev_close).abs(),
                        (low_s - prev_close).abs(),
                    ], axis=1).max(axis=1)
                    atr_series = tr.rolling(14).mean().dropna()
                    if not atr_series.empty:
                        g_atrs[name] = float(atr_series.iloc[-1])

            df_1d = yf.download(sym, period="2d", interval="1d", progress=False)
            if df_1d is not None and len(df_1d) >= 2:
                col_1d = df_1d["Close"] if "Close" in df_1d.columns else df_1d.iloc[:, 0]
                p0 = float(col_1d.iloc[-2].iloc[0] if hasattr(col_1d.iloc[-2], "iloc") else col_1d.iloc[-2])
                p1 = float(col_1d.iloc[-1].iloc[0] if hasattr(col_1d.iloc[-1], "iloc") else col_1d.iloc[-1])
                if p0 > 0:
                    g_daily_chg[name] = round(((p1 - p0) / p0) * 100, 2)
                    updated = True

            if fetch_tech and name in ("GOLD", "EURUSD", "USDJPY", "USDCAD", "DXY"):
                df_15m = yf.download(sym, period="5d", interval="15m", progress=False, auto_adjust=True)
                g_technicals[name] = compute_technical_snapshot(df_15m)
        except Exception:
            pass
    dxy_trends = fetch_dxy_trends()
    if dxy_trends["1h"]["trend"] != "unavailable" and dxy_trends["4h"]["trend"] != "unavailable":
        g_dxy_trends = dxy_trends
        g_dxy_updated_at = datetime.now(timezone.utc).isoformat()
        updated = True
    if updated:
        g_market_updated_at = datetime.now(timezone.utc).isoformat()

def _impacted_markets_for_country(country):
    c = (country or "USD").upper()
    mapping = {
        "CAD": ["USDCAD", "EURCAD", "GBPCAD", "CADJPY"],
        "USD": ["GOLD", "EURUSD", "USDJPY", "USDCAD", "GBPUSD"],
        "EUR": ["EURUSD", "EURGBP", "EURJPY", "EURCAD"],
        "GBP": ["GBPUSD", "EURGBP", "GBPJPY", "GBPCAD"],
        "JPY": ["USDJPY", "EURJPY", "GBPJPY", "CADJPY"],
        "AUD": ["AUDUSD", "AUDJPY", "EURAUD", "AUDCAD"],
    }
    return mapping.get(c, ["GOLD", "EURUSD", "USDJPY", "USDCAD"])


def _compute_tech_fund_breakdown(country, is_inv, fc, prv_raw, act, z_score, prices, slopes, daily_chg):
    c = (country or "USD").upper()
    dxy_daily = daily_chg.get("DXY", 0.0)
    yield_daily = daily_chg.get("US10Y", 0.0)
    gold_daily = daily_chg.get("GOLD", 0.0)
    cad_daily = daily_chg.get("USDCAD", 0.0)

    # Technical score (-100 to +100): price action, daily % change, and 1H/4H slopes
    if c == "CAD":
        # For CAD, negative USDCAD daily change / slope means CAD is technically stronger
        tech_raw = (-cad_daily * 28.0) - (slopes.get("USDCAD", 0.0) * 1800.0) + (dxy_daily * 10.0)
    else:
        htf_score = (dxy_daily * 22.0) + (yield_daily * 14.0) - (gold_daily * 10.0)
        micro_score = (
            (slopes.get("DXY", 0.0) * 1800.0)
            - (slopes.get("EURUSD", 0.0) * 1400.0)
            - (slopes.get("GOLD", 0.0) * 1100.0)
            + (slopes.get("USDJPY", 0.0) * 1300.0)
        )
        tech_raw = (htf_score * 0.65) + (micro_score * 0.35)

    # Heuristic model score capped at 85: this is not a calibrated win probability.
    tech_pct = int(round(max(50.0, min(85.0, 50.0 + abs(tech_raw) * 0.85))))
    if tech_raw > 6.0:
        tech_bias = f"{c} Bullish"
    elif tech_raw < -6.0:
        tech_bias = f"{c} Bearish"
    else:
        tech_bias = "Neutral"

    # Fundamental score (-100 to +100): Actual vs Forecast (post-release) or Forecast vs Previous (pre-release)
    prv = _number(prv_raw)
    if act is not None and fc is not None:
        fund_raw = z_score * 22.0
    elif fc is not None and prv is not None:
        diff = fc - prv
        if is_inv:
            diff = -diff
        denom = max(abs(prv), 0.1)
        rel_shift = (diff / denom) * 100.0
        fund_raw = max(-45.0, min(45.0, rel_shift * 1.4))
    else:
        fund_raw = (yield_daily * 12.0) - (gold_daily * 8.0)

    fund_pct = int(round(max(50.0, min(85.0, 50.0 + abs(fund_raw) * 0.85))))
    if fund_raw > 5.0:
        fund_bias = f"{c} Bullish"
    elif fund_raw < -5.0:
        fund_bias = f"{c} Bearish"
    else:
        fund_bias = "Neutral"

    # Combined prediction %
    same_dir = (tech_raw > 6.0 and fund_raw > 5.0) or (tech_raw < -6.0 and fund_raw < -5.0)
    if same_dir:
        combined_pct = int(round(min(85.0, (tech_pct * 0.5 + fund_pct * 0.5) + 6.0)))
    else:
        combined_pct = int(round(tech_pct * 0.5 + fund_pct * 0.5))

    return {
        "score_is_heuristic": True,
        "technical_pct": tech_pct,
        "technical_bias": tech_bias,
        "fundamental_pct": fund_pct,
        "fundamental_bias": fund_bias,
        "combined_pct": combined_pct,
        "impacted_markets": _impacted_markets_for_country(c),
    }


def _compute_currency_strength(daily_chg, slopes):
    dxy = daily_chg.get("DXY", 0.0)
    eur = daily_chg.get("EURUSD", 0.0)
    jpy = -daily_chg.get("USDJPY", 0.0)
    cad = -daily_chg.get("USDCAD", 0.0)
    gbp = daily_chg.get("GBPUSD", eur * 0.85)
    aud = daily_chg.get("AUDUSD", eur * 0.75)

    def to_pct(val):
        return int(round(max(10.0, min(90.0, 50.0 + val * 22.0))))

    return {
        "USD": to_pct(dxy),
        "CAD": to_pct(cad + (slopes.get("USDCAD", 0.0) * -600.0)),
        "EUR": to_pct(eur + (slopes.get("EURUSD", 0.0) * 600.0)),
        "GBP": to_pct(gbp),
        "JPY": to_pct(jpy + (slopes.get("USDJPY", 0.0) * -600.0)),
        "AUD": to_pct(aud),
    }


def _compute_atr_trade_levels(pair, price, atr, bias_text):
    if not price or price <= 0 or not atr or atr <= 0:
        return None
    b = (bias_text or "").upper()
    if "BUY" in b or "BULLISH" in b:
        direction = "BUY"
        sl = price - (1.0 * atr)
        tp = price + (1.8 * atr)
    elif "SELL" in b or "BEARISH" in b:
        direction = "SELL"
        sl = price + (1.0 * atr)
        tp = price - (1.8 * atr)
    else:
        return {"pair": pair, "direction": "WAIT", "entry": price, "sl": None, "tp": None}
    dec = 2 if pair in ("GOLD", "USDJPY") else 4
    return {
        "pair": pair,
        "direction": direction,
        "entry": round(price, dec),
        "sl": round(sl, dec),
        "tp": round(tp, dec),
    }


def compute_institutional_quant(ev, prices, slopes, daily_chg, atrs, market_data_fresh=False):
    title = ev.get("title", "").upper() if ev else "HIGH-IMPACT NEWS"
    country = ev.get("country", "USD").upper() if ev else "USD"
    fc = _number(ev.get("forecast", "")) if ev else None
    act = _number(ev.get("actual", "")) if ev else None
    prv_raw = ev.get("previous", "") if ev else ""

    is_inv = any(k in title for k in INVERTED_METRICS)
    is_core = "CORE" in title
    is_speech = any(k in title for k in ["SPEAKS", "SPEECH", "TESTIFIES", "PRESS CONFERENCE"])

    # 1. Unit-Aware Surprise Z-Score
    sigma = get_historical_std(title)
    z_score = 0.0

    # HTF Drivers
    dxy_daily = daily_chg.get("DXY", 0.0)
    yield_daily = daily_chg.get("US10Y", 0.0)
    gold_daily = daily_chg.get("GOLD", 0.0)
    cad_daily = daily_chg.get("USDCAD", 0.0)

    # 3. VIX Volatility Regime & Friction Haircut
    vix_val = prices.get("VIX", 20.48)
    if not isinstance(vix_val, (int, float)) or not math.isfinite(vix_val) or vix_val <= 0:
        vol_regime = "VOLATILITY DATA UNAVAILABLE"
    elif vix_val > 22.0:
        vol_regime = "HIGH VOLATILITY / WIDE SPREAD REGIME"
    elif vix_val < 15.0:
        vol_regime = "LOW VOLATILITY / TIGHT REGIME"
    else:
        vol_regime = "NORMAL VOLATILITY REGIME"

    if not is_speech and (act is None or fc is None):
        release_dt = ev.get("_dt_utc") if ev else None
        if not isinstance(release_dt, datetime) and ev:
            release_dt = _event_datetime(ev)
        is_upcoming = release_dt is not None and release_dt > datetime.now(timezone.utc)
        has_market_data = (
            prices.get("DXY", 0.0) > 0
            and any(prices.get(name, 0.0) > 0 for name in ("US10Y", "GOLD", "EURUSD", "USDJPY", "USDCAD"))
        )
        if act is None and is_upcoming and market_data_fresh and has_market_data:
            htf_score = 0.0
            if dxy_daily > 0.15:
                htf_score += 25.0
            elif dxy_daily < -0.15:
                htf_score -= 25.0
            if yield_daily > 1.0:
                htf_score += 35.0
            elif yield_daily < -1.0:
                htf_score -= 35.0
            if gold_daily < -0.5:
                htf_score += 15.0
            elif gold_daily > 0.5:
                htf_score -= 15.0
            micro_score = (slopes.get("DXY", 0.0) * 2000) - (slopes.get("EURUSD", 0.0) * 1500) - (slopes.get("GOLD", 0.0) * 1200) + (slopes.get("USDJPY", 0.0) * 1400)
            market_score = (htf_score * 0.45) + (micro_score * 0.15)
            if market_score > 12:
                provisional_verdict = "PROVISIONAL MARKET BIAS: USD STRONG"
                theme = "bullish"
                signals = {
                    "GOLD": "Bearish bias (provisional)",
                    "EURUSD": "Bearish bias (provisional)",
                    "USDJPY": "Bullish bias (provisional)",
                    "USDCAD": "Bullish bias (provisional)",
                }
            elif market_score < -12:
                provisional_verdict = "PROVISIONAL MARKET BIAS: USD WEAK"
                theme = "bearish"
                signals = {
                    "GOLD": "Bullish bias (provisional)",
                    "EURUSD": "Bullish bias (provisional)",
                    "USDJPY": "Bearish bias (provisional)",
                    "USDCAD": "Bearish bias (provisional)",
                }
            else:
                provisional_verdict = "PROVISIONAL MARKET BIAS: NEUTRAL"
                theme = "neutral"
                signals = {
                    name: "No trade bias (mixed market context)"
                    for name in ("GOLD", "EURUSD", "USDJPY", "USDCAD")
                }
            provisional_note = (
                "Live USD market context only; this does not predict the upcoming news result."
            )
            return {
                "usd_verdict": provisional_verdict,
                "usd_score": round(market_score, 2),
                "z_score": 0.0,
                "macro_note": provisional_note,
                "theme": theme,
                "phase1_call": "Provisional market bias only; actual release data is not available.",
                "phase2_call": "Reassess after the release; no order is sent.",
                "signals": signals,
                "desk_insights": [
                    {
                        "pillar": "Pre-release market context",
                        "metric": f"DXY: {dxy_daily:+.2f}% | Gold: {gold_daily:+.2f}% | US10Y: {yield_daily:+.2f}%",
                        "verdict": "PROVISIONAL — NOT A NEWS RESULT PREDICTION",
                        "desc": provisional_note,
                    }
                ],
                "vix": round(vix_val, 2),
                "vol_regime": vol_regime,
            }

        awaiting_verdict = "AWAITING RELEASE DATA" if ev else "NO NEWS EVENT SELECTED"
        macro_note = "Actual and forecast are required; market context alone is not a news signal."
        signals = {
            "GOLD": "No trade bias (release data unavailable)",
            "EURUSD": "No trade bias (release data unavailable)",
            "USDJPY": "No trade bias (release data unavailable)",
            "USDCAD": "No trade bias (release data unavailable)",
        }
        return {
            "usd_verdict": awaiting_verdict,
            "usd_score": 0.0,
            "z_score": 0.0,
            "macro_note": macro_note,
            "theme": "neutral",
            "phase1_call": "No BUY/SELL prediction before actual and forecast are available.",
            "phase2_call": "Wait for release data; market context alone does not predict the news result.",
            "signals": signals,
            "desk_insights": [
                {
                    "pillar": "Actual vs forecast release",
                    "metric": "Unavailable",
                    "verdict": "WAITING FOR RELEASE DATA",
                    "desc": macro_note,
                }
            ],
            "vix": round(vix_val, 2),
            "vol_regime": vol_regime,
        }

    if country == "CAD" and not is_speech:
        # Canadian Dollar news (CPI, Employment, BoC Rate Decision)
        if act is not None and fc is not None:
            diff = act - fc
            z_score = diff / sigma
            if is_inv: z_score = -z_score
            macro_note = f"CAD Actual {act} vs FC {fc} (Z={z_score:+.2f}σ). Primary affected market: USD/CAD."
            if z_score > 0.4:
                cad_verdict = "CAD STRONG (USDCAD BEARISH)"
                theme = "bullish"
                phase1_call = "CAD inflation beat forecast -> Bank of Canada hawkish bias."
                phase2_call = "Look for USD/CAD bearish continuation on 30s-1m retest."
                signals = {
                    "USDCAD": "Bearish bias (CAD Rally)",
                    "GOLD": "Neutral (CAD specific)",
                    "EURUSD": "Neutral (CAD specific)",
                    "USDJPY": "Neutral (CAD specific)"
                }
            elif z_score < -0.4:
                cad_verdict = "CAD WEAK (USDCAD BULLISH)"
                theme = "bearish"
                phase1_call = "CAD inflation missed forecast -> Bank of Canada dovish bias."
                phase2_call = "Look for USD/CAD bullish continuation on 30s-1m retest."
                signals = {
                    "USDCAD": "Bullish bias (CAD Drop)",
                    "GOLD": "Neutral (CAD specific)",
                    "EURUSD": "Neutral (CAD specific)",
                    "USDJPY": "Neutral (CAD release)"
                }
            else:
                cad_verdict = "CAD NEUTRAL / INLINE"
                theme = "neutral"
                phase1_call = "Release in-line with consensus. No directional edge."
                phase2_call = "Wait for clean market structure breakout."
                signals = {
                    "USDCAD": "No trade bias",
                    "GOLD": "Neutral (CAD release)",
                    "EURUSD": "Neutral (CAD release)",
                    "USDJPY": "Neutral (CAD release)"
                }
        else:
            cad_verdict = "AWAITING RELEASE DATA"
            theme = "neutral"
            phase1_call = "No BUY/SELL prediction before actual and forecast are available."
            phase2_call = "Wait for release data; no order is sent."
            signals = {
                "USDCAD": "No trade bias (release data unavailable)",
                "GOLD": "No trade bias (release data unavailable)",
                "EURUSD": "No trade bias (release data unavailable)",
                "USDJPY": "No trade bias (release data unavailable)"
            }
            macro_note = "Actual and forecast are required; market context alone is not a news signal."

        desk_insights = [
            {
                "pillar": "1. Canadian CPI Surprise Z-Score",
                "metric": f"{z_score:+.2f}σ (Benchmark σ: {sigma})",
                "verdict": "RELEASED SURPRISE" if act is not None and fc is not None else "AWAITING 7:30 PM BST RELEASE",
                "desc": "Canadian CPI directly drives Bank of Canada policy and CAD valuation. It has NO direct causal link to Gold or EUR/USD."
            },
            {
                "pillar": "2. USD/CAD Market Context",
                "metric": f"USDCAD: {prices.get('USDCAD', 0.0):.5f} ({cad_daily:+.2f}%) | DXY: {dxy_daily:+.2f}%",
                "verdict": cad_verdict,
                "desc": "If CAD CPI beats -> CAD rallies, pushing USD/CAD down. If CAD CPI misses -> CAD weakens, pushing USD/CAD up."
            },
            {
                "pillar": "3. Volatility & Spread Regime",
                "metric": f"VIX: {vix_val:.2f} | {vol_regime}",
                "verdict": "CHECK SPREAD ON USDCAD",
                "desc": "News spike spreads widen significantly. Do not market order at 0 seconds; wait for 30s-1m retest."
            },
            {
                "pillar": "4. Pair Selection Discipline",
                "metric": "PRIMARY PAIR: USD/CAD ONLY",
                "verdict": "AVOID GOLD / EURUSD ON CAD NEWS",
                "desc": "Trading Gold on Canadian news is a common retail mistake. Keep focus 100% on USD/CAD."
            }
        ]

        return {
            "usd_verdict": cad_verdict,
            "usd_score": round(z_score * 20.0, 2),
            "z_score": round(z_score, 2),
            "macro_note": macro_note,
            "theme": theme,
            "phase1_call": phase1_call,
            "phase2_call": phase2_call,
            "signals": signals,
            "desk_insights": desk_insights,
            "vix": round(vix_val, 2),
            "vol_regime": vol_regime,
        }

    elif is_speech:
        # Fed or Central Bank speech
        macro_note = "SPEECH / UNSTRUCTURED EVENT: No numeric forecast or release surprise. Direction driven by live central bank commentary on rates."
        usd_verdict = "SPEECH IN PROGRESS (MONITOR TAPE)"
        theme = "neutral"
        phase1_call = "Do not trade 0s spikes on speeches. No calendar number is released."
        phase2_call = "Listen for hawkish (rate cut delays) or dovish (faster rate cuts) commentary."
        signals = {
            "GOLD": "Watch Fed comments",
            "EURUSD": "Watch Fed comments",
            "USDJPY": "Watch Fed comments",
            "USDCAD": "Watch Fed comments"
        }
        desk_insights = [
            {
                "pillar": "1. Macro Speech Nature",
                "metric": "Unstructured Commentary",
                "verdict": "NO NUMERICAL SURPRISE",
                "desc": "Speeches do not have consensus forecast or actual numbers. Spikes are caused by live breaking news headlines."
            },
            {
                "pillar": "2. Market Context (DXY & 10Y)",
                "metric": f"DXY: {dxy_daily:+.2f}% | US10Y: {yield_daily:+.2f}%",
                "verdict": "MONITOR REACTION",
                "desc": "Watch if US 10-Year yield surges or drops on headline delivery."
            },
            {
                "pillar": "3. Volatility Regime",
                "metric": f"VIX: {vix_val:.2f} | {vol_regime}",
                "verdict": "HEADLINE WHIPSAW RISK",
                "desc": "Speeches often produce 2-way choppy spikes as comments unfold over 30-60 minutes."
            },
            {
                "pillar": "4. Trade Execution Rule",
                "metric": "Wait for Speech Conclusion",
                "verdict": "NO PRE-SPIKE ORDERS",
                "desc": "Wait for speech to finish and market to set a clear 5-minute trend before taking positions."
            }
        ]
        return {
            "usd_verdict": usd_verdict,
            "usd_score": 0.0,
            "z_score": 0.0,
            "macro_note": macro_note,
            "theme": theme,
            "phase1_call": phase1_call,
            "phase2_call": phase2_call,
            "signals": signals,
            "desk_insights": desk_insights,
            "vix": round(vix_val, 2),
            "vol_regime": vol_regime,
        }

    # Standard USD Macro Surprise Logic
    if act is not None and fc is not None:
        diff = act - fc
        z_score = diff / sigma
        if is_inv: z_score = -z_score
        macro_note = f"Actual {act} vs FC {fc} (Z={z_score:+.2f}σ)"
    else:
        macro_note = "Awaiting actual release; forecast vs previous is not a surprise"

    core_weight = 1.3 if is_core else 1.0
    macro_component = z_score * 20.0 * core_weight

    # 2. HTF Drivers
    htf_score = 0.0
    if dxy_daily > 0.15: htf_score += 25.0
    elif dxy_daily < -0.15: htf_score -= 25.0

    if yield_daily > 1.0: htf_score += 35.0
    elif yield_daily < -1.0: htf_score -= 35.0

    if gold_daily < -0.5: htf_score += 15.0
    elif gold_daily > 0.5: htf_score -= 15.0

    micro_score = (slopes.get("DXY", 0.0) * 2000) - (slopes.get("EURUSD", 0.0) * 1500) - (slopes.get("GOLD", 0.0) * 1200) + (slopes.get("USDJPY", 0.0) * 1400)

    usd_score = (macro_component * 0.40) + (htf_score * 0.45) + (micro_score * 0.15)

    if usd_score > 12:
          usd_verdict = "USD STRONG"
          theme = "bullish"
          phase1_call = "Analysis only. Check the paper-trade risk preflight."
          phase2_call = "No order is sent; all risk gates must pass first."
          signals = {
              "GOLD": "Bearish bias",
              "EURUSD": "Bearish bias",
              "USDJPY": "Bullish bias",
              "USDCAD": "Bullish bias"
          }
    elif usd_score < -12:
          usd_verdict = "USD WEAK"
          theme = "bearish"
          phase1_call = "Analysis only. Check the paper-trade risk preflight."
          phase2_call = "No order is sent; all risk gates must pass first."
          signals = {
              "GOLD": "Bullish bias",
              "EURUSD": "Bullish bias",
              "USDJPY": "Bearish bias",
              "USDCAD": "Bearish bias"
          }
    else:
          usd_verdict = "NEUTRAL / CHOP"
          theme = "neutral"
          phase1_call = "No trade bias: market inputs are not aligned."
          phase2_call = "Wait for a measurable setup; no order is sent."
          signals = {
              "GOLD": "No trade bias",
              "EURUSD": "No trade bias",
              "USDJPY": "No trade bias",
              "USDCAD": "No trade bias"
          }

    desk_insights = [
        {
        "pillar": "1. Actual vs forecast surprise",
            "metric": f"{z_score:+.2f}σ (Benchmark σ: {sigma})",
        "verdict": "RELEASED SURPRISE" if act is not None and fc is not None else "AWAITING ACTUAL",
        "desc": "Forecast versus previous is not a release surprise. Missing actual data contributes no macro surprise."
        },
        {
        "pillar": "2. Daily market confirmation",
        "metric": f"DXY: {dxy_daily:+.2f}% | Gold: {gold_daily:+.2f}% | US10Y: {yield_daily:+.2f}%",
        "verdict": usd_verdict,
        "desc": "Daily moves are context, not a guaranteed prediction. The paper preflight also requires 1H/4H DXY alignment for USD pairs."
        },
        {
        "pillar": "3. Volatility and liquidity",
        "metric": f"VIX: {vix_val:.2f} | {vol_regime}",
        "verdict": "CHECK SPREAD AND VOLUME",
        "desc": "VIX is a volatility proxy, not a broker spread quote. Paper entry requires a measured spread and usable volume/VWAP data."
        },
        {
        "pillar": "4. Capital-preservation limits",
        "metric": "1% risk | 1x max leverage | 3% daily loss | 5% daily target",
        "verdict": "PAPER MODE ONLY",
        "desc": "Position size is capped by both stop risk and notional leverage. No live broker order is submitted."
        }
    ]

    return {
        "usd_verdict": usd_verdict,
        "usd_score": round(usd_score, 2),
        "z_score": round(z_score, 2),
        "macro_note": macro_note,
        "theme": theme,
        "phase1_call": phase1_call,
        "phase2_call": phase2_call,
        "signals": signals,
        "desk_insights": desk_insights,
        "vix": round(vix_val, 2),
        "vol_regime": vol_regime,
    }

HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <meta name="theme-color" content="#050811">
  <meta name="apple-mobile-web-app-capable" content="yes">
  <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
  <meta name="apple-mobile-web-app-title" content="Risk-First Markets">
  <title>Risk-First Paper Trading Dashboard</title>
  <link rel="manifest" href="/static/manifest.webmanifest">
  <link rel="apple-touch-icon" href="/static/icon.svg">
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link href="https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400;600;700;800&family=Inter:wght@400;500;600;700;800&display=swap" rel="stylesheet">
  <style>
    :root {
      --bg: #050811;
      --card-bg: #0b1120;
      --card-border: #1e293b;
      --text: #f8fafc;
      --muted: #64748b;
      --accent: #00f2fe;
      --green: #10b981;
      --red: #ef4444;
      --gold: #f59e0b;
      --purple: #a855f7;
    }
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      background: var(--bg);
      color: var(--text);
      font-family: 'Inter', sans-serif;
      font-weight: 400;
      line-height: 1.5;
      padding: 20px;
      min-height: 100vh;
    }
    h1, h2, h3, .card-title, .quick-nav-label { font-weight: 700; letter-spacing: -0.01em; }
    .subtext, .muted, small, p { font-weight: 400; }
    .timing-strip {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
      gap: 12px;
      margin-bottom: 16px;
    }
    .timing-pill {
      background: var(--card-bg);
      border: 1px solid var(--card-border);
      border-radius: 12px;
      padding: 12px 16px;
      display: flex;
      flex-direction: column;
      gap: 4px;
    }
    .timing-pill-title { font-size: 13px; font-weight: 700; color: var(--accent); }
    .timing-pill-sub { font-size: 12px; font-weight: 400; color: #94a3b8; }
    .container { max-width: 1480px; width: 95%; margin: 0 auto; }
    
    .quick-nav-bar {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 12px;
      margin-bottom: 20px;
      background: #0b1120;
      border: 1px solid var(--card-border);
      padding: 14px 20px;
      border-radius: 14px;
    }
    .quick-nav-label { font-family: 'JetBrains Mono'; font-size: 12px; font-weight: 800; color: var(--accent); }
    .quick-nav-btn {
      background: #070c17;
      color: #94a3b8;
      border: 1px solid var(--card-border);
      border-radius: 8px;
      padding: 10px 16px;
      font-size: 13px;
      font-weight: 700;
      cursor: pointer;
      transition: all 0.2s;
    }
    .quick-nav-btn:hover, .quick-nav-btn.active-btn {
      color: #fff;
      background: #1e293b;
      border-color: var(--accent);
    }
    .quick-nav-btn.gold-btn {
      border-color: #f59e0b;
      color: #fef08a;
    }
    .quick-nav-btn.gold-btn:hover, .quick-nav-btn.gold-btn.active-btn {
      background: rgba(245, 158, 11, 0.2);
      border-color: #f59e0b;
      color: #fff;
    }

    .gold-notice {
      background: rgba(245, 158, 11, 0.12);
      border: 1px solid rgba(245, 158, 11, 0.35);
      border-radius: 12px;
      padding: 14px 20px;
      font-size: 14px;
      line-height: 1.6;
      color: #fef08a;
      margin-bottom: 22px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 14px;
    }
    .gold-notice button {
      background: #f59e0b;
      color: #040914;
      font-weight: 800;
      border: none;
      border-radius: 8px;
      padding: 8px 16px;
      cursor: pointer;
      font-size: 13px;
      white-space: nowrap;
      transition: all 0.2s;
    }
    .gold-notice button:hover {
      filter: brightness(1.15);
      transform: translateY(-1px);
    }

    .cal-filter-btn {
      background: #070c17;
      color: var(--muted);
      border: 1px solid var(--card-border);
      border-radius: 6px;
      padding: 6px 12px;
      cursor: pointer;
      font-size: 12px;
      font-weight: 700;
      transition: all 0.2s;
    }
    .cal-filter-btn:hover { color: #fff; border-color: #64748b; }
    .cal-filter-btn.active {
      color: var(--accent);
      border-color: var(--accent);
      background: rgba(0, 242, 254, 0.12);
    }
    header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      padding-bottom: 20px;
      border-bottom: 1px solid var(--card-border);
      margin-bottom: 24px;
    }
    .logo { font-size: 22px; font-weight: 800; color: #fff; display: flex; align-items: center; gap: 10px; }
    .badge { font-family: 'JetBrains Mono'; font-size: 11px; padding: 4px 10px; border-radius: 99px; background: rgba(0, 242, 254, 0.15); color: var(--accent); border: 1px solid rgba(0, 242, 254, 0.3); }

    .trap-banner {
      background: linear-gradient(90deg, rgba(239, 68, 68, 0.25), rgba(245, 158, 11, 0.25));
      border: 1px solid #f59e0b;
      color: #fef08a;
      padding: 16px 20px;
      border-radius: 12px;
      font-weight: 700;
      font-size: 14px;
      line-height: 1.5;
      margin-bottom: 24px;
      display: none;
      box-shadow: 0 4px 20px rgba(245, 158, 11, 0.25);
    }
    
    .grid { display: grid; grid-template-columns: 1.8fr 1.2fr; gap: 24px; }
    @media(max-width: 950px) { .grid { grid-template-columns: 1fr; } }
    
    .card {
      background: var(--card-bg);
      border: 1px solid var(--card-border);
      border-radius: 16px;
      padding: 24px;
      box-shadow: 0 10px 30px rgba(0,0,0,0.5);
      margin-bottom: 24px;
    }
    .card-title { font-size: 13px; text-transform: uppercase; letter-spacing: 1px; color: var(--muted); margin-bottom: 14px; font-weight: 600; display:flex; justify-content:space-between; align-items:center; }
    
    .bias-box {
      display: flex;
      align-items: center;
      justify-content: space-between;
      padding: 22px;
      border-radius: 12px;
      margin-bottom: 24px;
      border: 1px solid transparent;
    }
    .bias-box.bullish { background: rgba(16, 185, 129, 0.12); border-color: rgba(16, 185, 129, 0.35); }
    .bias-box.bearish { background: rgba(239, 68, 68, 0.12); border-color: rgba(239, 68, 68, 0.35); }
    .bias-box.neutral { background: rgba(245, 158, 11, 0.12); border-color: rgba(245, 158, 11, 0.35); }
    
    .bias-text { font-size: 32px; font-weight: 800; font-family: 'JetBrains Mono'; }
    .bias-box.bullish .bias-text { color: var(--green); }
    .bias-box.bearish .bias-text { color: var(--red); }
    .bias-box.neutral .bias-text { color: var(--gold); }
    
    .countdown-banner {
      font-family: 'JetBrains Mono';
      font-size: 36px;
      font-weight: 800;
      color: #fff;
      background: #070c17;
      padding: 18px;
      border-radius: 14px;
      text-align: center;
      border: 1px solid #1e293b;
      margin-bottom: 24px;
      letter-spacing: 2px;
    }
    
    .phase-container {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 14px;
      margin-bottom: 20px;
    }
    @media(max-width: 600px) { .phase-container { grid-template-columns: 1fr; } }
    .phase-card {
      background: #070c17;
      border: 1px solid var(--card-border);
      border-radius: 12px;
      padding: 16px;
    }
    .phase-tag { font-family: 'JetBrains Mono'; font-size: 11px; font-weight: 800; text-transform: uppercase; color: var(--accent); margin-bottom: 6px; }
    .phase-instruction { font-size: 13px; font-weight: 600; color: #fff; line-height: 1.5; }

    .signal-row {
      display: flex;
      justify-content: space-between;
      align-items: center;
      padding: 18px 20px;
      background: #070c17;
      border: 1px solid var(--card-border);
      border-radius: 12px;
      margin-bottom: 12px;
    }
    .pair-name { font-weight: 800; font-size: 18px; }
    .pair-call { font-family: 'JetBrains Mono'; font-weight: 800; font-size: 18px; padding: 6px 14px; border-radius: 8px; }
    .call-up { color: var(--green); background: rgba(16, 185, 129, 0.15); border: 1px solid var(--green); }
    .call-down { color: var(--red); background: rgba(239, 68, 68, 0.15); border: 1px solid var(--red); }
    
    .copy-btn {
      width: 100%;
      background: linear-gradient(135deg, #00f2fe, #4facfe);
      color: #040914;
      font-weight: 800;
      padding: 16px;
      border: none;
      border-radius: 12px;
      cursor: pointer;
      font-size: 16px;
      margin-top: 14px;
      transition: all 0.2s;
    }
    .copy-btn:hover { transform: translateY(-2px); filter: brightness(1.1); box-shadow: 0 4px 20px rgba(0,242,254,0.3); }
    
    .price-pill { font-family: 'JetBrains Mono'; color: #94a3b8; font-size: 13px; margin-top: 4px; }
    .cal-badge { font-family: 'JetBrains Mono'; background: #1e293b; color: #38bdf8; padding: 2px 8px; border-radius: 6px; font-size: 12px; }

    .pillar-item {
      background: #070c17;
      border: 1px solid var(--card-border);
      border-radius: 12px;
      padding: 16px;
      margin-bottom: 14px;
    }
    .pillar-title { font-size: 14px; font-weight: 700; color: #fff; margin-bottom: 4px; }
    .pillar-metric { font-family: 'JetBrains Mono'; font-size: 13px; font-weight: 800; color: #38bdf8; margin-bottom: 6px; }
    .pillar-verdict { font-family: 'JetBrains Mono'; font-size: 11px; font-weight: 800; color: #f59e0b; margin-bottom: 6px; }
    .pillar-desc { font-size: 12px; color: #94a3b8; line-height: 1.6; }

    .cal-summary {
      display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 8px;
      margin: 2px 0 12px; padding: 10px 14px; border-radius: 12px;
      background: linear-gradient(135deg, rgba(0,242,254,0.08), rgba(168,85,247,0.06));
      border: 1px solid rgba(56,189,248,0.18); color: #94a3b8;
      font-family: 'JetBrains Mono'; font-size: 11px; letter-spacing: 0.2px;
    }
    .cal-summary strong { color: #e2e8f0; }
    .cal-table-wrap { overflow-x: auto; border: 1px solid rgba(56,189,248,0.16); border-radius: 14px; background: rgba(7,12,23,0.55); }
    .cal-table { width: 100%; border-collapse: collapse; font-size: 13px; margin-top: 0; min-width: 900px; }
    .cal-table th { text-align: left; padding: 12px; color: var(--muted); background: #0a1324; border-bottom: 1px solid rgba(56,189,248,0.16); font-family: 'JetBrains Mono'; font-size: 10px; text-transform: uppercase; letter-spacing: 0.6px; position: sticky; top: 0; z-index: 1; }
    .cal-table td { padding: 12px; border-bottom: 1px solid rgba(30,41,59,0.7); vertical-align: middle; }
    .cal-table tbody tr:not(.cal-group-row) { transition: background 0.15s ease, transform 0.15s ease; }
    .cal-table tbody tr:not(.cal-group-row):hover { background: rgba(0, 242, 254, 0.05); cursor: pointer; }
    .cal-table tr.selected-event { background: linear-gradient(90deg, rgba(16,185,129,0.14), rgba(16,185,129,0.03)); box-shadow: inset 3px 0 0 #10b981; }
    .cal-group-row td { background: rgba(15,23,42,0.85); color: #38bdf8; font-family: 'JetBrains Mono'; font-size: 10px; font-weight: 800; letter-spacing: 1.2px; text-transform: uppercase; padding: 9px 12px; border-bottom: 1px solid rgba(56,189,248,0.14); }
    .cal-flag { display: inline-flex; align-items: center; gap: 5px; font-family: 'JetBrains Mono'; font-size: 11px; font-weight: 800; color: #e2e8f0; }
    .cal-event-title { display: block; color: #f8fafc; font-size: 13px; font-weight: 750; line-height: 1.35; }
    .cal-event-sub { display: block; color: #64748b; font-size: 10.5px; margin-top: 3px; font-family: 'JetBrains Mono'; }
    .cal-impact-pill { display: inline-flex; align-items: center; gap: 4px; padding: 3px 8px; border-radius: 999px; font-family: 'JetBrains Mono'; font-size: 9.5px; font-weight: 800; letter-spacing: 0.4px; }
    .cal-impact-pill.high { color: #fca5a5; background: rgba(239,68,68,0.14); border: 1px solid rgba(248,113,113,0.35); }
    .cal-impact-pill.medium { color: #fcd34d; background: rgba(245,158,11,0.12); border: 1px solid rgba(251,191,36,0.3); }
    .cal-actual.has { color: #34d399; font-weight: 800; }
    .cal-surprise { display: inline-block; margin-top: 4px; padding: 2px 6px; border-radius: 5px; font-family: 'JetBrains Mono'; font-size: 9px; font-weight: 800; letter-spacing: 0.3px; }
    .cal-surprise.above { color: #fbbf24; background: rgba(245,158,11,0.12); border: 1px solid rgba(251,191,36,0.3); }
    .cal-surprise.below { color: #38bdf8; background: rgba(56,189,248,0.1); border: 1px solid rgba(56,189,248,0.25); }
    .cal-surprise.inline { color: #94a3b8; background: rgba(148,163,184,0.1); border: 1px solid rgba(148,163,184,0.22); }
    .cal-tabs { display: flex; gap: 6px; }
    .cal-tab { background: #070c17; color: var(--muted); border: 1px solid var(--card-border); border-radius: 8px; padding: 7px 12px; cursor: pointer; font-weight: 800; font-size: 11px; }
    .cal-tab.active { color: var(--accent); border-color: var(--accent); background: rgba(0,242,254,0.08); }
    .cal-cards { display: none; }
    .cal-card {
      position: relative; padding: 14px 14px 12px; border-radius: 14px;
      background: linear-gradient(155deg, rgba(15,23,42,0.96), rgba(8,15,28,0.98));
      border: 1px solid rgba(148,163,184,0.18); box-shadow: 0 8px 22px rgba(0,0,0,0.28);
      cursor: pointer; transition: transform 0.15s ease, border-color 0.15s ease;
    }
    .cal-card:active { transform: scale(0.995); }
    .cal-card.high { border-left: 3px solid #ef4444; }
    .cal-card.medium { border-left: 3px solid #f59e0b; }
    .cal-card.selected { border-color: rgba(52,211,153,0.65); box-shadow: 0 0 0 1px rgba(52,211,153,0.28), 0 10px 24px rgba(0,0,0,0.32); }
    .cal-card-top { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 6px; }
    .cal-card-title { color: #f8fafc; font-size: 14px; font-weight: 800; line-height: 1.35; }
    .cal-card-meta { color: #94a3b8; font-family: 'JetBrains Mono'; font-size: 10.5px; line-height: 1.6; margin: 5px 0 10px; }
    .cal-card-values { display: grid; grid-template-columns: repeat(3, minmax(0,1fr)); gap: 7px; }
    .cal-value-box { padding: 7px 8px; border-radius: 9px; background: rgba(7,12,23,0.78); border: 1px solid rgba(148,163,184,0.14); }
    .cal-value-box span { display: block; color: #64748b; font-size: 9px; font-family: 'JetBrains Mono'; text-transform: uppercase; letter-spacing: 0.5px; margin-bottom: 2px; }
    .cal-value-box strong { display: block; color: #e2e8f0; font-family: 'JetBrains Mono'; font-size: 12px; }
    .cal-value-box.actual strong { color: #34d399; }
    .cal-card-foot { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-top: 9px; color: #64748b; font-family: 'JetBrains Mono'; font-size: 9.5px; }
    .cal-status-pill { padding: 2px 7px; border-radius: 999px; font-size: 8.5px; font-weight: 800; letter-spacing: 0.4px; white-space: nowrap; }
    .cal-status-pill.live { color: #34d399; background: rgba(16,185,129,0.14); border: 1px solid rgba(52,211,153,0.4); }
    .cal-status-pill.soon { color: #fbbf24; background: rgba(245,158,11,0.12); border: 1px solid rgba(251,191,36,0.35); }
    .cal-status-pill.released { color: #38bdf8; background: rgba(56,189,248,0.1); border: 1px solid rgba(56,189,248,0.28); }
    .cal-status-pill.upcoming { color: #94a3b8; background: rgba(148,163,184,0.09); border: 1px solid rgba(148,163,184,0.22); }
    .cal-footnote { margin-top: 12px; color: #64748b; font-size: 11px; line-height: 1.65; }
    .cal-footnote strong { color: #94a3b8; }
    .risk-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; margin: 14px 0; }
    .risk-field { display: flex; flex-direction: column; gap: 5px; min-width: 0; color: var(--muted); font-size: 12px; font-weight: 700; }
    .risk-field input, .risk-field select { width: 100%; min-width: 0; background: #070c17; border: 1px solid var(--card-border); border-radius: 6px; color: var(--text); padding: 10px; font: 13px 'JetBrains Mono'; }
    .risk-actions { display: flex; flex-wrap: wrap; gap: 8px; margin: 12px 0; }
    .risk-actions button { background: #102331; color: var(--accent); border: 1px solid #236273; border-radius: 6px; padding: 10px 12px; font-weight: 800; cursor: pointer; }
    .risk-actions button.primary { background: #14532d; color: #dcfce7; border-color: #22c55e; }
    .risk-summary, .risk-result { background: #070c17; border: 1px solid var(--card-border); border-radius: 6px; padding: 12px; color: #cbd5e1; font-size: 12px; line-height: 1.7; white-space: pre-wrap; }
    .confirmation-status { font-family: 'JetBrains Mono'; font-size: 12px; font-weight: 800; border: 1px solid var(--card-border); padding: 5px 8px; border-radius: 6px; color: var(--gold); }
    .confirmation-status.confirmed { color: var(--green); border-color: var(--green); }
    .confirmation-status.pending { color: var(--gold); border-color: var(--gold); }
    .confirmation-status.unconfirmed { color: var(--red); border-color: var(--red); }
    .radar-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(235px, 1fr)); gap: 10px; }
    .radar-row { background: rgba(15, 23, 42, 0.72); border: 1px solid rgba(148, 163, 184, 0.18); border-radius: 10px; padding: 10px 12px; }
    .radar-row.biggest { border-color: #f59e0b; box-shadow: 0 0 0 1px rgba(245, 158, 11, 0.35), 0 0 18px rgba(245, 158, 11, 0.12); }
    .radar-badge { font-family: 'JetBrains Mono'; font-size: 11px; font-weight: 800; padding: 3px 9px; border-radius: 999px; border: 1px solid; white-space: nowrap; }
    .radar-badge.buy { color: #34d399; border-color: rgba(52, 211, 153, 0.45); background: rgba(16, 185, 129, 0.14); }
    .radar-badge.sell { color: #f87171; border-color: rgba(248, 113, 113, 0.45); background: rgba(239, 68, 68, 0.14); }
    .radar-badge.wait { color: #94a3b8; border-color: rgba(148, 163, 184, 0.35); background: rgba(148, 163, 184, 0.10); }
    .radar-bar { height: 5px; border-radius: 999px; background: rgba(148, 163, 184, 0.18); overflow: hidden; }
    .radar-bar > div { height: 100%; background: linear-gradient(90deg, #f59e0b, #fbbf24); }
    #radar-sound-btn { cursor: pointer; font-family: 'JetBrains Mono'; font-size: 11px; font-weight: 700; padding: 4px 10px; border-radius: 8px; background: rgba(245, 158, 11, 0.14); color: #fbbf24; border: 1px solid rgba(245, 158, 11, 0.4); }
    .pb-settings { display: flex; flex-wrap: wrap; gap: 10px 16px; margin-bottom: 12px; font-size: 11px; color: #94a3b8; }
    .pb-settings label { display: flex; flex-direction: column; gap: 4px; font-weight: 700; }
    .pb-settings select, .pb-settings input { background: #070c17; border: 1px solid rgba(148, 163, 184, 0.25); border-radius: 6px; color: #e2e8f0; padding: 5px 8px; font: 11px 'JetBrains Mono'; }
    .pb-timeline { display: flex; gap: 6px; overflow-x: auto; padding: 8px 0 2px; margin-top: 10px; }
    .pb-step { flex: 0 0 auto; min-width: 128px; padding: 6px 8px; border-radius: 8px; background: rgba(15, 23, 42, 0.7); border: 1px solid rgba(148, 163, 184, 0.18); font-size: 10px; color: #cbd5e1; line-height: 1.45; }
    .pb-step strong { display: block; color: #fbbf24; font-family: 'JetBrains Mono'; font-size: 11px; }
    .pb-sweep-high { color: #f87171; }
    .pb-sweep-medium { color: #fbbf24; }
    .pb-sweep-low { color: #34d399; }
    .pb-sweep-unknown { color: #94a3b8; }
    .confirmation-checks { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px 16px; color: #cbd5e1; font: 12px 'JetBrains Mono'; }
    .source-links { display: flex; flex-wrap: wrap; gap: 8px 16px; margin-top: 14px; }
    .source-links a { color: var(--accent); font-size: 12px; font-weight: 700; }
    .source-status { color: var(--muted); font: 11px 'JetBrains Mono'; line-height: 1.7; margin-top: 8px; }
    @media(max-width: 600px) { .risk-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
    .impact-high { color: var(--red); font-weight: 800; }
    .impact-med { color: var(--gold); font-weight: 800; }
    @media(max-width: 760px) {
      body { padding: 12px; }
      .container { width: 100%; }
      header { flex-direction: column; align-items: flex-start; gap: 10px; }
      .logo { font-size: 17px; flex-wrap: wrap; line-height: 1.45; }
      .countdown-banner { font-size: 25px; padding: 14px 10px; letter-spacing: 1px; }
      .bias-text { font-size: 25px; }
      .bias-box { padding: 16px; }
      .card { padding: 16px; border-radius: 14px; }
      .quick-nav-bar { padding: 12px; }
      .quick-nav-btn { padding: 8px 11px; font-size: 11px; }
      .cal-table-wrap { display: none; }
      .cal-cards { display: flex; flex-direction: column; gap: 10px; }
      .cal-summary { font-size: 10px; padding: 9px 11px; }
      .cal-filter-btn { padding: 6px 9px; font-size: 10.5px; }
      .cal-tab { padding: 6px 10px; font-size: 10.5px; }
      .gold-notice { flex-direction: column; align-items: flex-start; }
      .gold-notice button { width: 100%; }
    }
    @media(max-width: 420px) {
      .cal-card-values { grid-template-columns: repeat(3, minmax(0, 1fr)); }
      .cal-value-box { padding: 6px 5px; }
      .cal-value-box strong { font-size: 11px; }
      .cal-card-foot { font-size: 9px; }
    }
  </style>
</head>
<body>
  <div class="container">
    <header>
      <div class="logo">
        <span>Risk-First Paper Trader</span>
        <span class="badge">SPOT: GC=F & DX-Y.NYB</span>
        <span class="badge" style="color:#10b981; border-color:#10b981;">PAPER MODE ONLY</span>
      </div>
      <div id="live-time" style="font-family:'JetBrains Mono'; color:var(--muted); font-size:14px;"></div>
    </header>

    <div class="trap-banner" id="trap-alert-box"></div>

    <div class="countdown-banner" id="countdown-box">
      SYNCING REAL-TIME MARKET CLOCK...
    </div>

    <!-- Exact Entry & Alert Timing Strip -->
    <div class="timing-strip" id="timing-strip">
      <div class="timing-pill">
        <div class="timing-pill-title">FOREX ENTRY: T-10m to T-5m</div>
        <div class="timing-pill-sub">Pre-news prediction entry • Max hold 30s–1m</div>
      </div>
      <div class="timing-pill">
        <div class="timing-pill-title">BINARY ENTRY: 29:50s (T-10s) → END: 31:00</div>
        <div class="timing-pill-sub">1m10s expiry ending 1 min after news (T+60s)</div>
      </div>
    </div>

    <!-- Quick Event Switcher Bar -->
    <div class="quick-nav-bar" id="quick-nav-bar">
      <div class="quick-nav-label">⚡ QUICK EVENT SWITCHER:</div>
      <span style="color:var(--muted); font-size:13px;">Loading upcoming high-impact events...</span>
    </div>

    <!-- Gold Trader Context Notice -->
    <div class="gold-notice" id="gold-advisory-box" style="display:none;"></div>

    <!-- News Playbook: plan the trade before the window -->
    <div class="card" id="playbook-card" style="display:none; margin-bottom:14px; padding:16px 20px; border:1px solid rgba(56,189,248,0.3); background:linear-gradient(135deg, rgba(8,20,36,0.96), rgba(11,17,32,0.92));">
      <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:10px; margin-bottom:10px;">
        <div style="display:flex; align-items:center; gap:10px; flex-wrap:wrap;">
          <span style="font-weight:800; font-size:14px; color:#38bdf8;">📋 NEWS PLAYBOOK</span>
          <span class="radar-badge wait" id="playbook-status">PLANNING</span>
          <span id="playbook-direction" style="font-family:'JetBrains Mono'; font-size:12px; font-weight:800; color:#e2e8f0;">—</span>
        </div>
        <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
          <span class="radar-badge wait" id="playbook-confidence">Confidence —%</span>
          <span class="radar-badge wait" id="playbook-spike">Spike —%</span>
          <span id="playbook-primary" style="font-family:'JetBrains Mono'; font-size:11px; color:#94a3b8;"></span>
        </div>
      </div>
      <div id="playbook-gate" style="display:none; margin-bottom:10px; padding:9px 12px; border-radius:8px; font-size:12px; line-height:1.45; font-weight:700;"></div>
      <div class="pb-settings">
        <label>RISK MODE
          <select id="pb-risk">
            <option value="conservative">Conservative (wider SL)</option>
            <option value="balanced">Balanced</option>
            <option value="aggressive">Aggressive (tight SL)</option>
          </select>
        </label>
        <label>PRE-ENTRY LEAD
          <select id="pb-lead">
            <option value="15">15 / 10 / 5 min</option>
            <option value="10">10 / 5 min</option>
            <option value="5">5 min only</option>
          </select>
        </label>
        <label>MIN CONFIDENCE
          <input id="pb-minconf" type="number" min="30" max="90" step="5" value="60">
        </label>
        <label>BINARY EXPIRY
          <select id="pb-expiry">
            <option value="60">1 minute</option>
            <option value="180">3 minutes</option>
            <option value="300">5 minutes</option>
          </select>
        </label>
        <label style="display:flex; align-items:center; gap:6px; cursor:pointer;">
          <input id="pb-safe" type="checkbox" checked style="width:auto; accent-color:#38bdf8;">
          SAFE MODE (no forecast-only trades)
        </label>
      </div>
      <div id="pb-alerts" style="display:flex; flex-wrap:wrap; align-items:center; gap:8px; margin:0 0 12px; padding:8px 10px; border-radius:8px; background:rgba(15,23,42,0.6); border:1px solid rgba(148,163,184,0.18); font-size:11px; color:#94a3b8;">
        <strong style="color:#e2e8f0;">🔔 ALERTS</strong>
        <span id="pb-discord-badge" class="radar-badge wait">Discord —</span>
        <span id="pb-push-badge" class="radar-badge wait">Push —</span>
        <button id="pb-enable-push" type="button" class="radar-sound-btn" style="display:none;">Enable notifications</button>
        <button id="pb-test-alert" type="button" class="radar-sound-btn" style="display:none;">Send test</button>
        <span id="pb-alert-status" style="font-size:10.5px;"></span>
      </div>
      <div class="radar-grid" id="playbook-symbols"></div>
      <div class="pb-timeline" id="playbook-timeline"></div>
      <ul id="playbook-checklist" style="margin:10px 0 0; padding-left:18px; font-size:11px; color:#cbd5e1; line-height:1.6;"></ul>
      <div id="playbook-note" style="font-size:11px; color:#94a3b8; margin-top:8px; line-height:1.5;"></div>
    </div>

    <!-- Post-News Manipulation / Sweep Watch -->
    <div class="card" id="manip-card" style="display:none; margin-bottom:14px; padding:16px 20px; border:1px solid rgba(248,113,113,0.35); background:linear-gradient(135deg, rgba(32,10,16,0.95), rgba(11,17,32,0.92));">
      <div style="display:flex; justify-content:space-between; align-items:center; gap:10px; flex-wrap:wrap; margin-bottom:8px;">
        <div style="display:flex; align-items:center; gap:10px; flex-wrap:wrap;">
          <span style="font-weight:800; font-size:14px; color:#f87171;">🕵️ MANIPULATION / SWEEP WATCH</span>
          <span class="radar-badge wait" id="manip-status">PRE</span>
        </div>
        <span id="manip-timing" style="font-family:'JetBrains Mono'; font-size:11px; color:#94a3b8;"></span>
      </div>
      <div id="manip-headline" style="font-size:12px; color:#fecaca; margin-bottom:10px; line-height:1.5;"></div>
      <div class="radar-grid" id="manip-symbols"></div>
      <div id="manip-note" style="font-size:11px; color:#94a3b8; margin-top:10px; line-height:1.5;"></div>
    </div>

    <!-- Pre-News Spike Radar (T-10m -> T-10s) -->
    <div class="card" id="spike-radar-card" style="display:none; margin-bottom:14px; padding:16px 20px; border:1px solid rgba(245,158,11,0.35); background:linear-gradient(135deg, rgba(28,19,6,0.95), rgba(11,17,32,0.92));">
      <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:10px; margin-bottom:10px;">
        <div style="display:flex; align-items:center; gap:10px; flex-wrap:wrap;">
          <span style="font-weight:800; font-size:14px; color:#fbbf24;">⚡ PRE-NEWS SPIKE RADAR</span>
          <span style="font-family:'JetBrains Mono'; font-size:11px; color:#94a3b8;">T-10m → T-10s</span>
          <span class="radar-badge wait" id="radar-status-badge">ARMED</span>
        </div>
        <div style="display:flex; align-items:center; gap:10px;">
          <span id="radar-clock" style="font-family:'JetBrains Mono'; font-size:16px; font-weight:800; color:#fbbf24;">T-00:00:00</span>
          <button id="radar-sound-btn" type="button" title="Toggle cockpit beeps">🔊 Sound: ON</button>
        </div>
      </div>
      <div id="radar-expectation" style="font-size:12px; color:#cbd5e1; margin-bottom:10px;">Waiting for forecast/previous expectation…</div>
      <div class="radar-grid" id="radar-instruments"></div>
      <div id="radar-note" style="font-size:11px; color:#94a3b8; margin-top:10px; line-height:1.5;"></div>
    </div>

        <!-- Technical vs Fundamental % & Impacted Markets -->
        <div id="tf-breakdown-card" class="card" style="display:none; margin-bottom:14px; padding:16px 20px; border:1px solid rgba(56,189,248,0.25); background:linear-gradient(135deg, rgba(15,23,42,0.92), rgba(30,41,59,0.85));">
          <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:12px; margin-bottom:12px;">
            <span style="font-weight:700; font-size:14px; color:#e2e8f0;">📊 Technical vs Fundamental Model Score (heuristic, not win probability)</span>
            <span id="tf-combined-badge" style="font-family:'JetBrains Mono'; font-size:13px; font-weight:700; padding:4px 12px; border-radius:999px; background:rgba(56,189,248,0.18); color:#38bdf8; border:1px solid rgba(56,189,248,0.4);">Model score: —%</span>
          </div>
          <div style="display:grid; grid-template-columns:repeat(auto-fit, minmax(220px, 1fr)); gap:14px; margin-bottom:12px;">
            <div style="background:rgba(15,23,42,0.6); padding:12px; border-radius:10px; border:1px solid rgba(148,163,184,0.15);">
              <div style="display:flex; justify-content:space-between; font-size:12px; margin-bottom:6px;">
                <span style="color:#94a3b8; font-weight:600;">TECHNICAL ANALYSIS</span>
                <span id="tf-tech-label" style="font-family:'JetBrains Mono'; font-weight:700; color:#38bdf8;">—%</span>
              </div>
              <div style="height:8px; background:rgba(148,163,184,0.2); border-radius:999px; overflow:hidden;">
                <div id="tf-tech-bar" style="height:100%; width:50%; background:linear-gradient(90deg, #0ea5e9, #38bdf8); transition:width 0.4s ease;"></div>
              </div>
            </div>
            <div style="background:rgba(15,23,42,0.6); padding:12px; border-radius:10px; border:1px solid rgba(148,163,184,0.15);">
              <div style="display:flex; justify-content:space-between; font-size:12px; margin-bottom:6px;">
                <span style="color:#94a3b8; font-weight:600;">FUNDAMENTAL ANALYSIS</span>
                <span id="tf-fund-label" style="font-family:'JetBrains Mono'; font-weight:700; color:#a855f7;">—%</span>
              </div>
              <div style="height:8px; background:rgba(148,163,184,0.2); border-radius:999px; overflow:hidden;">
                <div id="tf-fund-bar" style="height:100%; width:50%; background:linear-gradient(90deg, #9333ea, #c084fc); transition:width 0.4s ease;"></div>
              </div>
            </div>
          </div>
          <div style="display:flex; align-items:center; flex-wrap:wrap; gap:8px; font-size:12px; margin-bottom:10px;">
            <span style="color:#94a3b8; font-weight:600;">🎯 Impacted Markets (Click for Signal & Time):</span>
            <div id="tf-impacted-markets" style="display:flex; flex-wrap:wrap; gap:6px;"></div>
          </div>
          <div id="tf-market-detail" style="display:none; padding:10px 12px; border-radius:8px; background:rgba(56,189,248,0.1); border:1px solid rgba(56,189,248,0.3); font-family:'JetBrains Mono'; font-size:12px; margin-bottom:10px; color:#e2e8f0;"></div>
          <div id="tf-trade-levels" style="display:none; padding:10px 12px; border-radius:8px; background:rgba(16,185,129,0.08); border:1px solid rgba(16,185,129,0.25); font-family:'JetBrains Mono'; font-size:12px; margin-bottom:10px; color:#e2e8f0;"></div>
          <div style="display:flex; align-items:center; flex-wrap:wrap; gap:8px; font-size:12px;">
            <span style="color:#94a3b8; font-weight:600;">💪 Currency Strength:</span>
            <div id="tf-currency-strength" style="display:flex; flex-wrap:wrap; gap:6px;"></div>
          </div>
        </div>

    <div class="grid">
      <div>
        <div class="card">
          <div class="card-title">USD Market Bias & Macro Context</div>
          <div class="bias-box" id="bias-container">
            <div>
              <div class="bias-text" id="bias-label">—</div>
              <div style="font-size: 14px; color: var(--muted); margin-top: 4px;" id="event-title">Syncing Event...</div>
            </div>
            <div style="text-align: right;">
              <div style="font-size: 24px; font-weight: 800; font-family: 'JetBrains Mono';" id="score-label">Score: —</div>
            </div>
          </div>

          <div class="card-title">Live Asset Bias (Not Orders)</div>
          <div class="price-pill" id="market-updated">Waiting for live market data...</div>
          <div class="signal-row">
            <div>
              <div class="pair-name">🥇 GOLD Spot (CME GC=F)</div>
              <div class="price-pill" id="px-gold">Spot: — | 1D: —</div>
            </div>
            <div class="pair-call call-wait" id="sig-gold">No bias</div>
          </div>

          <div class="signal-row">
            <div>
              <div class="pair-name">🇪🇺 EUR/USD Spot</div>
              <div class="price-pill" id="px-eur">Price: — | 1D: —</div>
            </div>
            <div class="pair-call call-wait" id="sig-eur">No bias</div>
          </div>

          <div class="signal-row">
            <div>
              <div class="pair-name">🇯🇵 USD/JPY Spot</div>
              <div class="price-pill" id="px-jpy">Price: — | 1D: —</div>
            </div>
            <div class="pair-call call-wait" id="sig-jpy">No bias</div>
          </div>

          <div class="signal-row">
            <div>
              <div class="pair-name">🇨🇦 USD/CAD Spot</div>
              <div class="price-pill" id="px-cad">Price: — | 1D: —</div>
            </div>
            <div class="pair-call call-wait" id="sig-cad">No bias</div>
          </div>

        </div>

        <div class="card">
          <div class="card-title">
            <span>Direction Confirmation</span>
            <span class="confirmation-status" id="confirmation-status">CHECKING</span>
          </div>
          <div class="phase-container">
            <div class="phase-card">
              <div class="phase-tag">DIRECTION</div>
              <div class="phase-instruction" id="confirmation-direction">Waiting for market data</div>
            </div>
            <div class="phase-card">
              <div class="phase-tag">CONFIRMATION CHECKS</div>
              <div class="confirmation-checks" id="confirmation-checks"></div>
            </div>
          </div>
          <div class="source-status" id="feed-status"></div>
          <nav class="source-links" id="source-links" aria-label="Market information sources"></nav>
        </div>

        <!-- Monthly Calendar Table -->
        <div class="card" id="calendar-section" style="border: 1px solid rgba(56, 189, 248, 0.22); box-shadow: 0 12px 32px rgba(0,0,0,0.35);">
          <div class="card-title" style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px;">
            <span>📅 High-Impact Macro Calendar (Bangladesh BST & London Time)</span>
            <div style="display:flex; align-items:center; gap:8px;">
              <button class="cal-filter-btn active" id="high-impact-toggle" onclick="toggleHighImpactOnly()" style="background:rgba(239,68,68,0.18); border-color:rgba(239,68,68,0.45); color:#fca5a5;">🔥 High Impact Only</button>
              <span class="cal-badge" id="calendar-updated">Feed status unavailable</span>
            </div>
          </div>
          <div style="display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 10px; margin-bottom: 14px;">
            <div class="cal-tabs">
              <button class="cal-tab active" id="upcoming-tab" onclick="setCalendarView('upcoming')">Upcoming</button>
              <button class="cal-tab" id="past-tab" onclick="setCalendarView('past')">History</button>
            </div>
            <div style="display: flex; gap: 6px; flex-wrap: wrap;">
              <button class="cal-filter-btn active" id="filter-all" onclick="setCurrencyFilter('ALL')">ALL (High Impact)</button>
              <button class="cal-filter-btn" id="filter-usd" onclick="setCurrencyFilter('USD')">🇺🇸 USD (Gold & EUR)</button>
              <button class="cal-filter-btn" id="filter-cad" onclick="setCurrencyFilter('CAD')">🇨🇦 CAD (USD/CAD)</button>
              <button class="cal-filter-btn" id="filter-gbp" onclick="setCurrencyFilter('GBP')">🇬🇧 GBP</button>
              <button class="cal-filter-btn" id="filter-eur" onclick="setCurrencyFilter('EUR')">🇪🇺 EUR</button>
            </div>
          </div>
          <div class="cal-summary" id="cal-summary">Loading macro schedule…</div>
          <div class="cal-table-wrap">
            <table class="cal-table">
              <thead>
                <tr>
                  <th>Currency</th>
                  <th>Event</th>
                  <th>Target</th>
                  <th>Date & Bangladesh Time (BST)</th>
                  <th>Impact</th>
                  <th>Forecast</th>
                  <th>Previous</th>
                  <th>Actual</th>
                </tr>
              </thead>
              <tbody id="cal-body">
                <tr><td colspan="8" style="text-align:center; color:var(--muted);">Loading schedule...</td></tr>
              </tbody>
            </table>
          </div>
          <div class="cal-cards" id="cal-cards"></div>
          <div class="cal-footnote">Forecast vs previous is <strong>not</strong> the release surprise. Markets move on <strong>actual vs forecast</strong>; wait for the actual number and a 1-minute confirmation before entry.</div>
        </div>
      </div>

      <!-- Right Column: Market Context, Technicals & Live News -->
      <div>
        <div class="card">
          <div class="card-title">Spot & Volatility Cockpit</div>
          <div style="font-family:'JetBrains Mono'; font-size:13px; color:#94a3b8; line-height:2.2;">
            <div>💵 DXY Spot (DX-Y.NYB) : <strong style="color:#fff;" id="dxy-htf">—</strong></div>
            <div>↗ DXY Trend (1H / 4H) : <strong style="color:#fff;" id="dxy-trend">—</strong></div>
            <div>📈 US 10Y Yield (^TNX)  : <strong style="color:#fff;" id="yield-htf">—</strong></div>
            <div>⚡ VIX Volatility (^VIX): <strong style="color:#fff;" id="vix-val">—</strong></div>
            <div>🥇 Gold Spot (GC=F)     : <strong style="color:#fff;" id="gold-htf">—</strong></div>
          </div>
        </div>

        <div class="card">
          <div class="card-title">
            <span>📐 Technicals (15m) + Confluence</span>
            <span class="cal-badge">RSI • EMA20/50 • S/R</span>
          </div>
          <div id="tech-grid" style="display:flex; flex-direction:column; gap:10px; font-family:'JetBrains Mono'; font-size:12px;">
            <div style="color:var(--muted);">Loading 15m technical indicators...</div>
          </div>
        </div>

        <div class="card">
          <div class="card-title">
            <span>📰 Live News Wire (FXStreet + Investing)</span>
            <span class="cal-badge" id="news-sentiment-badge">SYNCING</span>
          </div>
          <div id="live-news-list" style="display:flex; flex-direction:column; gap:10px; max-height:420px; overflow-y:auto;">
            <div style="color:var(--muted); font-size:12px;">Fetching live RSS headlines...</div>
          </div>
        </div>
      </div>
    </div>
  </div>

  <script>
    let currentSignalData = null;
    let selectedEventId = null;
    let calendarView = 'upcoming';
    let highImpactOnly = false;

    function toggleHighImpactOnly() {
      highImpactOnly = !highImpactOnly;
      const btn = document.getElementById('high-impact-toggle');
      if (btn) btn.classList.toggle('active', highImpactOnly);
      if (currentSignalData) renderCalendar(currentSignalData);
    }
    let currentCurrencyFilter = 'ALL';
    let latestStatusRequest = 0;

    function formatTimestamp(value) {
      if (!value) return 'unavailable';
      const date = new Date(value);
      if (Number.isNaN(date.getTime())) return 'unavailable';
      return new Intl.DateTimeFormat('en-GB', {
        day: '2-digit',
        month: 'short',
        year: 'numeric',
        hour: '2-digit',
        minute: '2-digit',
        second: '2-digit',
        hourCycle: 'h23'
      }).format(date);
    }

    function setCurrencyFilter(ccy) {
      currentCurrencyFilter = ccy;
      ['filter-all', 'filter-usd', 'filter-cad', 'filter-gbp', 'filter-eur'].forEach(id => {
        const btn = document.getElementById(id);
        if (btn) btn.classList.remove('active');
      });
      const activeBtn = document.getElementById('filter-' + ccy.toLowerCase());
      if (activeBtn) activeBtn.classList.add('active');
      if (currentSignalData) renderCalendar(currentSignalData);
    }

    function renderQuickNav(data) {
      const bar = document.getElementById('quick-nav-bar');
      if (!bar) return;
      const upcoming = data.calendar_upcoming || [];
      const highEvents = upcoming.filter(e => e.impact === 'High').slice(0, 4);
      const list = highEvents.length ? highEvents : upcoming.slice(0, 4);
      bar.replaceChildren();
      const label = document.createElement('div');
      label.className = 'quick-nav-label';
      label.textContent = '⚡ QUICK EVENT SWITCHER:';
      bar.appendChild(label);
      const calJumpBtn = document.createElement('button');
      calJumpBtn.className = 'quick-nav-btn';
      calJumpBtn.style.borderColor = 'rgba(239, 68, 68, 0.5)';
      calJumpBtn.style.color = '#fca5a5';
      calJumpBtn.textContent = '📅 High-Impact Calendar';
      calJumpBtn.addEventListener('click', () => {
        highImpactOnly = true;
        const toggleBtn = document.getElementById('high-impact-toggle');
        if (toggleBtn) toggleBtn.classList.add('active');
        if (currentSignalData) renderCalendar(currentSignalData);
        const calSec = document.getElementById('calendar-section');
        if (calSec) calSec.scrollIntoView({ behavior: 'smooth', block: 'start' });
      });
      bar.appendChild(calJumpBtn);
      if (!list.length) {
        const empty = document.createElement('span');
        empty.style.color = 'var(--muted)';
        empty.style.fontSize = '13px';
        empty.textContent = 'No upcoming high-impact events in cache.';
        bar.appendChild(empty);
        return;
      }
      list.forEach(ev => {
        const btn = document.createElement('button');
        const isUsd = ev.country === 'USD';
        btn.className = 'quick-nav-btn' + (isUsd ? ' gold-btn' : '') + (ev.event_id === data.selected_event_id ? ' active-btn' : '');
        btn.textContent = `[${ev.country}] ${ev.title} (${ev.formatted_time.split('(')[0].trim()})`;
        btn.addEventListener('click', () => {
          selectedEventId = ev.event_id;
          updateStatus();
        });
        bar.appendChild(btn);
      });
    }

    // ---- Pre-News Spike Radar (T-10m -> T-10s) ----
    let radarEventTime = null;
    let radarLastSecs = null;
    let radarSoundOn = (localStorage.getItem('radarSound') || 'on') === 'on';
    const radarBeeped = new Set();
    let radarAudioCtx = null;
    const radarBeepMarks = [
      { secs: 600, key: '10m', beeps: 1 },
      { secs: 60, key: '1m', beeps: 2 },
      { secs: 10, key: '10s', beeps: 3 }
    ];

    function updateRadarSoundLabel() {
      const btn = document.getElementById('radar-sound-btn');
      if (btn) btn.textContent = radarSoundOn ? '🔊 Sound: ON' : '🔇 Sound: OFF';
    }

    function radarAudio() {
      if (!radarSoundOn) return null;
      try {
        if (!radarAudioCtx) {
          const Ctx = window.AudioContext || window.webkitAudioContext;
          if (!Ctx) return null;
          radarAudioCtx = new Ctx();
        }
        if (radarAudioCtx.state === 'suspended') radarAudioCtx.resume();
        return radarAudioCtx;
      } catch (e) {
        return null;
      }
    }

    function radarBeep(count) {
      const ctx = radarAudio();
      if (!ctx) return;
      for (let i = 0; i < count; i++) {
        const start = ctx.currentTime + i * 0.22;
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = 'square';
        osc.frequency.value = 880;
        gain.gain.setValueAtTime(0.0001, start);
        gain.gain.exponentialRampToValueAtTime(0.22, start + 0.02);
        gain.gain.exponentialRampToValueAtTime(0.0001, start + 0.16);
        osc.connect(gain).connect(ctx.destination);
        osc.start(start);
        osc.stop(start + 0.18);
      }
    }

    function toggleRadarSound() {
      radarSoundOn = !radarSoundOn;
      localStorage.setItem('radarSound', radarSoundOn ? 'on' : 'off');
      updateRadarSoundLabel();
      if (radarSoundOn) radarBeep(1);
    }

    function renderRadarInstrument(row, biggest) {
      const wrap = document.createElement('div');
      wrap.className = 'radar-row' + (row.symbol === biggest ? ' biggest' : '');

      const head = document.createElement('div');
      head.style.cssText = 'display:flex; justify-content:space-between; align-items:center; gap:8px; margin-bottom:6px;';
      const name = document.createElement('div');
      name.style.cssText = 'font-weight:800; font-size:13px; color:#e2e8f0;';
      name.textContent = (row.symbol === biggest ? '🔥 ' : '') + row.symbol;
      const badge = document.createElement('span');
      badge.className = 'radar-badge ' + (row.signal === 'BUY' ? 'buy' : row.signal === 'SELL' ? 'sell' : 'wait');
      badge.textContent = row.signal === 'WAIT' ? 'WAIT' : row.signal + ' ' + row.score;
      head.append(name, badge);
      wrap.appendChild(head);

      const stats = document.createElement('div');
      stats.style.cssText = "font-family:'JetBrains Mono'; font-size:11px; color:#94a3b8; display:flex; flex-direction:column; gap:3px;";
      const move = (row.move_pct === null || row.move_pct === undefined)
        ? '—'
        : (row.move_pct > 0 ? '+' : '') + row.move_pct.toFixed(2) + '%';
      const atrMove = (row.atr_move === null || row.atr_move === undefined) ? '—' : row.atr_move.toFixed(2) + ' ATR';
      stats.textContent = '10m: ' + move + ' • ' + atrMove + ' • expected ' + String(row.expected).toUpperCase();
      wrap.appendChild(stats);

      if (row.signal !== 'WAIT' && row.entry !== null && row.entry !== undefined) {
        const lv = document.createElement('div');
        lv.style.cssText = "font-family:'JetBrains Mono'; font-size:11px; color:#cbd5e1; margin-top:6px; line-height:1.6;";
        lv.textContent = 'Entry ' + row.entry + ' | SL ' + row.sl + ' | TP ' + row.tp + (row.lots ? ' | Lots ' + row.lots : '');
        wrap.appendChild(lv);
      }

      const bar = document.createElement('div');
      bar.className = 'radar-bar';
      bar.style.marginTop = '7px';
      const fill = document.createElement('div');
      fill.style.width = Math.max(0, Math.min(100, row.score || 0)) + '%';
      bar.appendChild(fill);
      wrap.appendChild(bar);

      if (row.reasons && row.reasons.length) {
        const why = document.createElement('div');
        why.style.cssText = 'font-size:10.5px; color:#94a3b8; margin-top:6px; line-height:1.45;';
        why.textContent = row.reasons[0];
        wrap.appendChild(why);
      }
      return wrap;
    }

    // ---- News Playbook (plan ahead) ----
    const PLAYBOOK_DEFAULTS = { risk_mode: 'balanced', max_lead_minutes: 15, min_confidence: 60, binary_expiry_seconds: 60, safe_mode: true };
    let playbookSettings = { ...PLAYBOOK_DEFAULTS };
    try {
      Object.assign(playbookSettings, JSON.parse(localStorage.getItem('newsPlaybook') || '{}'));
    } catch (e) {}

    function applyPlaybookControls() {
      const risk = document.getElementById('pb-risk');
      if (risk) risk.value = playbookSettings.risk_mode;
      const lead = document.getElementById('pb-lead');
      if (lead) lead.value = String(playbookSettings.max_lead_minutes);
      const conf = document.getElementById('pb-minconf');
      if (conf) conf.value = String(playbookSettings.min_confidence);
      const expiry = document.getElementById('pb-expiry');
      if (expiry) expiry.value = String(playbookSettings.binary_expiry_seconds);
      const safe = document.getElementById('pb-safe');
      if (safe) safe.checked = playbookSettings.safe_mode !== false;
    }

    function savePlaybookSettings() {
      const risk = document.getElementById('pb-risk');
      const lead = document.getElementById('pb-lead');
      const conf = document.getElementById('pb-minconf');
      const expiry = document.getElementById('pb-expiry');
      const safe = document.getElementById('pb-safe');
      playbookSettings = {
        risk_mode: risk ? risk.value : PLAYBOOK_DEFAULTS.risk_mode,
        max_lead_minutes: lead ? parseInt(lead.value, 10) : PLAYBOOK_DEFAULTS.max_lead_minutes,
        min_confidence: conf ? Math.max(30, Math.min(90, parseInt(conf.value, 10) || 60)) : PLAYBOOK_DEFAULTS.min_confidence,
        binary_expiry_seconds: expiry ? parseInt(expiry.value, 10) : PLAYBOOK_DEFAULTS.binary_expiry_seconds,
        safe_mode: safe ? safe.checked : PLAYBOOK_DEFAULTS.safe_mode
      };
      localStorage.setItem('newsPlaybook', JSON.stringify(playbookSettings));
      updateStatus();
    }

    function bindPlaybookControls() {
      ['pb-risk', 'pb-lead', 'pb-minconf', 'pb-expiry', 'pb-safe'].forEach(id => {
        const el = document.getElementById(id);
        if (el) el.addEventListener('change', savePlaybookSettings);
      });
    }

    // ---- Discord + push alerts ----
    let alertState = { discord: false, push: false, subscribers: 0, publicKey: null };

    function urlBase64ToUint8Array(value) {
      const padding = '='.repeat((4 - (value.length % 4)) % 4);
      const raw = atob((value + padding).replace(/-/g, '+').replace(/_/g, '/'));
      const out = new Uint8Array(raw.length);
      for (let i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i);
      return out;
    }

    function setAlertStatus(text) {
      const el = document.getElementById('pb-alert-status');
      if (el) el.textContent = text || '';
    }

    async function loadAlertStatus() {
      try {
        const response = await fetch('/api/alerts/status', { cache: 'no-store' });
        if (!response.ok) return;
        const data = await response.json();
        alertState = {
          discord: !!data.discord_configured,
          push: !!data.push_available,
          subscribers: data.subscribers || 0,
          publicKey: data.public_key || null
        };
        const discord = document.getElementById('pb-discord-badge');
        if (discord) {
          discord.textContent = alertState.discord ? 'Discord ON' : 'Discord OFF';
          discord.className = 'radar-badge ' + (alertState.discord ? 'buy' : 'wait');
          discord.title = alertState.discord
            ? 'DISCORD_WEBHOOK_URL is configured on the server.'
            : 'Set DISCORD_WEBHOOK_URL on the server to enable Discord alerts.';
        }
        const pushBadge = document.getElementById('pb-push-badge');
        if (pushBadge) {
          const ready = alertState.push && alertState.publicKey;
          const count = alertState.subscribers;
          pushBadge.textContent = ready ? ('Push ' + count + ' device' + (count === 1 ? '' : 's')) : 'Push OFF';
          pushBadge.className = 'radar-badge ' + (count > 0 ? 'buy' : 'wait');
        }
        const enableBtn = document.getElementById('pb-enable-push');
        if (enableBtn) enableBtn.style.display = (alertState.push && alertState.publicKey && 'Notification' in window && Notification.permission !== 'granted') ? 'inline-block' : 'none';
        const testBtn = document.getElementById('pb-test-alert');
        if (testBtn) testBtn.style.display = (alertState.discord || alertState.subscribers > 0) ? 'inline-block' : 'none';
      } catch (error) {}
    }

    async function enablePushAlerts() {
      setAlertStatus('Requesting permission…');
      try {
        if (!('serviceWorker' in navigator) || !('PushManager' in window)) {
          setAlertStatus('This browser has no Web Push support. On iPhone, install the app to the Home Screen first.');
          return;
        }
        const permission = await Notification.requestPermission();
        if (permission !== 'granted') {
          setAlertStatus('Notification permission was not granted.');
          return;
        }
        if (!alertState.publicKey) {
          setAlertStatus('Server has no VAPID key yet. Install pywebpush and restart the server.');
          return;
        }
        const registration = await navigator.serviceWorker.ready;
        const existing = await registration.pushManager.getSubscription();
        const subscription = existing || await registration.pushManager.subscribe({
          userVisibleOnly: true,
          applicationServerKey: urlBase64ToUint8Array(alertState.publicKey)
        });
        const response = await fetch('/api/push/subscribe', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(subscription)
        });
        const result = await response.json();
        if (!result.ok) {
          setAlertStatus(result.error || 'Subscription failed.');
          return;
        }
        setAlertStatus('Notifications enabled on this device (' + result.count + ' total).');
        await loadAlertStatus();
      } catch (error) {
        setAlertStatus('Could not enable notifications: ' + error.message);
      }
    }

    async function sendTestAlert() {
      setAlertStatus('Sending test…');
      try {
        const response = await fetch('/api/alerts/test', { method: 'POST' });
        const data = await response.json();
        if (!response.ok) {
          setAlertStatus(data.error || 'Test failed.');
          return;
        }
        const pushed = data.push && data.push.sent ? data.push.sent : 0;
        setAlertStatus('Test sent — Discord: ' + (data.discord_sent ? 'yes' : 'no') + ', push devices: ' + pushed + (data.push && data.push.error ? ' (' + data.push.error + ')' : ''));
      } catch (error) {
        setAlertStatus('Test failed: ' + error.message);
      }
    }

    function bindAlertControls() {
      const enableBtn = document.getElementById('pb-enable-push');
      if (enableBtn) enableBtn.addEventListener('click', enablePushAlerts);
      const testBtn = document.getElementById('pb-test-alert');
      if (testBtn) testBtn.addEventListener('click', sendTestAlert);
    }

    function formatBd(iso, withSeconds) {
      if (!iso) return '—';
      const date = new Date(iso);
      if (Number.isNaN(date.getTime())) return '—';
      const options = { timeZone: 'Asia/Dhaka', hour: '2-digit', minute: '2-digit', hour12: true };
      if (withSeconds) options.second = '2-digit';
      return new Intl.DateTimeFormat('en-GB', options).format(date) + ' BD';
    }

    function pbLine(text, css) {
      const el = document.createElement('div');
      el.style.cssText = css || 'font-family:"JetBrains Mono"; font-size:11px; color:#94a3b8; line-height:1.5;';
      el.textContent = text;
      return el;
    }

    function renderPlaybookSymbol(row) {
      const wrap = document.createElement('div');
      wrap.className = 'radar-row';

      const head = document.createElement('div');
      head.style.cssText = 'display:flex; justify-content:space-between; align-items:center; gap:8px; margin-bottom:6px;';
      const name = document.createElement('div');
      name.style.cssText = 'font-weight:800; font-size:13px; color:#e2e8f0;';
      name.textContent = row.symbol;
      const badge = document.createElement('span');
      badge.className = 'radar-badge ' + (row.direction === 'BUY' ? 'buy' : row.direction === 'SELL' ? 'sell' : 'wait');
      badge.textContent = row.direction;
      head.append(name, badge);
      wrap.appendChild(head);

      wrap.appendChild(pbLine(
        `Conf ${row.confidence}% (${row.confidence_label}) • Spike ${row.spike_chance}% (${row.spike_label})` + (row.speculative ? ' • FORECAST-ONLY (speculative)' : ''),
        "font-family:'JetBrains Mono'; font-size:11px; color:#cbd5e1;"
      ));

      if (row.action) {
        const actionColor = row.action === 'CONDITIONAL' ? '#34d399' : row.action === 'NO_TRADE' ? '#f87171' : '#fbbf24';
        wrap.appendChild(pbLine(
          `Action: ${row.action}` + (row.action === 'NO_TRADE' ? ' — do not enter' : row.action === 'WAIT' ? ' — wait for a qualifying setup' : row.action === 'WAIT_CONFIRMATION' ? ' — wait for 1m close outside pre-news range, no sweep' : ''),
          `font-family:'JetBrains Mono'; font-size:10.5px; font-weight:700; margin-top:4px; color:${actionColor};`
        ));
      }

      const bar = document.createElement('div');
      bar.className = 'radar-bar';
      bar.style.marginTop = '6px';
      const fill = document.createElement('div');
      fill.style.width = Math.max(0, Math.min(100, row.confidence)) + '%';
      bar.appendChild(fill);
      wrap.appendChild(bar);

      if (row.sl && row.tp) {
        wrap.appendChild(pbLine(
          `SL ${row.sl.price} (${row.sl.units} ${row.unit}) | TP ${row.tp.price} (${row.tp.units} ${row.unit}) | RR ${row.rr}`,
          "font-family:'JetBrains Mono'; font-size:11px; color:#cbd5e1; margin-top:6px;"
        ));
        if (row.lots) {
          wrap.appendChild(pbLine(
            `Lots ${row.lots} | Risk $${row.risk_amount} (${(row.risk_fraction * 100).toFixed(2)}% of balance)`,
            "font-family:'JetBrains Mono'; font-size:10.5px; color:#94a3b8; margin-top:2px;"
          ));
        }
      }

      const sweep = row.sweep_risk || {};
      const sweepClass = 'pb-sweep-' + String(sweep.level || 'unknown').toLowerCase();
      const sweepText = sweep.level === 'UNKNOWN'
        ? 'Sweep risk: unknown'
        : `Sweep risk: ${sweep.level}` + (sweep.distance_pips !== null && sweep.distance_pips !== undefined ? ` (${sweep.distance_pips} ${row.unit} to level)` : '');
      wrap.appendChild(pbLine(sweepText + (sweep.detail ? ' — ' + sweep.detail : ''), `font-family:'JetBrains Mono'; font-size:10.5px; margin-top:5px; ${sweepClass}`));

      const manip = row.manipulation_risk || {};
      if (manip.score !== undefined && manip.score !== null) {
        const manipClass = 'pb-sweep-' + String(manip.label || 'low').toLowerCase();
        wrap.appendChild(pbLine(
          `Manipulation risk: ${manip.label} (${manip.score}/100)` + (manip.penalty ? ` — confidence −${manip.penalty}%` : ''),
          `font-family:'JetBrains Mono'; font-size:10.5px; margin-top:4px; ${manipClass}`
        ));
      }

      const binary = row.binary || {};
      if (binary.entry_at) {
        const mins = Math.round((binary.expiry_seconds || 60) / 60);
        wrap.appendChild(pbLine(
          `Binary: ${formatBd(binary.entry_at, true)} → ${formatBd(binary.expiry_at, true)} (${mins}m)` + (binary.allowed ? ' ✓' : ' — blocked: ' + (binary.blocked_reason || 'rule not met')),
          "font-family:'JetBrains Mono'; font-size:10.5px; margin-top:5px; " + (binary.allowed ? 'color:#cbd5e1;' : 'color:#fbbf24;')
        ));
      }

      const windows = row.entry_windows || [];
      if (windows.length) {
        const parts = windows.map(w => `${w.lead_minutes}m ${formatBd(w.at, false)} ${w.allowed ? '✓' : '·'}`);
        const blocked = windows.every(w => !w.allowed) && windows[0] && windows[0].blocked_reason;
        wrap.appendChild(pbLine(
          'Pre-entry: ' + parts.join(' • ') + (blocked ? ' — blocked: ' + blocked : ''),
          "font-family:'JetBrains Mono'; font-size:10.5px; color:#94a3b8; margin-top:5px;"
        ));
      }

      if (row.reasons && row.reasons.length) {
        wrap.appendChild(pbLine(row.reasons[0], 'font-size:10.5px; color:#94a3b8; margin-top:6px; line-height:1.45;'));
      }
      return wrap;
    }

    function renderNewsPlaybook(pb) {
      const card = document.getElementById('playbook-card');
      if (!card) return;
      if (!pb || !pb.show) {
        card.style.display = 'none';
        return;
      }
      card.style.display = 'block';

      const status = document.getElementById('playbook-status');
      if (status) {
        status.textContent = pb.status;
        status.className = 'radar-badge ' + (pb.status === 'LIVE' ? 'buy' : 'wait');
      }
      const direction = document.getElementById('playbook-direction');
      if (direction) {
        direction.textContent = pb.direction_summary || 'NO CLEAR DIRECTION';
        const bias = (pb.expectation || {}).bias;
        direction.style.color = bias === 'bullish' ? '#34d399' : bias === 'bearish' ? '#f87171' : '#94a3b8';
      }
      const conf = document.getElementById('playbook-confidence');
      if (conf) {
        conf.textContent = `Confidence ${pb.confidence}% (${pb.confidence_label})`;
        conf.className = 'radar-badge ' + (pb.confidence >= (pb.settings || {}).min_confidence ? 'buy' : 'wait');
      }
      const spike = document.getElementById('playbook-spike');
      if (spike) {
        spike.textContent = `Spike ${pb.spike_chance}% (${pb.spike_label})`;
        spike.className = 'radar-badge ' + (pb.spike_chance >= 60 ? 'buy' : 'wait');
      }
      const primary = document.getElementById('playbook-primary');
      if (primary) {
        primary.textContent = pb.primary
          ? `Plan: ${pb.primary.symbol} ${pb.primary.direction} (${pb.primary.confidence}%)`
          : 'Plan: NO TRADE / WAIT';
      }

      const gateEl = document.getElementById('playbook-gate');
      if (gateEl) {
        const gate = pb.trade_gate || {};
        if (gate.label) {
          gateEl.style.display = 'block';
          const gateConfirmOnly = String(gate.label || '').startsWith('POST-RELEASE');
          gateEl.textContent = `${gate.allow_trade ? '✅' : gateConfirmOnly ? '⏳' : '⛔'} ${gate.label} — ${gate.reason || ''}`;
          gateEl.style.background = gate.allow_trade ? 'rgba(16,185,129,0.12)' : gateConfirmOnly ? 'rgba(251,191,36,0.12)' : 'rgba(239,68,68,0.12)';
          gateEl.style.border = gate.allow_trade ? '1px solid rgba(52,211,153,0.4)' : gateConfirmOnly ? '1px solid rgba(251,191,36,0.45)' : '1px solid rgba(248,113,113,0.45)';
          gateEl.style.color = gate.allow_trade ? '#a7f3d0' : gateConfirmOnly ? '#fde68a' : '#fecaca';
        } else {
          gateEl.style.display = 'none';
        }
      }

      const box = document.getElementById('playbook-symbols');
      if (box) {
        box.replaceChildren();
        (pb.symbols || []).forEach(row => box.appendChild(renderPlaybookSymbol(row)));
      }

      const timeline = document.getElementById('playbook-timeline');
      if (timeline) {
        timeline.replaceChildren();
        (pb.timeline || []).forEach(step => {
          const el = document.createElement('div');
          el.className = 'pb-step';
          const strong = document.createElement('strong');
          strong.textContent = step.label + ' · ' + formatBd(step.at, true);
          const text = document.createElement('span');
          text.textContent = step.action;
          el.append(strong, text);
          timeline.appendChild(el);
        });
      }

      const note = document.getElementById('playbook-note');
      if (note) note.textContent = pb.note || '';

      const checklist = document.getElementById('playbook-checklist');
      if (checklist) {
        checklist.replaceChildren();
        (pb.checklist || []).forEach(item => {
          const li = document.createElement('li');
          li.textContent = item;
          checklist.appendChild(li);
        });
      }
    }

    // ---- Post-News Manipulation / Sweep Watch ----
    function formatMmss(totalSeconds) {
      const abs = Math.max(0, Math.round(Math.abs(totalSeconds || 0)));
      const mm = String(Math.floor(abs / 60)).padStart(2, '0');
      const ss = String(abs % 60).padStart(2, '0');
      return `${mm}:${ss}`;
    }

    function manipulationVerdictClass(verdict) {
      const text = String(verdict || '');
      if (text.indexOf('BREAKOUT') >= 0) return 'buy';
      if (text.indexOf('BREAKDOWN') >= 0) return 'sell';
      if (text.indexOf('SWEEP') >= 0 || text.indexOf('WHIPSAW') >= 0) return 'sell';
      return 'wait';
    }

    function renderManipulationSymbol(row) {
      const wrap = document.createElement('div');
      wrap.className = 'radar-row';

      const head = document.createElement('div');
      head.style.cssText = 'display:flex; justify-content:space-between; align-items:center; gap:8px; margin-bottom:6px;';
      const name = document.createElement('div');
      name.style.cssText = 'font-weight:800; font-size:13px; color:#e2e8f0;';
      name.textContent = row.symbol;
      const badge = document.createElement('span');
      badge.className = 'radar-badge ' + manipulationVerdictClass(row.verdict);
      badge.textContent = row.verdict;
      head.append(name, badge);
      wrap.appendChild(head);

      if (row.pre_high !== null && row.pre_high !== undefined) {
        const liq = (row.liquidity_above_pips !== null && row.liquidity_below_pips !== null)
          ? ` • Liq: +${row.liquidity_above_pips} / −${row.liquidity_below_pips} pips`
          : '';
        wrap.appendChild(pbLine(
          `Pre-range: ${row.pre_low} – ${row.pre_high}${liq}`,
          "font-family:'JetBrains Mono'; font-size:10.5px; color:#cbd5e1; margin-top:2px;"
        ));
      }

      if (row.phase === 'LIVE' || row.phase === 'WAITING' || row.verdict === 'WAITING FOR FIRST 1m') {
        if (row.spike_high !== null && row.spike_high !== undefined) {
          const atrPart = row.spike_atr !== null && row.spike_atr !== undefined ? ` • ATR×${row.spike_atr}` : '';
          wrap.appendChild(pbLine(
            `Spike: ${row.spike_low} – ${row.spike_high} (${row.spike_pips} pips${atrPart}) • Retrace ${row.retrace_pct}%`,
            "font-family:'JetBrains Mono'; font-size:10.5px; color:#cbd5e1; margin-top:4px;"
          ));
          const swept = [row.sweep_up ? 'HIGH swept' : null, row.sweep_down ? 'LOW swept' : null].filter(Boolean);
          const aligned = row.aligned_with_plan === null || row.aligned_with_plan === undefined
            ? ''
            : ` • Plan ${row.expected_direction}: ${row.aligned_with_plan ? 'aligned' : 'against'}`;
          wrap.appendChild(pbLine(
            `Sweep: ${swept.length ? swept.join(', ') : 'none'}${aligned}`,
            "font-family:'JetBrains Mono'; font-size:10.5px; color:#94a3b8; margin-top:3px;"
          ));
        }
      }

      if (row.manipulation_score !== null && row.manipulation_score !== undefined) {
        const scoreClass = 'pb-sweep-' + String(row.manipulation_label || 'low').toLowerCase();
        wrap.appendChild(pbLine(
          `Manipulation score: ${row.manipulation_score}/100 (${row.manipulation_label}) • Chase risk: ${row.chase_risk || '—'}`,
          `font-family:'JetBrains Mono'; font-size:10.5px; margin-top:4px; ${scoreClass}`
        ));
      }

      if (row.advice) {
        wrap.appendChild(pbLine(row.advice, "font-size:10.5px; color:#cbd5e1; margin-top:5px; line-height:1.45;"));
      }
      return wrap;
    }

    function renderManipulationWatch(watch) {
      const card = document.getElementById('manip-card');
      if (!card) return;
      if (!watch || !watch.show) {
        card.style.display = 'none';
        return;
      }
      card.style.display = 'block';

      const status = document.getElementById('manip-status');
      if (status) {
        status.textContent = watch.status;
        status.className = 'radar-badge ' + (watch.status === 'LIVE' ? 'sell' : 'wait');
      }
      const timing = document.getElementById('manip-timing');
      if (timing) {
        if (watch.status === 'PRE') timing.textContent = 'Release in ' + formatMmss(watch.seconds_to_event);
        else timing.textContent = 'Since release ' + formatMmss(watch.seconds_from_event);
      }
      const headline = document.getElementById('manip-headline');
      if (headline) headline.textContent = watch.headline || '';

      const box = document.getElementById('manip-symbols');
      if (box) {
        box.replaceChildren();
        (watch.symbols || []).forEach(row => box.appendChild(renderManipulationSymbol(row)));
      }
      const note = document.getElementById('manip-note');
      if (note) note.textContent = watch.note || '';
    }

    function renderSpikeRadar(radar) {
      const card = document.getElementById('spike-radar-card');
      if (!card) return;
      if (!radar || !radar.show) {
        card.style.display = 'none';
        radarEventTime = null;
        radarLastSecs = null;
        return;
      }
      card.style.display = 'block';
      radarEventTime = radar.window && radar.window.event_time_utc ? Date.parse(radar.window.event_time_utc) : null;

      const badge = document.getElementById('radar-status-badge');
      if (badge) {
        badge.textContent = radar.window.status;
        badge.className = 'radar-badge ' + (radar.window.status === 'LIVE' ? 'buy' : 'wait');
      }
      const exp = document.getElementById('radar-expectation');
      if (exp) {
        const expectation = radar.expectation || {};
        exp.textContent = (expectation.detail || 'Expectation unavailable.')
          + (radar.biggest_move ? ' Biggest move: ' + radar.biggest_move + '.' : '');
      }
      const box = document.getElementById('radar-instruments');
      if (box) {
        box.replaceChildren();
        (radar.instruments || []).forEach(row => box.appendChild(renderRadarInstrument(row, radar.biggest_move)));
      }
      const note = document.getElementById('radar-note');
      if (note) note.textContent = radar.note || '';
    }

    function tickRadarClock() {
      if (radarEventTime === null || Number.isNaN(radarEventTime)) return;
      const secs = Math.round((radarEventTime - Date.now()) / 1000);
      const clock = document.getElementById('radar-clock');
      if (clock) {
        const abs = Math.abs(secs);
        const hh = String(Math.floor(abs / 3600)).padStart(2, '0');
        const mm = String(Math.floor((abs % 3600) / 60)).padStart(2, '0');
        const ss = String(abs % 60).padStart(2, '0');
        clock.textContent = 'T' + (secs >= 0 ? '-' : '+') + hh + ':' + mm + ':' + ss;
      }
      radarBeepMarks.forEach(mark => {
        if (radarLastSecs !== null && radarLastSecs > mark.secs && secs <= mark.secs && secs >= 0) {
          const key = String(radarEventTime) + ':' + mark.key;
          if (!radarBeeped.has(key)) {
            radarBeeped.add(key);
            radarBeep(mark.beeps);
          }
        }
      });
      radarLastSecs = secs;
    }

    async function updateStatus() {
      const requestId = ++latestStatusRequest;
      try {
        const statusParams = new URLSearchParams();
        if (selectedEventId) statusParams.set('event', selectedEventId);
        statusParams.set('risk_mode', playbookSettings.risk_mode);
        statusParams.set('lead', String(playbookSettings.max_lead_minutes));
        statusParams.set('min_confidence', String(playbookSettings.min_confidence));
        statusParams.set('expiry', String(playbookSettings.binary_expiry_seconds));
        statusParams.set('safe', playbookSettings.safe_mode === false ? '0' : '1');
        const statusUrl = '/api/status?' + statusParams.toString();
        const res = await fetch(statusUrl);
        const data = await res.json();
        if (requestId !== latestStatusRequest) return;
        currentSignalData = data;

        document.getElementById('countdown-box').innerText = data.countdown_text;
        document.getElementById('event-title').innerText = data.event_title + ' • ' + data.event_time + (data.event_actual ? ' • Actual: ' + data.event_actual : '');

        renderQuickNav(data);
        renderNewsPlaybook(data.news_playbook);
        renderManipulationWatch(data.manipulation_watch);
        renderSpikeRadar(data.spike_radar);

        // Update Technical vs Fundamental % & Impacted Markets
        const tfCard = document.getElementById('tf-breakdown-card');
        if (tfCard && data.tf_breakdown) {
          const tf = data.tf_breakdown;
          tfCard.style.display = 'block';
          document.getElementById('tf-tech-label').innerText = `${tf.technical_pct}% (${tf.technical_bias})`;
          document.getElementById('tf-tech-bar').style.width = `${tf.technical_pct}%`;
          document.getElementById('tf-fund-label').innerText = `${tf.fundamental_pct}% (${tf.fundamental_bias})`;
          document.getElementById('tf-fund-bar').style.width = `${tf.fundamental_pct}%`;
          document.getElementById('tf-combined-badge').innerText = `Model score: ${tf.combined_pct}% (heuristic)`;
          const mktBox = document.getElementById('tf-impacted-markets');
          mktBox.replaceChildren();
          const mktDetail = document.getElementById('tf-market-detail');
          if (mktDetail) mktDetail.style.display = 'none';
          (tf.impacted_markets || []).forEach(m => {
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.style.cssText = 'cursor:pointer; font-family:"JetBrains Mono"; font-size:11px; font-weight:700; padding:4px 10px; border-radius:6px; background:rgba(16,185,129,0.15); color:#34d399; border:1px solid rgba(16,185,129,0.35); transition:all 0.2s;';
            btn.textContent = m;
            btn.addEventListener('click', () => {
              if (!mktDetail) return;
              const bias = tf.fundamental_bias || 'Neutral';
              const cur = (data.event_title || '').match(/\[([A-Z]+)\]/)?.[1] || 'USD';
              const isBull = bias.includes('Bullish');
              const isBear = bias.includes('Bearish');
              let dirText = 'WAIT (Neutral)';
              let dirColor = '#94a3b8';
              if (isBull || isBear) {
                const isBase = m.startsWith(cur) || (m === 'GOLD' && cur !== 'USD');
                const goUp = (isBase && isBull) || (!isBase && isBear);
                dirText = goUp ? 'UP / BUY ▲' : 'DOWN / SELL ▼';
                dirColor = goUp ? '#34d399' : '#f87171';
              }
              mktDetail.style.display = 'block';
              mktDetail.innerHTML = `<strong>📌 ${m} Signal:</strong> <span style="color:${dirColor}; font-weight:800;">${dirText}</span> (model score ${tf.combined_pct}% — heuristic, not win probability) &nbsp;|&nbsp; <strong>⏰ Time:</strong> ${data.event_time || '—'}`;
            });
            mktBox.appendChild(btn);
          });
          const tlBox = document.getElementById('tf-trade-levels');
          if (tlBox && data.trade_levels && data.trade_levels.direction !== 'WAIT') {
            const tl = data.trade_levels;
            const cd = data.countdown_text || '';
            const isNearOrLive = cd.startsWith('T+00:0') || cd.startsWith('T-00:00:') || cd.startsWith('T-00:01:') || !!data.event_actual;
            tlBox.style.display = 'block';
            if (isNearOrLive) {
              tlBox.innerHTML = `<strong>⚡ ATR Trade Levels (${tl.pair} ${tl.direction}):</strong> Entry: <span style="color:#38bdf8;">${tl.entry}</span> &nbsp;|&nbsp; SL: <span style="color:#f87171;">${tl.sl}</span> &nbsp;|&nbsp; TP: <span style="color:#34d399;">${tl.tp}</span>`;
            } else {
              tlBox.innerHTML = `<strong>⏳ ATR Trade Levels (${tl.pair}):</strong> News রিলিজের <strong>২ মিনিট আগে</strong> লাইভ প্রাইস অনুযায়ী Entry / SL / TP আনলক হবে।`;
            }
          } else if (tlBox) {
            tlBox.style.display = 'none';
          }
          const csBox = document.getElementById('tf-currency-strength');
          if (csBox && data.currency_strength) {
            csBox.replaceChildren();
            Object.entries(data.currency_strength).forEach(([cur, pct]) => {
              const p = document.createElement('span');
              const isStrong = pct >= 55;
              const isWeak = pct <= 45;
              const col = isStrong ? '#34d399' : (isWeak ? '#f87171' : '#94a3b8');
              p.style.cssText = `font-family:"JetBrains Mono"; font-size:11px; font-weight:700; padding:3px 8px; border-radius:6px; background:rgba(148,163,184,0.12); color:${col}; border:1px solid rgba(148,163,184,0.25);`;
              p.textContent = `${cur}: ${pct}%`;
              csBox.appendChild(p);
            });
          }
        }

        // Update Dynamic Gold / Pair Notice
        const advBox = document.getElementById('gold-advisory-box');
        if (advBox) {
          const title = data.event_title || '';
          const isSpeech = title.includes('Speaks') || title.includes('Press Conference') || title.includes('Testifies');
          if (title.includes('[CAD]')) {
            advBox.style.display = 'flex';
            advBox.style.background = 'rgba(245, 158, 11, 0.12)';
            advBox.style.borderColor = 'rgba(245, 158, 11, 0.35)';
            advBox.style.color = '#fef08a';
            advBox.innerHTML = '<div><strong>🥇 GOLD TRADER NOTICE:</strong> Active event is <strong>[CAD]</strong>. Eitate Gold trade kora bhul—eitate shudhu <strong>USD/CAD</strong> trade hobe.</div>';
          } else if (isSpeech) {
            advBox.style.display = 'flex';
            advBox.style.background = 'rgba(168, 85, 247, 0.12)';
            advBox.style.borderColor = 'rgba(168, 85, 247, 0.35)';
            advBox.style.color = '#e9d5ff';
            advBox.innerHTML = '<div><strong>🎙️ SPEECH / PRESS CONF:</strong> Unstructured central bank commentary. Avoid 0s spike orders; wait for 5m trend confirmation.</div>';
          } else if (title.includes('[USD]')) {
            advBox.style.display = 'flex';
            advBox.style.background = 'rgba(16, 185, 129, 0.12)';
            advBox.style.borderColor = 'rgba(16, 185, 129, 0.35)';
            advBox.style.color = '#a7f3d0';
            advBox.innerHTML = `<div><strong>🎯 EASY TRADE TIMING (BD TIME):</strong> ${title} | Release: <strong>${data.bd_release_time || data.event_time}</strong> | Entry Window: <strong>${data.bd_entry_window || 'Wait 30s-1m retest after release'}</strong></div>`;
          } else {
            advBox.style.display = 'none';
          }
        }

        const bCont = document.getElementById('bias-container');
        bCont.className = 'bias-box ' + data.analysis.theme;
        document.getElementById('bias-label').innerText = data.analysis.usd_verdict;
        document.getElementById('score-label').innerText = 'Score: ' + data.analysis.usd_score.toFixed(2);

        function applySig(id, val) {
          const el = document.getElementById(id);
          if (!el) return;
          const isProv = val.toLowerCase().includes('provisional');
          const tag = isProv ? ' (Provisional)' : '';
          if (val.includes('Bullish')) {
            el.innerText = 'BUY ▲ (BULLISH)' + tag;
            el.className = 'pair-call call-up';
          } else if (val.includes('Bearish')) {
            el.innerText = 'SELL ▼ (BEARISH)' + tag;
            el.className = 'pair-call call-down';
          } else {
            el.innerText = val;
            el.className = 'pair-call call-wait';
          }
        }

        const impactedList = (data.tf_breakdown && data.tf_breakdown.impacted_markets) ? data.tf_breakdown.impacted_markets : [];
        const togglePairByImpact = (sigId, pairName) => {
          const el = document.getElementById(sigId);
          if (!el) return;
          const card = el.closest('.pair-row') || el.parentElement;
          if (card) {
            card.style.display = (impactedList.length && !impactedList.includes(pairName)) ? 'none' : '';
          }
        };

        applySig('sig-gold', data.analysis.signals.GOLD || 'No bias');
        togglePairByImpact('sig-gold', 'GOLD');
        applySig('sig-eur', data.analysis.signals.EURUSD || 'No bias');
        togglePairByImpact('sig-eur', 'EURUSD');
        applySig('sig-jpy', data.analysis.signals.USDJPY || 'No bias');
        togglePairByImpact('sig-jpy', 'USDJPY');
        if (data.analysis.signals.USDCAD) {
          applySig('sig-cad', data.analysis.signals.USDCAD);
          togglePairByImpact('sig-cad', 'USDCAD');
        }

        document.getElementById('px-gold').innerText = 'Spot: $' + data.prices.GOLD.toFixed(2) + ' (' + (data.daily_chg.GOLD>0?'+':'') + data.daily_chg.GOLD + '%)';
        document.getElementById('market-updated').innerText = data.market_updated_at ? 'Market data updated: ' + formatTimestamp(data.market_updated_at) : 'Live market feed unavailable';
        document.getElementById('calendar-updated').innerText = data.calendar_updated_at ? 'Calendar updated: ' + formatTimestamp(data.calendar_updated_at) : 'Calendar feed unavailable';
        document.getElementById('px-eur').innerText = 'Price: ' + data.prices.EURUSD.toFixed(4) + ' (' + (data.daily_chg.EURUSD>0?'+':'') + data.daily_chg.EURUSD + '%)';
        document.getElementById('px-jpy').innerText = 'Price: ' + data.prices.USDJPY.toFixed(2) + ' (' + (data.daily_chg.USDJPY>0?'+':'') + data.daily_chg.USDJPY + '%)';
        if (data.prices.USDCAD) {
          document.getElementById('px-cad').innerText = 'Price: ' + data.prices.USDCAD.toFixed(4) + ' (' + (data.daily_chg.USDCAD>0?'+':'') + data.daily_chg.USDCAD + '%)';
        }

        document.getElementById('dxy-htf').innerText = data.prices.DXY.toFixed(2) + ' (' + (data.daily_chg.DXY > 0 ? '+' : '') + data.daily_chg.DXY + '%)';
        document.getElementById('dxy-trend').innerText = '1H: ' + data.dxy_trends['1h'].trend + ' | 4H: ' + data.dxy_trends['4h'].trend;
        document.getElementById('yield-htf').innerText = data.prices.US10Y.toFixed(2) + '% (' + (data.daily_chg.US10Y > 0 ? '+' : '') + data.daily_chg.US10Y + '%)';
        document.getElementById('vix-val').innerText = data.prices.VIX.toFixed(2) + ' (' + data.analysis.vol_regime + ')';
        document.getElementById('gold-htf').innerText = '$' + data.prices.GOLD.toFixed(2) + ' (' + (data.daily_chg.GOLD > 0 ? '+' : '') + data.daily_chg.GOLD + '%)';

        renderConfirmation(data.direction_confirmation, data.source_links, data.data_sources);
        renderTechnicals(data.technicals || {}, data.confluence || {});
        renderLiveNews(data.live_news || {});

        renderCalendar(data);

      } catch(e) {
        console.error(e);
      }
    }

    function renderTechnicals(technicals, confluence) {
      const box = document.getElementById('tech-grid');
      if (!box) return;
      const pairs = ['GOLD', 'EURUSD', 'USDJPY', 'USDCAD'];
      box.replaceChildren();
      pairs.forEach(pair => {
        const t = technicals[pair] || {};
        const conf = confluence[pair] || 'NEUTRAL';
        const row = document.createElement('div');
        row.style.cssText = 'background:#070c17; border:1px solid var(--card-border); border-radius:10px; padding:12px;';
        const confColor = conf.includes('BUY') ? 'var(--green)' : conf.includes('SELL') ? 'var(--red)' : 'var(--gold)';
        row.innerHTML = `
          <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:4px;">
            <strong style="color:#fff; font-size:13px;">${pair}</strong>
            <span style="color:${confColor}; font-weight:800;">${conf}</span>
          </div>
          <div style="color:#94a3b8;">Tech: <strong style="color:#cbd5e1;">${t.tech_bias || 'NEUTRAL'}</strong> | RSI(14): <strong style="color:#38bdf8;">${t.rsi_14 ?? '—'}</strong></div>
          <div style="color:#64748b; margin-top:2px;">S: ${t.support ?? '—'} | R: ${t.resistance ?? '—'} | EMA20: ${t.ema_20 ?? '—'}</div>
        `;
        box.appendChild(row);
      });
    }

    function renderLiveNews(liveNews) {
      const badge = document.getElementById('news-sentiment-badge');
      if (badge) badge.textContent = liveNews.overall_sentiment || 'SYNCING';
      const list = document.getElementById('live-news-list');
      if (!list) return;
      const headlines = liveNews.headlines || [];
      list.replaceChildren();
      if (!headlines.length) {
        list.innerHTML = '<div style="color:var(--muted); font-size:12px;">No live headlines cached yet.</div>';
        return;
      }
      headlines.forEach(item => {
        const el = document.createElement('a');
        el.href = item.link || '#';
        el.target = '_blank';
        el.rel = 'noopener noreferrer';
        el.style.cssText = 'display:block; text-decoration:none; background:#070c17; border:1px solid var(--card-border); border-radius:10px; padding:10px 12px;';
        const sentColor = item.sentiment.includes('GOLD BUY') ? 'var(--green)' : item.sentiment.includes('GOLD SELL') ? 'var(--red)' : '#94a3b8';
        el.innerHTML = `
          <div style="display:flex; justify-content:space-between; font-family:'JetBrains Mono'; font-size:10px; margin-bottom:4px;">
            <span style="color:var(--accent);">${item.source}</span>
            <span style="color:${sentColor}; font-weight:800;">${item.sentiment}</span>
          </div>
          <div style="color:#f8fafc; font-size:12px; font-weight:600; line-height:1.4;">${item.title}</div>
        `;
        list.appendChild(el);
      });
    }

    const CAL_FLAGS = { USD: '🇺🇸', CAD: '🇨🇦', EUR: '🇪🇺', GBP: '🇬🇧', JPY: '🇯🇵', AUD: '🇦🇺' };

    function calStatusClass(status) {
      if (status === 'LIVE') return 'live';
      if (status === 'SOON' || status === 'AWAITING ACTUAL') return 'soon';
      if (status === 'RELEASED') return 'released';
      return 'upcoming';
    }

    function calSurpriseClass(surprise) {
      if (surprise === 'ABOVE FORECAST') return 'above';
      if (surprise === 'BELOW FORECAST') return 'below';
      return 'inline';
    }

    function makeCalendarStatus(status) {
      const pill = document.createElement('span');
      pill.className = 'cal-status-pill ' + calStatusClass(status);
      pill.textContent = status;
      return pill;
    }

    function makeCalendarSurprise(surprise) {
      if (!surprise) return null;
      const pill = document.createElement('span');
      pill.className = 'cal-surprise ' + calSurpriseClass(surprise);
      pill.textContent = surprise;
      return pill;
    }

    function makeCalendarCard(ev, selectedEventId) {
      const card = document.createElement('div');
      card.className = 'cal-card ' + (ev.impact === 'High' ? 'high' : 'medium') + (ev.event_id === selectedEventId ? ' selected' : '');
      const top = document.createElement('div');
      top.className = 'cal-card-top';
      const flag = document.createElement('span');
      flag.className = 'cal-flag';
      flag.textContent = `${CAL_FLAGS[ev.country] || '🌐'} ${ev.country}`;
      top.append(flag, makeCalendarStatus(ev.status || 'UPCOMING'));

      const title = document.createElement('div');
      title.className = 'cal-card-title';
      title.textContent = ev.title || 'Macro event';

      const meta = document.createElement('div');
      meta.className = 'cal-card-meta';
      meta.textContent = `${ev.date_label || ''} • ${ev.time_bd || ''} BD • ${ev.time_gmt || ''} GMT`;

      const values = document.createElement('div');
      values.className = 'cal-card-values';
      [
        ['Forecast', ev.forecast || '—', false],
        ['Previous', ev.previous || '—', false],
        ['Actual', ev.actual || '—', Boolean(ev.actual)]
      ].forEach(([label, value, isActual]) => {
        const box = document.createElement('div');
        box.className = 'cal-value-box' + (isActual ? ' actual' : '');
        const name = document.createElement('span');
        name.textContent = label;
        const strong = document.createElement('strong');
        strong.textContent = value;
        box.append(name, strong);
        values.appendChild(box);
      });

      const foot = document.createElement('div');
      foot.className = 'cal-card-foot';
      const target = document.createElement('span');
      target.textContent = 'Target: ' + (ev.target_pair || 'GOLD / EURUSD');
      foot.appendChild(target);
      const surprise = makeCalendarSurprise(ev.surprise);
      if (surprise) foot.appendChild(surprise);

      card.append(top, title, meta, values, foot);
      card.addEventListener('click', () => {
        selectedEventId = ev.event_id;
        updateStatus();
        window.scrollTo({ top: 0, behavior: 'smooth' });
      });
      return card;
    }

    function renderCalendar(data) {
      const body = document.getElementById('cal-body');
      const cards = document.getElementById('cal-cards');
      const summary = document.getElementById('cal-summary');
      const rawEvents = calendarView === 'past' ? data.calendar_past : data.calendar_upcoming;
      let events = currentCurrencyFilter === 'ALL' ? rawEvents : rawEvents.filter(e => e.country === currentCurrencyFilter);
      if (highImpactOnly) {
        events = events.filter(e => e.impact === 'High');
      }
      body.replaceChildren();
      if (cards) cards.replaceChildren();
      const highCount = events.filter(e => e.impact === 'High').length;
      const releasedCount = events.filter(e => e.status === 'RELEASED').length;
      if (summary) {
        summary.innerHTML = events.length
          ? `<span><strong>${events.length}</strong> events • <strong>${highCount}</strong> high impact • <strong>${releasedCount}</strong> released</span><span>Bangladesh time (BST) • tap an event to load its plan</span>`
          : `<span>No events for this filter.</span><span>Bangladesh time (BST)</span>`;
      }
      if (!events.length) {
        const row = body.insertRow();
        const cell = row.insertCell();
        cell.colSpan = 8;
        cell.style.textAlign = 'center';
        cell.style.color = 'var(--muted)';
        cell.textContent = calendarView === 'past' ? 'No archived macro events for selected filter.' : 'No upcoming macro events for selected filter.';
        return;
      }

      let currentDate = '';
      events.forEach(ev => {
        if (ev.date_label && ev.date_label !== currentDate) {
          currentDate = ev.date_label;
          const groupRow = body.insertRow();
          groupRow.className = 'cal-group-row';
          const groupCell = groupRow.insertCell();
          groupCell.colSpan = 8;
          groupCell.textContent = `${currentDate} • Bangladesh time (BST)`;
        }
        const row = body.insertRow();
        if (ev.event_id === data.selected_event_id) row.classList.add('selected-event');

        const currencyCell = row.insertCell();
        const flag = document.createElement('span');
        flag.className = 'cal-flag';
        flag.textContent = `${CAL_FLAGS[ev.country] || '🌐'} ${ev.country || 'USD'}`;
        currencyCell.appendChild(flag);

        const eventCell = row.insertCell();
        const title = document.createElement('span');
        title.className = 'cal-event-title';
        title.textContent = ev.title || 'Macro event';
        const sub = document.createElement('span');
        sub.className = 'cal-event-sub';
        sub.textContent = (ev.status || 'UPCOMING') + (ev.surprise ? ' • ' + ev.surprise : '');
        eventCell.append(title, sub);

        const targetCell = row.insertCell();
        targetCell.style.fontFamily = "'JetBrains Mono'";
        targetCell.style.color = '#00f2fe';
        targetCell.style.fontWeight = '700';
        targetCell.textContent = ev.target_pair || 'GOLD / EURUSD';

        const timeCell = row.insertCell();
        timeCell.style.fontFamily = "'JetBrains Mono'";
        timeCell.style.lineHeight = '1.5';
        const timeMain = document.createElement('div');
        timeMain.textContent = `${ev.time_bd || ''} BD`;
        const timeSub = document.createElement('div');
        timeSub.style.color = '#64748b';
        timeSub.style.fontSize = '10px';
        timeSub.textContent = `${ev.time_gmt || ''} GMT`;
        timeCell.append(timeMain, timeSub);

        const impactCell = row.insertCell();
        const impact = document.createElement('span');
        impact.className = 'cal-impact-pill ' + (ev.impact === 'High' ? 'high' : 'medium');
        impact.textContent = ev.impact === 'High' ? '● HIGH' : '● MEDIUM';
        impactCell.appendChild(impact);

        const forecastCell = row.insertCell();
        forecastCell.style.fontFamily = "'JetBrains Mono'";
        forecastCell.textContent = ev.forecast || '—';

        const previousCell = row.insertCell();
        previousCell.style.fontFamily = "'JetBrains Mono'";
        previousCell.textContent = ev.previous || '—';

        const actualCell = row.insertCell();
        actualCell.style.fontFamily = "'JetBrains Mono'";
        const actualText = document.createElement('span');
        actualText.className = ev.actual ? 'cal-actual has' : '';
        actualText.textContent = ev.actual || '—';
        actualCell.appendChild(actualText);
        const surprise = makeCalendarSurprise(ev.surprise);
        if (surprise) actualCell.appendChild(document.createElement('br')), actualCell.appendChild(surprise);

        row.addEventListener('click', () => {
          selectedEventId = ev.event_id;
          updateStatus();
          window.scrollTo({ top: 0, behavior: 'smooth' });
        });
        if (cards) cards.appendChild(makeCalendarCard(ev, data.selected_event_id));
      });
    }

    function setCalendarView(view) {
      calendarView = view;
      document.getElementById('upcoming-tab').classList.toggle('active', view === 'upcoming');
      document.getElementById('past-tab').classList.toggle('active', view === 'past');
      if (view === 'upcoming') {
        selectedEventId = null;
        updateStatus();
      } else if (currentSignalData) {
        renderCalendar(currentSignalData);
      }
    }

    function renderConfirmation(confirmation, sources, dataSources) {
      const status = document.getElementById('confirmation-status');
      status.textContent = confirmation.status;
      status.className = 'confirmation-status ' + (confirmation.status === 'CONFIRMED' ? 'confirmed' : confirmation.status === 'NOT CONFIRMED' || confirmation.status === 'NO CLEAR DIRECTION' ? 'unconfirmed' : 'pending');
      document.getElementById('confirmation-direction').textContent = confirmation.direction;

      const labels = {
        dxy_aligned: 'DXY 1H + 4H aligned',
        eurusd_confirms: 'EUR/USD confirms',
        gold_confirms: 'Gold confirms',
        yields_confirm: 'US yields confirm'
      };
      const checks = document.getElementById('confirmation-checks');
      checks.replaceChildren();
      Object.entries(labels).forEach(([key, label]) => {
        const item = document.createElement('div');
        item.textContent = label + ': ' + (confirmation.checks[key] ? 'Yes' : 'No');
        checks.appendChild(item);
      });

      const links = document.getElementById('source-links');
      links.replaceChildren();
      sources.forEach(source => {
        const link = document.createElement('a');
        link.href = source.url;
        link.target = '_blank';
        link.rel = 'noopener noreferrer';
        link.textContent = source.label;
        links.appendChild(link);
      });
      const marketTime = formatTimestamp(dataSources.market_updated_at);
      const dxyTime = formatTimestamp(dataSources.dxy_updated_at);
      const calendarTime = formatTimestamp(dataSources.calendar_updated_at);
      document.getElementById('feed-status').textContent = `${dataSources.market_provider} | Last market update: ${marketTime} | DXY update: ${dxyTime}\n${dataSources.calendar_provider} | Last calendar update: ${calendarTime} | Market refresh ~${dataSources.refresh_intervals.market_quotes_seconds}s, calendar sync ~${dataSources.refresh_intervals.economic_calendar_minutes}m. BLS/FXStreet/MUFG links are references, not ingested feeds.`;
    }

    setInterval(updateStatus, 5000);
    updateStatus();

    applyPlaybookControls();
    bindPlaybookControls();
    bindAlertControls();
    loadAlertStatus();
    setInterval(loadAlertStatus, 60000);
    updateRadarSoundLabel();
    const radarSoundBtn = document.getElementById('radar-sound-btn');
    if (radarSoundBtn) radarSoundBtn.addEventListener('click', toggleRadarSound);
    window.addEventListener('pointerdown', () => { if (radarSoundOn) radarAudio(); }, { once: true });
    setInterval(tickRadarClock, 1000);

    setInterval(() => {
      const now = new Date();
      document.getElementById('live-time').innerText = now.toLocaleString('en-GB', { timeZone: 'Asia/Dhaka', day: '2-digit', month: 'short', hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: true }) + ' BD Time';
    }, 1000);

    if ('serviceWorker' in navigator) {
      navigator.serviceWorker.register('/service-worker.js').catch(error => console.error('PWA setup failed:', error));
    }
  </script>
</body>
</html>
"""

@app.route("/")
def index():
    return render_template_string(HTML_TEMPLATE)

@app.route("/api/alerts/status")
def alerts_status():
  notifier = alerts.DiscordNotifier(os.environ.get("DISCORD_WEBHOOK_URL"))
  public_key = None
  if push.PUSH_AVAILABLE:
    try:
      public_key = push.ensure_keys(PUSH_KEYS_FILE).get("public_key")
    except Exception:
      public_key = None
  return jsonify({
    "discord_configured": notifier.configured,
    "push_available": push.PUSH_AVAILABLE,
    "public_key": public_key,
    "subscribers": len(push.load_subscriptions(PUSH_SUBS_FILE)),
    "server_push": True,
  })

def _alerts_write_allowed():
  if request.remote_addr in {"127.0.0.1", "::1"}:
    return True
  expected_key = os.environ.get("DASHBOARD_ACCESS_KEY", "")
  if not expected_key:
    return False
  supplied = request.headers.get("X-Dashboard-Key", "")
  return hmac.compare_digest(supplied, expected_key)

@app.route("/api/alerts/test", methods=["POST"])
def alerts_test():
  if not _alerts_write_allowed():
    return jsonify({"error": "Set DASHBOARD_ACCESS_KEY and send X-Dashboard-Key to test alerts."}), 401
  book = build_live_playbook()
  payload = alerts.build_push_payload(book, ["manual test"])
  discord_sent = alerts.DiscordNotifier(os.environ.get("DISCORD_WEBHOOK_URL")).send(
    alerts.build_discord_payload(book, ["manual test"])
  )
  push_result = push.notify_all(PUSH_SUBS_FILE, PUSH_KEYS_FILE, payload)
  return jsonify({
    "ok": discord_sent or push_result.get("sent", 0) > 0,
    "discord_sent": discord_sent,
    "push": push_result,
  })

@app.route("/api/push/subscribe", methods=["POST"])
def push_subscribe():
  result = push.add_subscription(PUSH_SUBS_FILE, request.get_json(silent=True) or {})
  return jsonify(result), (200 if result.get("ok") else 400)

@app.route("/api/push/unsubscribe", methods=["POST"])
def push_unsubscribe():
  data = request.get_json(silent=True) or {}
  endpoint = str(data.get("endpoint", ""))
  if not endpoint:
    return jsonify({"ok": False, "error": "endpoint is required"}), 400
  return jsonify(push.remove_subscription(PUSH_SUBS_FILE, endpoint))

@app.route("/healthz")
def health_check():
  return jsonify({"status": "ok"})

@app.route("/service-worker.js")
def pwa_service_worker():
  response = send_file(BASE_DIR / "static" / "service-worker.js", mimetype="application/javascript")
  response.headers["Service-Worker-Allowed"] = "/"
  return response

def _float_input(payload, key):
  try:
    value = float(payload.get(key))
    return value if math.isfinite(value) else None
  except (TypeError, ValueError):
    return None

def _paper_write_auth_error():
  expected_key = os.environ.get("DASHBOARD_ACCESS_KEY", "")
  if not expected_key:
    return jsonify({"error": "Paper write endpoints are disabled until DASHBOARD_ACCESS_KEY is configured."}), 503
  supplied_key = request.headers.get("X-Dashboard-Key", "")
  if not hmac.compare_digest(supplied_key, expected_key):
    return jsonify({"error": "Unauthorized paper write request."}), 401
  return None

def _paper_contract(symbol, price):
  return paper_contract(symbol, price)

def _paper_preflight(payload, ledger, now):
  symbol = str(payload.get("symbol", "")).upper().replace("/", "")
  current_price = float(g_prices.get(symbol, 0.0))
  requested_entry = _float_input(payload, "entry")
  entry = requested_entry or current_price
  stop_loss = _float_input(payload, "stop_loss") or 0.0
  take_profit = _float_input(payload, "take_profit") or 0.0
  pip_size, pip_value, contract_size = _paper_contract(symbol, current_price)
  notional_per_lot = contract_size * entry if symbol in {"EURUSD", "GOLD"} else contract_size
  spread = _float_input(payload, "spread_pips")
  liquidity = g_liquidity.get(symbol, {})

  result = evaluate_preflight(
    symbol=symbol,
    side=str(payload.get("side", "")),
    entry=entry,
    stop_loss=stop_loss,
    take_profit=take_profit,
    balance=float(ledger.get("balance", 0.0)),
    pip_size=pip_size,
    pip_value_per_lot=pip_value,
    spread_pips=spread,
    dxy_1h=g_dxy_trends["1h"]["trend"],
    dxy_4h=g_dxy_trends["4h"]["trend"],
    volume_ratio=liquidity.get("volume_ratio"),
    price_vs_vwap=liquidity.get("price_vs_vwap"),
    events=g_all_calendar,
    now=now,
    risk_fraction=0.01,
    max_spread_pips=1.5,
    notional_per_lot=notional_per_lot,
    max_leverage=1.0,
  )
  if symbol not in PAPER_SYMBOLS:
    result["reasons"].append("This paper module supports EURUSD, USDJPY, USDCAD, and GOLD only.")
  if current_price <= 0:
    result["reasons"].append("Current instrument quote is unavailable.")
  elif requested_entry is not None and abs(requested_entry - current_price) / current_price > 0.001:
    result["reasons"].append("Entry differs from the current quote by more than 0.10%.")
  if ledger.get("positions"):
    result["reasons"].append("Close the existing paper position before opening another.")

  market_time = datetime.fromisoformat(g_market_updated_at) if g_market_updated_at else None
  if market_time is None or (now - market_time.astimezone(timezone.utc)).total_seconds() > 300:
    result["reasons"].append("Market quote is missing or older than five minutes.")
  quote_time = datetime.fromisoformat(g_price_updated_at[symbol]) if symbol in g_price_updated_at and g_price_updated_at[symbol] else None
  if quote_time is None or (now - quote_time.astimezone(timezone.utc)).total_seconds() > 300:
    result["reasons"].append("Selected instrument quote is missing or older than five minutes.")
  dxy_time = datetime.fromisoformat(g_dxy_updated_at) if g_dxy_updated_at else None
  if dxy_time is None or (now - dxy_time.astimezone(timezone.utc)).total_seconds() > 900:
    result["reasons"].append("DXY 1H/4H data is missing or older than 15 minutes.")
  if g_calendar_updated_at is None or (now - g_calendar_updated_at).total_seconds() > 21600:
    result["reasons"].append("Economic calendar is missing or older than six hours.")
  if not g_all_calendar:
    result["reasons"].append("No USD calendar events are available; verify the economic calendar feed.")

  equity = paper_equity(ledger, g_prices)
  result["reasons"].extend(ledger_gate(ledger, now, equity))
  result["allowed"] = not result["reasons"]
  result["current_price"] = current_price
  result["spread_limit_pips"] = 1.5
  result["market_context"] = {
    "dxy_1h": g_dxy_trends["1h"],
    "dxy_4h": g_dxy_trends["4h"],
    "volume_ratio": liquidity.get("volume_ratio"),
    "vwap": liquidity.get("vwap"),
    "price_vs_vwap": liquidity.get("price_vs_vwap"),
    "updated_at": g_market_updated_at,
    "quote_updated_at": g_price_updated_at.get(symbol),
    "calendar_updated_at": g_calendar_updated_at.isoformat() if g_calendar_updated_at else None,
  }
  return result

@app.route("/api/paper/status")
def api_paper_status():
  refresh_prices_if_needed()
  return jsonify({"paper": paper_status(), "prices": g_prices, "dxy_trends": g_dxy_trends, "liquidity": g_liquidity, "market_updated_at": g_market_updated_at})

@app.route("/api/paper/account", methods=["POST"])
def api_paper_account():
  global g_paper_ledger
  auth_error = _paper_write_auth_error()
  if auth_error:
    return auth_error
  payload = request.get_json(silent=True) or {}
  balance = _float_input(payload, "balance")
  if balance is None or balance <= 0:
    return jsonify({"error": "Enter a positive paper-account balance."}), 400
  with g_paper_lock:
    ledger = ensure_paper_ledger()
    if ledger.get("positions") or ledger.get("closed_trades"):
      return jsonify({"error": "Starting balance can only be changed before the first paper trade."}), 409
    g_paper_ledger = new_ledger(balance, datetime.now(timezone.utc))
    save_paper_ledger()
  return jsonify(paper_status())

@app.route("/api/paper/evaluate", methods=["POST"])
def api_paper_evaluate():
  auth_error = _paper_write_auth_error()
  if auth_error:
    return auth_error
  refresh_prices_if_needed()
  payload = request.get_json(silent=True) or {}
  now = datetime.now(timezone.utc)
  with g_paper_lock:
    ledger = ensure_paper_ledger()
    result = _paper_preflight(payload, ledger, now)
    save_paper_ledger()
  return jsonify(result)

@app.route("/api/paper/open", methods=["POST"])
def api_paper_open():
  auth_error = _paper_write_auth_error()
  if auth_error:
    return auth_error
  refresh_prices_if_needed()
  payload = request.get_json(silent=True) or {}
  now = datetime.now(timezone.utc)
  with g_paper_lock:
    ledger = ensure_paper_ledger()
    manage_paper_positions(ledger, g_prices, now)
    result = _paper_preflight(payload, ledger, now)
    if not result["allowed"]:
      save_paper_ledger()
      return jsonify(result), 409
    symbol = str(payload["symbol"]).upper().replace("/", "")
    entry = float(payload.get("entry") or result["current_price"])
    pip_size, pip_value, contract_size = _paper_contract(symbol, result["current_price"])
    notional_per_lot = contract_size * entry if symbol in {"EURUSD", "GOLD"} else contract_size
    position = open_paper_position(
      ledger,
      symbol=symbol,
      side=str(payload["side"]),
      entry=entry,
      stop_loss=float(payload["stop_loss"]),
      take_profit=float(payload["take_profit"]),
      pip_size=pip_size,
      pip_value_per_lot=pip_value,
      spread_pips=float(payload["spread_pips"]),
      now=now,
      risk_fraction=0.01,
      notional_per_lot=notional_per_lot,
      max_leverage=1.0,
      z_score=_float_input(payload, "z_score"),
      verdict=str(payload["verdict"]) if payload.get("verdict") else None,
      signal_id=str(payload["signal_id"]) if payload.get("signal_id") else None,
    )
    save_paper_ledger()
  return jsonify({"opened": True, "mode": "paper", "position": position, "paper": paper_status(now)})

@app.route("/api/status")
def api_status():
    refresh_prices_if_needed()
    now = datetime.now(timezone.utc)

    with g_cache_lock:
        events = list(g_events)
        all_cal = list(g_all_calendar)

    requested_event_id = request.args.get("event")
    target_ev = next((ev for ev in all_cal if ev.get("event_id") == requested_event_id), None)
    if target_ev is None:
      target_ev = _pick_target_event(events, now)

    if target_ev:
        secs_left = (target_ev["_dt_utc"] - now).total_seconds()
        total_s = int(abs(secs_left))
        hours = total_s // 3600
        mins = (total_s % 3600) // 60
        secs = total_s % 60
        sign = "-" if secs_left > 0 else "+"
        countdown_text = f"T{sign}{hours:02d}:{mins:02d}:{secs:02d}"
        ev_country = target_ev.get("country", "USD").upper()
        ev_title = f"[{ev_country}] {target_ev.get('title', 'High-Impact Event')}"
        ev_bd_dt = target_ev["_dt_utc"].astimezone(BST_TZ)
        ev_bst = ev_bd_dt.strftime("%I:%M %p BD Time")
        ev_gmt = target_ev["_dt_utc"].astimezone(UK_TZ).strftime("%I:%M %p GMT")
        ev_date = ev_bd_dt.strftime("%d %b")
        ev_time = f"{ev_date} • {ev_bst} ({ev_gmt})"
        bd_release_time = ev_bd_dt.strftime("%d %b • %I:%M:%S %p BD Time")
        bd_entry_start = (ev_bd_dt + timedelta(seconds=30)).strftime("%I:%M:%S %p")
        bd_entry_end = (ev_bd_dt + timedelta(seconds=60)).strftime("%I:%M:%S %p BD Time")
        bd_entry_window = f"{bd_entry_start} – {bd_entry_end} (30s–1m Retest)"
        fc_val = target_ev.get("forecast", "—")
        prv_val = target_ev.get("previous", "—")
        actual_val = target_ev.get("actual", "")
    else:
        countdown_text = "NO UPCOMING HIGH-IMPACT NEWS"
        ev_title = "Live Market Bias"
        ev_bd_dt = now.astimezone(BST_TZ)
        ev_bst = ev_bd_dt.strftime("%I:%M %p BD Time")
        ev_gmt = now.astimezone(UK_TZ).strftime("%I:%M %p GMT")
        ev_date = ev_bd_dt.strftime("%d %b")
        ev_time = f"{ev_date} • {ev_bst} ({ev_gmt})"
        bd_release_time = ev_time
        bd_entry_window = "Wait for scheduled high-impact release"
        fc_val = "—"
        prv_val = "—"
        actual_val = ""

    market_data_fresh = False
    if g_market_updated_at:
      market_updated = datetime.fromisoformat(g_market_updated_at).astimezone(timezone.utc)
      market_age_seconds = (now - market_updated).total_seconds()
      market_data_fresh = 0 <= market_age_seconds <= 300
    analysis = compute_institutional_quant(
      target_ev,
      g_prices,
      g_slopes,
      daily_chg=g_daily_chg,
      atrs=g_atrs,
      market_data_fresh=market_data_fresh,
    )
    _ensure_logged_event_ids()
    for ev in events:
      event_id = ev.get("event_id")
      if not event_id or event_id in g_logged_event_ids or not str(ev.get("actual", "")).strip():
        continue
      ev_analysis = analysis if target_ev and event_id == target_ev.get("event_id") else compute_institutional_quant(
        ev, g_prices, g_slopes, daily_chg=g_daily_chg, atrs=g_atrs, market_data_fresh=market_data_fresh
      )
      _log_new_actual(ev, ev_analysis, prices=g_prices, daily_chg=g_daily_chg, atrs=g_atrs)
    ev_country_code = target_ev.get("country", "USD").upper() if target_ev else "USD"
    ev_title_upper = (target_ev.get("title", "") if target_ev else "").upper()
    cluster_events = []
    if target_ev:
      cluster_events = [
        ev for ev in all_cal
        if ev.get("country", "").upper() == ev_country_code
        and ev.get("_dt_utc") == target_ev.get("_dt_utc")
        and ev.get("impact") in {"High", "Medium"}
      ]
    if len(cluster_events) > 1:
      signed_fund_sum = 0.0
      tech_pct_val = 50
      tech_bias_val = "Neutral"
      for cev in cluster_events:
        c_tf = _compute_tech_fund_breakdown(
          ev_country_code,
          any(k in (cev.get("title", "")).upper() for k in INVERTED_METRICS),
          _number(cev.get("forecast", "")),
          cev.get("previous", ""),
          _number(cev.get("actual", "")),
          analysis.get("z_score", 0.0),
          g_prices,
          g_slopes,
          g_daily_chg,
        )
        tech_pct_val = c_tf["technical_pct"]
        tech_bias_val = c_tf["technical_bias"]
        sign = 1.0 if "Bullish" in c_tf["fundamental_bias"] else (-1.0 if "Bearish" in c_tf["fundamental_bias"] else 0.0)
        weight = 1.5 if cev.get("impact") == "High" else 0.8
        signed_fund_sum += sign * (c_tf["fundamental_pct"] - 50.0) * weight
      avg_mag = min(35.0, abs(signed_fund_sum) / max(1.0, len(cluster_events)))
      fund_pct_val = int(round(50.0 + avg_mag))
      if signed_fund_sum > 3.0:
        fund_bias_val = f"{ev_country_code} Bullish"
      elif signed_fund_sum < -3.0:
        fund_bias_val = f"{ev_country_code} Bearish"
      else:
        fund_bias_val = "Neutral"
      same_dir = (
        ("Bullish" in tech_bias_val and "Bullish" in fund_bias_val)
        or ("Bearish" in tech_bias_val and "Bearish" in fund_bias_val)
      )
      combined_pct_val = int(round(min(85.0, (tech_pct_val * 0.5 + fund_pct_val * 0.5) + (6.0 if same_dir else 0.0))))
      tf_breakdown = {
        "score_is_heuristic": True,
        "technical_pct": tech_pct_val,
        "technical_bias": tech_bias_val,
        "fundamental_pct": fund_pct_val,
        "fundamental_bias": fund_bias_val,
        "combined_pct": combined_pct_val,
        "impacted_markets": _impacted_markets_for_country(ev_country_code),
        "cluster_note": f"Cluster Consensus: {len(cluster_events)} simultaneous {ev_country_code} releases combined",
      }
      if ev_country_code == "CAD" and not _number(actual_val):
        if "Bearish" in fund_bias_val:
          analysis["usd_verdict"] = f"CLUSTER CAD BEARISH ({combined_pct_val}%)"
          analysis["theme"] = "bullish"
          analysis["signals"]["USDCAD"] = f"Bullish bias (Cluster CAD Bearish {fund_pct_val}%)"
        elif "Bullish" in fund_bias_val:
          analysis["usd_verdict"] = f"CLUSTER CAD BULLISH ({combined_pct_val}%)"
          analysis["theme"] = "bearish"
          analysis["signals"]["USDCAD"] = f"Bearish bias (Cluster CAD Bullish {fund_pct_val}%)"
        else:
          analysis["usd_verdict"] = f"CLUSTER CAD MIXED ({combined_pct_val}%)"
          analysis["theme"] = "neutral"
          analysis["signals"]["USDCAD"] = "Neutral (mixed simultaneous CAD releases)"
    else:
      tf_breakdown = _compute_tech_fund_breakdown(
        ev_country_code,
        any(k in ev_title_upper for k in INVERTED_METRICS),
        _number(fc_val),
        prv_val,
        _number(actual_val),
        analysis.get("z_score", 0.0),
        g_prices,
        g_slopes,
        g_daily_chg,
      )
    paper = paper_status(now)
    spike_radar = compute_spike_radar(
      target_ev,
      now,
      prices=g_prices,
      atrs=g_atrs,
      window_moves=g_window_moves,
      slopes=g_slopes,
      daily_chg=g_daily_chg,
      technicals=g_technicals,
      liquidity=g_liquidity,
      dxy_trends=g_dxy_trends,
      balance=float(paper.get("balance", DEFAULT_PAPER_BALANCE)),
    )
    news_playbook = compute_news_playbook(
      target_ev,
      now,
      prices=g_prices,
      atrs=g_atrs,
      window_moves=g_window_moves,
      technicals=g_technicals,
      daily_chg=g_daily_chg,
      dxy_trends=g_dxy_trends,
      vix=g_prices.get("VIX"),
      balance=float(paper.get("balance", DEFAULT_PAPER_BALANCE)),
      settings=parse_settings(request.args),
    )
    manipulation_watch = compute_manipulation_watch(
      target_ev,
      now,
      candles=g_candles,
      prices=g_prices,
      atrs=g_atrs,
      directions={row["symbol"]: row["direction"] for row in news_playbook["symbols"]},
    )
    event_pending = False
    if target_ev and target_ev.get("impact") == "High" and not target_ev.get("actual"):
      event_title = target_ev.get("title", "").upper()
      is_key_release = any(keyword in event_title for keyword in ("CPI", "PPI", "NON-FARM", "NONFARM", "PAYROLL", "FOMC"))
      age = now - target_ev["_dt_utc"]
      event_pending = is_key_release and timedelta(minutes=-30) <= age <= timedelta(hours=4)
    direction_confirmation = assess_direction_confirmation(
      analysis["usd_verdict"],
      g_dxy_trends["1h"]["trend"],
      g_dxy_trends["4h"]["trend"],
      g_daily_chg,
      event_actual_pending=event_pending,
    )

    def format_calendar_event(c):
      country = c.get("country", "USD").upper()
      target_pair = (
          "USDCAD" if country == "CAD"
          else "GBPUSD" if country == "GBP"
          else "EURUSD" if country == "EUR"
          else "USDJPY" if country == "JPY"
          else "GOLD / EURUSD"
      )
      ev_bst = c["_dt_utc"].astimezone(BST_TZ).strftime("%I:%M %p")
      ev_gmt = c["_dt_utc"].astimezone(UK_TZ).strftime("%I:%M %p")
      ev_date = c["_dt_utc"].astimezone(BST_TZ).strftime("%d %b")
      ev_day = c["_dt_utc"].astimezone(BST_TZ).strftime("%a, %d %b")
      seconds = (c["_dt_utc"] - now).total_seconds()
      actual = str(c.get("actual", "") or "").strip()
      if actual:
        status = "RELEASED"
      elif seconds <= 0:
        status = "AWAITING ACTUAL"
      elif seconds <= 600:
        status = "LIVE"
      elif seconds <= 1800:
        status = "SOON"
      else:
        status = "UPCOMING"
      act_num = _number(actual)
      fc_num = _number(c.get("forecast", ""))
      surprise = ""
      if act_num is not None and fc_num is not None:
        diff = act_num - fc_num
        if abs(diff) < 1e-9:
          surprise = "IN LINE"
        elif diff > 0:
          surprise = "ABOVE FORECAST"
        else:
          surprise = "BELOW FORECAST"
      return {
        "event_id": c["event_id"],
        "country": country,
        "target_pair": target_pair,
        "title": c.get("title"),
        "impact": c.get("impact"),
        "forecast": c.get("forecast"),
        "previous": c.get("previous"),
        "actual": actual,
        "actual_source": c.get("actual_source", ""),
        "formatted_time": f"{ev_date} • {ev_bst} BD ({ev_gmt} GMT)",
        "date_label": ev_day,
        "time_bd": ev_bst,
        "time_gmt": ev_gmt,
        "seconds_to_event": round(seconds, 1),
        "status": status,
        "surprise": surprise,
      }

    visible_impacts = {"High", "Medium"}
    upcoming_calendar = [format_calendar_event(c) for c in all_cal if c.get("impact") in visible_impacts and c["_dt_utc"] >= now]
    past_calendar = [format_calendar_event(c) for c in reversed(all_cal) if c.get("impact") in visible_impacts and c["_dt_utc"] < now]

    return jsonify({
        "event_title": ev_title,
        "event_time": ev_time,
        "bd_release_time": bd_release_time,
        "bd_entry_window": bd_entry_window,
        "event_actual": actual_val,
        "selected_event_id": target_ev.get("event_id") if target_ev else None,
        "countdown_text": countdown_text,
        "forecast": fc_val,
        "previous": prv_val,
        "analysis": analysis,
        "direction_confirmation": direction_confirmation,
        "spike_radar": spike_radar,
        "news_playbook": news_playbook,
        "manipulation_watch": manipulation_watch,
        "source_links": [
          {"label": "Yahoo Finance market data", "url": "https://finance.yahoo.com/"},
          {"label": "Forex Factory calendar feed", "url": FF_URL},
          {"label": "BLS Consumer Price Index", "url": "https://www.bls.gov/cpi/"},
          {"label": "Investing.com Economic Calendar", "url": "https://www.investing.com/economic-calendar/"},
          {"label": "CME FedWatch Tool", "url": "https://www.cmegroup.com/markets/interest-rates/cme-fedwatch-tool.html"},
        ],
        "data_sources": {
          "market_provider": "Yahoo Finance via yfinance (quotes, candles, volume/VWAP proxy)",
          "calendar_provider": "Forex Factory public weekly JSON feed",
          "market_updated_at": g_market_updated_at,
          "dxy_updated_at": g_dxy_updated_at,
          "calendar_updated_at": g_calendar_updated_at.isoformat() if g_calendar_updated_at else None,
          "refresh_intervals": {"market_quotes_seconds": 30, "economic_calendar_minutes": 30, "actual_numbers_seconds": 60, "dashboard_seconds": 5},
          "actual_numbers_provider": "TradingView public economic calendar endpoint",
          "research_links_are_ingested": False,
        },
        "paper": paper,
        "prices": g_prices,
        "slopes": g_slopes,
        "dxy_trends": g_dxy_trends,
        "dxy_updated_at": g_dxy_updated_at,
        "liquidity": g_liquidity,
        "daily_chg": g_daily_chg,
        "atrs": g_atrs,
        "technicals": g_technicals,
        "confluence": {
            pair: combine_fundamental_technical(
                analysis["signals"].get(pair, "No bias"),
                g_technicals.get(pair, {}).get("tech_bias", "NEUTRAL"),
            )
            for pair in ("GOLD", "EURUSD", "USDJPY", "USDCAD")
        },
        "tf_breakdown": tf_breakdown,
        "currency_strength": _compute_currency_strength(g_daily_chg, g_slopes),
        "trade_levels": _compute_atr_trade_levels(
            "USDCAD" if ev_country_code == "CAD" else "GOLD",
            g_prices.get("USDCAD" if ev_country_code == "CAD" else "GOLD", 0.0),
            g_atrs.get("USDCAD" if ev_country_code == "CAD" else "GOLD", 0.0),
            analysis["signals"].get("USDCAD" if ev_country_code == "CAD" else "GOLD", ""),
        ),
        "live_news": g_live_news,
        "calendar_upcoming": upcoming_calendar,
        "calendar_past": past_calendar,
        "market_updated_at": g_market_updated_at,
        "calendar_updated_at": g_calendar_updated_at.isoformat() if g_calendar_updated_at else None,
    })

def start_background_tasks():
  global g_background_started
  with g_background_lock:
    if g_background_started:
      return
    load_cached_calendar()
    ensure_paper_ledger()
    threading.Thread(target=background_calendar_sync, daemon=True).start()
    threading.Thread(target=background_actual_sync, daemon=True).start()
    threading.Thread(target=background_news_sync, daemon=True).start()
    threading.Thread(target=background_paper_monitor, daemon=True).start()
    threading.Thread(target=background_alert_loop, daemon=True).start()
    g_background_started = True


if __name__ == "__main__":
  start_background_tasks()
  port = int(os.environ.get("PORT", "5000"))
  print(f"\n[Risk-First Paper Trader] Launching on port {port} ...")
  app.run(host="0.0.0.0", port=port, debug=False)
