"""The safety layer, and the DuckLink every brain talks to.

Nothing above this file can make the robot move for longer than `limits.max_duration_s`, faster than
the caps, or with a number that is not a number. The upper layers ask; this file owns time.

    move(vx, wz, duration_s)   look(yaw_deg, pitch_deg)   mouth(opening)   do_skill(name)
    list_skills()              stop()                     get_frame()      get_state()

Conventions at this boundary: vx in m/s (forward positive), wz in rad/s (left positive), head angles
in degrees with yaw positive to the left and pitch positive **up**.
"""
from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from dataclasses import dataclass, field
from typing import Callable

from .backends.base import Backend, Frame, SkillInfo, Snapshot, Unsupported
from .config import Config

log = logging.getLogger("duck_bridge.controller")

# A tick this late means the event loop stalled; whatever was moving is ended rather than resumed.
STALL_S = 0.3
# stop() and the keepalive loop never wait longer than this for the zero command to leave.
HALT_TIMEOUT_S = 0.25
CLOSED = "rejected: the bridge is shutting down"
SKILL_NAME = re.compile(r"^[A-Za-z0-9_:\-]{1,64}$")
# Policy labels under which the robot is on its feet and takes a walking intent.
WALKING_LABELS = ("walk", "stand")
STEADY_LABELS = ("walk", "stand", "sit")
NOT_DRIVING_LABELS = ("held", "homing", "rest", "limp_fall", "limp_pose")
SIT_SETTLE_S = 2.0
SKILL_LABEL_WAIT_S = 0.6
SKILL_SETTLE_S = 0.8
SKILL_TIMEOUT_S = 20.0
DEFAULT_SKILL_S = 3.0


@dataclass
class ActionResult:
    ok: bool
    action: str
    message: str
    clamped: list[str] = field(default_factory=list)
    state: dict | None = None

    def to_dict(self) -> dict:
        return {"ok": self.ok, "action": self.action, "message": self.message, "clamped": self.clamped, "state": self.state}


@dataclass(frozen=True)
class Phase:
    vx: float
    wz: float
    duration_s: float


@dataclass
class Motion:
    label: str
    phases: list[Phase]
    started: float
    done: asyncio.Future

    @property
    def end(self) -> float:
        return self.started + sum(p.duration_s for p in self.phases)

    def twist_at(self, now: float) -> tuple[float, float]:
        elapsed = now - self.started
        for phase in self.phases:
            if elapsed < phase.duration_s:
                return phase.vx, phase.wz
            elapsed -= phase.duration_s
        return 0.0, 0.0


def number(name: str, value: object) -> float:
    """`value` as a finite float, or ValueError. Nothing else may reach the robot as a number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} is not a number")
    try:
        out = float(value)
    except OverflowError:  # an int too large for a float, as JSON can carry
        raise ValueError(f"{name} is out of range") from None
    if not math.isfinite(out):
        raise ValueError(f"{name} is not a finite number")
    return out


def clamp_move(vx: float, wz: float, duration_s: float, cfg: Config, limits=None) -> tuple[float, float, float, list[str]]:
    """Bring a request inside the caps, saying what was changed. Raises ValueError on a non-number."""
    vx, wz, duration_s = number("vx", vx), number("wz", wz), number("duration_s", duration_s)
    if duration_s <= 0:
        raise ValueError("duration_s must be above zero")
    lim = limits or cfg.limits
    notes: list[str] = []
    if vx > lim.vx_forward_max:
        notes.append(f"vx {vx:g} -> {lim.vx_forward_max:g} m/s")
        vx = lim.vx_forward_max
    elif vx < -lim.vx_back_max:
        notes.append(f"vx {vx:g} -> {-lim.vx_back_max:g} m/s")
        vx = -lim.vx_back_max
    if abs(wz) > lim.wz_max:
        capped = math.copysign(lim.wz_max, wz)
        notes.append(f"wz {wz:g} -> {capped:g} rad/s")
        wz = capped
    if duration_s > lim.max_duration_s:
        notes.append(f"duration {duration_s:g} -> {lim.max_duration_s:g} s")
        duration_s = lim.max_duration_s
    elif duration_s < lim.min_duration_s:
        notes.append(f"duration {duration_s:g} -> {lim.min_duration_s:g} s")
        duration_s = lim.min_duration_s
    return vx, wz, duration_s, notes


def plan_phases(vx: float, wz: float, duration_s: float, gait_running: bool, cfg: Config, limits=None) -> tuple[list[Phase], str | None]:
    """Turn one already-clamped request into what is actually sent, kick included.

    A standing duck does not start walking backwards, turning on the spot, or walking slowly. The kick
    is a short forward walk that gets the gait going first. It never exceeds the caps, and the whole
    plan never exceeds `max_duration_s`. `limits` are the caps that apply to this call (the lower,
    public set for commands from the internet): the kick obeys them like everything else.
    """
    kick, lim = cfg.kick, limits or cfg.limits
    if not kick.enabled or gait_running or vx >= kick.min_start_vx:
        return [Phase(vx, wz, duration_s)], None
    kick_vx = min(kick.vx, lim.vx_forward_max)
    if kick_vx < kick.min_start_vx or kick.duration_s >= lim.max_duration_s:
        return [Phase(vx, wz, duration_s)], None  # a kick that could not start the gait is no kick
    if vx > 0:
        # Slow forward: the kick is the first part of the same walk.
        first = min(kick.duration_s, duration_s)
        phases = [Phase(kick_vx, wz, first)]
        if duration_s - first > 1e-9:
            phases.append(Phase(vx, wz, duration_s - first))
        return phases, f"started at {kick_vx:g} m/s for {first:g} s"
    # Backwards or turning on the spot: the kick comes first and what was asked for follows.
    rest = min(duration_s, lim.max_duration_s - kick.duration_s)
    return (
        [Phase(kick_vx, wz, kick.duration_s), Phase(vx, wz, rest)],
        f"kick: forward {kick_vx:g} m/s for {kick.duration_s:g} s, then {rest:g} s as asked",
    )


class Controller:
    def __init__(self, backend: Backend, cfg: Config, clock: Callable[[], float] = time.monotonic):
        self.backend = backend
        self.cfg = cfg
        self._clock = clock
        self._motion: Motion | None = None
        self._last_motion_end = -math.inf
        self._last_command_at: float | None = None
        self._last_tick: float | None = None
        self._head_deg = (0.0, 0.0)
        self._head_held = False
        self._head_sent_at = -math.inf
        self._mouth = 0.0
        self._skill: dict | None = None
        self._skill_task: asyncio.Task | None = None
        self._skill_seconds: dict[str, float | None] = {}
        self._last: dict | None = None
        self._seq = 0
        self._last_seq = -1
        self._loop_task: asyncio.Task | None = None
        self._stop_gen = 0
        self._closed = False
        self._tick_error: str | None = None

    # ── lifecycle ─────────────────────────────────────────────────────────────
    async def start(self, run_loop: bool = True) -> None:
        await self.backend.connect()
        if run_loop:
            self._loop_task = asyncio.create_task(self._loop(), name="duck-keepalive")

    def refuse_new(self) -> None:
        """From here on every command but stop is refused. close() does this too; the app calls it
        first, so that nothing can start while the rest of it is taken down."""
        self._closed = True

    async def close(self) -> None:
        # From here on every command is refused, so nothing can start behind the last stop.
        self._closed = True
        try:
            await self.stop("shutdown")
        finally:
            if self._loop_task:
                self._loop_task.cancel()
                try:
                    await self._loop_task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
            if self._skill_task:
                self._skill_task.cancel()
            try:
                await self._halt()  # the last word on the wire is a zero, after the loop is gone
            finally:
                await self.backend.close()

    async def _loop(self) -> None:
        period = 1.0 / self.cfg.safety.keepalive_hz
        due = self._clock()
        while True:
            try:
                await self.tick()
                self._tick_error = None
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - the loop must outlive any one bad tick
                self._tick_error = str(exc)
                log.exception("tick failed")
            due += period
            delay = due - self._clock()
            if delay < -period:
                due = self._clock()  # fell behind: start counting again rather than bursting
                delay = 0.0
            await asyncio.sleep(max(0.0, delay))

    # ── the clock ─────────────────────────────────────────────────────────────
    async def tick(self) -> None:
        """One keepalive step: refresh what is moving, end what is over, and nothing else."""
        now = self._clock()
        stalled = self._last_tick is not None and now - self._last_tick > STALL_S
        self._last_tick = now
        motion = self._motion
        if motion is not None:
            if stalled:
                await self._end_motion(motion, "aborted: the bridge stalled")
            elif now >= motion.end:
                await self._end_motion(motion, "completed")
            else:
                snap = self.backend.snapshot()
                reason = self._blocked(snap) or self._walk_blocked(snap)
                if reason:
                    await self._end_motion(motion, f"aborted: {reason}")
                else:
                    try:
                        await self.backend.set_twist(*motion.twist_at(now))
                    except Exception as exc:  # noqa: BLE001
                        await self._end_motion(motion, f"aborted: {exc}")
        if self._motion is None:
            await self.backend.keepalive()
        if self._head_held and self._idle(now):
            # Idle: the gaze is let go for good. Only a new look takes the head again, never a stop.
            self._head_held = False
        if self._head_held and now - self._head_sent_at >= self.cfg.head.hold_refresh_s:
            await self._send_head()

    def _idle(self, now: float) -> bool:
        return self._last_command_at is None or now - self._last_command_at > self.cfg.safety.idle_timeout_s

    async def _end_motion(self, motion: Motion, outcome: str) -> None:
        current = self._motion is motion
        if current:
            self._motion = None
            self._last_motion_end = self._clock()
        # Whoever waits on this move is released before anything is awaited: a cancelled caller
        # must not leave it hanging.
        if not motion.done.done():
            motion.done.set_result(outcome)
        if current:
            await self._halt()

    async def _halt(self) -> str | None:
        """Send the zero. Never raises and never waits long; returns what went wrong, if anything."""
        try:
            await asyncio.wait_for(self.backend.halt(), HALT_TIMEOUT_S)
        except asyncio.TimeoutError:
            problem = f"no room to send it within {HALT_TIMEOUT_S:g} s"
        except Exception as exc:  # noqa: BLE001
            problem = str(exc) or type(exc).__name__
        else:
            return None
        log.warning("the zero command did not go out (%s); the robot's own deadman has to stop it", problem)
        return problem

    # ── checks ────────────────────────────────────────────────────────────────
    def _blocked(self, snap: Snapshot) -> str | None:
        """Why the robot must not move now, or None. Checked to start a move and on every tick of one."""
        safety = self.cfg.safety
        if not snap.connected:
            return "no link to the robot"
        if snap.age_s is None or snap.age_s > safety.state_stale_s:
            return "the robot's state is stale"
        if snap.fallen or snap.limp:
            return "the robot has fallen"
        if snap.picked_up and safety.refuse_when_picked_up:
            return "the robot is picked up"
        if snap.autonomous and safety.refuse_when_autonomous:
            return "autonomous mode is on and would fight the bridge; turn it off first"
        return None

    def _walk_blocked(self, snap: Snapshot) -> str | None:
        if snap.policy in NOT_DRIVING_LABELS:
            return f"the policy is not driving (state: {snap.policy}); use enable first"
        if snap.policy == "sit":
            return "the robot is sitting; stand it up first (skill sit_toggle; T on the panel)"
        if snap.policy is not None and snap.policy not in WALKING_LABELS:
            return f"the robot is busy ({snap.policy})"
        return None

    def walk_refusal(self) -> str:
        """Why a walking move would be refused right now, or "". The same checks move() makes, so a
        panel that greys its walk keys by this agrees with what the controller does."""
        if self._closed:
            return CLOSED.removeprefix("rejected: ")
        if self._skill is not None:
            return f"the skill {self._skill['name']} is still running"
        snap = self.backend.snapshot()
        return self._blocked(snap) or self._walk_blocked(snap) or ""

    def skill_refusal(self) -> str:
        """Why do_skill() would refuse a skill right now, or "". The same checks do_skill() makes."""
        if self._closed:
            return CLOSED.removeprefix("rejected: ")
        if self._skill is not None:
            return f"the skill {self._skill['name']} is still running"
        snap = self.backend.snapshot()
        reason = self._blocked(snap)
        if reason is None and snap.policy in NOT_DRIVING_LABELS:
            reason = f"the policy is not driving (state: {snap.policy}); use enable first"
        return reason or ""

    # ── motion ────────────────────────────────────────────────────────────────
    async def move(self, vx: float, wz: float, duration_s: float | None = None, wait: bool = True, label: str | None = None, limits=None) -> ActionResult:
        """`limits` narrows the caps for this one call (commands from the internet); it cannot widen them,
        because it is only ever built by `Config.public_limits`."""
        if duration_s is None:
            duration_s = self.cfg.defaults.duration_s if limits is None else min(self.cfg.defaults.duration_s, limits.max_duration_s)
        action = label or f"move vx={vx} wz={wz} t={duration_s}"
        seq = self._begin()
        if self._closed:
            return self._done(False, action, CLOSED)
        try:
            # Zero velocity is a stop, and a stop is never refused: not for a bad duration, not for
            # the state the robot is in.
            if number("vx", vx) == 0.0 and number("wz", wz) == 0.0:
                await self.stop("zero move")
                return self._done(True, action, "zero velocity: stopped")
            vx, wz, duration_s, clamped = clamp_move(vx, wz, duration_s, self.cfg, limits)
        except ValueError as exc:
            return self._done(False, action, f"rejected: {exc}")
        if self._skill is not None:
            return self._done(False, action, f"rejected: the skill {self._skill['name']} is still running", clamped)
        snap = self.backend.snapshot()
        reason = self._blocked(snap) or self._walk_blocked(snap)
        if reason:
            return self._done(False, action, f"rejected: {reason}", clamped)

        now = self._clock()
        previous = self._motion
        gait_running = previous is not None or now - self._last_motion_end <= self.cfg.kick.gait_memory_s
        phases, note = plan_phases(vx, wz, duration_s, gait_running, self.cfg, limits)
        motion = Motion(action, phases, now, asyncio.get_running_loop().create_future())
        self._motion = motion
        self._last_command_at = now
        if previous is not None and not previous.done.done():
            previous.done.set_result("replaced by a newer command")
        try:
            await self.backend.set_twist(*motion.twist_at(now))
        except Exception as exc:  # noqa: BLE001
            await self._end_motion(motion, f"aborted: {exc}")
        if not wait:
            return self._done(True, action, "started" + (f" ({note})" if note else ""), clamped)
        outcome = await asyncio.shield(motion.done)
        message = outcome + (f" ({note})" if note and outcome == "completed" else "")
        return self._done(outcome == "completed", action, message, clamped, seq)

    async def stop(self, reason: str = "STOP") -> ActionResult:
        """Zero the velocity now. Always available, never waits for anything but the send itself.

        This is not an emergency stop: the policy keeps balancing, and a skill that has started runs
        to its end. It ends whatever the bridge was sending and tells the robot to stand still.
        """
        now = self._clock()
        self._stop_gen += 1  # a skill request still on its way out sees this and gives up
        motion, self._motion = self._motion, None
        self._last_command_at = now
        if motion is not None:
            self._last_motion_end = now
            if not motion.done.done():
                motion.done.set_result("stopped")
        problem = await self._halt()
        if self.cfg.safety.stop_closes_mouth and self._mouth > 0.0:
            self._mouth = 0.0
            try:
                await self.backend.set_mouth(0.0)
            except Exception:  # noqa: BLE001 - the stop itself already went out
                pass
        message = "velocity zeroed"
        if problem:
            message = f"the bridge stopped sending, but the zero command did not go out ({problem}); the robot's deadman stops it within 0.5 s"
        if self._skill is not None and self._skill.get("pending"):
            message += f"; the skill {self._skill['name']} was on its way out and is cancelled if it had not left"
        elif self._skill is not None:
            message += f"; the skill {self._skill['name']} cannot be interrupted and will finish"
        return self._done(True, reason, message)

    # ── head and mouth ────────────────────────────────────────────────────────
    async def look(self, yaw_deg: float, pitch_deg: float, wait: bool = True) -> ActionResult:
        action = f"look yaw={yaw_deg} pitch={pitch_deg}"
        if self._closed:
            return self._done(False, action, CLOSED)
        try:
            yaw_deg, pitch_deg = number("yaw", yaw_deg), number("pitch", pitch_deg)
        except ValueError as exc:
            return self._done(False, action, f"rejected: {exc}")
        head = self.cfg.head
        clamped: list[str] = []
        yaw = max(-head.yaw_limit_deg, min(head.yaw_limit_deg, yaw_deg))
        pitch = max(-head.pitch_down_limit_deg, min(head.pitch_up_limit_deg, pitch_deg))
        if yaw != yaw_deg:
            clamped.append(f"yaw {yaw_deg:g} -> {yaw:g} deg")
        if pitch != pitch_deg:
            clamped.append(f"pitch {pitch_deg:g} -> {pitch:g} deg")
        snap = self.backend.snapshot()
        if not snap.connected:
            return self._done(False, action, "rejected: no link to the robot", clamped)
        self._head_deg = (yaw, pitch)
        self._head_held = True
        self._last_command_at = self._clock()
        try:
            await self._send_head()
        except Unsupported as exc:
            self._head_held = False
            return self._done(False, action, f"rejected: {exc}", clamped)
        except Exception as exc:  # noqa: BLE001
            return self._done(False, action, f"failed: {exc}", clamped)
        seq = self._begin()
        if wait:
            await asyncio.sleep(0.5)
        return self._done(True, action, f"looking yaw {yaw:g} deg, pitch {pitch:g} deg", clamped, seq)

    async def look_by(self, dyaw_deg: float, dpitch_deg: float, wait: bool = True) -> ActionResult:
        yaw, pitch = self._head_deg
        try:
            return await self.look(yaw + number("yaw", dyaw_deg), pitch + number("pitch", dpitch_deg), wait)
        except ValueError as exc:
            return self._done(False, "look", f"rejected: {exc}")

    async def _send_head(self) -> None:
        yaw, pitch = self._head_deg
        self._head_sent_at = self._clock()
        # The robot's head pitch is positive downwards; this boundary's is positive upwards.
        await self.backend.set_head(math.radians(yaw), -math.radians(pitch))

    async def mouth(self, opening: float) -> ActionResult:
        action = f"mouth {opening}"
        if self._closed:
            return self._done(False, action, CLOSED)
        try:
            value = max(0.0, min(1.0, number("opening", opening)))
        except ValueError as exc:
            return self._done(False, action, f"rejected: {exc}")
        self._last_command_at = self._clock()
        try:
            await self.backend.set_mouth(value)
        except Unsupported as exc:
            return self._done(False, action, f"rejected: {exc}")
        except Exception as exc:  # noqa: BLE001
            return self._done(False, action, f"failed: {exc}")
        self._mouth = value
        return self._done(True, action, "mouth open" if value > 0 else "mouth closed")

    # ── skills ────────────────────────────────────────────────────────────────
    async def enable(self) -> ActionResult:
        """Start the policy (the gamepad's Start). The robot stands up if it was limp."""
        if self._closed:
            return self._done(False, "enable", CLOSED)
        self._last_command_at = self._clock()
        try:
            result = await self.backend.enable()
        except Unsupported as exc:
            return self._done(False, "enable", f"rejected: {exc}")
        except Exception as exc:  # noqa: BLE001
            return self._done(False, "enable", f"failed: {exc}")
        return self._done(result.accepted, "enable", result.reason or ("enabled" if result.accepted else "refused"))

    async def list_skills(self) -> list[SkillInfo]:
        try:
            skills = await self.backend.skills()
        except Exception as exc:  # noqa: BLE001
            log.warning("could not list skills: %s", exc)
            return []
        self._skill_seconds = {s.name: s.duration_s for s in skills}
        return skills

    async def do_skill(self, name: str, wait: bool = True) -> ActionResult:
        action = f"do {name}"
        seq = self._begin()
        if not isinstance(name, str) or not SKILL_NAME.match(name):
            return self._done(False, "do", "rejected: not a skill name")
        if self._closed:
            return self._done(False, action, CLOSED)
        if self._skill is not None:
            return self._done(False, action, f"rejected: the skill {self._skill['name']} is still running")
        snap = self.backend.snapshot()
        reason = self._blocked(snap)
        if reason is None and snap.policy in NOT_DRIVING_LABELS:
            reason = f"the policy is not driving (state: {snap.policy}); use enable first"
        if reason:
            return self._done(False, action, f"rejected: {reason}")
        # From here to the end no move and no other skill gets in: the claim is made before the
        # first await, and a stop in between calls the whole thing off.
        claim = {"name": name, "started": self._clock(), "pending": True}
        self._skill = claim
        gen = self._stop_gen
        self._last_command_at = self._clock()
        try:
            if self._motion is not None:
                await self._end_motion(self._motion, "replaced by a skill")
            if name not in self._skill_seconds:
                await self.list_skills()
            if self._stop_gen != gen:
                return self._done(False, action, "cancelled by stop before it was sent", seq=seq)
            result = await self.backend.do(name)
        except Unsupported as exc:
            return self._done(False, action, f"rejected: {exc}")
        except Exception as exc:  # noqa: BLE001
            return self._done(False, action, f"failed: {exc}")
        finally:
            if self._skill is claim:
                self._skill = None  # taken again below once the robot has accepted
        if not result.accepted:
            return self._done(False, action, f"refused by the robot: {result.reason or 'no reason given'}", seq=seq)
        if self._skill is not None:  # cannot happen while the claim held; never run two watchers
            return self._done(True, action, "started")
        claim["pending"] = False
        claim["started"] = self._clock()
        self._skill = claim
        if self._motion is not None:
            await self._end_motion(self._motion, "replaced by a skill")
        task = asyncio.create_task(self._watch_skill(claim, snap.policy), name=f"skill-{name}")
        self._skill_task = task
        if not wait:
            return self._done(True, action, "started")
        how = await asyncio.shield(task)
        return self._done(True, action, how, seq=seq)

    async def _watch_skill(self, claim: dict, before: str | None) -> str:
        """Wait until the robot is done with the skill. Emotions leave no trace in the state; others do."""
        name = claim["name"]
        started = self._clock()
        try:
            label = before
            while self._clock() - started < SKILL_LABEL_WAIT_S:
                await asyncio.sleep(0.05)
                label = self.backend.snapshot().policy
                if label != before:
                    break
            if label != before and label not in STEADY_LABELS:
                while self._clock() - started < SKILL_TIMEOUT_S:
                    await asyncio.sleep(0.05)
                    label = self.backend.snapshot().policy
                    if label in STEADY_LABELS:
                        took = self._clock() - started
                        # The label changes back before the body has come to rest (a roll ends
                        # tilted). Nothing else is let in until it has had time to settle.
                        await asyncio.sleep(SKILL_SETTLE_S)
                        return f"finished in {took:.1f} s (now {label})"
                return f"still {label} after {SKILL_TIMEOUT_S:g} s; giving up waiting"
            if label != before and label == "sit":
                await asyncio.sleep(SIT_SETTLE_S)
                return "sitting"
            seconds = self._skill_seconds.get(name) or DEFAULT_SKILL_S
            await asyncio.sleep(max(0.0, seconds - (self._clock() - started)))
            return f"finished ({seconds:g} s)"
        finally:
            if self._skill is claim:
                self._skill = None

    # ── observation ───────────────────────────────────────────────────────────
    async def get_frame(self) -> Frame | None:
        try:
            return await self.backend.frame()
        except Exception as exc:  # noqa: BLE001
            log.warning("no frame: %s", exc)
            return None

    def get_tof(self) -> dict | None:
        return self.backend.tof()

    def status(self, snap: Snapshot | None = None) -> str:
        snap = snap or self.backend.snapshot()
        if not snap.connected or snap.age_s is None or snap.age_s > self.cfg.safety.state_stale_s:
            return "OFFLINE"
        if snap.fallen or snap.limp:
            return "FALLEN"
        if self._motion is not None:
            return "MOVING"
        if self._skill is not None or (snap.policy not in STEADY_LABELS and snap.policy not in NOT_DRIVING_LABELS and snap.policy is not None):
            return "BUSY"
        if snap.picked_up or snap.policy == "held":
            return "HELD"
        if snap.policy in NOT_DRIVING_LABELS:
            return "DISABLED"
        if snap.policy == "sit":
            return "SITTING"
        return "IDLE"

    def get_state(self) -> dict:
        now = self._clock()
        snap = self.backend.snapshot()
        motion = self._motion
        warnings: list[str] = []
        if snap.autonomous:
            warnings.append("autonomous mode is on")
        if snap.battery_pct is not None and snap.battery_pct < 15:
            warnings.append("battery critical")
        elif snap.battery_pct is not None and snap.battery_pct < 30:
            warnings.append("battery low")
        if snap.healthy is False:
            warnings.append(f"robot unhealthy: {snap.detail or 'no reason given'}")
        if self.backend.cannot_see:
            warnings.append(f"this link cannot see: {', '.join(self.backend.cannot_see)}")
        if self._tick_error:
            warnings.append(f"bridge error: {self._tick_error}")
        last = None
        if self._last is not None:
            last = {**{k: v for k, v in self._last.items() if k != "at"}, "age_s": round(now - self._last["at"], 2)}
        return {
            "status": self.status(snap),
            "connected": snap.connected,
            "backend": self.backend.name,
            "policy": snap.policy,
            "fallen": snap.fallen or snap.limp,
            "picked_up": snap.picked_up,
            "autonomous": snap.autonomous,
            "battery_pct": None if snap.battery_pct is None else round(snap.battery_pct, 1),
            "battery_v": snap.battery_v,
            "link_rtt_ms": None if snap.rtt_ms is None else round(snap.rtt_ms, 1),
            "state_age_s": None if snap.age_s is None else round(snap.age_s, 2),
            "moving": None if motion is None else {
                "action": motion.label,
                "remaining_s": round(max(0.0, motion.end - now), 2),
                "twist": list(motion.twist_at(now)),
            },
            "skill": None if self._skill is None else self._skill["name"],
            "head": {"yaw_deg": self._head_deg[0], "pitch_deg": self._head_deg[1], "held": self._head_held and not self._idle(now)},
            "mouth": self._mouth,
            "last_command": last,
            "warnings": warnings,
            "detail": snap.detail,
        }

    def _begin(self) -> int:
        self._seq += 1
        return self._seq

    def _done(self, ok: bool, action: str, message: str, clamped: list[str] | None = None, seq: int | None = None) -> ActionResult:
        # A command that waited (a move, a skill) reports when it ends. If something newer was issued
        # meanwhile — a STOP above all — that stays the last command shown.
        if seq is None:
            seq = self._begin()
        if seq >= self._last_seq:
            self._last_seq = seq
            self._last = {"action": action, "ok": ok, "message": message, "at": self._clock()}
        return ActionResult(ok, action, message, clamped or [], self.get_state())
