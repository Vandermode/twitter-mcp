import asyncio
from dataclasses import replace
import pytest
from xintel.model import Post, Problem
from xintel.storage import Store, local_search


def post(pid, *, private=False, body="a photon", handle="alice"):
    return Post(str(pid), "7", handle, body, "2026-12-07T00:00:00+00:00",
                f"https://x.com/{handle}/status/{pid}", None, False, False, private,
                "2026-12-07T00:01:00+00:00")


class Lookup:
    def __init__(self, value):
        self.value = value
    async def get_post(self, pid):
        if isinstance(self.value, Exception):
            raise self.value
        return self.value


def test_private_fts_and_access_revocation(tmp_path):
    s = Store(tmp_path)
    p = post(15, private=True)
    with s.db:
        s.save(p)
    assert not s.candidates("photon", None, None, None, 10)
    with s.db:
        s.save(p, True)
    assert asyncio.run(local_search(s, Lookup(p), "photon", private_bodies=True))[0]["text"] == p.text
    assert not asyncio.run(local_search(s, Lookup(p), "photon", agent=True, private_bodies=True))
    assert not asyncio.run(local_search(s, Lookup(Problem("unavailable")), "photon", private_bodies=True))
    assert not s.candidates("photon", None, None, None, 10)
    s.close()


def test_transition_to_private_and_edited_content(tmp_path):
    s = Store(tmp_path)
    p = post(33)
    with s.db:
        s.save(p)
    assert not s.candidates("photon","bob",None,None,5)
    assert not s.candidates("photon","alice","2026-12-08",None,5)
    assert not asyncio.run(local_search(s, Lookup(replace(p, text="edited")), "photon"))
    with s.db:
        s.save(p)
    assert not asyncio.run(local_search(s, Lookup(replace(p, is_protected=True)), "photon"))
    assert s.db.execute("SELECT body FROM posts").fetchone()[0] is None
    s.purge()
    assert not s.candidates("",None,None,None,10)
    s.close()
