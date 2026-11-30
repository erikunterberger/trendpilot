"""Read-only price data from Alpaca's market-data API — a fallback for
symbols the FMP plan doesn't cover.

Docs: https://docs.alpaca.markets/docs/about-market-data-api

The FMP free plan answers HTTP 402 for many symbols, so good candidates used
to be rejected for "no price data" alone. When that happens, market_data asks
here instead, with the Alpaca keys already in .env (paper keys work).

Every request is an HTTP GET; nothing here can place or change orders. Any
failure returns []/{} so a run never stops because the fallback didn't work,
and error text never includes the keys.
"""
from datetime import datetime, timedelta, timezone

import requests

from src import config

DATA_URL = "https://data.alpaca.markets"
# The free plan serves consolidated (SIP) history but not the most recent
# 15 minutes of it; IEX-only data is the fallback if SIP is refused.
SIP_DELAY = timedelta(minutes=16)
TIMEOUT = 15
# Data that stopped more than this long ago belongs to a delisted or acquired
# stock (Alpaca still serves its last bars and trade): treat it as none.
MAX_STALENESS = timedelta(days=7)

_bars_cache: dict[tuple[str, int], list[dict]] = {}
_price_cache: dict[str, dict] = {}
used: set[str] = set()  # symbols served from Alpaca this run (for the run log)


def is_configured() -> bool:
    return bool(config.ALPACA_API_KEY_ID and config.ALPACA_API_SECRET_KEY)


def _get(path: str, params: dict) -> dict | None:
    """GET -> parsed JSON, or None on any failure. Raises nothing."""
    headers = {
        "APCA-API-KEY-ID": config.ALPACA_API_KEY_ID,
        "APCA-API-SECRET-KEY": config.ALPACA_API_SECRET_KEY,
    }
    try:
        resp = requests.get(f"{DATA_URL}{path}", headers=headers, params=params, timeout=TIMEOUT)
    except requests.RequestException:
        return None
    if resp.status_code != 200:
        return {"_status": resp.status_code}
    try:
        return resp.json()
    except ValueError:
        return None


def _bars_page(symbol: str, params: dict) -> tuple[list[dict] | None, int | None]:
    """All pages for one feed. Returns (raw bars, None) or (None, status)."""
    out, token = [], None
    for _ in range(20):  # ~280 daily bars fit in one page; this is a safety cap
        p = dict(params, page_token=token) if token else params
        data = _get(f"/v2/stocks/{symbol}/bars", p)
        if data is None:
            return None, None
        if "_status" in data:
            return None, data["_status"]
        out.extend(data.get("bars") or [])
        token = data.get("next_page_token")
        if not token:
            break
    return out, None


def _normalize(raw: list[dict]) -> list[dict]:
    bars = []
    for b in raw:
        t, c = b.get("t"), b.get("c")
        if not t or c is None:
            continue
        bars.append({
            # Daily bars are stamped at midnight New York time (04:00/05:00Z),
            # so the UTC date is the trading day.
            "date": str(t)[:10],
            "open": b.get("o"), "high": b.get("h"), "low": b.get("l"),
            "close": float(c), "volume": b.get("v"),
        })
    bars.sort(key=lambda x: x["date"])
    return bars


def get_daily_bars(symbol: str, calendar_days: int = 400, now: datetime | None = None) -> list[dict]:
    """Split-adjusted daily bars, oldest first, in market_data's bar shape.
    [] if Alpaca isn't configured or has nothing for the symbol."""
    symbol = symbol.upper()
    if not is_configured() or symbol.startswith("^"):
        return []
    key = (symbol, calendar_days)
    if key in _bars_cache:
        return _bars_cache[key]
    now = now or datetime.now(timezone.utc)
    params = {
        "timeframe": "1Day",
        "adjustment": "split",
        "start": (now.date() - timedelta(days=calendar_days)).isoformat(),
        "end": (now - SIP_DELAY).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "limit": 10000,
        "feed": "sip",
    }
    raw, status = _bars_page(symbol, params)
    if raw is None and status in (403, 422):
        raw, status = _bars_page(symbol, dict(params, feed="iex"))
    bars = _normalize(raw or [])
    if bars and bars[-1]["date"] < (now - MAX_STALENESS).date().isoformat():
        bars = []  # stopped trading: no current data
    _bars_cache[key] = bars
    if bars:
        used.add(symbol)
    return bars


def get_latest_price(symbol: str, now: datetime | None = None) -> dict:
    """{"symbol", "price", "source": "alpaca"} from the latest IEX trade, or {}
    (also {} when that trade is over a week old)."""
    symbol = symbol.upper()
    if not is_configured() or symbol.startswith("^"):
        return {}
    if symbol in _price_cache:
        return _price_cache[symbol]
    now = now or datetime.now(timezone.utc)
    data = _get(f"/v2/stocks/{symbol}/trades/latest", {"feed": "iex"})
    trade = (data or {}).get("trade") or {}
    price, stamp = trade.get("p"), str(trade.get("t") or "")[:10]
    fresh = bool(stamp) and stamp >= (now - MAX_STALENESS).date().isoformat()
    out = {"symbol": symbol, "price": float(price), "source": "alpaca"} if price and fresh else {}
    _price_cache[symbol] = out
    if out:
        used.add(symbol)
    return out


def clear_cache() -> None:
    _bars_cache.clear()
    _price_cache.clear()
    used.clear()


if __name__ == "__main__":
    # Manual check: python -m src.fetchers.alpaca_data KHC DOC SPY
    import sys
    for sym in sys.argv[1:] or ["SPY"]:
        b = get_daily_bars(sym)
        q = get_latest_price(sym)
        last = b[-1] if b else {}
        print(f"{sym:<6} {len(b):>3} bars  last {last.get('date')} close {last.get('close')}  "
              f"latest trade {q.get('price')}")
