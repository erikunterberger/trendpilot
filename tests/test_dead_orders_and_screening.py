"""Found 12/13/2026: AES stopped trading and Alpaca cancelled its buy order,
but the book kept waiting and kept ~13% of the account reserved. Meanwhile
half of the screened candidates were stocks already held or on order."""
import unittest
from unittest import mock

from src.analysis import account as acct
from src.analysis import analyzer, technicals
from src.analysis import positions as pos
from src.fetchers import broker_alpaca
from tests.helpers import bars, open_position, strategy

TODAY = "2026-12-14"


def pending(ticker="AES", rec="2026-12-01", expires="2026-12-15"):
    p = open_position(ticker=ticker, entry_date=rec)
    for k in ("entry", "stop", "high_water"):
        p.pop(k)
    p["status"] = "pending"
    p["plan"].update(buy_limit=14.99, pending_expires=expires, size_pct=13.4)
    return p


def snapshot(positions=(), orders=()):
    return {"env": "paper", "equity": 1000.0, "positions": list(positions), "orders": list(orders)}


CANCELLED = {"status": "canceled", "filled_qty": 0.0}


class DeadOrders(unittest.TestCase):
    def drop(self, p, order=CANCELLED, tradable=False, snap=None):
        book = {"positions": [p]}
        lookup = order if callable(order) else (lambda t: order)
        return pos.drop_dead_orders(book, snap or snapshot(), TODAY, lookup, lambda t: tradable), book

    def test_stopped_trading_is_dropped_and_frees_its_room(self):
        p = pending()
        self.assertAlmostEqual(acct.live_exposure(snapshot(), {"positions": [p]})[1], 13.4)
        signals, book = self.drop(p)
        self.assertEqual((p["status"], p["closed_on"]), ("cancelled", TODAY))
        self.assertEqual(signals[0]["action"], "CANCEL")
        self.assertIn("no longer trades", p["close_reason"])
        self.assertEqual(acct.live_exposure(snapshot(), book)[1], 0.0)

    def test_cancelled_order_on_a_live_stock_is_dropped_too(self):
        p = pending()
        self.drop(p, tradable=True)
        self.assertIn("closed the order (canceled)", p["close_reason"])

    def test_never_placed_is_dropped(self):
        p = pending()
        self.drop(p, order=None, tradable=None)
        self.assertIn("no order was ever placed", p["close_reason"])

    def test_anything_uncertain_is_left_alone(self):
        def boom(t):
            raise broker_alpaca.AlpacaError("down")
        live = snapshot(orders=[{"symbol": "AES", "side": "buy", "status": "new"}])
        owned = snapshot(positions=[{"symbol": "AES", "qty": 9, "side": "long", "market_value": 135}])
        cases = {
            "order still live": dict(snap=live),
            "already bought": dict(snap=owned),
            "order filled": dict(order={"status": "filled", "filled_qty": 9.0}),
            "partly filled, then cancelled": dict(order={"status": "canceled", "filled_qty": 4.0}),
            "order still working": dict(order={"status": "new", "filled_qty": 0.0}),
            "lookup failed": dict(order=boom),
        }
        for name, kw in cases.items():
            with self.subTest(name):
                p = pending()
                self.assertEqual(self.drop(p, **kw)[0], [])
                self.assertEqual(p["status"], "pending")
        p = pending(rec=TODAY)  # picked today: its order may not exist yet
        self.assertEqual(self.drop(p)[0], [])

    def test_waiting_order_without_price_data_still_expires(self):
        p = pending(expires="2026-12-13")
        sig = pos.update_positions({"positions": [p]}, TODAY, lambda t, critical: [], [], strategy())
        self.assertEqual((p["status"], sig[0]["action"]), ("cancelled", "CANCEL"))
        p = pending(expires="2026-12-20")
        sig = pos.update_positions({"positions": [p]}, TODAY, lambda t, critical: [], [], strategy())
        self.assertEqual((p["status"], sig[0]["action"]), ("pending", "NO DATA"))


class BrokerLookups(unittest.TestCase):
    def test_tradable(self):
        for body, want in (({"tradable": True, "status": "active"}, True),
                           ({"tradable": False, "status": "inactive"}, False),
                           ({"tradable": True, "status": "inactive"}, False), ({}, None)):
            with mock.patch.object(broker_alpaca, "_get", return_value=body):
                self.assertIs(broker_alpaca.is_tradable("AES"), want)
        with mock.patch.object(broker_alpaca, "_get", side_effect=broker_alpaca.AlpacaError("x")):
            self.assertIsNone(broker_alpaca.is_tradable("AES"))

    def test_newest_buy_order_wins(self):
        rows = [{"symbol": "AES", "side": "buy", "status": "filled", "filled_qty": "3", "submitted_at": "2026-11-01"},
                {"symbol": "AES", "side": "sell", "status": "new", "filled_qty": "0", "submitted_at": "2026-12-03"},
                {"symbol": "AES", "side": "buy", "status": "canceled", "filled_qty": "0", "submitted_at": "2026-12-01"}]
        with mock.patch.object(broker_alpaca, "_get", return_value=rows):
            self.assertEqual(broker_alpaca.last_buy_order("AES"), CANCELLED)
        with mock.patch.object(broker_alpaca, "_get", return_value=[]):
            self.assertIsNone(broker_alpaca.last_buy_order("AES"))


class Screening(unittest.TestCase):
    def screen(self, tickers, tech=None, fund=None, **kw):
        prof = lambda t: {"symbol": t, "companyName": f"{t} Inc", "price": 50.0, "marketCap": 5e10,
                          "isActivelyTrading": True}
        with mock.patch.object(analyzer.market_data, "get_profile", side_effect=prof), \
             mock.patch.object(analyzer, "get_fundamentals", side_effect=lambda t: {"symbol": t, **(fund or {})}) as deep, \
             mock.patch.object(analyzer, "_candidate_technicals", return_value=tech or {"atr_pct": 0.03}):
            ok, bad = analyzer.screen_candidates([{"ticker": t} for t in tickers], {}, {}, **kw)
        return [e["ticker"] for e in ok], {r["ticker"]: r["reason"] for r in bad}, deep.call_count

    def test_active_names_never_take_a_slot(self):
        mine = [f"H{i}" for i in range(8)]
        ok, bad, _ = self.screen(mine + [f"N{i}" for i in range(analyzer.MAX_SCREENED)], active=set(mine))
        self.assertEqual(len(ok), analyzer.MAX_DEEP)
        self.assertTrue(all(t.startswith("N") for t in ok))
        self.assertEqual({bad[t] for t in mine}, {analyzer.ALREADY_ACTIVE})

    def test_untradable_rejected_before_deep_fetch_but_unknown_passes(self):
        status = {"GONE": False, "FINE": True, "UNSURE": None}
        ok, bad, deep = self.screen(list(status), is_tradable=status.get)
        self.assertEqual((ok, deep), (["FINE", "UNSURE"], 2))
        self.assertEqual(bad, {"GONE": analyzer.NOT_TRADABLE})

    def test_pinned_stock_rejected_but_quiet_fund_passes(self):
        self.assertEqual(self.screen(["AES"], tech={"range_10d": 0.0093})[1], {"AES": analyzer.PINNED})
        self.assertEqual(self.screen(["KO"], tech={"range_10d": 0.0181})[0], ["KO"])
        self.assertEqual(self.screen(["SCHD"], tech={"range_10d": 0.0102}, fund={"isEtf": True})[0], ["SCHD"])

    def test_range_comes_from_highs_and_lows(self):
        flat = technicals.compute(bars([15.0] * 30, spread=0.001))
        self.assertAlmostEqual(flat["range_10d"], 0.002, places=4)
        self.assertIsNone(technicals.compute(bars([15.0] * 5))["range_10d"])

    def test_prompt_asks_for_20_to_25_new_names_and_lookup_stays_local(self):
        prompts, seen = [], {}

        def gen(client, contents, system=None, **kw):
            prompts.append(contents)
            return '{"new_ideas": [], "position_reviews": []}' if len(prompts) == 4 else "[]"

        def screen(*a, **kw):
            seen.update(kw)
            return [], []
        ctx = {"today": TODAY, "constraints": {}, "track_record": {}, "open_positions": [{"ticker": "PFE"}],
               "is_tradable": lambda t: True}
        with mock.patch.object(analyzer, "_client", return_value=None), \
             mock.patch.object(analyzer, "_generate", side_effect=gen), \
             mock.patch.object(analyzer, "screen_candidates", side_effect=screen):
            analyzer.build_analysis({}, {}, [], ctx)
        self.assertIn("20-25 tickers", prompts[0])
        self.assertIn("never list a ticker that appears in `open_positions`", prompts[0])
        self.assertFalse(any("is_tradable" in p for p in prompts))
        self.assertEqual(seen["active"], {"PFE"})


if __name__ == "__main__":
    unittest.main()
