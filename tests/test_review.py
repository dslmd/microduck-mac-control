"""One test per defect the stage 3 review found, so none of them comes back."""
import asyncio

import pytest

from duck_bridge.backends import wire
from duck_bridge.backends.base import DoResult, Unsupported
from duck_bridge.backends.udp_pad import UdpPadBackend
from duck_bridge.commands import run_command
from duck_bridge.config import Config, ConfigError, UdpPad

from conftest import Rig, run


def no_kick() -> Config:
    cfg = Config()
    cfg.kick.enabled = False
    return cfg


# ── a zero move is a stop, whatever state the robot is in ─────────────────────
@pytest.mark.parametrize("change", [{"autonomous": True}, {"policy": "sit"}, {"connected": False}, {"fallen": True}])
def test_zero_move_always_stops(change):
    async def go():
        rig = Rig(no_kick())
        await rig.duck.move(0.3, 0.0, 2.0, wait=False)
        rig.robot.set(**change)
        result = await rig.duck.move(0.0, 0.0)
        assert result.ok and rig.duck.get_state()["moving"] is None
        sent = len(rig.nonzero())
        await rig.run(1.0)
        assert len(rig.nonzero()) == sent
    run(go())


def test_zero_move_stops_even_with_a_bad_duration():
    async def go():
        rig = Rig(no_kick())
        await rig.duck.move(0.3, 0.0, 2.0, wait=False)
        assert (await rig.duck.move(0, 0, float("nan"))).ok
        assert rig.duck.get_state()["moving"] is None
        await rig.duck.move(0.3, 0.0, 2.0, wait=False)
        assert (await run_command(rig.duck, "move 0 0")).ok
        assert rig.duck.get_state()["moving"] is None
    run(go())


@pytest.mark.parametrize("change", [{"autonomous": True}, {"policy": "sit"}, {"policy": "ground_pick"}, {"policy": "held"}])
def test_a_running_move_ends_when_the_robot_stops_being_drivable(change):
    async def go():
        rig = Rig(no_kick())
        await rig.duck.move(0.3, 0.0, 2.0, wait=False)
        await rig.run(0.3)
        rig.robot.set(**change)
        await rig.run(0.1)
        assert rig.duck.get_state()["moving"] is None and rig.robot.halts
        sent = len(rig.nonzero())
        await rig.run(1.0)
        assert len(rig.nonzero()) == sent
    run(go())


# ── numbers ───────────────────────────────────────────────────────────────────
def test_huge_ints_are_rejected_not_raised():
    async def go():
        rig = Rig()
        for result in (
            await rig.duck.move(10**400, 0, 1), await rig.duck.move(0.2, 10**400, 1), await rig.duck.move(0.2, 0, 10**400),
            await rig.duck.look(10**400, 0), await rig.duck.look_by(0, 10**400), await rig.duck.mouth(10**400),
        ):
            assert not result.ok and "rejected" in result.message
        assert not rig.robot.twists and not rig.robot.heads and not rig.robot.mouths
    run(go())


@pytest.mark.parametrize("duration", [0, -5, -0.0])
def test_no_time_asked_means_no_motion(duration):
    async def go():
        rig = Rig()  # kick on: this used to lurch forward for 0.3 s
        result = await rig.duck.move(0.0, 0.5, duration)
        assert not result.ok
        await rig.run(1.0)
        assert not rig.nonzero()
    run(go())


# ── skills are claimed before anything is awaited ─────────────────────────────
def slow_do(rig: Rig, seconds: float = 0.05):
    real = rig.robot.do

    async def do(skill: str) -> DoResult:
        await asyncio.sleep(seconds)
        return await real(skill)

    rig.robot.do = do


def test_no_move_slips_in_while_a_skill_is_on_its_way_out():
    async def go():
        rig = Rig(no_kick())
        slow_do(rig)
        skill = asyncio.create_task(rig.duck.do_skill("ground_pick", wait=False))
        await asyncio.sleep(0.01)
        move = await rig.duck.move(0.3, 0.0, 2.0, wait=False)
        assert not move.ok and "ground_pick" in move.message
        assert (await skill).ok
        await rig.run(1.0)
        assert not rig.nonzero()
    run(go())


def test_two_skills_at_once_send_one():
    async def go():
        rig = Rig()
        slow_do(rig)
        first = asyncio.create_task(rig.duck.do_skill("ground_pick", wait=False))
        await asyncio.sleep(0.01)
        second = await rig.duck.do_skill("sit_toggle", wait=False)
        assert not second.ok
        assert (await first).ok and rig.robot.done == ["ground_pick"]
        assert rig.duck.get_state()["skill"] == "ground_pick"
    run(go())


def test_stop_calls_off_a_skill_that_has_not_been_sent():
    async def go():
        rig = Rig()
        real = rig.robot.skills

        async def skills():
            await asyncio.sleep(0.05)
            return await real()

        rig.robot.skills = skills
        skill = asyncio.create_task(rig.duck.do_skill("yes", wait=False))
        await asyncio.sleep(0.01)
        assert (await rig.duck.stop()).ok
        result = await skill
        assert not result.ok and "cancelled" in result.message
        assert rig.robot.done == [] and rig.duck.get_state()["skill"] is None
        assert rig.duck.get_state()["last_command"]["action"] == "STOP"
    run(go())


def test_a_refused_skill_frees_the_robot_again():
    async def go():
        rig = Rig(no_kick())
        rig.robot.do_result = DoResult(False, "not now")
        assert not (await rig.duck.do_skill("yes")).ok
        assert rig.duck.get_state()["skill"] is None
        assert (await rig.duck.move(0.3, 0, 0.5, wait=False)).ok
    run(go())


# ── nothing waits on the robot to stop ────────────────────────────────────────
def test_a_cancelled_caller_does_not_leave_a_move_hanging():
    async def go():
        rig = Rig(no_kick())

        async def slow_halt():
            await asyncio.sleep(0.2)

        rig.robot.halt = slow_halt
        move = asyncio.create_task(rig.duck.move(0.3, 0.0, 2.0))
        await asyncio.sleep(0.01)
        skill = asyncio.create_task(rig.duck.do_skill("yes"))
        await asyncio.sleep(0.05)
        skill.cancel()
        result = await asyncio.wait_for(move, 1.0)
        assert not result.ok and "skill" in result.message
    run(go())


def test_stop_returns_even_when_the_zero_cannot_be_sent():
    async def go():
        rig = Rig(no_kick())

        async def stuck():
            await asyncio.sleep(3600)

        rig.robot.halt = stuck
        await rig.duck.move(0.3, 0.0, 2.0, wait=False)
        result = await asyncio.wait_for(rig.duck.stop(), 1.0)
        assert "did not go out" in result.message and rig.duck.get_state()["moving"] is None

        async def broken():
            raise OSError("pipe")

        rig.robot.halt = broken
        assert "pipe" in (await rig.duck.stop()).message
        sent = len(rig.nonzero())
        await rig.run(1.0)  # the loop survives a halt that fails, and sends nothing
        assert len(rig.nonzero()) == sent
    run(go())


# ── the head ──────────────────────────────────────────────────────────────────
def test_a_stop_after_idle_does_not_move_the_head():
    async def go():
        rig = Rig()
        await rig.duck.look(40, 20, wait=False)
        await rig.run(10.0)
        sent = len(rig.robot.heads)
        await rig.duck.stop()
        await rig.run(3.0)
        assert len(rig.robot.heads) == sent
    run(go())


# ── config ────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("section,key,value", [
    ("safety", "idle_timeout_s", 3600), ("safety", "state_stale_s", 1e9), ("kick", "vx", 0.5),
    ("udp_pad", "vx_max", 0.2), ("udp_pad", "vx_min", -0.1), ("udp_pad", "vyaw_max", 0.5), ("udp_pad", "vyaw_min", -0.5),
])
def test_rules_cannot_be_loosened_in_the_config(section, key, value):
    with pytest.raises(ConfigError):
        Config.from_dict({section: {key: value}})


def test_rules_can_be_tightened():
    cfg = Config.from_dict({"safety": {"idle_timeout_s": 2, "state_stale_s": 0.5}, "udp_pad": {"vx_max": 0.6}})
    assert cfg.safety.idle_timeout_s == 2 and cfg.udp_pad.vx_max == 0.6


# ── the UDP pad ───────────────────────────────────────────────────────────────
class Wire:
    def __init__(self):
        self.sent: list[bytes] = []

    def sendto(self, data: bytes) -> None:
        self.sent.append(data)

    def close(self) -> None: ...

    def buttons(self) -> list[int]:
        return [wire.decode_pad(d).buttons for d in self.sent]


def pad(**cfg) -> tuple[UdpPadBackend, Wire]:
    backend = UdpPadBackend("127.0.0.1", 4210, UdpPad(**cfg))
    backend._transport = Wire()
    return backend, backend._transport


def test_udp_stop_takes_back_a_button_not_yet_pressed():
    async def go():
        backend, sent = pad()
        do = asyncio.create_task(backend.do("sit_toggle"))
        await asyncio.sleep(0)
        await backend.halt()
        for _ in range(10):
            await backend.keepalive()
        result = await do
        assert not result.accepted and "cancelled" in result.reason
        assert not any(sent.buttons())
    run(go())


def test_udp_stop_does_not_drop_the_drive_mode_setup():
    async def go():
        backend, sent = pad()
        backend._setup.extend([0, wire.button_mask("left"), 0])
        await backend.halt()
        await backend.keepalive()
        assert wire.button_mask("left") in sent.buttons()
    run(go())


def test_udp_bumpers_are_refused_unless_allowed():
    async def go():
        backend, sent = pad()
        with pytest.raises(Unsupported, match="soccer"):
            await backend.do("yes")
        assert [s.name for s in await backend.skills()] == ["sit_toggle", "ground_pick", "excited"]
        allowed, _ = pad(allow_bumpers=True)
        assert "yes" in [s.name for s in await allowed.skills()]
    run(go())


def test_udp_never_sends_more_stick_than_the_cap_asks_for():
    async def go():
        backend, _ = pad()
        await backend.set_twist(0.4, 1.0)
        assert backend.pad_state().ly <= 1.0 and abs(backend.pad_state().rx) <= 1.0
        await backend.set_twist(0.2, 0.0)
        assert backend.pad_state().ly < 0.6  # half speed is not full stick
    run(go())


def test_a_link_that_cannot_see_autonomous_mode_says_so():
    backend, _ = pad()
    from duck_bridge.controller import Controller

    state = Controller(backend, Config()).get_state()
    assert any("autonomous" in w for w in state["warnings"])


# ── second pass ───────────────────────────────────────────────────────────────
def test_nothing_starts_after_close():
    async def go():
        rig = Rig(no_kick())
        await rig.duck.close()
        for result in (await rig.duck.move(0.3, 0, 1, wait=False), await rig.duck.do_skill("yes", wait=False),
                       await rig.duck.look(10, 0, wait=False), await rig.duck.mouth(1), await rig.duck.enable()):
            assert not result.ok and "shutting down" in result.message
        assert not rig.robot.twists and not rig.robot.done and not rig.robot.heads and not rig.robot.mouths
        assert len(rig.robot.halts) >= 2  # the stop, and the last word after the loop is gone
    run(go())


def status(driving: bool) -> bytes:
    return wire.encode_status(wire.Status(verdict=wire.VERDICT_DRIVING if driving else wire.VERDICT_DRIVING + 1, seq=0, accepted=1, stale=0, malformed=0))


def test_udp_presses_drive_mode_again_when_the_robot_starts_listening():
    async def go():
        backend, sent = pad()
        backend._queue_setup()
        backend.received(status(False))          # someone else holds the pad
        for _ in range(20):
            await backend.keepalive()            # the setup goes out and is ignored
        assert not backend.snapshot().connected
        sent.sent.clear()
        backend.received(status(True))           # they let go
        assert not backend.snapshot().connected  # not until the press has gone out again
        for _ in range(20):
            await backend.keepalive()
            backend.received(status(True))
        assert wire.button_mask("left") in sent.buttons()
        assert backend.snapshot().connected
    run(go())
