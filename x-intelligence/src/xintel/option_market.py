"""Public OKX option quotes. No exchange account or order-entry client."""
import asyncio
from datetime import datetime, timezone
import json
import re
import zlib

import httpx

from .model import Problem


BASE = "https://www.okx.com/api/v5/market/"
CONTRACT = re.compile(r"([A-Z0-9]+)-(USD(?:_UM)?)-(\d{6})-(\d+(?:\.\d+)?)-([PC])")


def stamp():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def pack(data):
    return zlib.compress(json.dumps(data, separators=(",", ":")).encode())


def unpack(data):
    return json.loads(zlib.decompress(data))


async def market_data(client, endpoint, params):
    response = await client.get(BASE + endpoint, params=params)
    response.raise_for_status()
    body = response.json()
    if body.get("code") != "0" or not isinstance(body.get("data"), list) or not body["data"]:
        raise Problem("okx_data_unavailable")
    return body["data"]


async def capture():
    snapshot = {"venue": "OKX", "requested_at": stamp(), "quotes": []}
    try:
        async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
            rows = await market_data(client, "tickers", {"instType":"OPTION"})
        for row in rows:
            contract = CONTRACT.fullmatch(row.get("instId",""))
            if contract:
                quote = {key:row.get(key) for key in ("instId","ts","bidPx","bidSz","askPx","askSz")}
                quote["price_unit"] = contract[1] if contract[2] == "USD" else "USD"
                quote["size_unit"] = "contracts"
                snapshot["quotes"].append(quote)
        if not snapshot["quotes"]:
            raise Problem("okx_data_unavailable")
    except (Problem, httpx.HTTPError, ValueError):
        snapshot["error"] = "okx_tickers_unavailable"
    snapshot["received_at"] = stamp()
    return snapshot


def matches(contract, leg):
    asset, family, expiry, strike, side = contract.groups()
    if leg["underlying"] and asset != leg["underlying"].upper():
        return False
    if leg["settlement"] in ("coin","usd") and (family == "USD") != (leg["settlement"] == "coin"):
        return False
    if leg["expiry"] and expiry != leg["expiry"].replace("-", "")[2:]:
        return False
    if leg["right"] != "unknown" and side != {"put":"P","call":"C"}[leg["right"]]:
        return False
    return ((leg["strike_low"] is None or float(strike) >= leg["strike_low"]) and
            (leg["strike_high"] is None or float(strike) <= leg["strike_high"]))


async def depth_for(client, symbol):
    try:
        rows = await market_data(client, "books", {"instId":symbol, "sz":5})
        book = rows[0]
        return {"instId":symbol, "ts":book["ts"], "received_at":stamp(),
                "bids":book["bids"][:5], "asks":book["asks"][:5]}
    except (Problem, httpx.HTTPError, KeyError, ValueError):
        return {"instId":symbol, "error":"okx_depth_unavailable", "received_at":stamp()}


async def select_books(snapshot, result):
    if not result["option_signal"] and not result.get("iv_description"):
        return None
    # If the post omits contract details, keep the relevant chain. Never create a synthetic quote.
    legs = result["legs"]
    rows = []
    covered = set()
    for quote in snapshot["quotes"]:
        contract = CONTRACT.fullmatch(quote["instId"])
        hits = [i for i, leg in enumerate(legs) if matches(contract, leg)]
        if hits or not legs:
            rows.append(quote)
            covered.update(hits)
    report = {**snapshot, "quotes":rows, "depth_after_analysis":[],
              "capture_reason":"option_signal" if result["option_signal"] else "iv_commentary",
              "unmatched_legs":[i for i in range(len(legs)) if i not in covered]}
    if 0 < len(rows) <= 20:
        async with httpx.AsyncClient(timeout=8, trust_env=False) as client:
            for start in range(0, len(rows), 4):
                report["depth_after_analysis"].extend(await asyncio.gather(*(
                    depth_for(client, q["instId"]) for q in rows[start:start+4])))
    return report
