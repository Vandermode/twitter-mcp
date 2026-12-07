import asyncio

from .events import visible_events
from .model import Problem, identifier, limit, query, username
from .monitor import check_rate, note_failure, options
from .storage import local_search


async def read(store, provider, action, *, name="", phrase="", pid="", count=20, since=None, until=None, agent=False):
    count = limit(count)
    if action == "status":
        return store.status()
    if action == "watches":
        return store.targets()
    check_rate(store)
    try:
        async with asyncio.timeout(45):
            if action == "health":
                return await provider.health_check()
            if action == "user":
                return await provider.get_user(username(name))
            if action == "post":
                return (await provider.get_post(identifier(pid))).output(agent)
            if action in ("timeline","search"):
                if action == "timeline":
                    batch = await provider.get_user_timeline(username(name),count)
                else:
                    batch = await provider.search(query(phrase),count)
                return [p.output(agent) for p in batch.posts[:count]]
            if action == "local":
                _, days, private_bodies = options()
                store.prune(days)
                return await local_search(store, provider, phrase, name, since, until, count, agent, private_bodies)
            if action == "events":
                return await visible_events(store,provider,count)
            raise Problem("unknown_action")
    except TimeoutError:
        raise Problem("timeout") from None
    except Problem as exc:
        note_failure(store, exc)
        raise
