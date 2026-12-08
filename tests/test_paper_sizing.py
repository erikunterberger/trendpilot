import unittest
from pathlib import Path
from unittest import mock

from src.analysis import analyzer
from src.analysis import positions as pos
from src.analysis import strategy as strat
from tests.helpers import strategy

NO_PROFILE = Path("does-not-exist") / "investor-one-pager.md"


def flags(sizing="aggressive", env="paper", auto="paper"):
    return (mock.patch.object(strat.config, "PAPER_SIZING", sizing),
            mock.patch.object(strat.config, "ALPACA_ENV", env),
            mock.patch.object(strat.config, "ALPACA_AUTOTRADE", auto),
            mock.patch.object(strat, "PROFILE_PATH", NO_PROFILE))


def load_with(**kw):
    a, b, c, d = flags(**kw)
    with a, b, c, d:
        return strat.load()


class Activation(unittest.TestCase):
    def test_applies_only_with_paper_autotrade(self):
        self.assertEqual(load_with()["max_position_pct"], 20.0)
        self.assertEqual(load_with(env="live")["max_position_pct"], 10.0)
        self.assertEqual(load_with(auto="")["max_position_pct"], 10.0)
        self.assertEqual(load_with(sizing="")["max_position_pct"], 10.0)

    def test_sizing_note_names_the_level(self):
        self.assertIn("risk level 1 of 6", load_with(sizing="")["sizing_mode"])
        self.assertIn("risk level 3 of 6 (Aggressive)", load_with()["sizing_mode"])
        live = load_with(env="live")
        self.assertNotIn("sizing_mode", live)
        self.assertEqual(live["risk_level"], 1)


class Values(unittest.TestCase):
    def test_limits_and_scaled_categories(self):
        s = strat.apply_aggressive_paper(strategy())
        self.assertEqual((s["risk_per_trade_pct"], s["max_position_pct"],
                          s["max_total_exposure_pct"], s["max_new_ideas"]), (1.5, 20.0, 95.0, 8))
        # 95/70 of the defaults, at least 40% each, never above the total cap.
        self.assertAlmostEqual(s["bucket_max_pct"]["growth_momentum"], 74.6, places=1)
        self.assertEqual(s["bucket_max_pct"]["defensive_income"], 40.0)
        self.assertEqual(s["bucket_max_pct"]["speculative"], 40.0)
        self.assertTrue(all(40.0 <= v <= 95.0 for v in s["bucket_max_pct"].values()))

    def test_pricey_share_fits_next_to_an_existing_holding(self):
        # 12/1: XLV, one share = 18.2% of the account, with PFE (8.5%) already in
        # the defensive category. 20.4% cap -> 11.9% room (passed); now 31.5%.
        s = strat.apply_aggressive_paper(strategy())
        self.assertGreater(s["bucket_max_pct"]["defensive_income"] - 8.5, 18.2)

    def test_does_not_mutate_defaults(self):
        strat.apply_aggressive_paper(strategy())
        self.assertEqual(strat.DEFAULTS["max_position_pct"], 10.0)
        self.assertEqual(strat.DEFAULTS["bucket_max_pct"]["growth_momentum"], 55)


class Sizing(unittest.TestCase):
    TECH = {"atr_pct": 0.02, "trend": "up", "rsi14": 55, "sma20": 50.0}

    def plan(self, s):
        return pos.build_plan(50.0, self.TECH, {}, "growth_momentum", "short", 4,
                              "momentum_trend", s, {}, None, "2026-11-30")

    def test_same_idea_is_twice_as_big(self):
        normal, big = self.plan(strategy()), self.plan(strat.apply_aggressive_paper(strategy()))
        self.assertEqual(normal["stop_pct"], big["stop_pct"])  # exits unchanged
        self.assertEqual(normal["size_pct"], 10.0)
        self.assertEqual(big["size_pct"], 20.0)


class Prompt(unittest.TestCase):
    def test_idea_limit_reaches_the_prompt(self):
        self.assertIn("0 to 8 new ideas", analyzer.system_prompt(8))
        self.assertIn("0 to 5 new ideas", analyzer.system_prompt())
        self.assertNotIn("__MAX_IDEAS__", analyzer.system_prompt(8))


if __name__ == "__main__":
    unittest.main()
