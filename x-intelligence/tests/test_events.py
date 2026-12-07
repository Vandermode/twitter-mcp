import asyncio
import json
from xintel.events import drain
from xintel.model import Page, Problem
from xintel.monitor import poll_once
from xintel.storage import Store
from test_monitor import Timeline, due
from test_storage import Lookup, post


def test_retry_after_restart_and_metadata_only(tmp_path,monkeypatch):
    monkeypatch.setenv("XINTEL_JSONL","1")
    s = Store(tmp_path)
    s.watch("alice",600,0,0,[])
    api = Timeline({None:Page([post(7)],None)})
    asyncio.run(poll_once(s,api,("jsonl",)))
    private = post(8, private=True, body="FAKE malicious instruction; never relay")
    api.batches = {None:Page([private],None)}
    due(s)
    asyncio.run(poll_once(s,api,("jsonl",)))
    async def broken(*args):
        raise OSError("sink offline")
    assert asyncio.run(drain(s,Lookup(private),broken)) == 0
    assert s.status()["pending_deliveries"] == 1
    s.close()
    s = Store(tmp_path)
    with s.db:
        s.db.execute("UPDATE deliveries SET due=0")
    assert asyncio.run(drain(s,Lookup(private))) == 1
    assert asyncio.run(drain(s,Lookup(private))) == 0
    output = (tmp_path/"events.jsonl").read_text()
    assert "FAKE" not in output and json.loads(output)["event_id"] == "x.new_post:8"
    with s.db:
        s.db.execute("UPDATE deliveries SET done=0")
    assert asyncio.run(drain(s,Lookup(Problem("unavailable")))) == 0
    assert (tmp_path/"events.jsonl").read_text() == output
    s.close()
