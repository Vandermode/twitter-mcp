import asyncio
import json
import os
import subprocess
import sys
import time

import httpx
import pytest
from twitter_mcp._vendor.twikit import errors

from xintel import provider
from xintel.events import drain
from xintel.model import Page, Problem
from xintel.monitor import note_failure, poll_once
from xintel.storage import Store, verification_status
from test_monitor import Timeline, due
from test_storage import post


def test_client_reused_until_rotation_or_error_and_closed_on_shutdown(monkeypatch):
    cookies = {"auth_token":"test-1", "ct0":"test-2"}
    monkeypatch.setattr(provider,"credentials",lambda: dict(cookies))
    calls = []
    busy = False

    async def search(self,*args):
        nonlocal busy
        assert not busy
        busy = True
        calls.append(self)
        await asyncio.sleep(0)
        busy = False
        if len(calls)==4:
            raise errors.AccountLocked("must never escape")
        return []

    monkeypatch.setattr(provider.Client,"search_tweet",search)
    monkeypatch.setattr(provider,"page",lambda *args,**kwargs: Page([],None))

    async def run():
        async with provider.TwikitProvider() as api:
            await asyncio.gather(api.author_latest("alice"), api.author_latest("alice"))
            assert calls[0] is calls[1] and not calls[0].http.is_closed
            cookies["ct0"] = "rotated"
            await api.author_latest("alice")
            assert calls[0].http.is_closed and calls[2] is not calls[0]
            with pytest.raises(Problem,match="^verification_required$"):
                await api.author_latest("alice")
            assert calls[2].http.is_closed
            await api.author_latest("alice")
            assert calls[4] is not calls[2]
        assert all(c.http.is_closed for c in calls)
        await provider.TwikitProvider().author_latest("alice")
        assert calls[-1].http.is_closed
    asyncio.run(run())


@pytest.mark.parametrize("code,content,location,expected",[
    (302,"","/account/access?next=home",True),
    (302,"","https://unrelated.invalid/account/access",False),
    (302,"","/i/flow/login",False),
    (200,"<title>Verify your account / X</title>",None,True),
    (200,"<h1>Verify you are human.</h1>",None,True),
    (200,"<title>Home / X</title><h2>Verify your account with X Premium</h2>",None,False),
    (200,"<h2>Verify your account: a guide to spotting scams</h2>",None,False),
    (200,"<article><h2>Verify your account</h2></article>",None,False),
    (200,"<meta http-equiv='refresh' content='0;url=https://x.com/account/access'>",None,True),
    (403,"<form action='/account/access'></form>",None,True),
    (403,"<h1>Forbidden</h1>",None,False),
    (200,"<script>verify your account</script><p>Verify you are human</p>",None,False),
    (200,"<html>unrecognized layout</html>",None,False),
])
def test_only_explicit_x_verification_pages(code,content,location,expected):
    headers = {"content-type":"text/html; charset=utf-8"}
    if location:
        headers["location"] = location
    response = httpx.Response(code,request=httpx.Request("GET","https://x.com/"),headers=headers,text=content)
    if expected:
        with pytest.raises(Problem,match="verification_required"):
            asyncio.run(provider.guard_response(response))
    else:
        asyncio.run(provider.guard_response(response))
    message = httpx.Response(200,request=httpx.Request("GET","https://x.com/"),
                             json={"tweet":{"text":content}})
    asyncio.run(provider.guard_response(message))


def test_single_alert_survives_restart_blocks_background_and_recovers(tmp_path,monkeypatch):
    monkeypatch.setenv("XINTEL_STATE_HOME",str(tmp_path))
    store = Store()
    store.watch("alice",60,True,False,[])
    feed = Timeline({None:Problem("verification_required")})
    result = asyncio.run(poll_once(store,feed))[0]
    assert result["retry_after"]==300
    check = verification_status()["verification"]
    assert check and check["retry_at"]>time.time()+290
    store.close()
    store = Store()
    with pytest.raises(Problem,match="verification_pending"):
        asyncio.run(poll_once(store,feed))
    monkeypatch.setenv("XINTEL_JSONL","1")
    with pytest.raises(Problem,match="verification_pending"):
        asyncio.run(drain(store,feed))
    assert len(feed.calls)==1
    note_failure(store,Problem("verification_required"))
    assert verification_status()["verification"]["id"]==check["id"]
    assert store.db.execute("SELECT count(*) FROM verification_checks").fetchone()[0]==1
    with store.db:
        store.db.execute("UPDATE verification_checks SET retry_at=0")
    due(store)
    feed.batches[None] = Page([post(8),post(9)],None)
    assert asyncio.run(poll_once(store,feed))[0]["baseline"]
    assert verification_status()=={"verification":None}
    note_failure(store,Problem("verification_required"))
    new_check = verification_status()["verification"]
    assert new_check["id"]!=check["id"]
    store.close()
    # A reader waking up late must also see short-lived incidents, exactly once per cursor.
    first, second = verification_status(0)["checks"]
    assert first["id"]==check["id"] and first["resolved_at"]
    assert second["id"]==new_check["id"] and second["resolved_at"] is None
    assert verification_status(first["id"])=={"checks":[second]}
    assert verification_status(second["id"])=={"checks":[]}
    with pytest.raises(Problem,match="invalid_verification_cursor"):
        verification_status(-1)


def test_quiet_local_reader_uses_neither_web_nor_private_bodies(tmp_path,monkeypatch):
    monkeypatch.setenv("XINTEL_STATE_HOME",str(tmp_path))
    store = Store()
    for code in ("authentication_failed","invalid_upstream_response","unavailable","timeout","rate_limited"):
        note_failure(store,Problem(code))
        assert verification_status()=={"verification":None}
    with store.db:
        store.save(post(100,private=True,body="PROTECTED_CANARY"),True)
    note_failure(store,Problem("verification_required"))
    expected = verification_status()
    store.close()
    child = subprocess.run([sys.executable,"-m","xintel.cli","--json","verification"],
        env=dict(os.environ,TWITTER_COOKIES=str(tmp_path/"absent")),capture_output=True,
        check=True,text=True,timeout=20)
    assert json.loads(child.stdout)==expected and "PROTECTED_CANARY" not in child.stdout
    history = subprocess.run([sys.executable,"-m","xintel.cli","--json","verification","--after","0"],
        env=dict(os.environ,TWITTER_COOKIES=str(tmp_path/"absent")),capture_output=True,
        check=True,text=True,timeout=20)
    assert json.loads(history.stdout)==verification_status(0) and "PROTECTED_CANARY" not in history.stdout
