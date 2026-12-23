import asyncio
from dataclasses import replace
from pathlib import Path

import pytest

from xintel import archive
from xintel.cli import dispatch, parser
from xintel.model import Page, Problem
from xintel.monitor import poll_once
from xintel.storage import Store, local_search
from test_monitor import Timeline, due
from test_storage import Lookup, post


class Latest(Timeline):
    async def author_latest(self, name, count, cursor=None):
        return await super().get_user_timeline(name,count,cursor)


def test_archive_jitter_draws_once_per_success_and_preserves_deadline(tmp_path, monkeypatch):
    s = Store(tmp_path)
    s.watch("alice", 60, True, False, [], codex=True)
    archive.enable(s, "alice", 30)
    feed = Latest({None: Page([post(10)], None)})
    asyncio.run(poll_once(s, feed))
    before = s.targets()[0]
    args = parser().parse_args(["archive", "enable", "alice", "--interval", "120", "--jitter", "30"])
    assert asyncio.run(dispatch(args, s, None))["jitter_seconds"] == 30
    assert s.targets()[0]["next_poll"] == before["next_poll"]

    offsets = iter([-30, 30])
    def draw(low, high):
        assert (low, high) == (-30, 30)
        return next(offsets)
    monkeypatch.setattr("xintel.monitor.random.randint", draw)
    for seconds in (90, 150):
        due(s)
        feed.batches[None] = Page([replace(post(11), reply_to_id="10"), post(10)], None)
        asyncio.run(poll_once(s, feed))
        target = s.targets()[0]
        assert target["next_poll"] - target["last_ok"] == seconds
        s.close()
        s = Store(tmp_path)
        assert s.targets()[0] == target
        assert asyncio.run(poll_once(s, feed)) == []
    assert archive.show(s, "11")["parent"] == "10"
    assert s.db.execute("SELECT count(*) FROM analyses WHERE post_id='11'").fetchone()[0] == 1
    asyncio.run(dispatch(parser().parse_args(["archive", "disable", "alice"]), s, None))
    assert s.targets()[0]["jitter"] == 0
    s.close()


def test_first_observation_survives_failed_page_deletion_and_restart(tmp_path):
    s = Store(tmp_path)
    s.watch("alice",60,True,False,[],codex=True)
    archive.enable(s,"alice",30)
    p = replace(post(11,body="卖 put",private=True),reply_to_id="8",thread_id="6",
                photo_urls=("https://pbs.twimg.com/media/sample",))
    feed = Latest({None:Page([p],"two"),"two":Problem("rate_limited",300)})
    asyncio.run(poll_once(s,Latest({None:Page([post(2)],None)})))
    due(s)
    assert asyncio.run(poll_once(s,feed))[0]["error"]=="rate_limited"
    assert not s.events() and s.status()["cached_posts"]==1
    assert archive.show(s,"11")["parent"]=="8"
    assert archive.show(s,"11")["thread"]=="6"
    archive.observe(s,"alice",[replace(p,text="edited",fetched_at="later"),
                               replace(post(12),is_repost=True),post(13,handle="bob"),post(10)])
    with s.db:
        s.save(p,True)
    assert not asyncio.run(local_search(s,Lookup(Problem("unavailable")),handle="alice",private_bodies=True))
    s.purge()
    s.prune(1)
    s.close()
    s = Store(tmp_path)
    args = parser().parse_args(["archive","show","11"])
    saved = asyncio.run(dispatch(args,s,None))
    assert saved["body"]=="卖 put" and saved["observed"]==p.fetched_at
    assert saved["photos"]==[{"slot":1,"local_path":None,"attempts":0}]
    assert [p["id"] for p in archive.listing(s,"alice","put")]==["11"]
    assert [p["id"] for p in archive.listing(s,"alice",before="11")]==["10","2"]
    s.close()


def test_live_head_during_archived_gap_preserves_events_and_photos(tmp_path,monkeypatch):
    s = Store(tmp_path)
    s.watch("alice",60,True,False,[])
    archive.enable(s,"alice",30)
    feed = Latest({None:Page([post(8),post(7)],None)})
    assert asyncio.run(poll_once(s,feed))[0]["baseline"]
    feed.batches = {None:Page([post(13),post(12)],"b"), "b":Page([post(11),post(10)],None)}
    due(s)
    assert asyncio.run(poll_once(s,feed,max_pages=1))[0]["coverage_gap"]
    reply = replace(post(15,private=True),reply_to_id="9",photo_urls=("https://pbs.twimg.com/media/example",))
    feed.batches[None] = Page([reply,post(14)],"future")
    feed.calls.clear()
    due(s)
    assert asyncio.run(poll_once(s,feed,max_pages=1))[0]["coverage_gap"]
    assert feed.calls==[None,"b"] and archive.show(s,"15")["parent"]=="9"
    assert {e["post_id"] for e in s.events()}=={"10","11","12","13","14","15"}
    async def offline(urls,tmp):
        return []
    monkeypatch.setattr("xintel.signal_codex.load_photos",offline)
    asyncio.run(archive.save_photos(s))
    assert archive.show(s,"15")["photos"][0]["attempts"]==1
    with s.db:
        s.db.execute("UPDATE archive_photos SET due=0")
    async def picture(urls,tmp):
        path=tmp/"photo.jpg"
        path.write_bytes(b"image content")
        return [path]
    monkeypatch.setattr("xintel.signal_codex.load_photos",picture)
    asyncio.run(archive.save_photos(s))
    path=Path(archive.show(s,"15")["photos"][0]["local_path"])
    assert path.parent==tmp_path/"archive-photos" and path.read_bytes()==b"image content"
    assert archive.analysis_photos(s,"15",[reply.photo_urls[0],"https://pbs.twimg.com/media/new"]) == [
        path,"https://pbs.twimg.com/media/new"]
    assert archive.analysis_photos(s,"14",reply.photo_urls)==list(reply.photo_urls)
    asyncio.run(dispatch(parser().parse_args(["archive","disable","alice"]),s,None))
    assert archive.show(s,"15")["photos"][0]["local_path"]==str(path)
    with pytest.raises(Problem,match="not_archived"):
        archive.show(s,"999")
    s.close()


def test_new_burst_between_head_and_pending_sweep(tmp_path):
    s=Store(tmp_path)
    s.watch("alice",60,True,False,[])
    archive.enable(s,"alice",30)
    def page(ids,cursor=None):
        return Page([post(i) for i in ids],cursor)
    feed=Latest({None:page([8,7])})
    asyncio.run(poll_once(s,feed))
    feed.batches={None:page([16,15],"b"),"b":page([14,13],"c"),"c":page([12,11],"d"),
                  "d":page([10,9],"e"),"e":page([8,7])}
    due(s)
    asyncio.run(poll_once(s,feed,max_pages=1))
    feed.batches.update({None:page([22,21],"new"),"new":page([20,19],"more"),
                         "more":page([18,17],"last"),"last":page([16,15],"b")})
    for _ in range(12):
        due(s)
        if not asyncio.run(poll_once(s,feed,max_pages=1))[0]["coverage_gap"]:
            break
    else:
        pytest.fail("archive did not recover its coverage")
    assert {int(r["id"]) for r in archive.listing(s,"alice")}==set(range(7,23))
    assert {int(r["post_id"]) for r in s.events()}==set(range(9,23))
    s.close()


def test_enabling_archive_preserves_requested_repost_events(tmp_path):
    s=Store(tmp_path)
    s.watch("alice",60,True,True,[])
    archive.enable(s,"alice",30)
    feed=Latest({None:Page([post(9)],None)})
    asyncio.run(poll_once(s,feed))
    due(s)
    feed.batches[None]=Page([replace(post(11),is_repost=True),post(10),post(9)],None)
    assert asyncio.run(poll_once(s,feed))[0]["new_events"]==2
    assert [r["id"] for r in archive.listing(s,"alice")]==["10","9"]
    s.close()
