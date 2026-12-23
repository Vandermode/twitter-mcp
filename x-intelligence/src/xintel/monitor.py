import asyncio
import json
import os
import random
import time

from filelock import FileLock, Timeout

from .archive import observe
from .model import Problem, now
from .storage import pending_check


VERIFICATION_RETRY_SECONDS = 300


def options():
    try:
        pages = int(os.getenv("XINTEL_MAX_PAGES", "5"))
        days = int(os.getenv("XINTEL_RETENTION_DAYS", "30"))
    except ValueError:
        raise Problem("invalid_settings") from None
    if not 1 <= pages <= 20 or not 1 <= days <= 365:
        raise Problem("invalid_settings")
    return pages, days, os.getenv("XINTEL_CACHE_PROTECTED") == "1"


def check_rate(store, *, recovery_poll=False):
    wait = float(store.setting("rate_until", "0")) - time.time()
    if wait > 0:
        raise Problem("rate_limited", max(1, int(wait + 1)))
    check = pending_check(store.db)
    if check:
        wait = check["retry_at"] - time.time()
        if not recovery_poll or wait > 0:
            raise Problem("verification_pending", max(1, int(wait + 1)))
    return check


def note_failure(store, error):
    if error.code == "verification_required":
        store.require_verification(time.time() + VERIFICATION_RETRY_SECONDS)
        return
    if error.code == "rate_limited":
        with store.db:
            until = max(float(store.setting("rate_until", "0")), time.time() + max(60, error.retry_after))
            store.set("rate_until", until)
    if error.code in {"authentication_failed", "auth_not_configured", "invalid_credentials_file",
                      "insecure_credentials_permissions"}:
        with store.db:
            store.set("paused", 1)


def eligible(post, target):
    if post.username != target["handle"] or (post.reply_to_id and not target["replies"]):
        return False
    if post.is_repost and not target["reposts"]:
        return False
    words = json.loads(target["keywords"])
    return not words or any(w.casefold() in post.text.casefold() for w in words)


async def collect(store, provider, target, max_pages, timestamp):
    posts, cursors = {}, set()
    progress = store.db.execute("SELECT * FROM scan_progress WHERE handle=?",
                                (target["handle"],)).fetchone()
    cursor = (progress["cursor"] or None) if progress else None
    # Past versions recorded only a gap flag. Restart that scan from the head.
    started = progress["started"] if progress else (
        target["last_ok"] if target["gap"] and target["last_ok"] is not None else timestamp)
    baseline_only = bool(progress["baseline_only"]) if progress else target["baseline"] is None
    if cursor:
        cursors.add(cursor)
    for _ in range(max_pages):
        try:
            batch = await provider.get_user_timeline(target["handle"], 20, cursor, bool(target["replies"]))
        except Problem as exc:
            if posts and cursor and exc.code == "unavailable" and not baseline_only:
                # Some X timeline cursors expire while the current head remains readable.
                # Preserve the head and cross-check the notification window using author search.
                prior = store.db.execute("""SELECT id FROM seen WHERE handle=? AND observed<?
                    ORDER BY length(id) DESC,id DESC LIMIT 1""",(target["handle"],started)).fetchone()
                lower = prior["id"] if prior else target["baseline"]
                supplement = await provider.search(f"from:{target['handle']} since_id:{lower}",20)
                for item in supplement.posts:
                    if item.username == target["handle"]:
                        posts[item.post_id] = item
                if len(supplement.posts) < 20:
                    return posts, None
                return posts, ("", started, baseline_only)
            if progress and cursor and exc.code in ("invalid_upstream_response","unavailable"):
                # Retry from the head with the original overlap cutoff if a continuation expired.
                with store.db:
                    store.db.execute("UPDATE scan_progress SET cursor='' WHERE handle=?", (target["handle"],))
            raise
        overlap = bool(batch.posts)
        for post in batch.posts:
            known = store.db.execute("SELECT 1 FROM seen WHERE handle=? AND id=? AND observed<?",
                                     (target["handle"], post.post_id, started)).fetchone()
            overlap = overlap and bool(known)
            posts[post.post_id] = post
        if target["baseline"] is None and len(posts) >= 2 and not cursor:
            # The first observation establishes a forward-only watch, not a historical backfill.
            return posts, None
        if not batch.cursor:
            return posts, None
        # Require an entire known page, including at least two IDs; one pinned item is insufficient.
        if overlap and len({p.post_id for p in batch.posts}) >= 2:
            return posts, None
        # During first-run backfill only, a full page older than the baseline is outside
        # the notification window. Incremental gap recovery never uses this shortcut.
        if progress and baseline_only and len(batch.posts) >= 2 and all(
                int(p.post_id) <= int(target["baseline"]) for p in batch.posts):
            return posts, None
        if batch.cursor in cursors:
            return posts, ("", started, baseline_only)
        cursor = batch.cursor
        cursors.add(cursor)
    return posts, (cursor, started, baseline_only)


async def collect_archive(store, provider, target, state, max_pages, timestamp):
    handle = target["handle"]
    progress = store.db.execute("SELECT cursor,started FROM scan_progress WHERE handle=?", (handle,)).fetchone()
    cursor = progress["cursor"] if progress else None
    started = progress["started"] if progress else timestamp
    watermark = int(state["watermark"]) if state["watermark"] else None
    posts = {}

    async def fetch(key):
        batch = await provider.author_latest(handle,20,key)
        own = [p for p in batch.posts if p.username==handle]
        observe(store,handle,own)
        posts.update((p.post_id,p) for p in own)
        return [int(p.post_id) for p in own], batch.cursor

    head, next_page = await fetch(None)
    head_id = max(head,default=watermark or 0)
    if cursor:
        # A live sample ahead of an unfinished sweep does not move its completion boundary.
        sweep_head = int(state["pending_head"])
    else:
        sweep_head = head_id
    used = set()
    for page_number in range(max_pages):
        if page_number==0 and not cursor:
            ids, next_cursor = head, next_page
        else:
            try:
                ids, next_cursor = await fetch(cursor)
            except Problem as exc:
                if exc.code not in ("unavailable","invalid_upstream_response"):
                    raise
                return posts, ("",started,False), watermark, sweep_head
        at_boundary = watermark is None or watermark in ids or (ids and max(ids)<=watermark)
        if at_boundary or not next_cursor:
            completed = max(watermark or 0,sweep_head)
            # Subsequent scans must traverse any burst between the sampled head and the old sweep.
            again = ("",timestamp,False) if head_id>completed else None
            return posts, again, completed, None
        if next_cursor==cursor or next_cursor in used:
            return posts, ("",started,False), watermark, sweep_head
        if cursor:
            used.add(cursor)
        cursor = next_cursor
    return posts, (cursor,started,False), watermark, sweep_head


async def poll_target(store, provider, target, sinks, max_pages, private_bodies, timestamp):
    state = store.db.execute("SELECT * FROM archive_targets WHERE handle=?", (target["handle"],)).fetchone()
    if state:
        posts, continuation, watermark, pending = await collect_archive(store,provider,target,state,max_pages,timestamp)
    else:
        posts, continuation = await collect(store, provider, target, max_pages, timestamp)
    gap = continuation is not None
    first = target["baseline"] is None
    # An empty baseline still has a time boundary so an old pinned post cannot trigger an alert.
    baseline = (max((int(p) for p in posts), default=max(0, (int(timestamp * 1000) - 1288834974657) << 22))
                if first else int(target["baseline"]))
    emitted = 0
    with store.db:
        if state:
            store.db.execute("UPDATE archive_targets SET watermark=?,pending_head=? WHERE handle=?",
                             (str(watermark) if watermark is not None else None,
                              str(pending) if pending is not None else None,target["handle"]))
        if continuation:
            store.db.execute("INSERT OR REPLACE INTO scan_progress VALUES(?,?,?,?)",
                             (target["handle"], *continuation))
        else:
            store.db.execute("DELETE FROM scan_progress WHERE handle=?", (target["handle"],))
        for post in sorted(posts.values(), key=lambda p: int(p.post_id)):
            added = store.db.execute("INSERT OR IGNORE INTO seen VALUES(?,?,?)",
                                     (target["handle"], post.post_id, timestamp)).rowcount
            if post.username != target["handle"]:
                continue
            store.save(post, private_bodies)
            if first or not added or int(post.post_id) <= baseline or not eligible(post, target):
                continue
            eid = "x.new_post:" + post.post_id
            inserted = store.db.execute("INSERT OR IGNORE INTO events VALUES(?,?,?,?)",
                                        (eid, post.post_id, post.username, now())).rowcount
            if inserted:
                store.db.execute("""INSERT OR IGNORE INTO analyses(post_id,mode,handle,detected,posted)
                    SELECT e.post_id,'live',e.username,e.detected_at,? FROM events e
                    JOIN analysis_targets a ON a.handle=e.username WHERE e.id=?""", (post.created_at,eid))
                store.db.executemany("INSERT INTO deliveries(event,sink) VALUES(?,?)",
                                     [(eid, sink) for sink in sinks])
                emitted += 1
        # Draw once per successful poll. Restarts and wakeups reuse the persisted deadline.
        delay = target["interval"]
        if target["jitter"]:
            delay += random.randint(-target["jitter"], target["jitter"])
        store.db.execute("""UPDATE watch_targets SET baseline=?,next_poll=?,last_ok=?,failures=0,
            problem=NULL,gap=? WHERE handle=?""",
            (str(baseline), timestamp + delay, timestamp, gap, target["handle"]))
    return {"username": target["handle"], "baseline": first, "new_events": emitted, "coverage_gap": gap}


async def poll_once(store, provider, sinks=(), *, max_pages=None):
    pages, days, private_bodies = options()
    lock = FileLock(str(store.directory / "poll.lock"), timeout=0)
    try:
        with lock:
            store.prune(days)
            if store.setting("paused") == "1":
                raise Problem("authentication_paused")
            check = check_rate(store, recovery_poll=True)
            summary = []
            for target in store.targets():
                stamp = time.time()
                if target["next_poll"] > stamp:
                    continue
                try:
                    result = await poll_target(store, provider, target, sinks, max_pages or pages, private_bodies, stamp)
                    if check:
                        store.resolve_verification(check["id"])
                        check = None
                except Problem as exc:
                    note_failure(store, exc)
                    failures = target["failures"] + 1
                    delay = max(exc.retry_after, min(86400, max(60, target["interval"]) * 2**min(failures-1, 8)))
                    if exc.code == "verification_required":
                        delay = VERIFICATION_RETRY_SECONDS
                    with store.db:
                        store.db.execute("UPDATE watch_targets SET next_poll=?,failures=?,problem=? WHERE handle=?",
                                         (stamp+delay, failures, exc.code, target["handle"]))
                    result = {"username":target["handle"], "error":exc.code, "retry_after":delay}
                summary.append(result)
                if pending_check(store.db) or store.setting("paused") == "1" or float(store.setting("rate_until", "0")) > stamp:
                    break
            return summary
    except Timeout:
        raise Problem("poll_in_progress") from None
