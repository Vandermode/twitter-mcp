"""Opt-in, metadata-only acceptance check. Run directly, outside pytest collection."""
import argparse
import asyncio
import json
import os
import sys

from xintel.model import Problem, identifier, username
from xintel.provider import TwikitProvider


async def main(a):
    provider = TwikitProvider()
    results = {}
    async def step(name, fn):
        try:
            return await fn()
        except Problem as exc:
            results[name] = exc.code
            if exc.code not in {"unavailable"}:
                raise
            return None
    try:
        me = await step("identity", provider.health_check)
        results["identity"] = bool(me and me["user_id"] == identifier(a.viewer_id))
        if not results["identity"]:
            return results
        for label, handle in [("public", a.public), ("protected", a.approved), ("denied", a.denied)]:
            handle = username(handle)
            user = await step(label+"_profile", lambda: provider.get_user(handle))
            protected = bool(user and user["is_protected"] is True)
            first = await step(label+"_timeline",lambda: provider.get_user_timeline(handle,20))
            posts = [p for p in first.posts if p.username == handle] if first else []
            protected = protected or any(p.is_protected is True for p in posts)
            ids = {p.post_id for p in posts}
            if label == "denied":
                # Caller verifies this control account in the web UI. An empty page alone proves little.
                verified_account = (user and user.get("author_id") and user.get("username") == handle
                                    and user.get("is_protected") is True)
                results["denied_timeline"] = (not ids if verified_account else "inconclusive_unknown_control")
                break
            results[label+"_timeline"] = bool(ids) and (label == "public" or protected)
            if label == "public":
                if first and first.cursor:
                    second = await step("pagination",lambda: provider.get_user_timeline(handle,20,first.cursor))
                    results["pagination"] = bool(second and {p.post_id for p in second.posts if p.username==handle}-ids)
                else:
                    results["pagination"] = "inconclusive_no_cursor"
            found = await step(label+"_search",lambda: provider.search("from:"+handle,20))
            searched = {p.post_id for p in found.posts if p.username == handle} if found else set()
            results[label+"_search"] = bool(ids & searched)
    except Problem:
        pass
    return results


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--viewer-id",required=True)
    p.add_argument("--public",default="NASA")
    p.add_argument("--approved",required=True)
    p.add_argument("--denied",required=True)
    args = p.parse_args()
    if os.getenv("XINTEL_LIVE_TESTS") != "1":
        sys.exit("Set XINTEL_LIVE_TESTS=1 to run the live checks.")
    result = asyncio.run(main(args))
    print(json.dumps(result,sort_keys=True))
    required = ("identity","public_timeline","public_search","pagination","protected_timeline",
                "protected_search","denied_timeline")
    sys.exit(0 if all(result.get(k) is True for k in required) else 2)
