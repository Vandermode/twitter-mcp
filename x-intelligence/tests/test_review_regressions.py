import asyncio
from datetime import datetime, timezone
from email.utils import format_datetime
import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from twitter_mcp._vendor.twikit.client.client import Client
from twitter_mcp._vendor.twikit.client.gql import GQLClient

from xintel.model import Page, Problem
from xintel.monitor import poll_once
from xintel.provider import TwikitProvider, guard_response
from xintel.storage import Store
from test_monitor import Timeline, due
from test_storage import post


def test_resume_capped_scan_after_process_reopen(tmp_path):
    store = Store(tmp_path)
    store.watch("alice",600,False,False,[])
    api = Timeline({None:Page([post(20),post(19)],None)})
    asyncio.run(poll_once(store,api))
    api.batches = {None:Page([post(26),post(25)],"B"),"B":Page([post(24),post(23)],"C"),
                   "C":Page([post(22),post(21),post(20)],None)}
    for expected, gap in [([None],True),(["B"],True),(["C"],False)]:
        store.close()
        store = Store(tmp_path)
        due(store)
        api.calls.clear()
        summary = asyncio.run(poll_once(store,api,max_pages=1))
        assert api.calls == expected and summary[0]["coverage_gap"] is gap
    assert {e["post_id"] for e in store.events()} == {str(i) for i in range(21,27)}
    assert store.db.execute("SELECT COUNT(*) FROM scan_progress").fetchone()[0] == 0
    store.close()


def test_vendor_nested_conversation_reply(monkeypatch):
    def entry(pid, name, parent=None):
        user = {"rest_id":"7","legacy":{"screen_name":name,"protected":False}}
        return {"item":{"tweet_results":{"result":{"rest_id":pid, "core":{"user_results":{"result":user}},
                "legacy":{"full_text":"sample","in_reply_to_status_id_str":parent}}}}}
    conversation = {"entryId":"profile-conversation-10","content":{"items":[entry("10","bob"),
                    entry("11","alice","10"), entry("11","alice","10")]}}
    cursors = [{"entryId":"cursor-"+v,"content":{"value":v}} for v in ("before","after")]
    response = {"instructions":[{"entries":[conversation,*cursors]}]}
    monkeypatch.setattr(GQLClient,"user_tweets_and_replies",AsyncMock(return_value=(response,None)))
    monkeypatch.setattr(Client,"get_user_by_screen_name",AsyncMock(return_value=SimpleNamespace(id="7")))
    monkeypatch.setattr("xintel.provider.credentials",lambda: {"auth_token":"fake","ct0":"fake"})
    batch = asyncio.run(TwikitProvider().get_user_timeline("alice",20,replies=True))
    assert [(p.username,p.post_id,p.reply_to_id) for p in batch.posts] == [("alice","11","10")]
    assert batch.cursor == "after"


@pytest.mark.parametrize("retry,reset", [("date","valid"),("invalid","valid"),("date","invalid")])
def test_independent_rate_headers(monkeypatch,retry,reset):
    fixed = 1_800_000_000
    monkeypatch.setattr("xintel.provider.time.time",lambda:fixed)
    date = format_datetime(datetime.fromtimestamp(fixed+3600,timezone.utc),usegmt=True)
    response = httpx.Response(429,headers={"retry-after":date if retry=="date" else retry,
                       "x-rate-limit-reset":str(fixed+3600) if reset=="valid" else reset})
    with pytest.raises(Problem) as err:
        asyncio.run(guard_response(response))
    assert err.value.retry_after == 3600


def test_live_harness_unknown_control_cannot_pass(monkeypatch):
    spec = importlib.util.spec_from_file_location("live_check",Path(__file__).parent/"live"/"check.py")
    harness = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(harness)
    class Fake:
        async def health_check(self):
            return {"user_id":"7"}
        async def get_user(self,name):
            if name == "unknown":
                raise Problem("unavailable")
            return {"author_id":"9","username":name,"is_protected":name=="private"}
        async def get_user_timeline(self,name,count,cursor=None):
            if name=="unknown":
                raise Problem("unavailable")
            return Page([post(51 if cursor else 52,private=name=="private",handle=name)],"two")
        async def search(self,q,count):
            name=q.removeprefix("from:")
            return Page([post(52,private=name=="private",handle=name)],None)
    monkeypatch.setattr(harness,"TwikitProvider",Fake)
    result = asyncio.run(harness.main(SimpleNamespace(viewer_id="7",public="nasa",approved="private",denied="unknown")))
    assert result["protected_search"] is True and result["pagination"] is True
    assert result["denied_timeline"] == "inconclusive_unknown_control"
