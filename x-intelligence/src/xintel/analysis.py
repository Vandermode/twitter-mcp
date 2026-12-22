"""Durable per-post analysis. The polling loop captures quotes independently of model latency."""
import asyncio
import json
import time

import httpx
from filelock import FileLock, Timeout

from .archive import analysis_photos
from .model import Problem, identifier, limit, username
from .monitor import check_rate, note_failure
from .option_market import capture, pack, select_books, stamp, unpack
from .signal_codex import classify
from .storage import pending_check
from .strategy_market import strategy_books


async def capture_pending(store, mode="live", post_id=None):
    ids = store.db.execute("""SELECT post_id FROM analyses WHERE mode=? AND snapshot IS NULL
        AND completed IS NULL AND (? IS NULL OR post_id=?)""",(mode,post_id,post_id)).fetchall()
    if not ids:
        return
    snapshot = pack(await capture())
    with store.db:
        store.db.executemany("""UPDATE analyses SET snapshot=? WHERE mode=? AND post_id=?
            AND snapshot IS NULL AND completed IS NULL""", [(snapshot,mode,row[0]) for row in ids])


def erase(store, post_id):
    with store.db:
        store.db.execute("DELETE FROM analyses WHERE post_id=?", (post_id,))


async def run_job(store, provider, row):
    key = row["post_id"], row["mode"]
    try:
        with FileLock(str(store.directory / "analysis-worker.lock"), timeout=0):
            row = store.db.execute("SELECT * FROM analyses WHERE post_id=? AND mode=?", key).fetchone()
            if row is None or row["completed"] or row["snapshot"] is None:
                return
            try:
                check_rate(store)
                if store.setting("paused") == "1":
                    raise Problem("authentication_paused")
                ancestors = {}
                post, photos, thread_id = await provider.analysis_source(row["post_id"], ancestors=ancestors)
                if post.username != row["handle"] or post.post_id != row["post_id"] or post.is_repost:
                    raise Problem("source_mismatch")
                context = {}
                if post.reply_to_id:
                    seen = {post.post_id}
                    for role, related_id in (("parent",post.reply_to_id), ("thread_root",thread_id)):
                        if not related_id or related_id in seen:
                            continue
                        seen.add(related_id)
                        try:
                            p = ancestors.get(related_id) or await provider.get_post(related_id)
                            if p.username == post.username or p.is_protected is False:
                                context[role] = {"author":p.username,"text":p.text}
                        except Problem as exc:
                            if exc.code != "unavailable":
                                raise
                photos = analysis_photos(store, post.post_id, photos)
                result = await classify(store.directory, post, context or None, photos)
                snapshot = await select_books(unpack(row["snapshot"]), result)
                books = await strategy_books(result.get("strategies", []), row["mode"])
                if books:
                    if snapshot is None:
                        snapshot = {"quotes": []}
                    snapshot["strategy_books"] = books
                with store.db:
                    store.db.execute("""UPDATE analyses SET posted=?,result=?,snapshot=?,completed=?,error=NULL
                        WHERE post_id=? AND mode=?""",(post.created_at,json.dumps(result,ensure_ascii=False),
                            pack(snapshot) if snapshot is not None else None,stamp(),*key))
            except (OSError,TimeoutError,Problem,httpx.HTTPError,ValueError) as exc:
                code = exc.code if isinstance(exc,Problem) else "analysis_io_error"
                if isinstance(exc,Problem):
                    note_failure(store,exc)
                if code in ("unavailable","source_mismatch"):
                    with store.db:
                        store.db.execute("DELETE FROM analyses WHERE post_id=? AND mode=?",key)
                    raise Problem(code) from None
                with store.db:
                    delay = max(getattr(exc,"retry_after",0), min(3600,30*2**min(row["attempts"],7)))
                    store.db.execute("""UPDATE analyses SET attempts=attempts+1,error=?,due=?
                        WHERE post_id=? AND mode=?""",(code,time.time()+delay,*key))
                raise Problem(code) from None
    except Timeout:
        raise Problem("analysis_worker_busy") from None


async def worker(store, provider):
    while True:
        row = store.db.execute("""SELECT * FROM analyses WHERE mode='live' AND completed IS NULL
            AND snapshot IS NOT NULL AND due<=? ORDER BY detected,rowid LIMIT 1""",(time.time(),)).fetchone()
        if row and not pending_check(store.db):
            try:
                await run_job(store,provider,row)
            except Problem:
                pass  # State and retry time are recorded on the job.
        await asyncio.sleep(1)


def recent(store, count):
    return [dict(row) for row in store.db.execute("""SELECT post_id,mode,handle,detected,completed,error,attempts
        FROM analyses ORDER BY detected DESC,rowid DESC LIMIT ?""",(limit(count),))]


async def show(store, provider, post_id, mode, all_books=False):
    row = store.db.execute("SELECT * FROM analyses WHERE post_id=? AND mode=?",
                           (identifier(post_id),mode)).fetchone()
    if not row:
        raise Problem("analysis_not_found")
    data = {k:row[k] for k in ("post_id","handle","mode","posted","detected","completed","attempts","error")}
    if not row["result"]:
        return data
    check_rate(store)
    try:
        post = await provider.get_post(post_id)
    except Problem as exc:
        note_failure(store,exc)
        if exc.code == "unavailable":
            erase(store,post_id)
        raise
    if post.username != row["handle"] or post.post_id != post_id:
        erase(store,post_id)
        raise Problem("source_mismatch")
    data["analysis"] = json.loads(row["result"])
    if row["snapshot"]:
        market = unpack(row["snapshot"])
        market["quote_count"] = len(market["quotes"])
        if "strategy_books" in market:
            market["strategy_quote_count"] = sum(item["status"] == "quoted" for item in market["strategy_books"])
        if not all_books:
            market["quotes"] = market["quotes"][:12]
        data["market"] = market
    return data


async def replay(store, provider, handle, post_id, refresh=False):
    handle, post_id = username(handle), identifier(post_id)
    with store.db:
        if refresh:
            store.db.execute("DELETE FROM analyses WHERE handle=? AND post_id=? AND mode='replay'",
                             (handle,post_id))
        store.db.execute("""INSERT OR IGNORE INTO analyses(post_id,mode,handle,detected)
            VALUES (?,'replay',?,?)""",(post_id,handle,stamp()))
    row = store.db.execute("SELECT * FROM analyses WHERE post_id=? AND mode='replay'",(post_id,)).fetchone()
    if row["handle"] != handle:
        raise Problem("source_mismatch")
    if not row["completed"]:
        await capture_pending(store,"replay",post_id)
        await run_job(store,provider,row)
    return await show(store,provider,post_id,"replay")
