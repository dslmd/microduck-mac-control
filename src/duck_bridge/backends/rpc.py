"""The JSON-RPC intent backend: robotd's own vocabulary, over whichever channel reaches it.

In simulation that is robotd's unix socket. On a robot it will be the WebRTC `control` datachannel,
which carries the same objects; only the channel opener changes.
"""
from __future__ import annotations

import asyncio
import logging
import math
import os
import time

from ..frames import FrameSource
from ..jsonrpc import JsonRpcClient, NotConnected, Opener, RpcError, UnixLineChannel
from .base import Backend, DoResult, Frame, SkillInfo, Snapshot

log = logging.getLogger("duck_bridge.rpc")

API_VERSION = 79
CLIENT_NAME = "duck-bridge"
STATE_HZ = 10
HEALTH_EVERY_S = 2.0

# Seconds to the last keyframe of each emotion shipped in robotd/emotions. An emotion does not change
# the robot's policy label while it plays, so its length is the only way to know it has finished.
EMOTION_SECONDS = {
    "yes": 1.4, "yes_fast": 1.4, "no": 1.7, "mmh": 1.9, "defiant": 2.1, "angry": 2.5, "impatient": 2.5,
    "mock": 2.5, "curious": 2.9, "laugh": 2.9, "excited": 3.3, "sad": 7.5, "devastated": 8.5,
}
BUILTIN_SECONDS = {"ground_pick": 3.0, "sit_toggle": 2.0}


class RpcBackend(Backend):
    name = "rpc"

    def __init__(self, robot: Opener, tof: Opener | None = None, frames: FrameSource | None = None):
        self._rpc = JsonRpcClient(robot, self._hello, name="robotd")
        self._rpc.on("robot.state", self._on_state)
        self._tof_rpc = JsonRpcClient(tof, self._tof_hello, name="tofd") if tof else None
        if self._tof_rpc:
            self._tof_rpc.on("tof.frame", self._on_tof)
        self._frames = frames
        self._state: dict | None = None
        self._state_at = 0.0
        self._health: dict | None = None
        self._mode: dict | None = None
        self._rtt_ms: float | None = None
        self._ack_skills: list[str] = []
        self._tof: dict | None = None
        self._tof_at = 0.0
        self._poller: asyncio.Task | None = None
        self._stops: set[asyncio.Task] = set()

    @classmethod
    def for_sim(cls, state_dir: str, duck: str, frames: FrameSource | None = None) -> "RpcBackend":
        base = os.path.expanduser(state_dir)
        robot_path = os.path.join(base, f"{duck}.sock")
        tof_path = os.path.join(base, f"{duck}-tof.sock")
        backend = cls(lambda: UnixLineChannel.open(robot_path), lambda: UnixLineChannel.open(tof_path), frames)
        backend.name = f"sim:{duck}"
        return backend

    # ── connection ────────────────────────────────────────────────────────────
    async def _hello(self, rpc: JsonRpcClient) -> None:
        await rpc.call("hello", {"api_version": API_VERSION, "client": CLIENT_NAME})
        ack = await rpc.call("robot.subscribe", {"hz": STATE_HZ}) or {}
        self._ack_skills = list(ack.get("skills") or [])

    async def _tof_hello(self, rpc: JsonRpcClient) -> None:
        await rpc.call("tof.stream", {})

    async def connect(self) -> None:
        await self._rpc.start()
        if self._tof_rpc:
            await self._tof_rpc.start(wait_s=0.5)
        if self._frames:
            await self._frames.start()
        self._poller = asyncio.create_task(self._poll(), name="robot-health")

    async def close(self) -> None:
        for task in list(self._stops):
            task.cancel()
        if self._poller:
            self._poller.cancel()
            try:
                await self._poller
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        if self._frames:
            await self._frames.close()
        if self._tof_rpc:
            await self._tof_rpc.close()
        await self._rpc.close()

    async def _poll(self) -> None:
        while True:
            if self._rpc.connected:
                try:
                    self._health, self._rtt_ms = await self._rpc.timed_call("robot.health", timeout=2.0)
                    self._mode = await self._rpc.call("robot.mode", timeout=2.0)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - this task must outlive a dropped link
                    log.debug("health poll: %s", exc)
                    self._rtt_ms = None
            else:
                # Nothing learnt before the link dropped is still known to be true.
                self._health, self._mode, self._rtt_ms = None, None, None
            await asyncio.sleep(HEALTH_EVERY_S)

    def _on_state(self, params: dict) -> None:
        self._state = params
        self._state_at = time.monotonic()

    def _on_tof(self, params: dict) -> None:
        self._tof = params
        self._tof_at = time.monotonic()

    # ── intents ───────────────────────────────────────────────────────────────
    async def set_twist(self, vx: float, wz: float) -> None:
        if not (math.isfinite(vx) and math.isfinite(wz)):
            raise ValueError("non-finite velocity")
        await self._rpc.notify("robot.move", {"vx": vx, "vy": 0.0, "vyaw": wz})

    async def halt(self) -> None:
        # The notification first: it needs no reply and is what actually stops the legs.
        # Its failure is the caller's to report: robotd's own deadman zeroes a twist nobody refreshes.
        await self._rpc.notify("robot.move", {"vx": 0.0, "vy": 0.0, "vyaw": 0.0})
        # robot.stop says the same thing a second way. Nobody waits for its answer: a stop that
        # blocks on a slow robot is not a stop, and it would stall the keepalive loop too.
        task = asyncio.create_task(self._confirm_stop(), name="robot-stop")
        self._stops.add(task)
        task.add_done_callback(self._stops.discard)

    async def _confirm_stop(self) -> None:
        try:
            await self._rpc.call("robot.stop", timeout=1.0)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("robot.stop was not acknowledged (%s)", exc)

    async def set_head(self, yaw: float, pitch: float) -> None:
        if not (math.isfinite(yaw) and math.isfinite(pitch)):
            raise ValueError("non-finite head angle")
        await self._rpc.notify("robot.head", {"neck_pitch": 0.0, "head_pitch": pitch, "head_yaw": yaw, "head_roll": 0.0})

    async def set_mouth(self, opening: float) -> None:
        if not math.isfinite(opening):
            raise ValueError("non-finite mouth opening")
        await self._rpc.notify("robot.mouth", {"open": max(0.0, min(1.0, opening))})

    async def enable(self) -> DoResult:
        result = await self._rpc.call("robot.enable", {"on": True}) or {}
        return DoResult(bool(result.get("accepted")), result.get("reason"))

    async def do(self, skill: str) -> DoResult:
        result = await self._rpc.call("robot.do", {"skill": skill}) or {}
        return DoResult(bool(result.get("accepted")), result.get("reason"))

    async def skills(self) -> list[SkillInfo]:
        found: dict[str, SkillInfo] = {}
        listing = await self._rpc.call("robot.skills") or {}
        for name in listing.get("built_in") or []:
            found[name] = SkillInfo(name, "builtin", BUILTIN_SECONDS.get(name))
        configured = set()
        for entry in listing.get("skills") or []:
            if entry.get("error"):
                continue
            name = entry["name"]
            configured.add(name)
            duration = float(entry.get("duration") or 0.0) + float(entry.get("unwind_s") or 0.0)
            found[name] = SkillInfo(name, "skill", duration or None)
        # The subscribe acknowledgement is the one list that also names the emotions.
        for name in self._ack_skills:
            if name not in found:
                found[name] = SkillInfo(name, "emotion", EMOTION_SECONDS.get(name))
        return list(found.values())

    async def frame(self) -> Frame | None:
        return await self._frames.frame() if self._frames else None

    def tof(self) -> dict | None:
        if self._tof is None:
            return None
        return {
            "rows": self._tof.get("rows", 8),
            "cols": self._tof.get("cols", 8),
            "distance_mm": self._tof.get("distance_mm"),
            "status": self._tof.get("status"),
            "age_s": round(time.monotonic() - self._tof_at, 3),
        }

    def snapshot(self) -> Snapshot:
        state = self._state
        if state is None:
            return Snapshot(connected=self._rpc.connected, detail=self._rpc.last_error)
        safety = state.get("safety") or {}
        health = self._health or {}
        battery = health.get("battery") or {}
        move = state.get("move") or {}
        autonomous = bool(state.get("autonomous")) or bool((self._mode or {}).get("autonomous"))
        return Snapshot(
            connected=self._rpc.connected,
            age_s=time.monotonic() - self._state_at,
            policy=state.get("policy"),
            fallen=bool(safety.get("fallen")),
            limp=bool(safety.get("limp")),
            picked_up=bool(safety.get("picked_up")),
            autonomous=autonomous,
            battery_pct=battery.get("percent"),
            battery_v=battery.get("volts"),
            rtt_ms=self._rtt_ms,
            healthy=health.get("healthy"),
            detail=health.get("reason") or self._rpc.last_error,
            extra={
                "requested": move.get("requested"),
                "applied": move.get("applied"),
                "source": move.get("source"),
                "limited_by": move.get("limited_by") or [],
                "head": state.get("head"),
                "odom": state.get("odom"),
            },
        )
