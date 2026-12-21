"""The MCP server, driven by the SDK's own client against a real server on a free port."""
import asyncio
import base64
import contextlib
import io
import json
import time

import httpx2
import pytest
from mcp import ClientSession, MCPError
from mcp.client.streamable_http import streamable_http_client
from PIL import Image

from duck_bridge.backends.fake import FakeBackend
from duck_bridge.config import Config
from duck_bridge.controller import Controller
from duck_bridge.mcp_server import LOCAL_ONLY, TOKEN_ENV, McpError, McpServer
from duck_bridge.tools import INSTRUCTIONS, TOOL_NAMES

from conftest import run

PUBLIC_TOKEN = "test-token-that-is-long-enough-0123456789"
INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}},
}


@pytest.fixture(autouse=True)
def no_env_token(monkeypatch):
    monkeypatch.delenv(TOKEN_ENV, raising=False)


def config(public: bool = False, kick: bool = False, host: str = "127.0.0.1") -> Config:
    cfg = Config()
    cfg.mcp.port = 0  # the OS picks a free port; McpServer.url reports it
    cfg.mcp.public = public
    cfg.mcp.host = host
    cfg.kick.enabled = kick
    return cfg


def served(body, public: bool = False, kick: bool = False, host: str = "127.0.0.1"):
    async def go():
        cfg = config(public, kick, host)
        robot = FakeBackend()
        duck = Controller(robot, cfg)
        await duck.start()
        server = McpServer(lambda: duck, cfg)
        await server.start()
        try:
            await body(server, robot, duck)
        finally:
            await server.close()
            await duck.close()

    run(go())


@pytest.fixture
def public_env(monkeypatch):
    monkeypatch.setenv(TOKEN_ENV, PUBLIC_TOKEN)


class session:
    """`async with session(server) as s:` an initialized ClientSession over streamable HTTP."""

    def __init__(self, server: McpServer, token: str | None = None):
        self.url = server.url
        self.token = server.token if token is None else token

    async def __aenter__(self) -> ClientSession:
        self.stack = stack = contextlib.AsyncExitStack()
        # trust_env=False: never route 127.0.0.1 through a proxy from the environment.
        http = await stack.enter_async_context(httpx2.AsyncClient(headers={"Authorization": f"Bearer {self.token}"}, trust_env=False, timeout=10))
        read, write = await stack.enter_async_context(streamable_http_client(self.url, http_client=http))
        s = await stack.enter_async_context(ClientSession(read, write))
        self.init = await s.initialize()
        return s

    async def __aexit__(self, *exc):
        await self.stack.aclose()


async def post(server: McpServer, body=INIT, token: str | None = "", **headers: str) -> httpx2.Response:
    """One raw POST, for the cases the SDK client would not send."""
    head = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if token is not None:
        head["Authorization"] = f"Bearer {token or server.token}"
    head.update({k.replace("_", "-"): v for k, v in headers.items()})
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    async with httpx2.AsyncClient(trust_env=False, timeout=10) as client:
        return await client.post(server.url, content=data, headers=head)


def payload(result) -> dict:
    return json.loads(result.content[-1].text)


def test_initialize_lists_exactly_the_eight_tools():
    async def body(server, robot, duck):
        assert server.url.startswith("http://127.0.0.1:") and server.url.endswith("/mcp")
        async with session(server) as s:
            tools = (await s.list_tools()).tools
        assert sorted(t.name for t in tools) == sorted(TOOL_NAMES) and len(tools) == 8
        move = next(t for t in tools if t.name == "move")
        assert move.input_schema["required"] == ["vx", "wz", "duration_s"]
    served(body)


def test_instructions_come_from_tools():
    async def body(server, robot, duck):
        s = session(server)
        async with s:
            assert s.init.instructions == INSTRUCTIONS
    served(body)


def test_move_waits_for_the_end_and_returns_the_new_state():
    async def body(server, robot, duck):
        async with session(server) as s:
            t0 = time.monotonic()
            result = await s.call_tool("move", {"vx": 0.3, "wz": 0.0, "duration_s": 0.5})
            took = time.monotonic() - t0
        data = payload(result)
        assert result.is_error is False and data["ok"] is True and data["message"] == "completed"
        assert took >= 0.45
        assert data["state"]["status"] == "IDLE" and data["state"]["last_command"]["action"].startswith("move")
        assert any(vx == 0.3 for _, vx, _ in robot.twists)
        status = server.status()
        assert status["calls"] == 1 and status["last_call"]["tool"] == "move" and status["last_call"]["ok"] is True
    served(body)


def test_get_frame_is_an_image_pil_can_open_plus_metadata():
    async def body(server, robot, duck):
        async with session(server) as s:
            result = await s.call_tool("get_frame", {})
        image, meta = result.content
        assert image.type == "image" and image.mime_type == "image/jpeg"
        picture = Image.open(io.BytesIO(base64.b64decode(image.data)))
        assert picture.size == (360, 640)
        assert json.loads(meta.text)["width"] == 360
    served(body)


def test_refused_action_is_an_answer_but_malformed_call_is_an_error():
    async def body(server, robot, duck):
        robot.set(policy="sit")
        async with session(server) as s:
            refused = await s.call_tool("move", {"vx": 0.3, "wz": 0, "duration_s": 0.5})
            unknown = await s.call_tool("fly", {})
            bad_type = await s.call_tool("move", {"vx": "fast", "wz": 0, "duration_s": 0.5})
            extra = await s.call_tool("stop", {"now": True})
        assert refused.is_error is False and payload(refused)["ok"] is False and "sitting" in payload(refused)["message"]
        assert unknown.is_error is True and "no tool named 'fly'" in payload(unknown)["message"]
        assert bad_type.is_error is True and "vx must be a number" in payload(bad_type)["message"]
        assert extra.is_error is True and "unknown argument: now" in payload(extra)["message"]
        assert robot.twists == []
    served(body)


def test_wrong_or_missing_token_is_401():
    async def body(server, robot, duck):
        missing = await post(server, token=None)
        wrong = await post(server, token="not-the-token")
        basic = await post(server, token=None, Authorization=f"Basic {server.token}")
        for response in (missing, wrong, basic):
            assert response.status_code == 401
            assert response.headers["www-authenticate"].startswith("Bearer")
            assert server.token not in response.text
        assert (await post(server)).status_code == 200
    served(body)


def test_sdk_client_with_wrong_token_does_not_get_in():
    async def body(server, robot, duck):
        async def attempt():
            async with session(server, token="wrong"):
                pass

        # In its own task: a client that fails to enter leaves anyio cancel scopes behind.
        with pytest.raises(MCPError):
            await asyncio.create_task(attempt())
        assert server.status()["calls"] == 0
    served(body)


def test_local_mode_refuses_tunnels_foreign_hosts_and_other_sites():
    async def body(server, robot, duck):
        port = server.url.split(":")[2].split("/")[0]
        for header in ({"X-Forwarded-For": "203.0.113.9"}, {"CF-Ray": "abc"}, {"Tailscale-User-Login": "x@y"}, {"Forwarded": "for=1.2.3.4"}):
            response = await post(server, **header)
            assert response.status_code == 403 and LOCAL_ONLY in response.json()["error"], header
        foreign = await post(server, Host="duck.example.com")
        assert foreign.status_code == 403
        rebound = await post(server, Host=f"evil.example:{port}")
        assert rebound.status_code == 403
        assert (await post(server, Host=f"localhost:{port}")).status_code == 200
        assert (await post(server, Origin="https://evil.example")).status_code == 403
        assert (await post(server, Origin=f"http://127.0.0.1:{port}")).status_code == 200
    served(body)


def test_body_over_64_kib_is_refused():
    async def body(server, robot, duck):
        big = json.dumps({**INIT, "padding": "x" * 70_000}).encode()
        assert (await post(server, body=big)).status_code == 413
    served(body)


def test_public_mode_refuses_to_start_without_an_env_token(monkeypatch):
    async def go(token):
        if token is None:
            monkeypatch.delenv(TOKEN_ENV, raising=False)
        else:
            monkeypatch.setenv(TOKEN_ENV, token)
        cfg = config(public=True)
        server = McpServer(lambda: None, cfg)
        with pytest.raises(McpError) as caught:
            await server.start()
        assert server.status()["running"] is False and server.status()["problem"]
        return str(caught.value)

    assert TOKEN_ENV in run(go(None))
    message = run(go("short-token"))
    assert "too short" in message and "short-token" not in message


def test_public_mode_holds_moves_to_the_public_caps(public_env):
    async def body(server, robot, duck):
        assert server.token_source == "env" and server.status()["public"] is True
        async with session(server) as s:
            result = await s.call_tool("move", {"vx": 0.4, "wz": 0.0, "duration_s": 0.3})
        data = payload(result)
        cap = Config().public_limits().vx_forward_max
        assert data["ok"] is True and f"vx 0.4 -> {cap:g} m/s" in data["clamped"]
        assert max(vx for _, vx, _ in robot.twists) == pytest.approx(cap)
        # Through a tunnel: the tunnel's own Host and headers are fine here, the token is not optional.
        assert (await post(server, Host="duck.example.com", X_Forwarded_For="203.0.113.9")).status_code == 200
        assert (await post(server, token=None, Host="duck.example.com")).status_code == 401
    served(body, public=True)


def test_public_mode_never_sends_the_local_start_kick(public_env):
    # The shipped config has the kick on, at the local 0.4 m/s. A move from the internet that needs a
    # kick gets one inside the public caps, and the whole plan stays inside the public time limit.
    async def body(server, robot, duck):
        pub = Config().public_limits()
        async with session(server) as s:
            for args in (
                {"vx": 0.0, "wz": 0.6, "duration_s": 1.0},   # turn on the spot
                {"vx": -0.15, "wz": 0.0, "duration_s": 1.0},  # backwards
                {"vx": 0.1, "wz": 0.0, "duration_s": 1.0},   # slow forward
                {"vx": 0.4, "wz": 0.3, "duration_s": 1.5},   # too fast and too long
            ):
                t0 = time.monotonic()
                result = await s.call_tool("move", args)
                took = time.monotonic() - t0
                data = payload(result)
                assert result.is_error is False and data["ok"] is True, (args, data)
                assert took < pub.max_duration_s + 0.4, (args, took)
                await asyncio.sleep(0.6)  # let the gait "stop", so the next move needs its own kick
        assert any(vx > 0 for _, vx, _ in robot.twists)
        assert max(vx for _, vx, _ in robot.twists) <= pub.vx_forward_max + 1e-9
        assert min(vx for _, vx, _ in robot.twists) >= -pub.vx_back_max - 1e-9
        assert max(abs(wz) for _, _, wz in robot.twists) <= pub.wz_max + 1e-9
    served(body, public=True, kick=True)


def test_local_mode_accepts_its_own_url_on_any_loopback_host():
    # start() takes any loopback mcp.host and reports it in url; that url must then work.
    async def body(server, robot, duck):
        assert server.url.startswith("http://127.0.0.2:")
        assert (await post(server)).status_code == 200
        async with session(server) as s:
            assert len((await s.list_tools()).tools) == 8
        assert (await post(server, Host="evil.example.com")).status_code == 403
    served(body, host="127.0.0.2")


def test_stop_does_not_queue_behind_a_running_move():
    async def body(server, robot, duck):
        async with session(server) as s:
            move = asyncio.create_task(s.call_tool("move", {"vx": 0.3, "wz": 0.0, "duration_s": 2.0}))
            for _ in range(200):
                if duck.get_state()["status"] == "MOVING":
                    break
                await asyncio.sleep(0.01)
            # The move call is still waiting on its answer when stop goes out.
            assert duck.get_state()["status"] == "MOVING" and not move.done()
            t0 = time.monotonic()
            stop = await s.call_tool("stop", {})
            assert time.monotonic() - t0 < 0.5 and payload(stop)["ok"] is True
            moved = payload(await asyncio.wait_for(move, 1.0))
            # ... and it ends with the stop, long before its 2 s were up.
            assert time.monotonic() - t0 < 1.0
        assert moved["ok"] is False and moved["message"] == "stopped"
    served(body)


def test_close_is_quick_with_a_client_still_connected():
    async def go():
        cfg = config()
        duck = Controller(FakeBackend(), cfg)
        await duck.start()
        server = McpServer(lambda: duck, cfg)
        await server.start()
        s = session(server)
        client = await s.__aenter__()
        await client.list_tools()
        pending = asyncio.create_task(client.call_tool("move", {"vx": 0.3, "wz": 0.0, "duration_s": 2.0}))
        await asyncio.sleep(0.2)
        t0 = time.monotonic()
        await server.close()
        took = time.monotonic() - t0
        assert took < 2.0 and server.status()["running"] is False
        # The waiting move got an answer rather than a cut connection.
        answer = payload(await asyncio.wait_for(pending, 1.0))
        assert answer["ok"] is False and "shutting down" in answer["message"]
        try:
            await s.__aexit__(None, None, None)
        except BaseException:  # noqa: BLE001 - the server went away under it, as intended
            pass
        await duck.close()
        # The port is free again: a new server can take it.
        cfg.mcp.port = int(server.url.split(":")[2].split("/")[0])
        again = McpServer(lambda: duck, cfg)
        await again.start()
        await again.close()

    run(go())


def test_the_token_never_appears_in_status():
    async def body(server, robot, duck):
        await post(server, token="wrong")
        async with session(server) as s:
            await s.call_tool("get_state", {})
            await s.call_tool("fly", {})
        status = server.status()
        assert server.token_source == "temporary" and len(server.token) >= 32
        assert server.token not in json.dumps(status)
        assert set(status) == {"running", "url", "public", "token_source", "calls", "last_call", "problem"}
        assert status["calls"] == 2 and status["last_call"]["tool"] == "fly" and status["last_call"]["ok"] is False
    served(body)


def test_controller_is_looked_up_on_every_call():
    async def go():
        cfg = config()
        current = {"duck": None}
        server = McpServer(lambda: current["duck"], cfg)
        await server.start()
        try:
            async with session(server) as s:
                offline = await s.call_tool("get_state", {})
                assert offline.is_error is False and "no robot connection" in payload(offline)["message"]
                duck = Controller(FakeBackend(), cfg)
                await duck.start()
                current["duck"] = duck  # a reconnect swaps the controller
                online = await s.call_tool("get_state", {})
                assert payload(online)["status"] == "IDLE"
                await duck.close()
        finally:
            await server.close()

    run(go())
