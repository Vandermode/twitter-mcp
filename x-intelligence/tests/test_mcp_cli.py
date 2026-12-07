import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


TOOLS = {"x_search","x_get_user","x_get_user_timeline","x_get_post","x_search_local",
         "x_list_watched_users","x_get_recent_events","x_get_status"}


def test_cli_persistence_no_credentials(tmp_path):
    env = dict(os.environ, XINTEL_STATE_HOME=str(tmp_path), TWITTER_COOKIES=str(tmp_path/"absent"))
    def cli(*args):
        p = subprocess.run([sys.executable,"-m","xintel.cli","--json",*args],capture_output=True,
                           text=True,timeout=20,env=env)
        return p.returncode,json.loads(p.stdout)
    assert cli("watch","add","Alice")[1]["interval_seconds"] == 600
    assert cli("poll","--once")[1][0]["error"] == "auth_not_configured"
    assert cli("status")[1]["auth_paused"] is True
    assert cli("timeline","alice") == (2,{"error":"auth_not_configured"})
    assert cli("watch","list")[1][0]["handle"] == "alice"


def test_real_stdio_process(tmp_path):
    async def roundtrip():
        params = StdioServerParameters(command=sys.executable,args=["-m","xintel.cli","mcp"],
            env={"XINTEL_STATE_HOME":str(tmp_path),"TWITTER_COOKIES":str(tmp_path/"absent")})
        async with stdio_client(params) as streams:
            async with ClientSession(*streams) as session:
                await session.initialize()
                tools = (await session.list_tools()).tools
                assert {t.name for t in tools} == TOOLS
                assert all(t.annotations.read_only_hint for t in tools)
                status = await session.call_tool("x_get_status",{})
                assert not status.is_error and "pending_deliveries" in status.content[0].text
                assert (await session.call_tool("x_search",{"query":"optics","limit":21})).is_error
                failure = await session.call_tool("x_search",{"query":"from:NASA","limit":1})
                assert failure.is_error and "auth_not_configured" in failure.content[0].text
                assert (await session.call_tool("post_tweet",{"text":"FAKE"})).is_error
    asyncio.run(roundtrip())
