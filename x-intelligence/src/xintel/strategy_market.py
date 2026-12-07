"""Match disclosed spot and perpetual legs to their own public order books."""
import asyncio
from decimal import Decimal, InvalidOperation
import re

import httpx

from .option_market import market_data, stamp
from .model import Problem


VENUES = {"binance": "Binance", "币安": "Binance", "okx": "OKX", "欧易": "OKX"}
TOKEN = re.compile(r"[A-Z0-9]{1,20}")
LIVE_STAGES = {"observed", "conditional_plan", "position", "adjusted"}


def leg_key(leg):
    if not leg["venue"] or leg["market"] == "unknown":
        return "insufficient_detail", None
    venue = VENUES.get(leg["venue"].strip().lower())
    if not venue or leg["market"] not in {"spot", "perpetual"}:
        return "unsupported_market", None
    base, quote = (str(leg[k] or "").upper() for k in ("base", "quote"))
    if not TOKEN.fullmatch(base) or not TOKEN.fullmatch(quote) or base == quote:
        return "insufficient_detail", None
    if leg["market"] == "perpetual" and quote not in {"USDT", "USDC"}:
        return "unsupported_market", None
    return "matched", (venue, leg["market"], base, quote)


async def get_book(client, key):
    venue, market, base, quote = key
    requested = stamp()
    try:
        if venue == "OKX":
            symbol = f"{base}-{quote}" + ("-SWAP" if market == "perpetual" else "")
            rows = await market_data(client, "books", {"instId":symbol, "sz":1})
            book = rows[0]
        else:
            symbol = base + quote
            endpoint = ("https://api.binance.com/api/v3/depth" if market == "spot"
                        else "https://fapi.binance.com/fapi/v1/depth")
            response = await client.get(endpoint, params={"symbol":symbol, "limit":5})
            response.raise_for_status()
            book = response.json()
        bid, bid_size = book["bids"][0][:2]
        ask, ask_size = book["asks"][0][:2]
        values = [Decimal(str(v)) for v in (bid, ask, bid_size, ask_size)]
        if not all(v.is_finite() and v > 0 for v in values) or values[0] > values[1]:
            raise ValueError("invalid book")
        return {"status":"quoted", "capture_phase":"after_analysis", "venue":venue, "market":market, "instrument":symbol,
                "bid":bid, "ask":ask, "bid_size":bid_size, "ask_size":ask_size,
                "price_unit":quote, "size_unit":"contracts" if venue == "OKX" and market == "perpetual" else base,
                "exchange_ts_ms":book.get("ts") or book.get("T"), "requested_at":requested, "received_at":stamp()}
    except (Problem, httpx.HTTPError, IndexError, KeyError, ValueError, TypeError, InvalidOperation):
        return {"status":"book_unavailable", "venue":venue, "market":market, "instrument":symbol,
                "requested_at":requested, "received_at":stamp()}


async def strategy_books(strategies, mode):
    entries, targets = [], {}
    for i, strategy in enumerate(strategies):
        for j, leg in enumerate(strategy["legs"]):
            if leg["market"] == "option":
                continue  # Option-chain references are kept separately.
            item = {"strategy_index":i, "leg_index":j}
            entries.append(item)
            if mode == "replay":
                item["status"] = "no_historical_book"
            elif strategy["stage"] not in LIVE_STAGES or strategy["horizon"] in {"historical", "hypothetical"}:
                item["status"] = "no_live_setup"
            else:
                item["status"], key = leg_key(leg)
                if key:
                    targets.setdefault(key, []).append(item)
    if targets:
        async with httpx.AsyncClient(timeout=6, trust_env=False) as client:
            keys = list(targets)
            for start in range(0, len(keys), 5):
                batch = keys[start:start+5]
                for key, book in zip(batch, await asyncio.gather(*(get_book(client, key) for key in batch))):
                    for item in targets[key]:
                        item.update(book)
    return entries
