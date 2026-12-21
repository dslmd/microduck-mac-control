"""The panel's server: who may talk to it, one action at a time, and STOP above everything."""
import asyncio
import json

import pytest

from duck_bridge.backends.fake import FakeBackend
from duck_bridge.config import Config, ConfigError
from duck_bridge.controller import Controller
from duck_bridge.panel.server import Panel

from conftest import run

PORT = 18765


async def http(method: str, path: str, body: dict | None = None, **headers: str) -> tuple[int, bytes]:
    reader, writer = await asyncio.open_connection("127.0.0.1", PORT)
    data = b"" if body is None else json.dumps(body).encode()
    head = {"Host": f"127.0.0.1:{PORT}", **({"Content-Type": "application/json"} if body is not None else {})}
    head.update({k.replace("_", "-"): v for k, v in headers.items()})
    lines = [f"{method} {path} HTTP/1.1"] + [f"{k}: {v}" for k, v in head.items() if v is not None] + [f"Content-Length: {len(data)}", "", ""]
    writer.write("\r\n".join(lines).encode() + data)
    await writer.drain()
    raw = await reader.read()
    writer.close()
    head_raw, _, payload = raw.partition(b"\r\n\r\n")
    return int(head_raw.split()[1]), payload


async def rig():
    cfg = Config()
    cfg.panel.port = PORT
    cfg.kick.enabled = False
    robot = FakeBackend()
    duck = Controller(robot, cfg)
    await duck.start()
    panel = Panel(duck, cfg)
    await panel.start()
    return robot, duck, panel


async def until(panel: Panel, test, seconds: float = 3.0) -> dict:
    for _ in range(int(seconds / 0.02)):
        state = panel.state()
        if test(state):
            return state
        await asyncio.sleep(0.02)
    raise AssertionError(f"never happened: {panel.state()['panel']}")


def served(body):
    async def go():
        robot, duck, panel = await rig()
        try:
            await body(robot, duck, panel)
        finally:
            await panel.close()
            await duck.close()
    run(go())


def test_page_state_and_frame_are_served():
    async def body(robot, duck, panel):
        status, page = await http("GET", "/")
        assert status == 200 and b"STOP" in page and b"alert(" not in page and b"confirm(" not in page and b":hover" not in page
        status, raw = await http("GET", "/api/state")
        state = json.loads(raw)
        assert status == 200 and state["status"] == "IDLE" and state["panel"]["busy"] is None
        status, jpeg = await http("GET", "/frame.jpg")
        assert status == 200 and jpeg[:2] == b"\xff\xd8"
        assert (await http("GET", "/etc/passwd"))[0] == 404
    served(body)


def test_another_site_cannot_drive_the_robot():
    async def body(robot, duck, panel):
        cmd = {"text": "fwd"}
        # a page on another site, posting a form or a fetch
        assert (await http("POST", "/api/cmd", cmd, Origin="https://evil.example"))[0] == 403
        assert (await http("POST", "/api/cmd", cmd, Origin=f"http://127.0.0.1:{PORT + 1}"))[0] == 403
        assert (await http("POST", "/api/cmd", cmd, Sec_Fetch_Site="cross-site"))[0] == 403
        assert (await http("POST", "/api/cmd", cmd, Content_Type="text/plain"))[0] == 403
        assert (await http("POST", "/api/cmd", cmd, Content_Type="application/x-www-form-urlencoded"))[0] == 403
        # a name that merely resolves here (DNS rebinding)
        assert (await http("POST", "/api/cmd", cmd, Host=f"evil.example:{PORT}"))[0] == 403
        assert (await http("GET", "/api/state", Host="evil.example"))[0] == 403
        assert (await http("GET", "/", Host=None))[0] == 403
        await asyncio.sleep(0.1)
        assert not robot.twists and panel.state()["panel"]["last"] is None
        # the page itself
        assert (await http("POST", "/api/cmd", cmd, Origin=f"http://127.0.0.1:{PORT}", Sec_Fetch_Site="same-origin"))[0] == 200
        assert (await http("GET", "/api/state", Host=f"localhost:{PORT}"))[0] == 200
    served(body)


def test_garbage_does_not_take_the_server_down():
    async def body(robot, duck, panel):
        for junk in (b"\r\n\r\n", b"GET\r\n\r\n", b"POST /api/cmd HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nContent-Type: application/json\r\nContent-Length: 999999\r\n\r\n" % PORT, b"x" * 70000):
            reader, writer = await asyncio.open_connection("127.0.0.1", PORT)
            writer.write(junk)
            await writer.drain()
            await reader.read()
            writer.close()
        assert (await http("POST", "/api/cmd", {"text": 5}))[0] == 400
        assert (await http("POST", "/api/cmd", {"nothing": 1}))[0] == 400
        assert (await http("GET", "/api/state"))[0] == 200
        assert not robot.twists
    served(body)


def test_a_button_runs_one_action_and_reports_it():
    async def body(robot, duck, panel):
        status, raw = await http("POST", "/api/cmd", {"text": "fwd 0.3 0.3"})
        answer = json.loads(raw)
        assert status == 200 and answer["accepted"]
        state = panel.state()
        assert state["panel"]["busy"] == "fwd 0.3 0.3" and state["status"] == "MOVING"
        state = await until(panel, lambda s: s["panel"]["busy"] is None)
        assert state["panel"]["last"] == {"n": answer["n"], "text": "fwd 0.3 0.3", "ok": True, "message": "completed"}
        assert state["status"] == "IDLE"
    served(body)


def test_one_action_at_a_time():
    async def body(robot, duck, panel):
        await http("POST", "/api/cmd", {"text": "fwd 0.3 1"})
        _, raw = await http("POST", "/api/cmd", {"text": "left"})
        answer = json.loads(raw)
        assert not answer["accepted"] and "busy" in answer["message"]
        assert all(wz == 0 for _, _, wz in robot.twists)
    served(body)


def test_stop_always_gets_through_and_stays_on_show():
    async def body(robot, duck, panel):
        await http("POST", "/api/cmd", {"text": "fwd 0.3 2"})
        await asyncio.sleep(0.1)
        status, raw = await http("POST", "/api/stop", {})
        assert status == 200 and json.loads(raw)["accepted"]
        state = await until(panel, lambda s: s["panel"]["busy"] is None, 1.0)
        assert state["moving"] is None and state["panel"]["last"]["text"] == "STOP" and state["panel"]["last"]["ok"]
        # typed into the box, a stop is still a stop
        await http("POST", "/api/cmd", {"text": "fwd 0.3 2"})
        await http("POST", "/api/cmd", {"text": "stop"})
        assert panel.state()["moving"] is None
    served(body)


def test_mistyped_commands_are_reported_not_run():
    async def body(robot, duck, panel):
        await http("POST", "/api/cmd", {"text": "fly 3"})
        state = await until(panel, lambda s: s["panel"]["last"] is not None)
        assert not state["panel"]["last"]["ok"] and "not understood" in state["panel"]["last"]["message"]
        await http("POST", "/api/cmd", {"text": "fwd 9 9"})
        state = await until(panel, lambda s: s["moving"] is not None)
        assert state["moving"]["twist"][0] <= 0.4 and state["moving"]["remaining_s"] <= 2.0
    served(body)


def test_skills_get_keys_that_do_not_collide_or_move():
    async def body(robot, duck, panel):
        state = await until(panel, lambda s: s["panel"]["skills"])
        skills = state["panel"]["skills"]
        assert [s["name"] for s in skills] == ["yes"]  # sit and pick have their own buttons
        fixed = set("wasdijkluopgtev")
        assert not fixed & {s["key"] for s in skills}
    served(body)


def test_the_panel_stays_on_this_machine():
    for host in ("0.0.0.0", "192.168.1.5", "example.com", ""):
        with pytest.raises(ConfigError):
            Config.from_dict({"panel": {"host": host}})
    assert Config.from_dict({"panel": {"host": "localhost"}}).panel.host == "localhost"
