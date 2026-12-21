"""The same safety rules, checked against a running duck-sim with MuJoCo's own position as the judge.

Not part of the default run (it moves the simulated robot and takes about a minute):

    scripts/duck-sim up            # in the microduck checkout
    uv run pytest -m sim
"""
import asyncio
import json
import math
import os
import socket
import time

import pytest

from conftest import SIM_SOCKET
from duck_bridge.backends.rpc import RpcBackend
from duck_bridge.config import Config
from duck_bridge.controller import Controller

pytestmark = [
    pytest.mark.sim,
    pytest.mark.skipif(not os.path.exists(SIM_SOCKET), reason="duck-sim is not running"),
]

BODY_PORT = int(os.environ.get("DUCK_SIM_BODY_PORT", "7801"))
STILL_CM = 2.0  # a standing duck sways; less than this over a second is "not walking"


def truth() -> tuple[float, float, float]:
    """Where the trunk really is: x cm, y cm, yaw deg, from the physics, not the robot's odometry."""
    with socket.create_connection(("127.0.0.1", BODY_PORT), timeout=2) as sock:
        f = sock.makefile("rw")
        f.write(json.dumps({"op": "hello", "protocol": 1, "joints": 15}) + "\n")
        f.flush()
        f.readline()
        f.write('{"op":"read"}\n')
        f.flush()
        r = json.loads(f.readline())
    w, x, y, z = r["imu"]["quat"]
    yaw = math.degrees(math.atan2(2 * (w * z + x * y), 1 - 2 * (y * y + z * z)))
    return r["trunk"][0] * 100, r["trunk"][1] * 100, yaw


def dist(a, b) -> float:
    return math.hypot(b[0] - a[0], b[1] - a[1])


async def drift(seconds: float = 1.0) -> float:
    a = truth()
    await asyncio.sleep(seconds)
    return dist(a, truth())


async def with_duck(body):
    cfg = Config()
    duck = Controller(RpcBackend.for_sim(cfg.sim.state_dir, cfg.sim.duck), cfg)
    await duck.start()
    try:
        await asyncio.sleep(0.5)
        state = duck.get_state()
        assert state["connected"], state
        if state["status"] == "SITTING":
            assert (await duck.do_skill("sit_toggle")).ok
        await asyncio.sleep(1.0)
        assert duck.get_state()["status"] == "IDLE", duck.get_state()
        return await body(duck)
    finally:
        await duck.close()


def sim(body):
    return asyncio.run(with_duck(body))


def test_a_move_walks_then_ends_by_itself():
    async def body(duck):
        a = truth()
        result = await duck.move(0.4, 0.0, 1.0)
        assert result.ok, result.message
        await asyncio.sleep(1.0)  # let the gait wind down
        assert dist(a, truth()) > 5.0
        assert await drift() < STILL_CM
        assert duck.get_state()["status"] == "IDLE"

    sim(body)


def test_duration_is_capped_at_two_seconds():
    async def body(duck):
        t0 = time.monotonic()
        result = await duck.move(0.3, 0.0, 10.0)
        took = time.monotonic() - t0
        assert result.ok and result.clamped
        assert 1.8 < took < 2.6
        await asyncio.sleep(1.0)
        assert await drift() < STILL_CM

    sim(body)


def test_stop_cuts_a_move_short():
    async def body(duck):
        started = await duck.move(0.4, 0.0, 2.0, wait=False)
        assert started.ok
        await asyncio.sleep(0.7)
        assert duck.get_state()["status"] == "MOVING"
        assert (await duck.stop()).ok
        assert duck.get_state()["moving"] is None
        await asyncio.sleep(0.8)
        assert await drift() < STILL_CM  # this second is still inside the 2 s that was asked for

    sim(body)


def test_speed_is_capped():
    async def body(duck):
        a = truth()
        result = await duck.move(5.0, 0.0, 2.0)
        assert result.ok and result.clamped
        await asyncio.sleep(1.0)
        assert dist(a, truth()) < 0.40 * 2.0 * 100 + 10  # no further than the official top speed allows

    sim(body)


def test_robot_stops_when_the_bridge_dies_mid_move():
    """No halt, no goodbye: the keepalive just ends. robotd's own 500 ms deadman has to catch it."""

    async def body(duck):
        await duck.move(0.4, 0.0, 2.0, wait=False)
        await asyncio.sleep(0.6)
        duck._loop_task.cancel()
        await asyncio.sleep(1.5)
        assert await drift() < STILL_CM

    sim(body)


def test_sitting_refuses_to_walk_and_stands_again():
    async def body(duck):
        sat = await duck.do_skill("sit_toggle")
        assert sat.ok, sat.message
        assert duck.get_state()["status"] == "SITTING"
        a = truth()
        refused = await duck.move(0.3, 0.0, 1.0)
        assert not refused.ok and "sitting" in refused.message
        assert dist(a, truth()) < STILL_CM
        up = await duck.do_skill("sit_toggle")
        assert up.ok, up.message
        assert duck.get_state()["status"] == "IDLE"

    sim(body)


def test_head_goes_where_asked():
    async def body(duck):
        assert (await duck.look(30, 10)).ok
        head = duck.get_state()["head"]
        assert head["yaw_deg"] == 30 and head["pitch_deg"] == 10
        assert (await duck.look(0, 0)).ok

    sim(body)
