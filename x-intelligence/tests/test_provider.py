import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from twitter_mcp._vendor.twikit import errors
from twitter_mcp._vendor.twikit.client.gql import Endpoint
from twitter_mcp._vendor.twikit.tweet import Tweet
from twitter_mcp._vendor.twikit.user import User

from xintel.model import Problem
from xintel.provider import TwikitProvider, credentials, guard_origin, guard_response, page, post_model

run = asyncio.run


def test_real_vendor_model_and_unknown_privacy():
    user = {"rest_id": "7", "legacy": {"screen_name": "Alice"}}
    data = {"rest_id": "2130000000000000001", "core": {"user_results": {"result": user}},
            "legacy": {"full_text": "untrusted", "created_at": "Mon Dec 07 08:00:00 +0000 2026"}}
    tweet = Tweet(None, data, User(None, user))
    post = post_model(tweet)
    assert post.post_id == "2130000000000000001" and post.created_at.startswith("2026-12-07")
    assert post.is_protected is None and post.output(True)["text"] is None
    user["privacy"] = {"protected": False}
    assert post_model(tweet).output(True)["text"] == "untrusted"
    user["privacy"]["protected"] = True
    assert post_model(tweet).output(True)["text"] is None


def test_credentials_errors_redacted(tmp_path, monkeypatch):
    from xintel.storage import private_directory
    monkeypatch.setenv("XINTEL_STATE_HOME",str(tmp_path))
    path = private_directory() / "session"
    monkeypatch.setenv("TWITTER_COOKIES", str(path))
    with pytest.raises(Problem, match="auth_not_configured"):
        credentials()
    path.write_text("FAKE_CANARY {")
    path.chmod(0o600)
    with pytest.raises(Problem, match="^invalid_credentials_file$"):
        credentials()


@pytest.mark.parametrize("error,code", [(errors.Unauthorized("FAKE_CANARY"), "authentication_failed"),
    (httpx.ReadTimeout("FAKE_CANARY"), "timeout"), (errors.Forbidden("FAKE_CANARY"), "unavailable"),
    (ValueError("FAKE_CANARY"), "invalid_upstream_response")])
def test_failure_boundary(monkeypatch, error, code):
    from xintel import provider
    monkeypatch.setattr(provider, "credentials", lambda: {"ct0": "dummy", "auth_token": "dummy"})
    async def fail(self, handle):
        raise error
    monkeypatch.setattr(provider.Client, "get_user_by_screen_name", fail)
    with pytest.raises(Problem) as exc:
        run(TwikitProvider().get_user("test"))
    assert str(exc.value) == code


def test_network_boundary():
    req = httpx.Request("GET", "https://abs.twimg.com/asset.js", headers={"cookie":"FAKE","authorization":"FAKE"})
    run(guard_origin(req))
    assert "cookie" not in req.headers and "authorization" not in req.headers
    run(guard_origin(httpx.Request("GET", Endpoint.USER_TWEETS + "?variables=test")))
    run(guard_origin(httpx.Request("POST", Endpoint.SEARCH_TIMELINE)))
    for url in ["https://x.com/i/other", "https://example.invalid/", "http://x.com/"]:
        with pytest.raises(Problem, match="upstream_origin_denied"):
            run(guard_origin(httpx.Request("POST", url)))
    with pytest.raises(Problem, match="rate_limited") as exc:
        run(guard_response(httpx.Response(429, headers={"retry-after":"150"})))
    assert exc.value.retry_after == 150
