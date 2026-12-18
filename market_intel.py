"""
Live News RSS (FXStreet & Investing.com) + Multi-Indicator Technical Analysis
Designed for permanent, self-updating cloud or local operation.
"""

from datetime import datetime, timezone
import xml.etree.ElementTree as ET
import numpy as np
import pandas as pd
import requests

NEWS_FEEDS = [
    ("FXStreet News", "https://www.fxstreet.com/rss/news"),
    ("FXStreet Analysis", "https://www.fxstreet.com/rss/analysis"),
    ("Investing.com Forex", "https://www.investing.com/rss/news_1.rss"),
]

_USD_BULL_WEIGHTS = {
    "hawkish": 2, "rate hike": 2, "higher for longer": 2, "hot inflation": 2, "cpi beats": 2,
    "dollar surges": 2, "dollar rallies": 2, "usd climbs": 1, "usd strengthens": 1,
    "treasury yields rise": 2, "yields surge": 2, "payrolls beat": 2, "strong jobs": 2,
    "fed holds": 1, "cut delay": 2, "beat forecast": 1, "hotter than expected": 2,
}
_USD_BEAR_WEIGHTS = {
    "dovish": 2, "rate cut": 2, "cooling inflation": 2, "cpi misses": 2, "dollar drops": 2,
    "dollar slides": 2, "dollar falls": 2, "usd weakens": 1, "treasury yields fall": 2,
    "yields drop": 2, "weak jobs": 2, "unemployment rises": 2, "cooler than expected": 2,
    "misses forecast": 1,
}
_GOLD_BULL_WEIGHTS = {
    "gold surges": 2, "gold rallies": 2, "gold climbs": 1, "gold hits": 1, "xau/usd rises": 2,
    "safe haven": 2, "geopolitical": 1, "central bank buying": 2, "gold bullish": 2,
}
_GOLD_BEAR_WEIGHTS = {
    "gold falls": 2, "gold drops": 2, "gold slides": 2, "gold retreats": 1, "xau/usd drops": 2,
    "gold bearish": 2, "gold tumbles": 2,
}
_NEGATIONS = ("not ", "no ", "less ", "fails to ", "unlikely ")


def _weighted_lexicon_score(text: str, weights: dict[str, int]) -> int:
    score = 0
    for kw, w in weights.items():
        idx = text.find(kw)
        if idx != -1:
            prefix = text[max(0, idx - 16):idx]
            negated = any(neg in prefix for neg in _NEGATIONS)
            score += -w if negated else w
    return score


def classify_headline_sentiment(title: str) -> dict:
    text = (title or "").lower()
    usd_score = _weighted_lexicon_score(text, _USD_BULL_WEIGHTS) - _weighted_lexicon_score(text, _USD_BEAR_WEIGHTS)
    gold_score = _weighted_lexicon_score(text, _GOLD_BULL_WEIGHTS) - _weighted_lexicon_score(text, _GOLD_BEAR_WEIGHTS)

    if gold_score > 0 or usd_score < 0:
        tag = "GOLD BUY / USD SELL"
    elif gold_score < 0 or usd_score > 0:
        tag = "USD BUY / GOLD SELL"
    else:
        tag = "NEUTRAL / INFO"
    return {"tag": tag, "usd_score": usd_score, "gold_score": gold_score, "model": "fx_lexicon"}


def fetch_live_news_feeds(limit: int = 12) -> dict:
    items = []
    feed_status = {}
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

    for source_name, url in NEWS_FEEDS:
        try:
            resp = requests.get(url, timeout=8, headers=headers)
            if resp.status_code != 200:
                feed_status[source_name] = f"HTTP {resp.status_code}"
                continue
            root = ET.fromstring(resp.text)
            count = 0
            for item in root.findall(".//item")[:6]:
                title = (item.findtext("title") or "").strip()
                link = (item.findtext("link") or "").strip()
                pub_date = (item.findtext("pubDate") or "").strip()
                if not title:
                    continue
                sent = classify_headline_sentiment(title)
                items.append({
                    "source": source_name,
                    "title": title,
                    "link": link,
                    "pub_date": pub_date,
                    "sentiment": sent["tag"],
                    "usd_score": sent["usd_score"],
                    "gold_score": sent["gold_score"],
                })
                count += 1
            feed_status[source_name] = f"OK ({count})"
        except Exception as exc:
            feed_status[source_name] = f"ERR: {exc.__class__.__name__}"

    total_usd = sum(i["usd_score"] for i in items)
    total_gold = sum(i["gold_score"] for i in items)
    if total_usd > 1 or total_gold < -1:
        overall = "USD BULLISH / GOLD BEARISH"
    elif total_usd < -1 or total_gold > 1:
        overall = "USD BEARISH / GOLD BULLISH"
    else:
        overall = "MIXED / NEUTRAL"

    return {
        "headlines": items[:limit],
        "feed_status": feed_status,
        "overall_sentiment": overall,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


def compute_rsi(closes: pd.Series, period: int = 14) -> float | None:
    if len(closes) < period + 1:
        return None
    delta = closes.diff()
    gain = delta.clip(lower=0.0).ewm(alpha=1.0 / period, adjust=False).mean()
    loss = (-delta.clip(upper=0.0)).ewm(alpha=1.0 / period, adjust=False).mean()
    last_loss = float(loss.iloc[-1])
    last_gain = float(gain.iloc[-1])
    if last_loss == 0.0:
        return 100.0 if last_gain > 0 else 50.0
    rs = last_gain / last_loss
    return round(100.0 - (100.0 / (1.0 + rs)), 2)


def compute_technical_snapshot(df_15m: pd.DataFrame) -> dict:
    empty = {
        "rsi_14": None,
        "ema_20": None,
        "ema_50": None,
        "support": None,
        "resistance": None,
        "tech_bias": "NEUTRAL",
        "summary": "Waiting for 15m candles",
    }
    if df_15m is None or df_15m.empty or "Close" not in df_15m.columns:
        return empty

    close_s = df_15m["Close"].iloc[:, 0] if isinstance(df_15m["Close"], pd.DataFrame) else df_15m["Close"]
    high_s = df_15m["High"].iloc[:, 0] if isinstance(df_15m["High"], pd.DataFrame) else df_15m["High"]
    low_s = df_15m["Low"].iloc[:, 0] if isinstance(df_15m["Low"], pd.DataFrame) else df_15m["Low"]

    close_s = close_s.dropna().astype(float)
    high_s = high_s.dropna().astype(float)
    low_s = low_s.dropna().astype(float)
    if len(close_s) < 20:
        return empty

    last_price = float(close_s.iloc[-1])
    rsi = compute_rsi(close_s, 14)
    ema20 = float(close_s.ewm(span=20, adjust=False).mean().iloc[-1])
    ema50 = float(close_s.ewm(span=50, adjust=False).mean().iloc[-1])
    support = float(low_s.iloc[-20:].min())
    resistance = float(high_s.iloc[-20:].max())

    score = 0
    if last_price > ema20 > ema50:
        score += 2
    elif last_price < ema20 < ema50:
        score -= 2
    elif last_price > ema20:
        score += 1
    elif last_price < ema20:
        score -= 1

    if rsi is not None:
        if rsi >= 55 and rsi < 75:
            score += 1
        elif rsi <= 45 and rsi > 25:
            score -= 1

    if score >= 2:
        tech_bias = "BUY ▲ (BULLISH)"
    elif score <= -2:
        tech_bias = "SELL ▼ (BEARISH)"
    else:
        tech_bias = "NEUTRAL"

    return {
        "rsi_14": rsi,
        "ema_20": round(ema20, 4),
        "ema_50": round(ema50, 4),
        "support": round(support, 4),
        "resistance": round(resistance, 4),
        "tech_bias": tech_bias,
        "summary": f"RSI {rsi if rsi is not None else '—'} | EMA20 {ema20:.4f} vs EMA50 {ema50:.4f}",
    }


def combine_fundamental_technical(fund_signal: str, tech_bias: str) -> str:
    fund_up = "Bullish" in fund_signal or "BUY" in fund_signal
    fund_dn = "Bearish" in fund_signal or "SELL" in fund_signal
    tech_up = "BUY" in tech_bias or "BULLISH" in tech_bias
    tech_dn = "SELL" in tech_bias or "BEARISH" in tech_bias

    if fund_up and tech_up:
        return "STRONG BUY ▲ (Fund + Tech Aligned)"
    if fund_dn and tech_dn:
        return "STRONG SELL ▼ (Fund + Tech Aligned)"
    if (fund_up and tech_dn) or (fund_dn and tech_up):
        return "CONFLICT — WAIT (Fund vs Tech)"
    if tech_up:
        return "TECH BUY ▲ (Wait News)"
    if tech_dn:
        return "TECH SELL ▼ (Wait News)"
    return "NEUTRAL — WAIT"
