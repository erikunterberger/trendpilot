import inspect
import unittest
from datetime import datetime, timezone
from unittest import mock

from src.analysis import technicals
from src.fetchers import alpaca_data, market_data

KEY_ID, SECRET = "PKTESTKEYID123", "testsecret456"
NOW = datetime(2026, 11, 30, 14, 0, tzinfo=timezone.utc)


class Resp:
    def __init__(self, status, body):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


def bar(day, c):
    return {"t": f"{day}T05:00:00Z", "o": c, "h": c + 1, "l": c - 1, "c": c, "v": 1000}


class Base(unittest.TestCase):
    def setUp(self):
        alpaca_data.clear_cache()
        self.p = [mock.patch.object(alpaca_data.config, "ALPACA_API_KEY_ID", KEY_ID),
                  mock.patch.object(alpaca_data.config, "ALPACA_API_SECRET_KEY", SECRET)]
        for p in self.p:
            p.start()

    def tearDown(self):
        for p in self.p:
            p.stop()
        alpaca_data.clear_cache()


class Bars(Base):
    def test_parses_pages_oldest_first(self):
        pages = [Resp(200, {"bars": [bar("2026-11-26", 11.0), bar("2026-11-25", 10.0)], "next_page_token": "x"}),
                 Resp(200, {"bars": [bar("2026-11-27", 12.0)], "next_page_token": None})]
        with mock.patch.object(alpaca_data.requests, "get", side_effect=pages) as g:
            b = alpaca_data.get_daily_bars("khc", 400, now=NOW)
        self.assertEqual([x["date"] for x in b], ["2026-11-25", "2026-11-26", "2026-11-27"])
        self.assertEqual(b[-1], {"date": "2026-11-27", "open": 12.0, "high": 13.0, "low": 11.0,
                                 "close": 12.0, "volume": 1000})
        first = g.call_args_list[0]
        self.assertTrue(first.args[0].endswith("/v2/stocks/KHC/bars"))
        params = first.kwargs["params"]
        self.assertEqual((params["timeframe"], params["adjustment"], params["feed"]), ("1Day", "split", "sip"))
        self.assertEqual(params["end"], "2026-11-30T13:44:00Z")  # >= 15 min old for the free SIP feed
        self.assertEqual(g.call_args_list[1].kwargs["params"]["page_token"], "x")
        self.assertIn("KHC", alpaca_data.used)

    def test_sip_refused_falls_back_to_iex(self):
        with mock.patch.object(alpaca_data.requests, "get",
                               side_effect=[Resp(403, {}), Resp(200, {"bars": [bar("2026-11-27", 5.0)]})]) as g:
            b = alpaca_data.get_daily_bars("DOC", now=NOW)
        self.assertEqual(len(b), 1)
        self.assertEqual(g.call_args_list[1].kwargs["params"]["feed"], "iex")

    def test_failures_are_soft_and_cached(self):
        with mock.patch.object(alpaca_data.requests, "get",
                               side_effect=alpaca_data.requests.ConnectionError(f"boom {SECRET}")) as g:
            self.assertEqual(alpaca_data.get_daily_bars("O", now=NOW), [])
            self.assertEqual(alpaca_data.get_daily_bars("O", now=NOW), [])
        self.assertEqual(g.call_count, 1)

    def test_not_configured_or_index_makes_no_request(self):
        with mock.patch.object(alpaca_data.requests, "get") as g:
            self.assertEqual(alpaca_data.get_daily_bars("^GSPC"), [])
            with mock.patch.object(alpaca_data.config, "ALPACA_API_KEY_ID", ""):
                self.assertEqual(alpaca_data.get_daily_bars("KHC"), [])
                self.assertEqual(alpaca_data.get_latest_price("KHC"), {})
        g.assert_not_called()


    def test_stale_history_of_a_delisted_stock_is_ignored(self):
        with mock.patch.object(alpaca_data.requests, "get",
                               return_value=Resp(200, {"bars": [bar("2026-07-14", 31.49)]})):
            self.assertEqual(alpaca_data.get_daily_bars("CPRX", now=NOW), [])
        self.assertNotIn("CPRX", alpaca_data.used)


class LatestPrice(Base):
    def test_latest_trade(self):
        trade = {"trade": {"p": 25.5, "t": "2026-11-30T13:59:01Z"}}
        with mock.patch.object(alpaca_data.requests, "get", return_value=Resp(200, trade)) as g:
            q = alpaca_data.get_latest_price("gis", now=NOW)
        self.assertEqual(q, {"symbol": "GIS", "price": 25.5, "source": "alpaca"})
        self.assertEqual(g.call_args.kwargs["params"], {"feed": "iex"})

    def test_stale_trade_is_ignored(self):
        trade = {"trade": {"p": 31.49, "t": "2026-07-14T19:59:59Z"}}
        with mock.patch.object(alpaca_data.requests, "get", return_value=Resp(200, trade)):
            self.assertEqual(alpaca_data.get_latest_price("CPRX", now=NOW), {})

    def test_bare_price_is_not_an_indicator_set(self):
        self.assertEqual(technicals.from_quote({"symbol": "GIS", "price": 25.5, "source": "alpaca"}), {})


class MarketDataFallback(Base):
    FMP_BARS = [{"date": "2026-11-27", "open": 1, "high": 2, "low": 0.5, "close": 1.5, "volume": 1}]

    def test_fmp_bars_used_when_present(self):
        with mock.patch.object(market_data, "_fmp_history", return_value=self.FMP_BARS), \
             mock.patch.object(alpaca_data, "get_daily_bars") as alp:
            self.assertEqual(market_data.get_history("AAPL"), self.FMP_BARS)
        alp.assert_not_called()

    def test_alpaca_used_when_fmp_has_none(self):
        with mock.patch.object(market_data, "_fmp_history", return_value=[]), \
             mock.patch.object(alpaca_data, "get_daily_bars", return_value=["alpaca bars"]) as alp:
            self.assertEqual(market_data.get_history("KHC"), ["alpaca bars"])
        alp.assert_called_once_with("KHC", market_data.HISTORY_CALENDAR_DAYS)

    def test_quota_error_still_raised(self):
        with mock.patch.object(market_data, "_fmp_history", side_effect=market_data.FMPQuotaExhausted("x")), \
             mock.patch.object(alpaca_data, "get_daily_bars") as alp:
            with self.assertRaises(market_data.FMPQuotaExhausted):
                market_data.get_history("KHC")
        alp.assert_not_called()

    def test_quote_falls_back(self):
        with mock.patch.object(market_data.fmp_client, "get_soft", return_value=[]), \
             mock.patch.object(alpaca_data, "get_latest_price", return_value={"price": 9.0, "source": "alpaca"}):
            self.assertEqual(market_data.get_quote("KHC")["price"], 9.0)
        with mock.patch.object(market_data.fmp_client, "get_soft", return_value=[{"price": 7.0}]), \
             mock.patch.object(alpaca_data, "get_latest_price") as alp:
            self.assertEqual(market_data.get_quote("AAPL")["price"], 7.0)
        alp.assert_not_called()


class ReadOnly(unittest.TestCase):
    def test_module_only_reads(self):
        src = inspect.getsource(alpaca_data)
        for verb in (".post(", ".put(", ".patch(", ".delete(", ".request("):
            self.assertNotIn(verb, src)


if __name__ == "__main__":
    unittest.main()
