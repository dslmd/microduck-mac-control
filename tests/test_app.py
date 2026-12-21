"""The app around the panel: settings that save, a robot that can be swapped, a STOP that outranks
every brain, and a global key that never claims to work when it does not."""
import asyncio
import json
import sys
import time
import tomllib
import types

import pytest

from duck_bridge import config_edit, hotkey
from duck_bridge.app import Bridge, check_target
from duck_bridge.config import Config, ConfigError

from conftest import run

PORT = 18790


def make(tmp_path, **over) -> Bridge:
    path = tmp_path / "duck-bridge.toml"
    path.write_text('[app]\ntarget = "fake"   # keep me\n\n[defaults]\nforward_vx = 0.30  # m/s\n')
    cfg = Config.load(path)
    overrides = {("panel", "port"): PORT, ("kick", "enabled"): False}
    overrides.update({tuple(key.split("__")): value for key, value in over.items()})
    return Bridge(cfg, str(path), "fake", overrides)


async def http(method: str, path: str, body: dict | None = None, **headers: str) -> tuple[int, dict, bytes]:
    reader, writer = await asyncio.open_connection("127.0.0.1", PORT)
    data = b"" if body is None else json.dumps(body).encode()
    head = {"Host": f"127.0.0.1:{PORT}", **({"Content-Type": "application/json"} if body is not None else {})}
    head.update({k.replace("_", "-"): v for k, v in headers.items()})
    lines = [f"{method} {path} HTTP/1.1"] + [f"{k}: {v}" for k, v in head.items()] + [f"Content-Length: {len(data)}", "", ""]
    writer.write("\r\n".join(lines).encode() + data)
    await writer.drain()
    raw = await reader.read()
    writer.close()
    top, _, payload = raw.partition(b"\r\n\r\n")
    heads = {k.lower(): v.strip() for k, _, v in (line.partition(":") for line in top.decode().split("\r\n")[1:])}
    return int(top.split()[1]), heads, payload


# ── the config file ───────────────────────────────────────────────────────────
def test_saving_keeps_comments_and_everything_else(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text('# top\n[app]\ntarget = "sim"   # where\n\n[panel]\nport = 8765 # p\n')
    cfg = config_edit.save(path, {("app", "target"): "192.168.1.9", ("mcp", "enabled"): True, ("defaults", "turn_wz"): 0.5})
    text = path.read_text()
    assert '# top' in text and 'target = "192.168.1.9"   # where' in text and "port = 8765 # p" in text
    assert cfg.app.target == "192.168.1.9" and cfg.mcp.enabled and cfg.defaults.turn_wz == 0.5
    assert tomllib.loads(text)["mcp"]["enabled"] is True


def test_a_change_the_config_would_refuse_is_not_written(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text("[limits]\nvx_forward_max = 0.4\n")
    before = path.read_text()
    with pytest.raises(ConfigError):
        config_edit.save(path, {("limits", "vx_forward_max"): 0.9})
    assert path.read_text() == before


def test_public_caps_are_always_a_step_below_the_local_ones():
    cfg = Config()
    cfg.mcp.public_vx_forward_max = cfg.mcp.public_wz_max = cfg.mcp.public_max_duration_s = 99.0
    pub = cfg.public_limits()
    assert pub.vx_forward_max <= cfg.limits.vx_forward_max * 0.75 + 1e-9
    assert pub.wz_max <= cfg.limits.wz_max * 0.75 + 1e-9 and pub.max_duration_s <= cfg.limits.max_duration_s * 0.75 + 1e-9
    cfg.limits.vx_forward_max = 0.2
    assert cfg.public_limits().vx_forward_max == pytest.approx(0.15)


def test_targets():
    assert check_target(" sim ") == "sim" and check_target("192.168.1.5") == "192.168.1.5"
    for bad in ("", "robot.local", "http://1.2.3.4", "1.2.3"):
        with pytest.raises(ConfigError):
            check_target(bad)


# ── settings through the app ──────────────────────────────────────────────────
def test_settings_save_and_take_effect_at_once(tmp_path):
    async def go():
        bridge = make(tmp_path)
        await bridge.start()
        try:
            answer = await bridge.apply({"forward_vx": 0.2, "duration_s": 0.5})
            assert answer["ok"], answer
            assert bridge.cfg.defaults.forward_vx == 0.2 and bridge.panel.state()["panel"]["defaults"]["duration_s"] == 0.5
            assert bridge.cfg.panel.port == PORT  # the port given on the command line outlives a save
            text = open(bridge.config_path).read()
            assert "forward_vx = 0.2  # m/s" in text and "# keep me" in text
            for bad in ({"forward_vx": "fast"}, {"limits": 9}, {"target": "example.com"}, {"mcp_enabled": 1}, {}):
                refused = await bridge.apply(bad)
                assert not refused["ok"], bad
            assert open(bridge.config_path).read() == text
            # through the page's own door
            status, _, body = await http("POST", "/api/settings", {"turn_wz": 0.6})
            assert status == 200 and json.loads(body)["ok"] and bridge.cfg.defaults.turn_wz == 0.6
            status, _, _ = await http("POST", "/api/settings", {"turn_wz": 0.7}, Origin="http://evil.example")
            assert status == 403 and bridge.cfg.defaults.turn_wz == 0.6
        finally:
            await bridge.close()

    run(go())


def test_switching_robots_stops_the_old_one_and_the_panel_follows(tmp_path):
    async def go():
        bridge = make(tmp_path)
        await bridge.start()
        try:
            old = bridge.controller
            await old.move(0.3, 0.0, 2.0, wait=False)
            answer = await bridge.apply({"target": "sim"})  # no simulator here: it connects and shows OFFLINE
            assert answer["ok"] and bridge.target == "sim" and bridge.controller is not old
            assert old.backend.halts and old.get_state()["moving"] is None
            assert bridge.panel.controller is bridge.controller
            state = bridge.panel.state()
            assert state["status"] == "OFFLINE" and state["panel"]["target"] == "sim"
            refused = await old.move(0.3, 0.0, 1.0)
            assert not refused.ok  # the robot that was left takes no more orders
            assert (await bridge.apply({"target": "fake"}))["ok"] and bridge.panel.state()["status"] == "IDLE"
        finally:
            await bridge.close()

    run(go())


def test_a_persons_stop_holds_off_remote_commands_but_not_the_panel(tmp_path):
    async def go():
        bridge = make(tmp_path)
        await bridge.start()
        try:
            remote = bridge.remote_controller()
            assert (await remote.move(0.3, 0.0, 0.2)).ok
            await http("POST", "/api/stop", {})
            held = await remote.move(0.3, 0.0, 0.2)
            assert not held.ok and "STOP" in held.message and bridge.controller.get_state()["moving"] is None
            for call in (remote.look(10, 0), remote.mouth(1.0), remote.do_skill("yes")):
                assert not (await call).ok
            assert (await remote.stop("stop")).ok and remote.get_state()["status"] == "IDLE"
            assert bridge.panel.state()["panel"]["brains"] is not None
            assert (await bridge.controller.move(0.3, 0.0, 0.2)).ok  # the person at the panel is not held
        finally:
            await bridge.close()

    run(go())


def test_mcp_can_be_switched_on_and_off_and_a_bad_public_setup_says_why(tmp_path, monkeypatch):
    async def go():
        monkeypatch.delenv("DUCK_BRIDGE_MCP_TOKEN", raising=False)
        bridge = make(tmp_path)
        await bridge.start()
        try:
            assert bridge.mcp is None and bridge.app_state()["mcp"]["running"] is False
            path = open(bridge.config_path).read()
            open(bridge.config_path, "w").write(path + f"\n[mcp]\nport = {PORT + 1}\n")
            assert (await bridge.apply({"mcp_enabled": True}))["ok"]
            app = bridge.app_state()
            assert bridge.mcp is not None and app["mcp"]["running"] and app["mcp"]["token_source"] == "temporary"
            assert bridge.mcp.token not in json.dumps(app)
            status, _, body = await http("GET", "/api/mcp-token")
            assert status == 404  # not readable with a GET, so no other page can fetch it
            status, _, body = await http("POST", "/api/mcp-token", {})
            assert json.loads(body)["token"] == bridge.mcp.token
            answer = await bridge.apply({"mcp_public": True})  # no token in the environment
            assert bridge.mcp is None and "DUCK_BRIDGE_MCP_TOKEN" in answer["message"] and bridge.app_state()["mcp"]["problem"]
            assert (await bridge.apply({"mcp_public": False, "mcp_enabled": False}))["ok"] and bridge.mcp is None
        finally:
            await bridge.close()

    run(go())


def test_muse_without_a_key_refuses_and_says_so(tmp_path, monkeypatch):
    async def go():
        monkeypatch.delenv("MODEL_API_KEY", raising=False)
        bridge = make(tmp_path)
        await bridge.start()
        try:
            status, _, body = await http("POST", "/api/brain", {"which": "muse", "action": "start", "instruction": "walk"})
            answer = json.loads(body)
            assert status == 200 and not answer["ok"] and "MODEL_API_KEY" in answer["message"]
            assert bridge.app_state()["muse"]["key_present"] is False
            assert not json.loads((await http("POST", "/api/brain", {"which": "x", "action": "start"}))[2])["ok"]
        finally:
            await bridge.close()

    run(go())


# ── the pages ─────────────────────────────────────────────────────────────────
def test_pages_are_served_to_this_machine_only(tmp_path):
    async def go():
        bridge = make(tmp_path)
        await bridge.start()
        try:
            status, heads, body = await http("GET", "/settings")
            assert status == 200 and b"Settings" in body and heads["cross-origin-resource-policy"] == "same-origin"
            assert (await http("GET", "/icon.png"))[2][:4] == b"\x89PNG"
            assert (await http("GET", "/api/app"))[0] == 200
            for path in ("/frame.jpg", "/api/state", "/api/app", "/"):
                assert (await http("GET", path, Sec_Fetch_Site="cross-site"))[0] == 403, path
            first = json.loads((await http("GET", "/api/state"))[2])["panel"]["frame"]
            assert first is None or first["age_s"] < 1.0
        finally:
            await bridge.close()

    run(go())


def test_leaving_stops_the_robot_at_once_even_with_an_idle_connection_open(tmp_path):
    async def go():
        bridge = make(tmp_path)
        await bridge.start()
        robot = bridge.controller.backend
        await bridge.controller.move(0.3, 0.0, 2.0, wait=False)
        _, idle = await asyncio.open_connection("127.0.0.1", PORT)  # a browser's spare socket: says nothing
        started = time.monotonic()
        await bridge.close()
        took = time.monotonic() - started
        assert took < 1.0, took
        assert robot.halts and bridge.controller.get_state()["moving"] is None
        idle.close()

    run(go())


def test_a_slow_request_body_cannot_cancel_the_stop_it_asked_for(tmp_path):
    async def go():
        bridge = make(tmp_path)
        await bridge.start()
        try:
            await bridge.controller.move(0.3, 0.0, 2.0, wait=False)
            status, _, body = await http("POST", "/api/stop", {})
            assert status == 200 and json.loads(body)["accepted"] and bridge.controller.get_state()["moving"] is None
        finally:
            await bridge.close()

    run(go())


# ── the global key ────────────────────────────────────────────────────────────
def test_combos():
    assert hotkey.parse_combo("<ctrl>+<alt>+<cmd>+s") == (frozenset({"ctrl", "alt", "cmd"}), "s")
    assert hotkey.parse_combo("<cmd>+<f13>")[1] == "f13"
    for bad in ("s", "<ctrl>", "<ctrl>+a+b", "<ctrl>+<nope>"):
        with pytest.raises(ValueError):
            hotkey.parse_combo(bad)
    assert hotkey.clash("<ctrl>+<alt>+<space>") and hotkey.clash("<ctrl>+<alt>+<cmd>+s") is None
    assert hotkey.clash(Config().panel.stop_hotkey) is None  # the default must not be one macOS owns


def fake_pynput(monkeypatch, alive: bool, trusted: bool = True):
    class Listener:
        IS_TRUSTED = trusted

        def __init__(self, keys):
            self.keys, self.running = keys, False

        def start(self):
            self.running = alive

        def wait(self):
            pass

        def is_alive(self):
            return self.running

        def stop(self):
            self.running = False

    keyboard = types.SimpleNamespace(GlobalHotKeys=Listener)
    package = types.ModuleType("pynput")
    package.keyboard = keyboard
    monkeypatch.setitem(sys.modules, "pynput", package)
    monkeypatch.setitem(sys.modules, "pynput.keyboard", keyboard)


@pytest.mark.parametrize("alive,trusted,expect", [(True, True, True), (False, True, False), (True, False, False)])
def test_the_key_is_only_called_on_when_the_listener_really_runs(monkeypatch, alive, trusted, expect):
    async def go():
        fake_pynput(monkeypatch, alive, trusted)

        async def on_stop():
            pass

        key = hotkey.StopHotkey("<ctrl>+<alt>+<cmd>+s", on_stop)
        assert key.start() is expect and key.active is expect
        assert (key.problem is None) is expect
        key.stop()
        assert not key.alive()

    run(go())


def test_a_combo_that_cannot_be_heard_is_refused_up_front():
    async def go():
        key = hotkey.StopHotkey("s", lambda: None)
        assert key.start() is False and "must be one key" in key.problem

    run(go())


def test_the_start_kick_obeys_the_caps_of_the_call():
    from duck_bridge.controller import plan_phases

    cfg = Config()
    pub = cfg.public_limits()
    for vx, wz in ((0.0, 0.6), (-0.15, 0.0), (0.1, 0.0)):
        phases, _ = plan_phases(vx, wz, pub.max_duration_s, False, cfg, pub)
        assert max(p.vx for p in phases) <= pub.vx_forward_max + 1e-9
        assert sum(p.duration_s for p in phases) <= pub.max_duration_s + 1e-9
        local, _ = plan_phases(vx, wz, 1.0, False, cfg)
        assert max(p.vx for p in local) == cfg.kick.vx  # and local callers keep the full kick


def test_a_save_does_not_undo_what_the_command_line_asked_for(tmp_path, monkeypatch):
    async def go():
        monkeypatch.delenv("DUCK_BRIDGE_MCP_TOKEN", raising=False)
        bridge = make(tmp_path, mcp__enabled=True, mcp__port=PORT + 2)   # as with --mcp
        await bridge.start()
        try:
            assert bridge.mcp is not None
            token = bridge.mcp.token
            assert (await bridge.apply({"forward_vx": 0.25}))["ok"]
            assert bridge.mcp is not None and bridge.mcp.token == token and bridge.cfg.panel.port == PORT  # untouched, not even restarted
            assert "enabled" not in open(bridge.config_path).read()  # and the flag was not written to the file
            assert (await bridge.apply({"mcp_enabled": False}))["ok"] and bridge.mcp is None  # but the person can still switch it off
        finally:
            await bridge.close()

    run(go())
