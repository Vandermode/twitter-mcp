from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import re
from typing import Protocol


class Problem(Exception):
    """Only fixed, non-sensitive codes cross the provider boundary."""
    def __init__(self, code: str, retry_after: int = 0):
        super().__init__(code)
        self.code = code
        self.retry_after = retry_after


def username(value):
    if not isinstance(value, str) or not re.fullmatch(r"@?[A-Za-z0-9_]{1,15}", value):
        raise Problem("invalid_username")
    return value.lstrip("@").lower()


def identifier(value):
    if type(value) not in (int, str) or not re.fullmatch(r"[1-9][0-9]{0,19}", str(value)):
        raise Problem("invalid_id")
    return str(value)


def limit(value):
    if type(value) is not int or not 1 <= value <= 20:
        raise Problem("limit_must_be_1_to_20")
    return value


def query(value):
    if not isinstance(value, str) or not (1 <= len(value.strip()) <= 512):
        raise Problem("invalid_query")
    return value.strip()


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True)
class Post:
    post_id: str
    author_id: str
    username: str
    text: str
    created_at: str | None
    url: str
    reply_to_id: str | None
    is_repost: bool
    is_quote: bool
    is_protected: bool | None
    fetched_at: str
    thread_id: str | None = None
    photo_urls: tuple[str, ...] = ()

    def output(self, agent=False):
        data = asdict(self)
        data.pop("photo_urls")
        data.pop("thread_id")
        if agent and self.is_protected is not False:
            data["text"] = None
        return data


@dataclass(frozen=True)
class Page:
    posts: list[Post]
    cursor: str | None


class XProvider(Protocol):
    async def health_check(self) -> dict: ...
    async def get_user(self, handle: str) -> dict: ...
    async def get_post(self, post_id: str) -> Post: ...
    async def search(self, phrase: str, count: int) -> Page: ...
    async def get_user_timeline(self, handle: str, count: int, cursor=None, replies=False) -> Page: ...
