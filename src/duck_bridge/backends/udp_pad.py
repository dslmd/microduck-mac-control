"""The UDP virtual pad backend: a gamepad nobody is holding.

A fallback. It needs `[netpad] enabled = true` set on the robot by hand (which also switches the
Bluetooth gamepad off), has no camera and no depth, cannot aim the head, and reaches only the six
skills bound to the pad's buttons. What it does have is a robot that stops by itself 300 ms after
the datagrams stop, and a status answer to every datagram.

The robot keeps which stick mode it is in to itself, so the D-pad's "drive" arrow is pressed once
on connecting. It also sits down about two seconds after the datagrams stop, which is why the
safety layer's tick calls `keepalive()` for as long as the bridge runs.
"""
from __future__ import annotations

import asyncio
import collections
import logging
import random
import time
from typing import Callable

from ..config import UdpPad
from . import wire
from .base import Backend, DoResult, SkillInfo, Snapshot, Unsupported
from .rpc import BUILTIN_SECONDS, EMOTION_SECONDS

log = logging.getLogger("duck_bridge.udp_pad")

TAP_FRAMES = 4          # a button is held this many datagrams so one lost datagram does not lose the press
SETTLE_FRAMES = 5       # the first datagram of a new client fires no buttons
LINK_SILENT_S = 0.5


class UdpPadBackend(Backend):
    name = "udp-pad"
    cannot_see = ("autonomous mode", "roller mode", "soccer mode")

    def __init__(self, host: str, port: int, cfg: UdpPad, clock: Callable[[], float] = time.monotonic):
        self._addr = (host, port)
        self._cfg = cfg
        self._clock = clock
        self._transport: asyncio.DatagramTransport | None = None
        self._seq = random.getrandbits(32)
        self._t0 = clock()
        self._ly = self._rx = self._rt = 0.0
        self._setup: collections.deque[int] = collections.deque()   # sent first, never dropped
        self._script: collections.deque[int] = collections.deque()  # skill buttons; a stop empties it
        self._tap: dict | None = None
        self._sent: collections.OrderedDict[int, float] = collections.OrderedDict()
        self._status: wire.Status | None = None
        self._status_at: float | None = None
        self._report: dict | None = None
        self._report_at: float | None = None
        self._rtt_ms: float | None = None
        self._error: str | None = None
        self.name = f"udp-pad:{host}"

    async def connect(self) -> None:
        loop = asyncio.get_running_loop()
        # One socket for the bridge's whole life: the robot's lock is the source address and port.
        self._transport, _ = await loop.create_datagram_endpoint(lambda: _Protocol(self), remote_addr=self._addr)
        self._queue_setup()

    def _queue_setup(self) -> None:
        """Press the D-pad's "drive" arrow. The robot keeps its stick mode across clients, and in any
        other mode the same sticks pose the head or the body instead of walking."""
        self._setup.clear()
        self._setup.extend([0] * SETTLE_FRAMES + [wire.button_mask("left")] * TAP_FRAMES + [0] * 2)

    async def close(self) -> None:
        if self._transport is not None:
            self._ly = self._rx = self._rt = 0.0
            self._setup.clear()
            self._script.clear()
            self._send()
            self._transport.close()
            self._transport = None

    # ── sending ───────────────────────────────────────────────────────────────
    def pad_state(self) -> wire.PadState:
        queue = self._setup or self._script
        buttons = queue[0] if queue else 0
        return wire.PadState(ly=self._ly, rx=self._rx, rt=self._rt, buttons=buttons)

    def _send(self) -> None:
        if self._transport is None:
            return
        state = self.pad_state()
        queue = self._setup or self._script
        if queue:
            queue.popleft()
            if queue is self._script and state.buttons and self._tap is not None:
                self._tap["sent"] = True
        self._seq = (self._seq + 1) & 0xFFFFFFFF
        now = self._clock()
        flags = wire.FLAG_SENDER_SOUNDS if self._cfg.sender_sounds else 0
        self._transport.sendto(wire.encode_pad(state, self._seq, int((now - self._t0) * 1000) + 1, flags))
        self._sent[self._seq] = now
        while len(self._sent) > 256:
            self._sent.popitem(last=False)

    async def set_twist(self, vx: float, wz: float) -> None:
        pad = self._cfg
        self._ly = wire.stick_for_velocity(vx, pad.vx_max, pad.vx_min, pad.deadzone)
        # Stick right turns right, which is a negative yaw rate.
        self._rx = -wire.stick_for_velocity(wz, pad.vyaw_max, pad.vyaw_min, pad.deadzone)
        self._send()

    async def halt(self) -> None:
        self._ly = self._rx = 0.0
        # A stop also takes back a button that has not been pressed yet. Once one datagram carried
        # it the robot has seen the press, and the skill runs.
        if self._tap is not None and not self._tap["sent"]:
            self._tap["cancelled"] = True
        self._script.clear()
        self._send()

    async def keepalive(self) -> None:
        self._send()

    async def set_mouth(self, opening: float) -> None:
        self._rt = max(0.0, min(1.0, opening))
        self._send()

    async def do(self, skill: str) -> DoResult:
        button = self._cfg.bindings.get(skill)
        if button is None:
            bound = ", ".join(sorted(self._cfg.bindings)) or "none"
            raise Unsupported(f"over the UDP pad only the skills bound to buttons can run ({bound})")
        if button in ("lb", "rb") and not self._cfg.allow_bumpers:
            # In soccer mode the robot turns the bumpers into kicks whatever they are bound to,
            # and nothing it sends back says which mode it is in.
            raise Unsupported(
                f"{skill} is on the {button.upper()} bumper, which kicks instead when the robot is in soccer mode; "
                "set [udp_pad] allow_bumpers = true once you know soccer mode is off"
            )
        if self._script or self._tap is not None:
            return DoResult(False, "another button press is still going out")
        asked = self._clock()
        tap = self._tap = {"sent": False, "cancelled": False}
        self._script.extend([wire.button_mask(button)] * TAP_FRAMES + [0])
        try:
            return await self._await_refusal(asked, tap)
        finally:
            self._tap = None

    async def _await_refusal(self, asked: float, tap: dict) -> DoResult:
        # The robot's refusal, if any, comes back in its once-a-second report.
        while self._clock() - asked < 1.5:
            await asyncio.sleep(0.05)
            if tap["cancelled"]:
                return DoResult(False, "cancelled by stop before the button was pressed")
            refused = (self._report or {}).get("refused")
            if refused and self._report_at is not None and self._report_at >= asked and refused.get("ago_ms", 1e9) <= (self._clock() - asked) * 1000 + 200:
                return DoResult(False, refused.get("reason"))
        return DoResult(True)

    async def skills(self) -> list[SkillInfo]:
        out = []
        for name, button in self._cfg.bindings.items():
            if button in ("lb", "rb") and not self._cfg.allow_bumpers:
                continue
            if name in BUILTIN_SECONDS:
                out.append(SkillInfo(name, "builtin", BUILTIN_SECONDS[name]))
            else:
                out.append(SkillInfo(name, "emotion" if name in EMOTION_SECONDS else "skill", EMOTION_SECONDS.get(name)))
        return out

    # ── receiving ─────────────────────────────────────────────────────────────
    def received(self, data: bytes) -> None:
        now = self._clock()
        kind = wire.classify(data)
        try:
            if kind == "status":
                status = wire.decode_status(data)
                was_driving = (
                    self._status is not None and self._status.driving
                    and self._status_at is not None and now - self._status_at <= LINK_SILENT_S
                )
                if status.driving and not was_driving and self._status is not None:
                    # The robot has just started listening to this bridge (someone else let go, or
                    # the link came back): what was sent before went nowhere, so say it again.
                    self._queue_setup()
                self._status, self._status_at, self._error = status, now, None
                sent = self._sent.get(status.seq)
                if sent is not None:
                    self._rtt_ms = (now - sent) * 1000.0
            elif kind == "report":
                self._report, self._report_at = wire.decode_report(data), now
        except ValueError as exc:
            log.debug("bad datagram from the robot: %s", exc)

    def failed(self, exc: Exception) -> None:
        self._error = f"the robot refused the datagram ({exc}); is netpad enabled?"

    def snapshot(self) -> Snapshot:
        now = self._clock()
        if self._status is None or self._status_at is None:
            return Snapshot(connected=False, detail=self._error or "no answer from the robot yet")
        silent = now - self._status_at
        # Not ready to drive until the drive-mode press has gone out.
        driving = self._status.driving and silent <= LINK_SILENT_S and not self._setup
        report = self._report or {}
        posture = report.get("posture") or {}
        health = report.get("health") or {}
        battery = health.get("battery") or {}
        detail = self._error or health.get("reason")
        if not self._status.driving:
            detail = "busy: another client is driving the robot"
        return Snapshot(
            connected=driving,
            age_s=silent,
            policy=posture.get("policy"),
            fallen=bool(posture.get("fallen")),
            limp=bool(posture.get("limp")),
            picked_up=bool(posture.get("picked_up")),
            battery_pct=battery.get("percent"),
            battery_v=battery.get("volts"),
            rtt_ms=self._rtt_ms,
            healthy=health.get("healthy"),
            detail=detail,
            extra={"accepted": self._status.accepted, "stale": self._status.stale, "malformed": self._status.malformed, "refused": report.get("refused")},
        )


class _Protocol(asyncio.DatagramProtocol):
    def __init__(self, backend: UdpPadBackend):
        self._backend = backend

    def datagram_received(self, data: bytes, addr) -> None:  # noqa: ANN001
        self._backend.received(data)

    def error_received(self, exc: Exception) -> None:
        self._backend.failed(exc)
