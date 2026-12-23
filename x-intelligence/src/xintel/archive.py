"""Owner-local, first-observation archive. Reads are independent of X and cache retention."""
import asyncio
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time

from filelock import FileLock, Timeout
import httpx

from .model import Problem, identifier, limit, query, username


def enable(store, handle, interval, jitter=0):
    handle = username(handle)
    if not 0 <= jitter <= min(interval - 30, 604800 - interval):
        raise Problem("invalid_watch_settings")
    with store.db:
        if not store.db.execute("SELECT 1 FROM watch_targets WHERE handle=?", (handle,)).fetchone():
            raise Problem("watch_target_required")
        added = store.db.execute("""INSERT OR IGNORE INTO archive_targets(handle,watermark)
            SELECT handle,coalesce((SELECT id FROM seen WHERE handle=? ORDER BY length(id) DESC,id DESC LIMIT 1),
                     baseline) FROM watch_targets WHERE handle=?""",(handle,handle)).rowcount
        store.db.execute("UPDATE watch_targets SET interval=? WHERE handle=?", (interval,handle))
        store.set_jitter(handle, jitter)
        if added:
            # A saved profile-timeline cursor cannot be used with author search.
            store.db.execute("DELETE FROM scan_progress WHERE handle=?", (handle,))
            store.db.execute("UPDATE watch_targets SET next_poll=0,failures=0,problem=NULL WHERE handle=?", (handle,))
    return {"archive_enabled":handle,"interval_seconds":interval,"jitter_seconds":jitter}


def observe(store, handle, posts):
    # Persist each received page before another network request or any analysis.
    with store.db:
        for p in posts:
            if p.username != handle or p.is_repost:
                continue
            store.db.execute("""INSERT OR IGNORE INTO archive_posts
                (id,handle,author_id,posted,observed,body,parent,thread,quoted) VALUES(?,?,?,?,?,?,?,?,?)""",
                (p.post_id,handle,p.author_id,p.created_at,p.fetched_at,p.text,p.reply_to_id,p.thread_id,p.is_quote))
            store.db.executemany("INSERT OR IGNORE INTO archive_photos(post_id,slot,url) VALUES(?,?,?)",
                [(p.post_id,i,url) for i,url in enumerate(p.photo_urls,1)])


def listing(store, handle, word=None, before=None, count=20):
    cond, args = ["handle=?"], [username(handle)]
    if word:
        cond.append("instr(lower(body),lower(?))>0")
        args.append(query(word))
    if before:
        before = identifier(before)
        cond.append("(length(id)<length(?) OR (length(id)=length(?) AND id<?))")
        args.extend([before]*3)
    return [dict(row) for row in store.db.execute(
        "SELECT id,posted,observed,parent,quoted FROM archive_posts WHERE "+" AND ".join(cond)+
        " ORDER BY length(id) DESC,id DESC LIMIT ?", (*args,limit(count)))]


def show(store, pid):
    pid = identifier(pid)
    row = store.db.execute("SELECT * FROM archive_posts WHERE id=?", (pid,)).fetchone()
    if row is None:
        raise Problem("not_archived")
    photos = store.db.execute("SELECT slot,path,attempts FROM archive_photos WHERE post_id=? ORDER BY slot",(pid,))
    return {**dict(row), "url":f"https://x.com/{row['handle']}/status/{pid}",
            "photos":[{"slot":p["slot"], "local_path":str(store.directory/p["path"]) if p["path"] else None,
                       "attempts":p["attempts"]} for p in photos]}


def analysis_photos(store, post_id, urls):
    """Reuse a saved image only when the current, authorized detail still names that exact URL."""
    if not urls:
        return urls
    rows = store.db.execute("SELECT url,path FROM archive_photos WHERE post_id=? AND path IS NOT NULL",
                            (post_id,))
    available = {}
    directory = store.directory / "archive-photos"
    for row in rows:
        path = store.directory / row["path"]
        if (path.parent == directory and not directory.is_symlink() and not path.is_symlink()
                and path.suffix in {".jpg", ".png", ".webp"} and path.is_file()):
            available[row["url"]] = path
    return [available.get(url, url) for url in urls]


async def save_photos(store):
    from .signal_codex import load_photos
    try:
        with FileLock(str(store.directory/"archive-photos.lock"),timeout=0):
            rows = store.db.execute("""SELECT post_id,slot,url,attempts FROM archive_photos
                WHERE path IS NULL AND due<=? ORDER BY due, rowid LIMIT 4""",(time.time(),)).fetchall()
            for row in rows:
                key = row["post_id"],row["slot"]
                dest = store.directory/"archive-photos"
                dest.mkdir(mode=0o700,exist_ok=True)
                try:
                    with TemporaryDirectory(dir=dest) as tmp:
                        files = await load_photos([row["url"]],Path(tmp))
                        if not files:
                            raise Problem("archive_photo_unavailable")
                        path = dest / f"{key[0]}-{key[1]}{files[0].suffix}"
                        os.replace(files[0],path)
                    with store.db:
                        store.db.execute("UPDATE archive_photos SET path=? WHERE post_id=? AND slot=?",
                                         (str(path.relative_to(store.directory)),*key))
                except (OSError,TimeoutError,httpx.HTTPError,Problem):
                    delay = min(86400,60*2**min(row["attempts"],11))
                    with store.db:
                        store.db.execute("""UPDATE archive_photos SET attempts=attempts+1,due=?
                            WHERE post_id=? AND slot=?""", (time.time()+delay,*key))
    except Timeout:
        return


async def photo_worker(store):
    while True:
        await save_photos(store)
        await asyncio.sleep(2)
