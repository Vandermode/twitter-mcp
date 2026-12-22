import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from xintel import analysis
from xintel.model import Page, Problem
from xintel.monitor import poll_once
from xintel.option_market import select_books, unpack
from xintel.storage import Store
from test_monitor import Timeline, due
from test_storage import post


def test_opted_in_posts_and_replies_capture_before_classification(tmp_path, monkeypatch):
    store = Store(tmp_path)
    store.watch("alice",60,True,False,[],True)
    first = post(10)
    feed = Timeline({None:Page([first],None)})
    asyncio.run(poll_once(store,feed))
    assert not analysis.recent(store,20)
    reply = replace(post(12,private=True,body="SIMULATED PRIVATE TEXT"),reply_to_id="10")
    feed.batches = {None:Page([reply,post(11),first],None)}
    due(store)
    asyncio.run(poll_once(store,feed))
    due(store)
    asyncio.run(poll_once(store,feed))
    assert {r["post_id"] for r in analysis.recent(store,20)} == {"11","12"}
    quotes = {"quotes":[],"requested_at":"first observation","received_at":"first response"}
    getter = AsyncMock(return_value=quotes)
    monkeypatch.setattr(analysis,"capture",getter)
    asyncio.run(analysis.capture_pending(store))
    asyncio.run(analysis.capture_pending(store))
    assert getter.await_count == 1
    feed.analysis_source = AsyncMock(return_value=(reply,[],"10"))
    feed.get_post = AsyncMock(return_value=first)
    model = AsyncMock(side_effect=[Problem("codex_timeout"),{"kind":"update","option_signal":True,"legs":[]}])
    monkeypatch.setattr(analysis,"classify",model)
    row = store.db.execute("SELECT * FROM analyses WHERE post_id='12'").fetchone()
    with pytest.raises(Problem, match="codex_timeout"):
        asyncio.run(analysis.run_job(store,feed,row))
    asyncio.run(analysis.run_job(store,feed,row))
    asyncio.run(analysis.run_job(store,feed,row))
    assert model.await_count == 2
    assert model.await_args.args[2]["parent"]["author"] == "alice"
    saved = store.db.execute("SELECT * FROM analyses WHERE post_id='12'").fetchone()
    assert unpack(saved["snapshot"])["requested_at"] == "first observation"
    assert saved["completed"] and saved["error"] is None and saved["mode"] == "live"
    assert "SIMULATED PRIVATE TEXT" not in saved["result"]
    feed.get_post = AsyncMock(side_effect=Problem("unavailable"))
    with pytest.raises(Problem,match="unavailable"):
        asyncio.run(analysis.show(store,feed,"12","live"))
    assert not store.db.execute("SELECT 1 FROM analyses WHERE post_id='12'").fetchone()
    store.close()


def test_range_matching_and_non_signal(monkeypatch):
    import xintel.option_market as market
    monkeypatch.setattr(market,"depth_for",AsyncMock(return_value={"bids":[],"asks":[]}))
    quotes = [{"instId":s} for s in ("BTC-USD-270129-36000-P","BTC-USD-270129-38000-P",
               "BTC-USD_UM-270129-38000-P","BTC-USD-270129-40000-P","BTC-USD-270129-36000-C")]
    leg = dict(underlying="BTC",right="put",expiry="2027-01-29",strike_low=36000,strike_high=38000,settlement="coin")
    result = {"option_signal":True,"legs":[leg,dict(leg,underlying="MU")]}
    out = asyncio.run(select_books({"quotes":quotes},result))
    assert out["quotes"] == quotes[:2] and out["unmatched_legs"] == [1]
    assert len(out["depth_after_analysis"]) == 2
    assert asyncio.run(select_books({"quotes":quotes},dict(result,option_signal=False))) is None


def test_use_returned_ancestors_without_reloading_or_leaking_other_protected_author(tmp_path,monkeypatch):
    from xintel import provider
    from twitter_mcp._vendor.twikit.tweet import Tweet
    from twitter_mcp._vendor.twikit.user import User

    def tweet(pid,name,text,private):
        user={"rest_id":"7","legacy":{"screen_name":name,"protected":private}}
        data={"rest_id":pid,"core":{"user_results":{"result":user}},
              "legacy":{"full_text":text,"created_at":"Mon Dec 07 08:00:00 +0000 2026",
                        "conversation_id_str":"10","in_reply_to_status_id_str":"11" if pid=="12" else None}}
        return Tweet(None,data,User(None,user))

    item=tweet("12","alice","reply",True)
    item.reply_to=[tweet("10","alice","root text",True),tweet("11","bob","private text",True)]
    monkeypatch.setattr(provider,"credentials",lambda: {"auth_token":"fake","ct0":"fake"})
    fetch=AsyncMock(return_value=item)
    monkeypatch.setattr(provider.Client,"get_tweet_by_id",fetch)
    classify=AsyncMock(return_value={"kind":"commentary","option_signal":False,"legs":[]})
    monkeypatch.setattr(analysis,"classify",classify)
    store=Store(tmp_path)
    with store.db:
        store.db.execute("""INSERT INTO analyses(post_id,mode,handle,detected,snapshot)
            VALUES('12','live','alice','2026-12-07',?)""",(analysis.pack({"quotes":[]}),))
    row=store.db.execute("SELECT * FROM analyses").fetchone()
    asyncio.run(analysis.run_job(store,provider.TwikitProvider(),row))
    fetch.assert_awaited_once_with("12")
    assert classify.await_args.args[2]=={"thread_root":{"author":"alice","text":"root text"}}
    store.close()


def test_forward_watch_with_inaccessible_old_pages(tmp_path):
    store = Store(tmp_path)
    store.watch("alice",60,True,False,[],True)
    feed = Timeline({None:Page([post(10),post(9)],"unavailable")})
    assert asyncio.run(poll_once(store,feed))[0]["baseline"]
    assert feed.calls == [None]
    due(store)
    feed.batches = {None:Page([post(12),post(10)],"expired"),"expired":Problem("unavailable")}
    feed.search = AsyncMock(return_value=Page([post(12),post(11)],None))
    run = asyncio.run(poll_once(store,feed))[0]
    assert run["new_events"] == 2 and not run["coverage_gap"]
    feed.search.assert_awaited_once_with("from:alice since_id:10",20)
    store.close()


def test_non_option_replay_preserves_strategy_and_drops_unrelated_chain(tmp_path, monkeypatch):
    store = Store(tmp_path)
    item = post(12)
    feed = Timeline({})
    feed.analysis_source = AsyncMock(return_value=(item, [], None))
    feed.get_post = AsyncMock(return_value=item)
    monkeypatch.setattr(analysis, "capture", AsyncMock(return_value={"quotes":[{"instId":"unrelated"}]}))
    strategy = {"name_zh":"合成汇率", "stage":"reported_outcome", "horizon":"historical",
                "legs":[{"market":"spot", "base":"AAA", "quote":"BBB", "venue":None}]}
    result = {"kind":"reported_outcome", "option_signal":False, "legs":[], "strategies":[strategy]}
    monkeypatch.setattr(analysis, "classify", AsyncMock(return_value=result))
    saved = asyncio.run(analysis.replay(store, feed, item.username, item.post_id))
    assert saved["analysis"]["strategies"] == [strategy]
    assert saved["market"] == {"quotes":[], "quote_count":0, "strategy_quote_count":0,
                               "strategy_books":[{"strategy_index":0, "leg_index":0, "status":"no_historical_book"}]}
    store.close()
