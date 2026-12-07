import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest

from xintel import strategy_market


def leg(base, quote, venue="Binance", market="spot"):
    return {"base":base, "quote":quote, "market":market, "venue":venue}


def setup(legs, stage="observed", horizon="at_post_time"):
    return {"stage":stage, "horizon":horizon, "legs":legs}


def test_synthetic_cross_keeps_only_disclosed_instruments(monkeypatch):
    get_book = AsyncMock(return_value={"status":"quoted"})
    monkeypatch.setattr(strategy_market, "get_book", get_book)
    legs = [leg("AAA", "BBB"), leg("AAA", "CCC"), leg("AAA", "CCC")]
    output = asyncio.run(strategy_market.strategy_books([setup(legs)], "live"))
    assert [(entry["strategy_index"], entry["leg_index"], entry["status"]) for entry in output] == [
        (0, 0, "quoted"), (0, 1, "quoted"), (0, 2, "quoted")]
    assert [call.args[1] for call in get_book.await_args_list] == [
        ("Binance", "spot", "AAA", "BBB"), ("Binance", "spot", "AAA", "CCC")]


def test_incomplete_legs_and_old_ideas_do_not_trigger_unrelated_quotes(monkeypatch):
    get_book = AsyncMock()
    monkeypatch.setattr(strategy_market, "get_book", get_book)
    groups = [setup([leg("AAA", None), leg("AAA", "BBB", None), leg("AAA", "BBB", "elsewhere"),
                     leg("AAA", "BBB", market="unknown"), leg("AAA", "BBB", market="option")]),
              setup([leg("AAA", "BBB")], "declined"), setup([leg("AAA", "BBB")], "method"),
              setup([leg("AAA", "BBB")], "position", "historical"),
              setup([leg("AAA", "BBB")], "conditional_plan", "hypothetical")]
    rows = asyncio.run(strategy_market.strategy_books(groups, "live"))
    assert [r["status"] for r in rows] == ["insufficient_detail", "insufficient_detail", "unsupported_market",
                                           "insufficient_detail", "no_live_setup", "no_live_setup", "no_live_setup",
                                           "no_live_setup"]
    rows = asyncio.run(strategy_market.strategy_books(groups, "replay"))
    assert {r["status"] for r in rows} == {"no_historical_book"}
    get_book.assert_not_awaited()


@pytest.mark.parametrize(("venue", "market", "path", "symbol", "size_unit"), [
    ("Binance", "spot", "/api/v3/depth", "AAAUSDT", "AAA"),
    ("Binance", "perpetual", "/fapi/v1/depth", "AAAUSDT", "AAA"),
    ("OKX", "perpetual", "/api/v5/market/books", "AAA-USDT-SWAP", "contracts"),
])
def test_disclosed_book_and_units(venue, market, path, symbol, size_unit):
    def respond(request):
        assert request.url.path == path and symbol in request.url.params.values()
        book = {"asks":[["1.02", "7"]], "bids":[["1.01", "8"]]}
        return httpx.Response(200, json={"code":"0", "data":[book]} if venue == "OKX" else book)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            return await strategy_market.get_book(client, (venue, market, "AAA", "USDT"))

    row = asyncio.run(run())
    assert (row["bid"], row["ask"], row["size_unit"], row["price_unit"]) == ("1.01", "1.02", size_unit, "USDT")
    assert row["exchange_ts_ms"] is None and row["requested_at"] <= row["received_at"]
