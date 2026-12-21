"""The safety layer: time, caps, and stop. All on a fake clock, so nothing here sleeps for real."""
import asyncio
import math

import pytest

from duck_bridge.backends.base import DoResult
from duck_bridge.commands import CommandError, run_command
from duck_bridge.config import Config, ConfigError
from duck_bridge.controller import clamp_move, plan_phases

from conftest import Rig, run


def no_kick() -> Config:
    cfg = Config()
    cfg.kick.enabled = False
    return cfg


# ── duration ──────────────────────────────────────────────────────────────────
def test_a_move_ends_by_itself_and_zeroes():
    async def go():
        rig = Rig(no_kick())
        result = await rig.duck.move(0.3, 0.0, 1.0, wait=False)
        assert result.ok and rig.duck.get_state()["status"] == "MOVING"
        await rig.run(0.9)
        assert rig.duck.get_state()["status"] == "MOVING" and not rig.robot.halts
        await rig.run(0.2)
        assert rig.duck.get_state()["status"] == "IDLE"
        assert len(rig.robot.halts) == 1
        sent = len(rig.robot.twists)
        await rig.run(3.0)                      # and nothing more is ever sent for it
        assert len(rig.robot.twists) == sent
        last = rig.nonzero()[-1][0]
        assert last - 100.0 <= 1.0 + 1e-6       # no velocity went out past the asked duration
    run(go())


def test_duration_is_capped_at_two_seconds():
    async def go():
        rig = Rig(no_kick())
        result = await rig.duck.move(0.3, 0.0, 60.0, wait=False)
        assert any("duration" in note for note in result.clamped)
        await rig.run(2.2)
        assert rig.duck.get_state()["status"] == "IDLE"
        assert rig.nonzero()[-1][0] - 100.0 <= 2.0 + 1e-6
    run(go())


def test_the_cap_cannot_be_configured_away():
    for section, key, value in [
        ("limits", "max_duration_s", 2.5), ("limits", "vx_forward_max", 0.41),
        ("limits", "vx_back_max", 0.31), ("limits", "wz_max", 1.2),
    ]:
        with pytest.raises(ConfigError):
            Config.from_dict({section: {key: value}})
    with pytest.raises(ConfigError):
        Config.from_dict({"limits": {"no_such_key": 1}})
    assert Config.from_dict({"limits": {"vx_forward_max": 0.2}}).limits.vx_forward_max == 0.2


def test_keepalive_is_the_bridges_job_at_thirty_hertz():
    async def go():
        rig = Rig(no_kick())
        await rig.duck.move(0.3, 0.5, 1.0, wait=False)   # the brain says it once
        await rig.run(1.0)
        times = [t for t, _, _ in rig.nonzero()]
        assert 29 <= len(times) <= 31
        gaps = [b - a for a, b in zip(times, times[1:])]
        assert max(gaps) < 0.05                          # far inside the robot's 500 ms deadman
        assert all((vx, wz) == (0.3, 0.5) for _, vx, wz in rig.nonzero())
    run(go())


def test_a_waited_move_returns_when_it_is_over():
    async def go():
        rig = Rig(no_kick())
        task = asyncio.create_task(rig.duck.move(0.3, 0.0, 0.5))
        await rig.run(0.4)
        assert not task.done()
        await rig.run(0.2)
        result = await task
        assert result.ok and result.message == "completed" and result.state["status"] == "IDLE"
    run(go())


# ── caps and bad numbers ──────────────────────────────────────────────────────
def test_speed_is_capped():
    cfg = Config()
    assert clamp_move(5.0, -5.0, 1.0, cfg)[:2] == (0.4, -1.0)
    assert clamp_move(-5.0, 5.0, 1.0, cfg)[:2] == (-0.3, 1.0)
    assert clamp_move(0.2, 0.3, 1.0, cfg) == (0.2, 0.3, 1.0, [])
    assert clamp_move(0.2, 0.3, 0.01, cfg)[2] == cfg.limits.min_duration_s

    async def go():
        rig = Rig(no_kick())
        await rig.duck.move(9.0, 9.0, 0.5, wait=False)
        assert rig.robot.twists[0][1:] == (0.4, 1.0)
    run(go())


@pytest.mark.parametrize("bad", [float("inf"), float("-inf"), float("nan"), "0.2", None, True])
def test_non_numbers_are_refused_not_sent(bad):
    async def go():
        rig = Rig()
        for args in [(bad, 0.0, 1.0), (0.2, bad, 1.0), (0.2, 0.0, bad)]:
            if args[2] is None:
                continue                       # an absent duration means "the default", which is fine
            result = await rig.duck.move(*args, wait=False)
            assert not result.ok and "rejected" in result.message
        assert not (await rig.duck.look(bad, 0.0, wait=False)).ok
        assert not (await rig.duck.mouth(bad)).ok
        assert not rig.robot.twists and not rig.robot.heads and not rig.robot.mouths
    run(go())


# ── stop ──────────────────────────────────────────────────────────────────────
def test_stop_ends_a_move_at_once():
    async def go():
        rig = Rig(no_kick())
        waiting = asyncio.create_task(rig.duck.move(0.3, 0.0, 2.0))
        await rig.run(0.5)
        sent = len(rig.nonzero())
        result = await rig.duck.stop()
        assert result.ok and result.state["status"] == "IDLE"
        assert len(rig.robot.halts) == 1
        outcome = await waiting
        assert not outcome.ok and outcome.message == "stopped"
        await rig.run(2.0)
        assert len(rig.nonzero()) == sent                # the stopped move never resumes
        assert rig.duck.get_state()["last_command"]["action"] == "STOP"   # the stop stays on top
    run(go())


def test_stop_works_with_nothing_moving_and_with_no_link():
    async def go():
        rig = Rig()
        rig.robot.set(connected=False)
        assert (await rig.duck.stop()).ok
        assert len(rig.robot.halts) == 1
    run(go())


def test_stop_closes_the_mouth():
    async def go():
        rig = Rig()
        await rig.duck.mouth(1.0)
        await rig.duck.stop()
        assert rig.robot.mouths == [1.0, 0.0]
    run(go())


# ── silence ───────────────────────────────────────────────────────────────────
def test_nothing_happens_without_a_command():
    async def go():
        rig = Rig()
        await rig.run(20.0)
        assert not rig.robot.twists and not rig.robot.heads and not rig.robot.done and not rig.robot.mouths
        assert rig.robot.keepalives > 0                  # only the neutral keepalive
    run(go())


def test_gaze_is_held_only_while_the_brain_is_present():
    async def go():
        rig = Rig()
        await rig.duck.look(20.0, 10.0, wait=False)
        yaw, pitch = rig.robot.heads[0][1:]
        assert yaw == pytest.approx(math.radians(20.0))
        assert pitch == pytest.approx(-math.radians(10.0))   # the robot's pitch is positive downwards
        await rig.run(4.5)
        refreshed = len(rig.robot.heads)
        assert refreshed >= 4                            # resent about once a second
        await rig.run(10.0)                              # the brain goes quiet for more than 5 s
        assert len(rig.robot.heads) <= refreshed + 1
        assert rig.duck.get_state()["head"]["held"] is False
    run(go())


def test_head_angles_are_clamped():
    async def go():
        rig = Rig()
        result = await rig.duck.look(400.0, 80.0, wait=False)
        assert result.ok and len(result.clamped) == 2
        assert rig.duck.get_state()["head"] == {"yaw_deg": 90.0, "pitch_deg": 35.0, "held": True}
    run(go())


# ── when the robot is not fit to move ─────────────────────────────────────────
@pytest.mark.parametrize(
    "change, word",
    [
        ({"connected": False}, "no link"), ({"age_s": 5.0}, "stale"), ({"age_s": None}, "stale"),
        ({"fallen": True}, "fallen"), ({"limp": True}, "fallen"), ({"autonomous": True}, "autonomous"),
        ({"policy": "sit"}, "sitting"), ({"policy": "held"}, "not driving"), ({"policy": "ground_pick"}, "busy"),
    ],
)
def test_moves_are_refused_when(change, word):
    async def go():
        rig = Rig()
        rig.robot.set(**change)
        result = await rig.duck.move(0.3, 0.0, 1.0, wait=False)
        assert not result.ok and word in result.message
        assert not rig.robot.twists
    run(go())


def test_a_fall_or_a_lost_link_ends_the_move():
    for change in ({"fallen": True}, {"connected": False}, {"age_s": 3.0}):
        async def go(change=change):
            rig = Rig(no_kick())
            waiting = asyncio.create_task(rig.duck.move(0.3, 0.0, 2.0))
            await rig.run(0.3)
            rig.robot.set(**change)
            await rig.run(0.1)
            outcome = await waiting
            assert not outcome.ok and outcome.message.startswith("aborted")
            assert rig.robot.halts
            sent = len(rig.nonzero())
            await rig.run(2.0)
            assert len(rig.nonzero()) == sent
        run(go())


def test_a_failing_link_ends_the_move():
    async def go():
        rig = Rig(no_kick())
        await rig.duck.move(0.3, 0.0, 2.0, wait=False)
        rig.robot.fail_sends = True
        await rig.run(0.1)
        assert rig.duck.get_state()["status"] == "IDLE" and rig.robot.halts
    run(go())


def test_a_stalled_bridge_does_not_resume_the_move():
    async def go():
        rig = Rig(no_kick())
        await rig.duck.move(0.3, 0.0, 2.0, wait=False)
        await rig.run(0.2)
        sent = len(rig.nonzero())
        rig.clock.now += 0.8                 # the event loop hangs; the robot's own deadman has stopped it
        await rig.duck.tick()
        assert rig.duck.get_state()["status"] == "IDLE"
        assert len(rig.nonzero()) == sent and rig.robot.halts
    run(go())


# ── replacing, kicking ────────────────────────────────────────────────────────
def test_a_new_move_replaces_the_old_one_and_resets_the_clock():
    async def go():
        rig = Rig(no_kick())
        first = asyncio.create_task(rig.duck.move(0.3, 0.0, 2.0))
        await rig.run(1.5)
        await rig.duck.move(0.0, 0.8, 1.0, wait=False)
        assert (await first).message == "replaced by a newer command"
        await rig.run(0.5)
        assert rig.robot.twists[-1][1:] == (0.0, 0.8)
        await rig.run(0.6)
        assert rig.duck.get_state()["status"] == "IDLE"
        assert rig.nonzero()[-1][0] - 100.0 <= 2.5 + 1e-6
    run(go())


def test_kick_plans():
    cfg = Config()
    k = cfg.kick
    # Fast enough already, or the gait is running: sent as asked.
    assert [(p.vx, p.wz, p.duration_s) for p in plan_phases(0.3, 0.0, 1.0, False, cfg)[0]] == [(0.3, 0.0, 1.0)]
    assert len(plan_phases(-0.3, 0.0, 1.0, True, cfg)[0]) == 1
    # Slow forward from standing: the kick is the first part of the same walk.
    phases, note = plan_phases(0.1, 0.0, 1.0, False, cfg)
    assert [(p.vx, p.duration_s) for p in phases] == [(k.vx, k.duration_s), (0.1, pytest.approx(1.0 - k.duration_s))]
    assert note
    # Backwards and turning: the kick comes first, and the total never passes the cap.
    for vx, wz in ((-0.3, 0.0), (0.0, 0.8)):
        phases, _ = plan_phases(vx, wz, 2.0, False, cfg)
        assert phases[0].vx == k.vx and phases[0].wz == wz and phases[1].vx == vx
        assert sum(p.duration_s for p in phases) <= cfg.limits.max_duration_s + 1e-9
    # A kick is itself capped.
    cfg.limits.vx_forward_max = 0.25
    assert plan_phases(0.0, 0.8, 1.0, False, cfg)[0][0].vx == 0.25
    cfg.limits.vx_forward_max = 0.1          # too slow to start a gait: no kick at all
    assert len(plan_phases(0.0, 0.8, 1.0, False, cfg)[0]) == 1


def test_a_kicked_move_still_ends_inside_the_cap():
    async def go():
        rig = Rig()
        await rig.duck.move(-0.3, 0.0, 2.0, wait=False)
        assert rig.robot.twists[0][1] == rig.cfg.kick.vx
        await rig.run(2.2)
        assert rig.duck.get_state()["status"] == "IDLE"
        assert rig.nonzero()[-1][0] - 100.0 <= 2.0 + 1e-6
        assert rig.nonzero()[-1][1] == -0.3
        assert max(vx for _, vx, _ in rig.robot.twists) <= rig.cfg.limits.vx_forward_max
    run(go())


# ── skills ────────────────────────────────────────────────────────────────────
def test_skills():
    async def go():
        rig = Rig()
        assert not (await rig.duck.do_skill("rm -rf /", wait=False)).ok and not rig.robot.done
        rig.robot.do_result = DoResult(False, "no skill named x")
        refused = await rig.duck.do_skill("x", wait=False)
        assert not refused.ok and "no skill named x" in refused.message
        rig.robot.do_result = DoResult(True)
        await rig.duck.move(0.3, 0.0, 2.0, wait=False)
        started = await rig.duck.do_skill("yes", wait=False)
        assert started.ok and rig.robot.halts                 # the walk was ended first
        assert started.state["status"] == "BUSY"
        assert not (await rig.duck.move(0.3, 0.0, 1.0, wait=False)).ok
        assert not (await rig.duck.do_skill("yes", wait=False)).ok
        stop = await rig.duck.stop()
        assert "cannot be interrupted" in stop.message
    run(go())


def test_skill_names_come_from_the_robot():
    async def go():
        rig = Rig()
        assert [s.name for s in await rig.duck.list_skills()] == ["sit_toggle", "ground_pick", "yes"]
    run(go())


# ── text commands ─────────────────────────────────────────────────────────────
def test_text_commands():
    async def go():
        rig = Rig(no_kick())
        d = rig.cfg.defaults
        task = asyncio.create_task(run_command(rig.duck, "fwd 0.2 1.0"))
        await asyncio.sleep(0)
        assert rig.robot.twists[-1][1:] == (0.2, 0.0)
        await rig.run(1.1)
        assert (await task).ok
        for text, twist in [("fwd", (d.forward_vx, 0.0)), ("back", (-d.back_vx, 0.0)), ("left", (0.0, d.turn_wz)), ("right 0.5", (0.0, -0.5)), ("move 0.1 -0.2 0.5", (0.1, -0.2))]:
            task = asyncio.create_task(run_command(rig.duck, text))
            await asyncio.sleep(0)
            assert rig.robot.twists[-1][1:] == twist, text
            await rig.duck.stop()
            await task
        for bad in ["", "fly", "fwd fast", "move 1", "look 1", "mouth", "do", "fwd 1 2 3"]:
            with pytest.raises(CommandError):
                await run_command(rig.duck, bad)
        assert (await run_command(rig.duck, "stop")).ok
        assert (await run_command(rig.duck, "state"))["status"] == "IDLE"
    run(go())
