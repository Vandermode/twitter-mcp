import asyncio
import json
import os
from pathlib import Path
import time
from urllib.parse import urlsplit

from filelock import FileLock, Timeout
import httpx

from .model import Problem
from .monitor import check_rate, note_failure
from .storage import event_data


def sinks():
    names = []
    if os.getenv("XINTEL_JSONL") == "1":
        names.append("jsonl")
    if os.getenv("XINTEL_HOOK"):
        names.append("hook")
    if os.getenv("XINTEL_WEBHOOK"):
        names.append("webhook")
    return names


async def deliver(store, sink, event):
    data = (json.dumps(event, ensure_ascii=True, separators=(",", ":")) + "\n").encode()
    if sink == "jsonl":
        with (store.directory / "events.jsonl").open("ab") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
    elif sink == "hook":
        exe = Path(os.environ["XINTEL_HOOK"])
        if not exe.is_absolute() or (os.name == "nt" and exe.suffix.lower() in {".bat", ".cmd"}):
            raise Problem("invalid_hook")
        env = {k: os.environ[k] for k in ("PATH","SystemRoot","TEMP","TMP","LANG") if k in os.environ}
        proc = await asyncio.create_subprocess_exec(str(exe), stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL, env=env)
        try:
            await asyncio.wait_for(proc.communicate(data), 15)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise Problem("delivery_timeout") from None
        if proc.returncode:
            raise Problem("delivery_failed")
    elif sink == "webhook":
        url = os.environ["XINTEL_WEBHOOK"]
        parts = urlsplit(url)
        token = os.getenv("XINTEL_WEBHOOK_TOKEN")
        if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or not token:
            raise Problem("invalid_webhook")
        async with httpx.AsyncClient(timeout=10, follow_redirects=False, trust_env=False) as client:
            async with client.stream("POST",url,content=data,headers={
                "Content-Type":"application/json", "Authorization":"Bearer " + token,
                "Idempotency-Key":event["event_id"]}) as response:
                if not 200 <= response.status_code < 300:
                    raise Problem("delivery_failed")
    else:
        raise Problem("unknown_sink")


async def still_visible(provider, event):
    try:
        post = await provider.get_post(event["post_id"])
    except Problem as exc:
        if exc.code == "unavailable":
            return False
        raise
    return post.post_id == event["post_id"] and post.username == event["username"]


async def visible_events(store, provider, count):
    return [e for e in store.events(count) if await still_visible(provider, e)]


async def drain(store, provider, send=deliver):
    available = sinks()
    if not available or store.setting("paused") == "1":
        return 0
    check_rate(store)
    delivered = 0
    try:
        with FileLock(str(store.directory / "delivery.lock"), timeout=0):
            marks = ",".join("?" for _ in available)
            rows = store.db.execute(f"""SELECT e.*,d.sink,d.attempts FROM deliveries d
                JOIN events e ON e.id=d.event WHERE d.done=0 AND d.due<=? AND d.sink IN ({marks})
                ORDER BY d.due,e.rowid LIMIT 20""", (time.time(),*available)).fetchall()
            for row in rows:
                event = event_data(row)
                key = row["id"], row["sink"]
                try:
                    visible = await still_visible(provider, event)
                    if visible:
                        await send(store, row["sink"], event)
                        delivered += 1
                except (OSError, ValueError, KeyError, httpx.HTTPError, Problem, TimeoutError) as exc:
                    if isinstance(exc, Problem):
                        note_failure(store, exc)
                    with store.db:
                        delay = min(3600, 30 * 2**min(row["attempts"],7))
                        store.db.execute("UPDATE deliveries SET attempts=attempts+1,due=? WHERE event=? AND sink=?",
                                         (time.time()+delay,*key))
                    if (isinstance(exc, Problem) and exc.code == "verification_required"
                            or store.setting("paused") == "1" or float(store.setting("rate_until","0")) > time.time()):
                        break
                    continue
                with store.db:
                    store.db.execute("UPDATE deliveries SET done=1 WHERE event=? AND sink=?",key)
            return delivered
    except Timeout:
        return 0
