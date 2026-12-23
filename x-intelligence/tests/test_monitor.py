import asyncio
from dataclasses import replace
from filelock import FileLock
import pytest

from xintel.model import Page, Problem
from xintel.monitor import poll_once
from xintel.storage import Store
from test_storage import post


class Timeline:
    def __init__(self, batches):
        self.batches = batches
        self.calls = []
    async def get_user_timeline(self, name, limit, cursor=None, replies=False):
        self.calls.append(cursor)
        value = self.batches[cursor]
        if isinstance(value, Exception):
            raise value
        return value


def due(s):
    with s.db:
        s.db.execute("UPDATE watch_targets SET next_poll=0")


def test_jitter_bounds_and_existing_fixed_watch(tmp_path):
    from xintel.archive import enable
    s = Store(tmp_path)
    s.watch("alice", 120, True, False, [])
    # Reopen a pre-jitter database without losing the old watch.
    s.db.execute("DROP TABLE watch_jitter")
    s.close()
    s = Store(tmp_path)
    assert s.targets()[0]["jitter"] == 0
    for interval, jitter in [(120, -1), (60, 1), (604800, 1)]:
        with pytest.raises(Problem, match="invalid_watch_settings"):
            s.watch("alice", interval, True, False, [], jitter=jitter)
    for interval, jitter in [(120, -1), (30, 1), (604800, 1)]:
        with pytest.raises(Problem, match="invalid_watch_settings"):
            enable(s, "alice", interval, jitter)
    s.watch("bob", 120, False, False, [], jitter=30)
    asyncio.run(poll_once(s, Timeline({None: Page([], None)})))
    alice, bob = s.targets()
    assert alice["next_poll"] - alice["last_ok"] == 120
    assert bob["jitter"] == 30
    assert 90 <= bob["next_poll"] - bob["last_ok"] <= 150
    s.close()


@pytest.mark.parametrize("code,delay", [
    ("verification_required", 300), ("rate_limited", 900), ("timeout", 120)
])
def test_jitter_never_changes_failure_waits(tmp_path, monkeypatch, code, delay):
    s = Store(tmp_path)
    s.watch("alice", 120, True, False, [], jitter=30)
    monkeypatch.setattr("xintel.monitor.random.randint", lambda *_: pytest.fail("unexpected draw"))
    feed = Timeline({None: Problem(code, 900 if code == "rate_limited" else 0)})
    assert asyncio.run(poll_once(s, feed))[0]["retry_after"] == delay
    if code == "timeout":
        assert asyncio.run(poll_once(s, feed)) == []
    else:
        with pytest.raises(Problem, match="verification_pending|rate_limited"):
            asyncio.run(poll_once(s, feed))
    assert feed.calls == [None]
    s.close()


def test_poll_pagination_reopen_dedup_and_filters(tmp_path):
    s = Store(tmp_path)
    s.watch("Alice",600,False,False,["photon"])
    api = Timeline({None:Page([post(10),post(9)],None)})
    assert asyncio.run(poll_once(s,api))[0]["baseline"]
    s.close()
    s = Store(tmp_path)
    due(s)
    api.batches = {None:Page([post(9), post(13),replace(post(14),reply_to_id="5")],"two"),
                   "two":Page([post(12),post(8),replace(post(16),is_repost=True),post(15, body="other")],None)}
    assert asyncio.run(poll_once(s,api,("jsonl",)))[0]["new_events"] == 2
    assert {e["post_id"] for e in s.events()} == {"12","13"}
    due(s)
    assert asyncio.run(poll_once(s,api))[0]["new_events"] == 0
    assert s.status()["pending_deliveries"] == 2
    s.close()


def test_gap_and_lock(tmp_path):
    s = Store(tmp_path)
    s.watch("alice",600,0,0,[])
    api = Timeline({None:Page([post(9)],"again")})
    assert asyncio.run(poll_once(s,api,max_pages=1))[0]["coverage_gap"]
    with FileLock(str(tmp_path/"poll.lock")):
        with pytest.raises(Problem,match="poll_in_progress"):
            asyncio.run(poll_once(s,api))
    s.close()


@pytest.mark.parametrize("code",["rate_limited","authentication_failed","timeout"])
def test_backoff_or_pause_and_atomic_pages(tmp_path,code):
    s = Store(tmp_path)
    s.watch("alice",600,0,0,[])
    api = Timeline({None:Page([post(9)],"two"),"two":Problem(code,100)})
    result = asyncio.run(poll_once(s,api))
    assert result[0]["error"] == code
    assert s.targets()[0]["baseline"] is None and s.status()["cached_posts"] == 0
    assert s.targets()[0]["next_poll"] > 0
    if code != "timeout":
        with pytest.raises(Problem):
            asyncio.run(poll_once(s,api))
    s.close()
