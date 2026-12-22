import asyncio
from contextlib import asynccontextmanager
from datetime import timezone
from email.utils import parsedate_to_datetime
import json
import os
from pathlib import Path
import time
from urllib.parse import urlsplit

import httpx
from bs4 import BeautifulSoup
from twitter_mcp._vendor.twikit import Client
from twitter_mcp._vendor.twikit import errors
from twitter_mcp._vendor.twikit.client.gql import Endpoint

from .model import Page, Post, Problem, identifier, limit, now, query, username


def cookie_path():
    return Path(os.getenv("TWITTER_COOKIES", "~/.config/twitter-mcp/cookies.json")).expanduser()


def check_windows_permissions(path):
    import pywintypes
    import win32api
    import win32con
    import win32security as sec
    try:
        token = sec.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
        owner = sec.GetTokenInformation(token, sec.TokenUser)[0]
        sd = sec.GetNamedSecurityInfo(str(path), sec.SE_FILE_OBJECT,
                                      sec.OWNER_SECURITY_INFORMATION | sec.DACL_SECURITY_INFORMATION)
        acl = sd.GetSecurityDescriptorDacl()
        trusted = {sec.ConvertSidToStringSid(owner), "S-1-5-18", "S-1-5-32-544"}
        if sd.GetSecurityDescriptorOwner() != owner or acl is None:
            raise Problem("insecure_credentials_permissions")
        for index in range(acl.GetAceCount()):
            ace = acl.GetAce(index)
            if ace[0][0] == sec.ACCESS_DENIED_ACE_TYPE or ace[0][1] & 8:  # inherit-only
                continue
            if ace[0][0] != sec.ACCESS_ALLOWED_ACE_TYPE or sec.ConvertSidToStringSid(ace[-1]) not in trusted:
                raise Problem("insecure_credentials_permissions")
    except pywintypes.error:
        raise Problem("insecure_credentials_permissions") from None


def credentials():
    path = cookie_path()
    try:
        info = path.stat()
        if os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise Problem("insecure_credentials_permissions")
        if not path.is_file() or info.st_size > 16384:
            raise Problem("invalid_credentials_file")
        if os.name == "nt":
            check_windows_permissions(path)
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict) or any(not isinstance(data.get(k), str) or not data[k].strip()
                                             for k in ("auth_token", "ct0")):
            raise Problem("invalid_credentials_file")
        return {k: data[k] for k in ("auth_token", "ct0")}
    except FileNotFoundError:
        raise Problem("auth_not_configured") from None
    except (OSError, UnicodeError, ValueError):
        raise Problem("invalid_credentials_file") from None


async def guard_origin(request):
    url = request.url
    if url.scheme != "https" or url.port not in (443, None) or url.userinfo:
        raise Problem("upstream_origin_denied")
    target = str(url.copy_with(query=None))
    reads = {"https://x.com/", "https://x.com", "https://api.x.com/1.1/account/settings.json",
             Endpoint.USER_BY_SCREEN_NAME, Endpoint.USER_TWEETS, Endpoint.USER_TWEETS_AND_REPLIES,
             Endpoint.TWEET_DETAIL, Endpoint.TWEET_RESULT_BY_REST_ID}
    if (request.method == "GET" and target in reads) or (
            request.method == "POST" and target == Endpoint.SEARCH_TIMELINE):
        return
    if url.host == "abs.twimg.com" and request.method == "GET":
        for key in ("cookie", "authorization", "x-csrf-token", "proxy-authorization"):
            request.headers.pop(key, None)
        return
    raise Problem("upstream_origin_denied")


def verification_route(url):
    try:
        target = urlsplit(url)
        return (target.scheme in ("", "https") and target.hostname in (None, "x.com", "api.x.com")
                and target.path.rstrip("/") == "/account/access")
    except ValueError:
        return False


async def verification_page(response):
    if response.request.url.host not in {"x.com", "api.x.com"}:
        return False
    if response.is_redirect:
        return verification_route(response.headers.get("location", ""))
    if "text/html" not in response.headers.get("content-type", "").lower():
        return False
    # Look only at access prompts, never search post text, scripts, or API payloads for keywords.
    content = await response.aread()
    page = BeautifulSoup(content, "html.parser")
    if any(verification_route(form["action"]) for form in page.select("form[action]")):
        return True
    for tag in page.select('meta[http-equiv="refresh" i][content]'):
        _, separator, url = tag["content"].partition("=")
        if separator and verification_route(url.strip(" '\"")):
            return True
    prompts = ("verify you are human", "verify you are a human", "confirm you are human",
               "verify you're human", "verify your account", "authenticate your account",
               "complete a liveness check", "confirm you’re human", "confirm you're human",
               "are you a human?", "x / account access", "确认你是真人", "请验证你的账号", "请完成人机验证")
    for tag in page.select("title, h1, h2"):
        if tag.find_parent(["article", "aside", "nav"]):
            continue
        label = " ".join(tag.stripped_strings).casefold().strip()
        if tag.name == "title":
            label = label.removesuffix(" / x")
        if label.rstrip(".!。！") in prompts:
            return True
    return False


async def guard_response(response):
    # Stop at the first rate limit. The upstream client may otherwise make a follow-up request.
    if response.status_code == 429:
        header = response.headers.get("retry-after", "")
        try:
            retry = int(header)
        except ValueError:
            try:
                retry = int(parsedate_to_datetime(header).timestamp()) - int(time.time())
            except (OverflowError, OSError, TypeError, ValueError):
                retry = 0
        try:
            reset = int(response.headers.get("x-rate-limit-reset", "0")) - int(time.time())
        except ValueError:
            reset = 0
        delay = max(60, retry, reset) if max(retry, reset) > 0 else 600
        await response.aclose()
        raise Problem("rate_limited", delay)
    if await verification_page(response):
        await response.aclose()
        raise Problem("verification_required")


def post_model(tweet):
    raw = tweet._data
    author = raw.get("core", {}).get("user_results", {}).get("result", {})
    legacy = author.get("legacy", {})
    handle = username(author.get("core", {}).get("screen_name") or tweet.user.screen_name)
    aid, pid = identifier(tweet.user.id), identifier(tweet.id)
    flags = [legacy.get("protected"), author.get("privacy", {}).get("protected")]
    # Public requires explicit evidence. The vendored User.protected defaults to False on omission.
    protection = True if True in flags else (False if any(v is False for v in flags) else None)
    status = raw.get("legacy", {})
    repost = bool(status.get("retweeted_status_result") or status.get("retweeted_status_id_str"))
    quote = bool(tweet.is_quote_status or raw.get("quoted_status_result"))
    if repost or quote:
        # A wrapper can embed material originating from a differently protected author.
        protection = True if protection is True else None
    try:
        date = parsedate_to_datetime(tweet.created_at).astimezone(timezone.utc).isoformat(timespec="seconds")
    except (ValueError, TypeError, AttributeError, OverflowError):
        date = None
    body = tweet.full_text
    if not isinstance(body, str):
        raise Problem("invalid_upstream_response")
    photos = []
    for group in ("extended_entities", "entities"):
        for item in (status.get(group) or {}).get("media", []):
            if item.get("type") == "photo" and item.get("source_status_id_str") in (None, pid):
                url = item.get("media_url_https")
                if isinstance(url, str) and url.startswith("https://pbs.twimg.com/media/") and url not in photos:
                    photos.append(url)
    return Post(pid, aid, handle, body, date, f"https://x.com/{handle}/status/{pid}",
                identifier(tweet.in_reply_to) if tweet.in_reply_to else None,
                repost, quote, protection, now(), status.get("conversation_id_str"), tuple(photos[:4]))


def page(result, *, reply_author=None):
    cursor = result.next_cursor
    if cursor is not None and (not isinstance(cursor, str) or len(cursor) > 4096):
        raise Problem("invalid_upstream_response")
    posts = {}
    for item in result:
        items = [item]
        if reply_author:
            items.extend(item.replies or ())
        for candidate in items:
            post = post_model(candidate)
            if reply_author is None or post.username == reply_author:
                posts[post.post_id] = post
    return Page(list(posts.values()), cursor or None)


@asynccontextmanager
async def translate_errors():
    try:
        async with asyncio.timeout(25):
            yield
    except Problem:
        raise
    except errors.AccountLocked:
        raise Problem("verification_required") from None
    except (errors.Unauthorized, errors.AccountSuspended):
        raise Problem("authentication_failed") from None
    except (errors.Forbidden, errors.UserUnavailable, errors.UserNotFound, errors.NotFound,
            errors.TweetNotAvailable):
        raise Problem("unavailable") from None
    except errors.TooManyRequests as e:
        raise Problem("rate_limited", max(60, int((e.rate_limit_reset or 0) - time.time()))) from None
    except (TimeoutError, httpx.TimeoutException, errors.RequestTimeout):
        raise Problem("timeout") from None
    except (errors.ServerError, httpx.TransportError):
        raise Problem("upstream_unavailable") from None
    except Exception:
        raise Problem("invalid_upstream_response") from None


def session():
    """One-shot client for callers outside a managed provider lifetime."""
    return TwikitProvider().request()


class TwikitProvider:
    def __init__(self, *, before_request=None):
        self._before_request = before_request
        self._client = None
        self._credentials = None
        self._lock = asyncio.Lock()
        self._managed = False

    async def __aenter__(self):
        self._managed = True
        return self

    async def __aexit__(self, *exc_info):
        self._managed = False
        await self._close()

    async def _close(self):
        client, self._client = self._client, None
        self._credentials = None
        if client is not None:
            await client.http.aclose()

    @asynccontextmanager
    async def request(self):
        # Twikit mutates its cookie jar during a request. Serialize only the X I/O,
        # leaving market capture, image downloads and model inference independent.
        async with self._lock:
            # A concurrent task may have entered a cooldown while this one waited.
            if self._before_request is not None:
                self._before_request()
            try:
                async with translate_errors():
                    data = credentials()
                    if data != self._credentials:
                        await self._close()
                        self._client = Client("en", trust_env=False, timeout=10, follow_redirects=False,
                            limits=httpx.Limits(keepalive_expiry=75, max_connections=8, max_keepalive_connections=4),
                            event_hooks={"request":[guard_origin], "response":[guard_response]})
                        for key, value in data.items():
                            self._client.http.cookies.set(key, value, domain="x.com", path="/")
                        self._credentials = data
                    yield self._client
            except Problem as exc:
                if exc.code != "unavailable":
                    await self._close()
                raise
            except asyncio.CancelledError:
                await self._close()
                raise
            finally:
                if not self._managed:
                    await self._close()

    async def author_latest(self, handle, count=20, cursor=None):
        name = username(handle)
        async with self.request() as c:
            result = await c.search_tweet(f"from:{name}", "Latest", limit(count), cursor)
            return page(result, reply_author=name)

    async def analysis_source(self, post_id, *, ancestors=None):
        pid = identifier(post_id)
        async with self.request() as c:
            tweet = await c.get_tweet_by_id(pid)
            post = post_model(tweet)
            if post.post_id != pid:
                raise Problem("invalid_upstream_response")
            if ancestors is not None and post.reply_to_id:
                for item in getattr(tweet, "reply_to", None) or ():
                    if str(getattr(item, "id", "")) not in {post.reply_to_id, post.thread_id}:
                        continue
                    try:
                        related = post_model(item)
                    except (Problem, AttributeError, KeyError, TypeError, ValueError):
                        continue  # An incomplete ancestor will be fetched by ID if needed.
                    ancestors[related.post_id] = related
            photos = [m.media_url for m in tweet.media if m.type == "photo"
                      and m.source_status_id in (None, pid)]
            return post, photos, post.thread_id

    async def health_check(self):
        async with self.request() as c:
            return {"authenticated": True, "user_id": identifier(await c.user_id())}

    async def get_user(self, handle):
        name = username(handle)
        async with self.request() as c:
            user = await c.get_user_by_screen_name(name)
            return {"author_id": identifier(user.id), "username": name, "name": user.name,
                    "is_protected": True if user.protected else None}

    async def get_user_timeline(self, handle, count=20, cursor=None, replies=False):
        name, count = username(handle), limit(count)
        async with self.request() as c:
            user = await c.get_user_by_screen_name(name)
            result = await c.get_user_tweets(user.id, "Replies" if replies else "Tweets", count, cursor)
            return page(result, reply_author=name if replies else None)

    async def search(self, phrase, count=20):
        phrase, count = query(phrase), limit(count)
        async with self.request() as c:
            return page(await c.search_tweet(phrase, "Latest", count))

    async def get_post(self, post_id):
        pid = identifier(post_id)
        async with self.request() as c:
            post = post_model(await c.get_tweet_by_id(pid))
            if post.post_id != pid:
                raise Problem("invalid_upstream_response")
            return post
