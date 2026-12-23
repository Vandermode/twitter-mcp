import argparse
import asyncio
import json
import os
import sqlite3
import sys
import time
from contextlib import closing

from .events import drain, sinks
from .model import Problem, username
from .monitor import check_rate, poll_once
from .provider import TwikitProvider, credentials
from .service import read
from .storage import Store, verification_status


def parser():
    p = argparse.ArgumentParser(prog="xintel", description="Read-only X intelligence service")
    p.add_argument("--json",action="store_true", help="machine-readable output")
    subs = p.add_subparsers(dest="action",required=True)
    doc = subs.add_parser("doctor")
    doc.add_argument("--live",action="store_true",help="verify the session with X")
    subs.add_parser("user").add_argument("name")
    tl = subs.add_parser("timeline")
    tl.add_argument("name")
    tl.add_argument("--limit", type=int, default=20)
    subs.add_parser("post").add_argument("pid")
    search = subs.add_parser("search")
    search.add_argument("phrase",nargs="?",default="")
    search.add_argument("--local",action="store_true")
    search.add_argument("--username", dest="name",default="")
    search.add_argument("--since")
    search.add_argument("--until")
    search.add_argument("--limit",type=int,default=20)
    watch = subs.add_parser("watch").add_subparsers(dest="verb",required=True)
    add = watch.add_parser("add")
    add.add_argument("name")
    add.add_argument("--interval",type=int,default=600)
    add.add_argument("--include-replies",action="store_true")
    add.add_argument("--include-reposts",action="store_true")
    add.add_argument("--codex",action="store_true",help="analyze this author's new events with Codex")
    add.add_argument("--keyword",action="append",default=[])
    watch.add_parser("remove").add_argument("name")
    watch.add_parser("list")
    subs.add_parser("poll").add_argument("--once",action="store_true",required=True)
    subs.add_parser("resume")
    subs.add_parser("daemon")
    archive = subs.add_parser("archive").add_subparsers(dest="verb",required=True)
    enable = archive.add_parser("enable",help="keep this watched author's first-seen posts and replies locally")
    enable.add_argument("name")
    enable.add_argument("--interval",type=int,default=30)
    for command in (add, enable):
        command.add_argument("--jitter", type=int, default=0, metavar="SECONDS",
                             help="vary each successful poll interval by up to +/- SECONDS (default 0)")
    archive.add_parser("disable").add_argument("name")
    listing = archive.add_parser("list")
    listing.add_argument("name")
    listing.add_argument("--query")
    listing.add_argument("--before",help="only return post IDs earlier than this one")
    listing.add_argument("--limit",type=int,default=20)
    archive.add_parser("show").add_argument("pid")
    analysis = subs.add_parser("analysis").add_subparsers(dest="verb", required=True)
    replay = analysis.add_parser("replay")
    replay.add_argument("name")
    replay.add_argument("pid")
    replay.add_argument("--refresh",action="store_true",help="replace the stored replay with a fresh observation")
    show = analysis.add_parser("show")
    show.add_argument("pid")
    show.add_argument("--mode", choices=["live","replay"], default="live")
    show.add_argument("--all-books",action="store_true")
    analysis.add_parser("list").add_argument("--limit",type=int,default=20)
    ev = subs.add_parser("events").add_subparsers(dest="verb",required=True)
    ev.add_parser("list").add_argument("--limit",type=int,default=20)
    ev.add_parser("drain")
    cache = subs.add_parser("cache").add_subparsers(dest="verb",required=True)
    cache.add_parser("purge").add_argument("--username",dest="name")
    subs.add_parser("status")
    verification = subs.add_parser("verification",help="read X verification alerts locally, without contacting X")
    verification.add_argument("--after",type=int,metavar="ID",
                              help="list up to 100 newer checks, including those already resolved")
    subs.add_parser("mcp")
    return p


async def dispatch(a, s, api):
    action = a.action
    if action == "doctor":
        try:
            credentials()
            credential_status = "configured"
        except Problem as exc:
            credential_status = exc.code
        report = {"credentials":credential_status,"provider":"twikit-mcp 0.1.46",
                  "fts5":True,"live_tested":False}
        if a.live:
            report.update(await read(s,api,"health"))
            report["live_tested"] = True
        return report
    if action == "resume":
        await read(s,api,"health")
        with s.db:
            s.set("paused",0)
            s.db.execute("UPDATE watch_targets SET next_poll=0,failures=0")
        return {"resumed":True}
    if action == "watch":
        if a.verb == "add":
            return s.watch(a.name,a.interval,a.include_replies,a.include_reposts,a.keyword,a.codex,a.jitter)
        if a.verb == "remove":
            with s.db:
                removed = s.db.execute("DELETE FROM watch_targets WHERE handle=?",(username(a.name),)).rowcount
                s.db.execute("DELETE FROM analyses WHERE mode='live' AND completed IS NULL AND handle=?",
                             (username(a.name),))
            return {"removed":bool(removed)}
        enabled = {row[0] for row in s.db.execute("SELECT handle FROM analysis_targets")}
        archived = {row[0] for row in s.db.execute("SELECT handle FROM archive_targets")}
        return [{**dict(row),"codex":row["handle"] in enabled,"archive":row["handle"] in archived}
                for row in s.targets()]
    if action == "analysis":
        from . import analysis
        if a.verb == "replay":
            return await analysis.replay(s,api,a.name,a.pid,a.refresh)
        if a.verb == "show":
            return await analysis.show(s,api,a.pid,a.mode,a.all_books)
        return analysis.recent(s,a.limit)
    if action == "archive":
        from . import archive
        if a.verb == "enable":
            return archive.enable(s,a.name,a.interval,a.jitter)
        if a.verb == "disable":
            with s.db:
                name = username(a.name)
                removed = s.db.execute("DELETE FROM archive_targets WHERE handle=?", (name,)).rowcount
                if removed:
                    s.db.execute("DELETE FROM scan_progress WHERE handle=?", (name,))
                    s.set_jitter(name, 0)
                    s.db.execute("UPDATE watch_targets SET interval=max(interval,60),next_poll=0 WHERE handle=?", (name,))
            return {"archive_disabled":bool(removed)}
        if a.verb == "show":
            return archive.show(s,a.pid)
        return archive.listing(s,a.name,a.query,a.before,a.limit)
    if action == "cache":
        return s.purge(a.name)
    if action == "poll":
        from .analysis import capture_pending
        from .archive import save_photos
        result = await poll_once(s,api,sinks())
        await asyncio.gather(capture_pending(s),save_photos(s))
        return result
    if action == "events" and a.verb == "drain":
        return {"delivered":await drain(s,api)}
    if action == "daemon":
        from .analysis import capture_pending, worker
        from .archive import photo_worker
        async with api, asyncio.TaskGroup() as tasks:
            tasks.create_task(worker(s,api))
            tasks.create_task(photo_worker(s))
            tasks.create_task(poll_loop(s,api))
            tasks.create_task(delivery_loop(s,api,capture_pending))
    if action == "search" and not a.local and (a.since or a.until or a.name):
        raise Problem("filters_require_local_search")
    return await read(s,api,"local" if action == "search" and a.local else action,
                      name=getattr(a,"name",""),phrase=getattr(a,"phrase",""),pid=getattr(a,"pid",""),
                      count=getattr(a,"limit",20),since=getattr(a,"since",None),until=getattr(a,"until",None))


async def poll_loop(s, api):
    while True:
        try:
            result = await poll_once(s,api,sinks())
            if sys.stdout is not None:
                for item in result:
                    print(json.dumps(item),flush=True)
        except Problem as exc:
            if exc.code not in ("authentication_paused","verification_pending","rate_limited","poll_in_progress"):
                raise
        due = min((r["next_poll"] for r in s.targets()),default=0)
        await asyncio.sleep(max(1,min(10,due-time.time())) if due>time.time() else 10)


async def delivery_loop(s, api, capture_pending):
    while True:
        await capture_pending(s)
        try:
            await drain(s,api)
        except Problem as exc:
            if exc.code not in ("rate_limited","verification_pending"):
                raise
        await asyncio.sleep(2)


def display(data):
    if isinstance(data,list):
        return "\n\n".join(display(item) for item in data) or "(empty)"
    if isinstance(data,dict):
        return "\n".join(f"{key}: {value}" for key,value in data.items())
    return str(data)


def main():
    args = parser().parse_args()
    if os.name == "posix":
        os.umask(0o077)
    if args.action == "mcp":
        from .mcp_server import server
        server.run(transport="stdio")
        return 0
    try:
        if args.action == "verification":
            data = verification_status(args.after)
        else:
            with closing(Store()) as store:
                api = TwikitProvider(before_request=lambda: check_rate(store, recovery_poll=True))
                data = asyncio.run(dispatch(args, store, api))
        print(json.dumps(data,ensure_ascii=sys.stdout.encoding is None or not sys.stdout.encoding.lower().startswith("utf"))
              if args.json else display(data))
        if args.action == "poll" and any("error" in item for item in data):
            return 2
        return 0
    except (Problem,OSError,sqlite3.Error) as exc:
        code = exc.code if isinstance(exc,Problem) else "local_io_error"
        print(json.dumps({"error":code}) if args.json else code,
              file=sys.stdout if args.json else sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
