"""The last review round: one STOP everywhere, a close that lets nothing start, a robot address that
is saved only once it works, and numbers on the page and in the tools that match what the bridge does."""
import argparse
import asyncio
import json

import pytest

from duck_bridge import app as app_module, cli
from duck_bridge.app import Bridge, check_target
from duck_bridge.backends.fake import FakeBackend
from duck_bridge.config import Config, ConfigError, Limits
from duck_bridge.mcp_server import TOKEN_ENV
from duck_bridge.muse.runner import flat_tools, nested_tools
from duck_bridge.tools import tool_specs

from conftest import run
from test_app import PORT, http, make
from test_mcp import served, session


class Brain:
    """Stands in for the Muse runner: running until stopped, slow to close if asked."""

    def __init__(self, close_s: float = 0.0):
        self.running, self.stops, self.close_s = True, 0, close_s

    def status(self) -> dict:
        return {"running": self.running, "log": []}

    async def stop(self) -> None:
        self.running, self.stops = False, self.stops + 1

    async def close(self) -> None:
        await asyncio.sleep(self.close_s)
        self.running = False


class Unreachable(FakeBackend):
    async def connect(self) -> None:
        raise OSError(101, "Network is unreachable")


def unreachable(monkeypatch, *targets: str) -> None:
    real = app_module.build_backend

    def build(cfg, target):
        return Unreachable() if check_target(target) in targets else real(cfg, target)

    monkeypatch.setattr(app_module, "build_backend", build)


# ── one STOP ──────────────────────────────────────────────────────────────────
def test_a_stop_typed_in_the_terminal_is_a_persons_stop(tmp_path):
    async def go():
        bridge = make(tmp_path)
        await bridge.start(panel=False)
        try:
            bridge.muse = brain = Brain()
            assert await cli.repl(bridge, ["stop"]) == 0
            await asyncio.sleep(0.05)
            assert bridge.hold_left() > 9 and brain.stops == 1
            held = await bridge.remote_controller().move(0.3, 0.0, 0.5)
            assert not held.ok and "STOP" in held.message
        finally:
            await bridge.close()

    run(go())


def test_starting_a_brain_does_not_lift_the_hold_on_mcp(tmp_path, monkeypatch):
    async def go():
        monkeypatch.delenv("MODEL_API_KEY", raising=False)
        bridge = make(tmp_path)
        await bridge.start(panel=False)
        try:
            await bridge.operator_stop("STOP")
            answer = await bridge.brain("muse", "start", "walk")
            assert not answer["ok"]
            assert bridge.hold_left() > 9
            assert not (await bridge.remote_controller().move(0.3, 0.0, 0.5)).ok
        finally:
            await bridge.close()

    run(go())


def test_a_zero_move_from_outside_is_a_stop_even_during_the_hold(tmp_path):
    async def go():
        bridge = make(tmp_path)
        await bridge.start(panel=False)
        try:
            await bridge.operator_stop("STOP")
            answer = await bridge.remote_controller().move(0, 0.0, 1.0)
            assert answer.ok and "stopped" in answer.message
            assert not (await bridge.remote_controller().move(0.3, 0.0, 1.0)).ok  # anything else still waits
        finally:
            await bridge.close()

    run(go())


# ── leaving ───────────────────────────────────────────────────────────────────
def test_nothing_starts_while_the_bridge_closes_and_the_last_word_is_a_zero(tmp_path):
    async def go():
        bridge = make(tmp_path)
        await bridge.start()
        robot = bridge.controller.backend
        bridge.muse = Brain(close_s=0.4)
        closing = asyncio.ensure_future(bridge.close())
        await asyncio.sleep(0.05)
        assert not closing.done()
        refused = await bridge.controller.move(0.3, 0.0, 1.0)
        assert not refused.ok and "shutting down" in refused.message
        assert not (await bridge.remote_controller().move(0.3, 0.0, 1.0)).ok
        assert not (await bridge.brain("muse", "start", "walk"))["ok"]
        assert (await bridge.controller.stop("STOP")).ok  # a stop is still taken
        assert not (await bridge.apply({"forward_vx": 0.2}))["ok"]
        await closing
        assert not [t for t in robot.twists if t[1] or t[2]]
        assert robot.halts

    run(go())


# ── the robot's address ───────────────────────────────────────────────────────
def test_targets_that_are_not_one_robot_are_refused():
    for bad in ("0.0.0.0", "::", "224.0.0.1", "239.1.2.3", "ff02::1", "255.255.255.255", "240.0.0.1"):
        with pytest.raises(ConfigError):
            check_target(bad)
    assert check_target("192.168.1.42") == "192.168.1.42" and check_target("fe80::1") == "fe80::1"


def test_a_robot_that_cannot_be_reached_is_not_saved(tmp_path, monkeypatch):
    async def go():
        unreachable(monkeypatch, "192.168.9.9")
        bridge = make(tmp_path)
        await bridge.start()
        try:
            before = open(bridge.config_path).read()
            answer = await bridge.apply({"target": "192.168.9.9"})
            assert not answer["ok"] and "192.168.9.9" in answer["message"] and "back on fake" in answer["message"]
            assert open(bridge.config_path).read() == before and bridge.target == "fake"
            assert (await bridge.controller.move(0.3, 0.0, 0.2)).ok  # a live controller, not the closed one
            assert (await bridge.apply({"target": "sim"}))["ok"]
            assert 'target = "sim"' in open(bridge.config_path).read()  # saved once it connected
        finally:
            await bridge.close()

    run(go())


def test_when_neither_robot_answers_the_bridge_ends_on_the_fake_one(tmp_path, monkeypatch):
    async def go():
        bridge = make(tmp_path)
        await bridge.start()
        try:
            assert (await bridge.apply({"target": "192.168.9.8"}))["ok"]
            unreachable(monkeypatch, "192.168.9.8", "192.168.9.9")  # the Wi-Fi is gone
            status, _, body = await http("POST", "/api/settings", {"target": "192.168.9.9"})
            answer = json.loads(body)
            assert status == 200 and not answer["ok"] and "fake" in answer["message"]
            assert bridge.target == "fake" and bridge.cfg.app.target == "192.168.9.8"
            assert 'target = "192.168.9.8"' in open(bridge.config_path).read()
            state = bridge.panel.state()
            assert state["panel"]["notice"] and state["status"] == "IDLE" and bridge.panel.controller is bridge.controller
            assert (await bridge.controller.move(0.3, 0.0, 0.2)).ok
        finally:
            await bridge.close()

    run(go())


def test_at_start_the_app_comes_up_on_the_fake_robot_and_says_why(tmp_path, monkeypatch):
    async def go():
        unreachable(monkeypatch, "192.168.9.9")
        path = tmp_path / "duck-bridge.toml"
        path.write_text('[app]\ntarget = "192.168.9.9"\n')
        bridge = Bridge(Config.load(path), str(path), None, {("panel", "port"): PORT})
        await bridge.start(fallback=True)
        try:
            state = bridge.panel.state()
            assert bridge.target == "fake" and "192.168.9.9" in state["panel"]["notice"]
            assert len(state["panel"]["notice"]) <= 40  # it has to fit the chip on the page
            assert "192.168.9.9" in state["panel"]["notice_detail"] and "fake" in state["panel"]["notice_detail"]
            assert 'target = "192.168.9.9"' in path.read_text()  # not rewritten
        finally:
            await bridge.close()
        plain = Bridge(Config.load(path), str(path), None, {("panel", "port"): PORT})
        with pytest.raises(OSError):
            await plain.start(panel=False)  # in a terminal: say it and leave
        await plain.close()

    run(go())


def test_the_notice_is_empty_when_all_is_well(tmp_path):
    async def go():
        bridge = make(tmp_path)
        await bridge.start()
        try:
            assert bridge.panel.state()["panel"]["notice"] == ""
        finally:
            await bridge.close()

    run(go())


# ── the key for Muse ──────────────────────────────────────────────────────────
@pytest.mark.parametrize("url,ok", [
    ("https://api.example.com/v1", True),
    ("http://127.0.0.1:8080/v1", True),
    ("http://localhost/v1", True),
    ("http://[::1]:9000/v1", True),
    ("http://127.0.0.1.attacker.example/v1", False),
    ("http://127.0.0.1@evil.example/v1", False),
    ("https://user:pw@api.example.com/v1", False),
    ("http://api.example.com/v1", False),
    ("ftp://127.0.0.1/", False),
    ("https:///nohost", False),
])
def test_the_key_goes_only_over_https_or_to_this_machine(url, ok):
    raw = {"muse": {"base_url": url}}
    if ok:
        Config.from_dict(raw)
    else:
        with pytest.raises(ConfigError):
            Config.from_dict(raw)


def test_the_voice_url_is_checked_the_same_way():
    Config.from_dict({"muse": {"voice_url": "ws://127.0.0.1:9999"}})
    for bad in ("ws://127.0.0.1.evil.example", "ws://127.0.0.1@evil.example", "ws://example.com"):
        with pytest.raises(ConfigError):
            Config.from_dict({"muse": {"voice_url": bad}})


# ── the MCP token ─────────────────────────────────────────────────────────────
def test_the_temporary_token_outlives_an_mcp_restart(tmp_path, monkeypatch):
    async def go():
        monkeypatch.delenv(TOKEN_ENV, raising=False)
        bridge = make(tmp_path, mcp__port=PORT + 3)
        await bridge.start()
        try:
            assert (await bridge.apply({"mcp_enabled": True}))["ok"] and bridge.mcp is not None
            token = bridge.mcp.token
            assert (await bridge.apply({"mcp_enabled": False}))["ok"] and bridge.mcp is None
            assert (await bridge.apply({"mcp_enabled": True}))["ok"] and bridge.mcp.token == token
            answer = json.loads((await http("POST", "/api/mcp-token", {}))[2])
            assert answer == {"ok": True, "token": token, "message": answer["message"]}
        finally:
            await bridge.close()

    run(go())


def test_a_token_from_the_environment_is_never_handed_out(tmp_path, monkeypatch):
    async def go():
        monkeypatch.setenv(TOKEN_ENV, "a-secret-from-the-environment-0123456789")
        bridge = make(tmp_path, mcp__port=PORT + 4)
        await bridge.start()
        try:
            answer = json.loads((await http("POST", "/api/mcp-token", {}))[2])
            assert answer["token"] is None and not answer["ok"]  # MCP is off
            assert (await bridge.apply({"mcp_enabled": True}))["ok"] and bridge.mcp.token_source == "env"
            status, _, body = await http("POST", "/api/mcp-token", {})
            answer = json.loads(body)
            assert status == 200 and answer["token"] is None and TOKEN_ENV in answer["message"]
            assert b"a-secret-from-the-environment" not in body
        finally:
            await bridge.close()

    run(go())


# ── walking allowed or not: one rule ──────────────────────────────────────────
def test_the_panel_greys_the_walk_keys_exactly_when_the_controller_refuses(tmp_path):
    async def go():
        bridge = make(tmp_path)
        await bridge.start()
        robot = bridge.controller.backend
        try:
            assert bridge.panel.state()["panel"]["walk_blocked"] == ""
            robot.set(picked_up=True)  # on a stand it may read as picked up: allowed by default
            assert bridge.panel.state()["panel"]["walk_blocked"] == "" and (await bridge.controller.move(0.3, 0.0, 0.2)).ok
            bridge.cfg.safety.refuse_when_picked_up = True
            reason = bridge.panel.state()["panel"]["walk_blocked"]
            refused = await bridge.controller.move(0.3, 0.0, 0.2)
            assert reason and not refused.ok and refused.message == f"rejected: {reason}"
            bridge.cfg.safety.refuse_when_picked_up = False
            robot.set(picked_up=False, policy="sit")
            reason = bridge.panel.state()["panel"]["walk_blocked"]
            refused = await bridge.controller.move(0.3, 0.0, 0.2)
            assert reason and refused.message == f"rejected: {reason}"
        finally:
            await bridge.close()

    run(go())


def test_skill_blocked_says_what_do_skill_would_say(tmp_path):
    async def go():
        bridge = make(tmp_path)
        await bridge.start()
        robot = bridge.controller.backend
        try:
            assert bridge.panel.state()["panel"]["skill_blocked"] == ""
            bridge.cfg.safety.refuse_when_autonomous = True
            robot.set(autonomous=True)
            reason = bridge.panel.state()["panel"]["skill_blocked"]
            refused = await bridge.controller.do_skill("no")
            assert reason and "autonomous" in reason and refused.message == f"rejected: {reason}"
            robot.set(autonomous=False, policy="rest")
            reason = bridge.panel.state()["panel"]["skill_blocked"]
            refused = await bridge.controller.do_skill("no")
            assert reason and refused.message == f"rejected: {reason}"
        finally:
            await bridge.close()

    run(go())


# ── numbers that match what happens ───────────────────────────────────────────
def test_the_panel_shows_what_a_press_really_does_and_settings_refuse_values_above_the_caps(tmp_path):
    async def go():
        bridge = make(tmp_path)
        await bridge.start()
        try:
            before = open(bridge.config_path).read()
            for name, value, limit in (("forward_vx", 5, "vx_forward_max"), ("back_vx", 0.5, "vx_back_max"),
                                       ("turn_wz", 3, "wz_max"), ("duration_s", 10, "max_duration_s")):
                answer = await bridge.apply({name: value})
                assert not answer["ok"] and f"limits.{limit}" in answer["message"], answer
            assert open(bridge.config_path).read() == before
            assert (await bridge.apply({"forward_vx": 0.4, "duration_s": 2}))["ok"]  # at the cap is fine
            bridge.cfg.defaults.turn_wz = 3.0   # a file written by hand, or limits lowered later
            bridge.cfg.limits.max_duration_s = 1.5
            d = bridge.panel.state()["panel"]["defaults"]
            assert d["turn_wz"] == bridge.cfg.limits.wz_max and d["duration_s"] == 1.5 and d["forward_vx"] == 0.4
        finally:
            await bridge.close()

    run(go())


def test_tool_descriptions_carry_the_caps_that_apply():
    cfg = Config()
    pub = cfg.public_limits()
    move = next(t for t in tool_specs(pub) if t["name"] == "move")
    assert f"{pub.vx_forward_max:g} m/s" in move["description"] and f"at most {pub.max_duration_s:g}" in move["parameters"]["properties"]["duration_s"]["description"]
    local = next(t for t in tool_specs(cfg.limits) if t["name"] == "move")
    assert "at most 2" in local["parameters"]["properties"]["duration_s"]["description"]
    narrow = Limits(vx_forward_max=0.1, vx_back_max=0.1, wz_max=0.3, max_duration_s=0.7)
    assert "0.7" in nested_tools(narrow)[0]["function"]["description"] and "0.3 rad/s" in flat_tools(narrow)[0]["description"]


def test_mcp_lists_the_public_caps_in_public_mode(monkeypatch):
    monkeypatch.setenv(TOKEN_ENV, "x" * 40)

    async def body(server, robot, duck):
        async with session(server) as s:
            tools = (await s.list_tools()).tools
        move = next(t for t in tools if t.name == "move")
        pub = Config().public_limits()
        assert f"at most {pub.max_duration_s:g} s" in move.description or f"{pub.max_duration_s:g} s per call" in move.description
        assert f"{pub.vx_forward_max:g} m/s" in move.description

    served(body, public=True)


# ── --muse ────────────────────────────────────────────────────────────────────
def test_muse_mode_installs_the_stop_key_and_says_ctrl_c_stops(tmp_path, monkeypatch, capsys):
    started = []

    class Key:
        def __init__(self, combo, on_stop):
            self.combo, self.on_stop, self.problem = combo, on_stop, None

        def start(self):
            started.append(self)
            return True

        def stop(self):
            pass

    monkeypatch.setattr(cli, "StopHotkey", Key)
    monkeypatch.delenv("MODEL_API_KEY", raising=False)
    path = tmp_path / "c.toml"
    path.write_text('[app]\ntarget = "fake"\n')
    args = argparse.Namespace(config=str(path), port=None, mcp=False, target=None, no_panel=False, command=None,
                              muse="walk to the ball", settle=0.0, app=False)
    assert run(cli.amain(args)) == 1  # no key: Muse does not start
    out = capsys.readouterr().out
    assert started and "Ctrl-C" in out and "global STOP key" in out
