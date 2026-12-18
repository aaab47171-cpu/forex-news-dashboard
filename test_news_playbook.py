import unittest
from datetime import datetime, timedelta, timezone

from news_playbook import (
    NEWS_ATR_FACTOR,
    compute_news_playbook,
    confidence_score,
    instrument_direction,
    manipulation_risk,
    news_atr,
    parse_settings,
    playbook_status,
    spike_chance,
    sweep_risk,
    usd_expectation,
)


EVENT_TIME = datetime(2026, 12, 15, 13, 30, tzinfo=timezone.utc)


def make_event(**overrides):
    event = {
        "event_id": "USD|Core PPI m/m|2026-12-15T13:30:00+00:00",
        "title": "Core PPI m/m",
        "country": "USD",
        "impact": "High",
        "forecast": "0.4%",
        "previous": "0.3%",
        "actual": "",
        "_dt_utc": EVENT_TIME,
    }
    event.update(overrides)
    return event


class PlaybookSettingsTests(unittest.TestCase):
    def test_defaults_and_clamping(self):
        defaults = parse_settings(None)
        self.assertEqual(defaults["risk_mode"], "balanced")
        self.assertEqual(defaults["max_lead_minutes"], 15)
        self.assertEqual(defaults["min_confidence"], 70)
        self.assertEqual(defaults["binary_expiry_seconds"], 60)
        self.assertTrue(defaults["safe_mode"])

        clamped = parse_settings({
            "risk_mode": "unknown",
            "lead": "1",
            "min_confidence": "10",
            "expiry": "9999",
            "safe": "0",
        })
        self.assertEqual(clamped["risk_mode"], "balanced")
        self.assertEqual(clamped["max_lead_minutes"], 5)
        self.assertEqual(clamped["min_confidence"], 30)
        self.assertEqual(clamped["binary_expiry_seconds"], 300)
        self.assertFalse(clamped["safe_mode"])

        high = parse_settings({"lead": "30", "min_confidence": "99", "safe": "false"})
        self.assertEqual(high["max_lead_minutes"], 15)
        self.assertEqual(high["min_confidence"], 90)
        self.assertFalse(high["safe_mode"])
        self.assertTrue(parse_settings({"safe": "1"})["safe_mode"])

    def test_risk_mode_is_selected(self):
        self.assertEqual(parse_settings({"risk_mode": "aggressive"})["risk_mode"], "aggressive")
        self.assertEqual(parse_settings({"risk_mode": "conservative"})["risk_mode"], "conservative")


class PlaybookExpectationTests(unittest.TestCase):
    def test_usd_and_non_usd_expectations(self):
        usd = usd_expectation(make_event())
        self.assertEqual(usd["bias"], "bullish")
        self.assertAlmostEqual(usd["strength"], 33.3, places=1)
        self.assertNotIn("USD bullish, USD bullish", usd["detail"])

        cad = usd_expectation(make_event(country="CAD", forecast="0.5%", previous="0.2%"))
        self.assertEqual(cad["bias"], "bearish")
        self.assertIn("CAD", cad["detail"])

        inverted = usd_expectation(make_event(title="Unemployment Claims", forecast="240K", previous="220K"))
        self.assertEqual(inverted["bias"], "bearish")

        missing = usd_expectation(make_event(forecast=""))
        self.assertEqual(missing["bias"], "unavailable")

    def test_actual_vs_forecast_drives_direction_after_release(self):
        # PPI-style example: forecast was bearish, actual core came hotter.
        hot = usd_expectation(make_event(forecast="0.2%", previous="0.3%", actual="0.4%"))
        self.assertEqual(hot["basis"], "actual_vs_forecast")
        self.assertFalse(hot["speculative"])
        self.assertTrue(hot["actual_available"])
        self.assertEqual(hot["bias"], "bullish")
        self.assertIn("Actual 0.4% vs forecast 0.2%", hot["detail"])

        cool = usd_expectation(make_event(forecast="0.2%", previous="0.3%", actual="0.1%"))
        self.assertEqual(cool["bias"], "bearish")

        inverted = usd_expectation(
            make_event(title="Unemployment Rate", forecast="4.9%", previous="4.9%", actual="5.2%")
        )
        self.assertEqual(inverted["bias"], "bearish")

        pre = usd_expectation(make_event())
        self.assertEqual(pre["basis"], "forecast_vs_previous")
        self.assertTrue(pre["speculative"])
        self.assertIn("Forecast-only", pre["detail"])

    def test_instrument_direction_mapping(self):
        self.assertEqual(instrument_direction("bullish", "GOLD"), "SELL")
        self.assertEqual(instrument_direction("bullish", "EURUSD"), "SELL")
        self.assertEqual(instrument_direction("bullish", "USDJPY"), "BUY")
        self.assertEqual(instrument_direction("bullish", "USDCAD"), "BUY")
        self.assertEqual(instrument_direction("bearish", "GOLD"), "BUY")
        self.assertEqual(instrument_direction("unavailable", "GOLD"), "WAIT")


class PlaybookScoringTests(unittest.TestCase):
    def test_confidence_grows_with_expectation_strength_and_alignment(self):
        strong = usd_expectation(make_event())
        weak = usd_expectation(make_event(forecast="0.31%", previous="0.30%"))
        base = dict(symbol="GOLD", direction="BUY", technical_bias="NEUTRAL", daily_chg=0.0, dxy_aligned=False, vix=None)
        self.assertGreater(
            confidence_score(expectation=strong, **base),
            confidence_score(expectation=weak, **base),
        )

        confirmed = usd_expectation(make_event(forecast="0.4%", previous="0.3%", actual="0.6%"))
        aligned = confidence_score(
            expectation=confirmed, symbol="GOLD", direction="BUY",
            technical_bias="BUY ▲ (BULLISH)", daily_chg=1.0, dxy_aligned=True, vix=18.0,
        )
        unaligned = confidence_score(expectation=confirmed, **base)
        self.assertGreater(aligned, unaligned)
        self.assertLessEqual(aligned, 90)
        self.assertEqual(confidence_score(expectation=confirmed, symbol="GOLD", direction="WAIT", technical_bias="NEUTRAL", daily_chg=0.0, dxy_aligned=False, vix=None), 0)

    def test_forecast_only_confidence_is_capped_at_55(self):
        pre = usd_expectation(make_event())
        score = confidence_score(
            expectation=pre, symbol="GOLD", direction="BUY",
            technical_bias="BUY ▲ (BULLISH)", daily_chg=1.0, dxy_aligned=True, vix=18.0,
        )
        self.assertLessEqual(score, 55)
        self.assertTrue(pre["speculative"])

        confirmed = usd_expectation(make_event(forecast="0.4%", previous="0.3%", actual="0.6%"))
        confirmed_score = confidence_score(
            expectation=confirmed, symbol="GOLD", direction="BUY",
            technical_bias="BUY ▲ (BULLISH)", daily_chg=1.0, dxy_aligned=True, vix=18.0,
        )
        self.assertGreater(confirmed_score, score)
        self.assertGreater(confirmed_score, 55)

    def test_spike_chance_rewards_key_releases_and_volatility(self):
        expectation = usd_expectation(make_event())
        key = spike_chance(event=make_event(), expectation=expectation, move_pct=None, atr_move=None, dxy_aligned=False, vix=None)
        non_key = spike_chance(
            event=make_event(title="Retail Sales m/m"),
            expectation=expectation, move_pct=None, atr_move=None, dxy_aligned=False, vix=None,
        )
        self.assertGreater(key, non_key)

        volatile = spike_chance(event=make_event(), expectation=expectation, move_pct=None, atr_move=None, dxy_aligned=False, vix=28.0)
        self.assertGreater(volatile, key)
        self.assertLessEqual(volatile, 85)

    def test_sweep_risk_uses_distance_to_level(self):
        close = sweep_risk(
            symbol="GOLD", price=3700.0, direction="BUY",
            technicals={"resistance": 3700.8}, atr=2.0,
        )
        self.assertEqual(close["level"], "HIGH")
        self.assertEqual(close["distance_pips"], 80.0)

        far = sweep_risk(
            symbol="GOLD", price=3700.0, direction="BUY",
            technicals={"resistance": 3720.0}, atr=2.0,
        )
        self.assertEqual(far["level"], "LOW")

        sell = sweep_risk(
            symbol="GOLD", price=3700.0, direction="SELL",
            technicals={"support": 3699.3}, atr=2.0,
        )
        self.assertEqual(sell["level"], "HIGH")

        unknown = sweep_risk(symbol="GOLD", price=3700.0, direction="BUY", technicals={}, atr=2.0)
        self.assertEqual(unknown["level"], "UNKNOWN")


class PlaybookStatusTests(unittest.TestCase):
    def test_status_phases(self):
        event = make_event()
        self.assertEqual(playbook_status(event, EVENT_TIME - timedelta(hours=6))["status"], "PLANNING")
        self.assertEqual(playbook_status(event, EVENT_TIME - timedelta(minutes=20))["status"], "ARMED")
        self.assertEqual(playbook_status(event, EVENT_TIME - timedelta(minutes=5))["status"], "LIVE")
        self.assertEqual(playbook_status(event, EVENT_TIME + timedelta(seconds=5))["status"], "LIVE")
        after = playbook_status(event, EVENT_TIME + timedelta(seconds=20))
        self.assertEqual(after["status"], "AWAITING ACTUAL")
        self.assertTrue(after["show"])
        self.assertEqual(playbook_status(event, EVENT_TIME + timedelta(minutes=16))["status"], "CLOSED")
        actual_event = make_event(actual="0.5%")
        post = playbook_status(actual_event, EVENT_TIME + timedelta(seconds=30))
        self.assertEqual(post["status"], "POST-RELEASE")
        self.assertTrue(post["show"])
        self.assertEqual(playbook_status(actual_event, EVENT_TIME + timedelta(minutes=16))["status"], "CLOSED")
        self.assertFalse(playbook_status(None, EVENT_TIME)["show"])


class PlaybookEngineTests(unittest.TestCase):
    def setUp(self):
        self.now = EVENT_TIME - timedelta(hours=5)
        self.prices = {"GOLD": 3700.0, "EURUSD": 1.0733, "USDJPY": 161.90, "USDCAD": 1.4431, "VIX": 18.0}
        self.atrs = {"GOLD": 2.0, "EURUSD": 0.00025, "USDJPY": 0.04, "USDCAD": 0.0004}
        self.technicals = {
            "GOLD": {"tech_bias": "BUY ▲ (BULLISH)", "support": 3680.0, "resistance": 3740.0},
            "EURUSD": {"tech_bias": "NEUTRAL", "support": 1.0600, "resistance": 1.0900},
            "USDJPY": {"tech_bias": "BUY ▲ (BULLISH)", "support": 160.0, "resistance": 164.0},
            "USDCAD": {"tech_bias": "NEUTRAL", "support": 1.4300, "resistance": 1.4600},
        }
        self.dxy = {"1h": {"trend": "bearish"}, "4h": {"trend": "bearish"}}

    def run_book(self, settings=None, event=None, **overrides):
        kwargs = {
            "event": event or make_event(),
            "now": self.now,
            "prices": self.prices,
            "atrs": self.atrs,
            "window_moves": {},
            "technicals": self.technicals,
            "daily_chg": {"GOLD": 0.5, "EURUSD": -0.2, "USDJPY": 0.1, "USDCAD": 0.1},
            "dxy_trends": self.dxy,
            "vix": 18.0,
            "balance": 10_000.0,
            "settings": settings,
        }
        kwargs.update(overrides)
        return compute_news_playbook(**kwargs)

    def rows(self, book):
        return {row["symbol"]: row for row in book["symbols"]}

    def test_planning_view_is_visible_hours_ahead(self):
        book = self.run_book()
        self.assertEqual(book["status"], "PLANNING")
        self.assertTrue(book["show"])
        self.assertEqual(book["direction_summary"], "USD BULLISH")
        self.assertIsNone(book["primary"])
        self.assertFalse(book["trade_gate"]["allow_trade"])
        self.assertIn("NO TRADE", book["trade_gate"]["label"])
        self.assertEqual(len(book["symbols"]), 4)
        self.assertGreaterEqual(len(book["timeline"]), 7)
        self.assertGreaterEqual(len(book["checklist"]), 5)

    def test_safe_mode_blocks_forecast_only_entries_and_binary(self):
        book = self.run_book()
        self.assertTrue(book["settings"]["safe_mode"])
        self.assertTrue(book["expectation"]["speculative"])
        for row in book["symbols"]:
            self.assertLessEqual(row["confidence"], 55)
            self.assertEqual(row["action"], "NO_TRADE")
            self.assertTrue(row["speculative"])
            self.assertFalse(row["binary"]["allowed"])
            self.assertIn("forecast-only", row["binary"]["blocked_reason"])
            self.assertTrue(row["entry_windows"])
            self.assertTrue(all(not w["allowed"] for w in row["entry_windows"]))
            self.assertTrue(all("safe mode" in w["blocked_reason"] for w in row["entry_windows"]))

    def test_safe_mode_can_be_disabled_for_speculative_planning(self):
        book = self.run_book(settings={"safe_mode": False, "min_confidence": 30})
        self.assertTrue(book["trade_gate"]["allow_trade"])
        row = self.rows(book)["GOLD"]
        self.assertTrue(row["speculative"])
        self.assertEqual(row["action"], "CONDITIONAL")
        self.assertTrue(row["binary"]["allowed"])
        self.assertIsNotNone(book["primary"])

    def test_actual_release_uses_actual_vs_forecast_not_forecast_vs_previous(self):
        event = make_event(forecast="0.2%", previous="0.3%", actual="0.4%")
        book = self.run_book(
            event=event,
            dxy_trends={"1h": {"trend": "bullish"}, "4h": {"trend": "bullish"}},
            vix=15.0,
            daily_chg={"US10Y": 0.05, "GOLD": -0.5},
        )
        self.assertEqual(book["expectation"]["basis"], "actual_vs_forecast")
        self.assertFalse(book["expectation"]["speculative"])
        self.assertEqual(book["direction_summary"], "USD BULLISH")
        rows = self.rows(book)
        self.assertEqual(rows["GOLD"]["direction"], "SELL")
        self.assertEqual(rows["EURUSD"]["direction"], "SELL")
        self.assertEqual(rows["USDJPY"]["direction"], "BUY")
        self.assertTrue(book["trade_gate"]["allow_trade"])

    def test_post_release_uses_actual_but_requires_confirmation_and_blocks_expired_binary(self):
        event = make_event(forecast="0.2%", previous="0.3%", actual="0.4%")
        book = self.run_book(
            event=event,
            now=EVENT_TIME + timedelta(seconds=30),
            dxy_trends={"1h": {"trend": "bullish"}, "4h": {"trend": "bullish"}},
            vix=15.0,
            daily_chg={"US10Y": 0.05, "GOLD": -0.5},
        )
        self.assertEqual(book["status"], "POST-RELEASE")
        self.assertEqual(book["direction_summary"], "USD BULLISH")
        self.assertFalse(book["trade_gate"]["allow_trade"])
        self.assertIn("CONFIRM ONLY", book["trade_gate"]["label"])
        self.assertIsNone(book["primary"])
        for row in book["symbols"]:
            self.assertEqual(row["action"], "WAIT_CONFIRMATION")
            self.assertFalse(row["binary"]["allowed"])
            self.assertIn("entry window passed", row["binary"]["blocked_reason"])
            self.assertTrue(all(not w["allowed"] for w in row["entry_windows"]))

    def test_binary_is_blocked_once_t_minus_30s_entry_has_passed(self):
        event = make_event(forecast="0.4%", previous="0.3%", actual="0.6%")
        book = self.run_book(
            event=event,
            now=EVENT_TIME - timedelta(seconds=5),
            settings={"safe_mode": False},
        )
        row = self.rows(book)["GOLD"]
        self.assertFalse(row["binary"]["allowed"])
        self.assertIn("entry window passed", row["binary"]["blocked_reason"])

    def test_usd_bullish_plan_maps_each_instrument(self):
        rows = self.rows(self.run_book())
        self.assertEqual(rows["GOLD"]["direction"], "SELL")
        self.assertEqual(rows["EURUSD"]["direction"], "SELL")
        self.assertEqual(rows["USDJPY"]["direction"], "BUY")
        self.assertEqual(rows["USDCAD"]["direction"], "BUY")

    def test_balanced_levels_and_pips(self):
        gold = self.rows(self.run_book())["GOLD"]
        atr_news = 2.0 * NEWS_ATR_FACTOR
        self.assertEqual(gold["direction"], "SELL")
        self.assertAlmostEqual(gold["sl"]["price"], 3700.0 + atr_news, places=2)
        self.assertAlmostEqual(gold["sl"]["units"], atr_news / 0.01, places=1)
        self.assertAlmostEqual(gold["tp"]["price"], 3700.0 - 1.8 * atr_news, places=2)
        self.assertAlmostEqual(gold["tp"]["units"], 1.8 * atr_news / 0.01, places=1)
        self.assertEqual(gold["rr"], 1.8)
        self.assertEqual(gold["unit"], "cents")
        self.assertAlmostEqual(gold["atr_news"], atr_news, places=3)
        self.assertGreater(gold["lots"], 0)

    def test_risk_modes_change_stop_distance(self):
        conservative = self.rows(self.run_book(settings={"risk_mode": "conservative"}))["GOLD"]
        aggressive = self.rows(self.run_book(settings={"risk_mode": "aggressive"}))["GOLD"]
        atr_news = 2.0 * NEWS_ATR_FACTOR
        self.assertAlmostEqual(conservative["sl"]["price"], 3700.0 + 1.5 * atr_news, places=2)
        self.assertAlmostEqual(aggressive["sl"]["price"], 3700.0 + 0.8 * atr_news, places=2)
        self.assertGreater(aggressive["target_risk_fraction"], conservative["target_risk_fraction"])
        self.assertLessEqual(aggressive["risk_fraction"], aggressive["target_risk_fraction"])

    def test_news_atr_floor_prevents_tiny_stops(self):
        self.assertAlmostEqual(news_atr("EURUSD", 0.00002), 0.0012)
        self.assertAlmostEqual(news_atr("GOLD", 0.5), 5.0)
        self.assertAlmostEqual(news_atr("GOLD", 2.0), 2.0 * NEWS_ATR_FACTOR)

    def test_eurusd_floor_gives_usable_pip_stop(self):
        book = self.run_book(atrs={**self.atrs, "EURUSD": 0.00002})
        row = self.rows(book)["EURUSD"]
        self.assertEqual(row["sl"]["units"], 12.0)
        self.assertEqual(row["tp"]["units"], 21.6)

    def test_binary_plan_defaults_to_t_minus_30_and_one_minute_expiry(self):
        rows = self.rows(self.run_book())
        for row in rows.values():
            binary = row["binary"]
            self.assertEqual(binary["entry_at"], "2026-12-15T13:29:50+00:00")
            self.assertEqual(binary["expiry_at"], "2026-12-15T13:31:00+00:00")
            self.assertEqual(binary["expiry_seconds"], 60)

    def test_binary_expiry_option(self):
        rows = self.rows(self.run_book(settings={"binary_expiry_seconds": 300}))
        self.assertEqual(rows["GOLD"]["binary"]["expiry_at"], "2026-12-15T13:35:00+00:00")

    def test_confidence_score_is_capped_below_certainty(self):
        expectation = usd_expectation(make_event())
        score = confidence_score(
            expectation=expectation, symbol="GOLD", direction="BUY",
            technical_bias="BUY ▲ (BULLISH)", daily_chg=1.0, dxy_aligned=True, vix=18.0,
        )
        self.assertLessEqual(score, 85)

    def test_manipulation_risk_penalizes_sweep_zone_and_stretched_rsi(self):
        low = manipulation_risk(sweep={"level": "LOW"}, direction="BUY", technicals={})
        high = manipulation_risk(sweep={"level": "HIGH"}, direction="BUY", technicals={})
        stretched = manipulation_risk(sweep={"level": "HIGH"}, direction="BUY", technicals={"rsi_14": 78})
        self.assertEqual(low["penalty"], 0)
        self.assertEqual(high["label"], "HIGH")
        self.assertEqual(high["penalty"], 10)
        self.assertEqual(stretched["score"], 80)
        self.assertEqual(manipulation_risk(sweep={"level": "LOW"}, direction="WAIT", technicals={})["penalty"], 0)

    def test_high_sweep_blocks_binary_and_lowers_confidence(self):
        event = make_event(forecast="0.4%", previous="0.3%", actual="0.6%")
        far = self.rows(self.run_book(event=event, settings={"min_confidence": 60}))["GOLD"]
        near_technicals = {
            **self.technicals,
            "GOLD": {**self.technicals["GOLD"], "support": 3698.0},
        }
        near = self.rows(self.run_book(event=event, technicals=near_technicals))["GOLD"]
        self.assertEqual(near["sweep_risk"]["level"], "HIGH")
        self.assertEqual(near["manipulation_risk"]["label"], "HIGH")
        self.assertEqual(near["confidence"], far["confidence"] - 10)
        self.assertTrue(far["binary"]["allowed"])
        self.assertFalse(near["binary"]["allowed"])
        self.assertIn("sweep", near["binary"]["blocked_reason"])

    def test_binary_requires_ten_points_above_min_confidence(self):
        row = self.rows(self.run_book(settings={"min_confidence": 75, "safe_mode": False}))["GOLD"]
        self.assertFalse(row["binary"]["allowed"])
        self.assertEqual(row["binary"]["required_confidence"], 85)
        self.assertIn("confidence", row["binary"]["blocked_reason"])

    def test_pre_entry_windows_follow_lead_setting(self):
        full = self.rows(self.run_book(settings={"max_lead_minutes": 15}))["GOLD"]["entry_windows"]
        self.assertEqual([w["lead_minutes"] for w in full], [15, 10, 5])

        short = self.rows(self.run_book(settings={"max_lead_minutes": 5}))["GOLD"]["entry_windows"]
        self.assertEqual([w["lead_minutes"] for w in short], [5])

    def test_window_gating_uses_confidence(self):
        rows = self.rows(self.run_book(settings={"min_confidence": 90}))["GOLD"]["entry_windows"]
        self.assertFalse(any(w["allowed"] for w in rows))
        self.assertEqual(rows[0]["required_confidence"], 100)

    def test_missing_expectation_keeps_plan_directionless(self):
        book = self.run_book(event=make_event(forecast=""))
        self.assertIsNone(book["primary"])
        for row in book["symbols"]:
            self.assertEqual(row["direction"], "WAIT")
            self.assertIsNone(row["sl"])

    def test_cad_event_plan_maps_usdcad(self):
        book = self.run_book(event=make_event(country="CAD", title="CPI m/m", forecast="0.5%", previous="0.2%"))
        self.assertEqual(book["direction_summary"], "USD BEARISH")
        self.assertEqual(self.rows(book)["USDCAD"]["direction"], "SELL")


if __name__ == "__main__":
    unittest.main()


class SentimentAndRegimeTests(unittest.TestCase):
    def test_weighted_lexicon_and_negation(self):
        from market_intel import classify_headline_sentiment

        bull = classify_headline_sentiment("Fed stays hawkish as hot inflation beats")
        self.assertEqual(bull["tag"], "USD BUY / GOLD SELL")
        self.assertGreater(bull["usd_score"], 0)
        self.assertEqual(bull["model"], "fx_lexicon")

        negated = classify_headline_sentiment("Fed is not hawkish on rates")
        self.assertLessEqual(negated["usd_score"], 0)

    def test_surprise_vs_consensus_tiers(self):
        from news_playbook import surprise_vs_consensus

        s = surprise_vs_consensus({"actual": "0.6%", "forecast": "0.4%", "previous": "0.3%"})
        self.assertTrue(s["has_actual"])
        self.assertEqual(s["tier"], "EXTREME")
        self.assertGreater(s["surprise_pct"], 0)

    def test_regime_filter_blocks_high_vix_and_counter_trend(self):
        from news_playbook import regime_filter

        high_vol = regime_filter({}, vix=32.5, usd_bias="bullish")
        self.assertTrue(high_vol["block_trade"])
        self.assertEqual(high_vol["regime"], "HIGH_VOL")

        counter = regime_filter(
            {"1h": {"trend": "bearish"}, "4h": {"trend": "bearish"}},
            vix=18.0,
            usd_bias="bullish",
        )
        self.assertTrue(counter["block_trade"])
        self.assertEqual(counter["regime"], "COUNTER_TREND")

    def test_cross_asset_confirmation(self):
        from news_playbook import cross_asset_confirmation

        aligned = cross_asset_confirmation("bullish", us10y_change=0.05, gold_change=-0.8)
        self.assertTrue(aligned["aligned"])
        self.assertEqual(aligned["confirmations"], 2)

        conflict = cross_asset_confirmation("bullish", us10y_change=-0.04, gold_change=0.9)
        self.assertFalse(conflict["aligned"])
        self.assertEqual(conflict["conflicts"], 2)

    def test_hard_block_when_vix_high(self):
        from news_playbook import compute_news_playbook

        book = compute_news_playbook(
            event=make_event(forecast="0.2%", previous="0.3%", actual="0.4%"),
            now=EVENT_TIME - timedelta(hours=5),
            prices={"GOLD": 3700.0, "EURUSD": 1.0733, "USDJPY": 161.90, "USDCAD": 1.4431},
            atrs={"GOLD": 2.0, "EURUSD": 0.00025, "USDJPY": 0.04, "USDCAD": 0.0004},
            window_moves={},
            technicals={
                "GOLD": {"tech_bias": "BUY ▲ (BULLISH)"},
                "EURUSD": {"tech_bias": "NEUTRAL"},
                "USDJPY": {"tech_bias": "BUY ▲ (BULLISH)"},
                "USDCAD": {"tech_bias": "NEUTRAL"},
            },
            daily_chg={"US10Y": 0.05, "GOLD": -0.5},
            dxy_trends={"1h": {"trend": "bullish"}, "4h": {"trend": "bullish"}},
            vix=35.0,
        )
        self.assertFalse(book["trade_gate"]["allow_trade"])
        self.assertEqual(book["trade_gate"]["label"], "NO TRADE / AVOID")

    def test_missing_regime_data_does_not_block(self):
        from news_playbook import compute_news_playbook

        book = compute_news_playbook(
            event=make_event(forecast="0.2%", previous="0.3%", actual="0.4%"),
            now=EVENT_TIME - timedelta(hours=5),
            prices={"GOLD": 3700.0, "EURUSD": 1.0733, "USDJPY": 161.90, "USDCAD": 1.4431},
            atrs={"GOLD": 2.0, "EURUSD": 0.00025, "USDJPY": 0.04, "USDCAD": 0.0004},
            window_moves={},
            technicals={
                "GOLD": {"tech_bias": "BUY ▲ (BULLISH)"},
                "EURUSD": {"tech_bias": "NEUTRAL"},
                "USDJPY": {"tech_bias": "BUY ▲ (BULLISH)"},
                "USDCAD": {"tech_bias": "NEUTRAL"},
            },
            daily_chg={"US10Y": 0.05, "GOLD": -0.5},
            dxy_trends={"1h": {"trend": "bullish"}, "4h": {"trend": "bullish"}},
            vix=None,
        )
        self.assertTrue(book["trade_gate"]["allow_trade"])
        self.assertFalse(book["regime"]["block_trade"])
        self.assertIn("DATA_UNAVAILABLE", book["regime"]["flags"])
