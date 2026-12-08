import http.client
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import dashboard_server
from src.analysis import performance
from src.analysis import positions as pos
from src.analysis import strategy as strat
from tests.helpers import open_position, strategy


class TempProfile(unittest.TestCase):
    """Points the profile (and so risk_level.json) at a temp dir, with paper auto-trading on."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        for p in (mock.patch.object(strat, "PROFILE_PATH", self.dir / "investor-one-pager.md"),
                  mock.patch.object(strat.config, "ALPACA_ENV", "paper"),
                  mock.patch.object(strat.config, "ALPACA_AUTOTRADE", "paper"),
                  mock.patch.object(strat.config, "PAPER_SIZING", "")):
            p.start()
            self.addCleanup(p.stop)


class Levels(unittest.TestCase):
    def test_level_3_is_the_old_aggressive_mode(self):
        s = strat.apply_risk_level(strategy(), 3)
        self.assertEqual((s["risk_per_trade_pct"], s["max_position_pct"], s["max_total_exposure_pct"],
                          s["max_new_ideas"]), (1.5, 20.0, 95.0, 8))
        self.assertEqual(s["bucket_max_pct"]["defensive_income"], 40.0)

    def test_level_1_keeps_profile_limits(self):
        s = strat.apply_risk_level(strategy(), 1)
        self.assertEqual(s["max_position_pct"], 10.0)
        self.assertEqual(s["bucket_max_pct"], strategy()["bucket_max_pct"])

    def test_caps_never_exceed_max_invested(self):
        for n in strat.RISK_LEVELS:
            s = strat.apply_risk_level(strategy(), n)
            self.assertTrue(all(v <= s["max_total_exposure_pct"] for v in s["bucket_max_pct"].values()), n)
            self.assertLess(s["max_total_exposure_pct"], 100)

    def test_validation(self):
        self.assertEqual([strat.valid_risk_level(v) for v in (1, 6, "4")], [1, 6, 4])
        self.assertEqual({strat.valid_risk_level(v) for v in (0, 7, "x", 2.5, True, None, "3.0")}, {None})


class Sizing(unittest.TestCase):
    TECH = {"atr_pct": 0.02, "trend": "up", "rsi14": 55, "sma20": 50.0}

    def plan(self, level):
        return pos.build_plan(50.0, self.TECH, {}, "growth_momentum", "short", 4, "momentum_trend",
                              strat.apply_risk_level(strategy(), level), {}, None, "2026-12-08")

    def test_sizes_grow_and_stops_stay(self):
        plans = {n: self.plan(n) for n in (1, 3, 5, 6)}
        self.assertEqual(len({p["stop"] for p in plans.values()}), 1)
        sizes = [plans[n]["size_pct"] for n in (1, 3, 5, 6)]
        self.assertEqual(sizes, sorted(sizes))
        self.assertLess(sizes[0], sizes[-1])
        self.assertLessEqual(plans[6]["size_pct"], 50.0)


class Resolution(TempProfile):
    def test_saved_level_beats_env_and_live_ignores_it(self):
        self.assertEqual(strat.load()["risk_level"], 1)
        with mock.patch.object(strat.config, "PAPER_SIZING", "aggressive"):
            self.assertEqual(strat.load()["risk_level"], 3)
            strat.save_risk_level(5)
            self.assertEqual(strat.load()["risk_level"], 5)
        with mock.patch.object(strat.config, "ALPACA_ENV", "live"):
            self.assertEqual(strat.load()["risk_level"], 1)
        with mock.patch.object(strat.config, "ALPACA_AUTOTRADE", ""):
            self.assertEqual(strat.load()["max_position_pct"], 10.0)

    def test_invalid_file_falls_back(self):
        strat.risk_level_path().write_text('{"level": 9}', encoding="utf-8")
        self.assertIsNone(strat.saved_risk_level())
        self.assertEqual(strat.load()["risk_level"], 1)
        strat.risk_level_path().write_text("not json", encoding="utf-8")
        self.assertEqual(strat.load()["risk_level"], 1)
        with self.assertRaises(ValueError):
            strat.save_risk_level(7)


class Tagging(unittest.TestCase):
    def test_new_and_legacy_levels(self):
        p = open_position(entry_date="2026-12-08")
        p["risk_level"] = 6
        self.assertEqual(performance.risk_level_of(p), 6)
        old = open_position(entry_date="2026-11-24")
        old["recommended_on"] = "2026-11-24"
        self.assertEqual(performance.risk_level_of(old), 1)
        old["recommended_on"] = "2026-11-30"
        self.assertEqual(performance.risk_level_of(old), 3)
        self.assertIsNone(performance.risk_level_of(open_position(source="legacy")))

    def test_results_grouped_by_level(self):
        a = open_position(ticker="A", entry_date="2026-12-01")
        a.update(recommended_on="2026-12-01", risk_level=5, last_price=110.0, last_price_date="2026-12-05",
                 bench_last=505.0)
        b = open_position(ticker="B", entry_date="2026-11-24")
        b.update(recommended_on="2026-11-24", last_price=95.0, last_price_date="2026-12-05", bench_last=505.0)
        stats = performance.compute({"positions": [a, b]})
        self.assertEqual(set(stats["by_risk_level_all"]), {1, 5})
        self.assertEqual(stats["by_risk_level_all"][5]["n"], 1)


class ServerApi(TempProfile):
    def setUp(self):
        super().setUp()
        self.server = ThreadingHTTPServer(("localhost", 0), dashboard_server.DashboardHandler)
        port = self.server.server_address[1]
        p = mock.patch.object(dashboard_server, "ALLOWED_HOSTS", {f"localhost:{port}"})
        p.start()
        self.addCleanup(p.stop)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = port

    def call(self, method, body=None, headers=None):
        c = http.client.HTTPConnection("localhost", self.port, timeout=5)
        h = {"Content-Type": "application/json", **(headers or {})}
        c.request(method, "/api/risk", body=json.dumps(body) if body is not None else None, headers=h)
        r = c.getresponse()
        data = json.loads(r.read() or b"{}")
        c.close()
        return r.status, data

    def test_round_trip(self):
        status, st = self.call("GET")
        self.assertEqual((status, st["saved"], st["next_run"], st["max"]), (200, None, 1, 6))
        self.assertEqual(len(st["levels"]), 6)
        status, st = self.call("POST", {"level": 6}, {"X-TrendPilot": "1"})
        self.assertEqual((status, st["saved"], st["next_run"]), (200, 6, 6))
        self.assertEqual(json.loads(strat.risk_level_path().read_text(encoding="utf-8"))["level"], 6)

    def test_rejections(self):
        self.assertEqual(self.call("POST", {"level": 4})[0], 403)  # no header
        for bad in (0, 7, "x"):
            self.assertEqual(self.call("POST", {"level": bad}, {"X-TrendPilot": "1"})[0], 400)
        with mock.patch.object(dashboard_server, "ALLOWED_HOSTS", {"localhost:8765"}):
            self.assertEqual(self.call("POST", {"level": 4}, {"X-TrendPilot": "1"})[0], 403)  # wrong Host
        self.assertIsNone(strat.saved_risk_level())


if __name__ == "__main__":
    unittest.main()
