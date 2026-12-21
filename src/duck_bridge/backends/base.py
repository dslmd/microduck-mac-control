"""What a robot transport has to do. Instantaneous primitives only: time belongs to the safety layer.

Robot conventions throughout: metres, radians, trunk frame (x forward, y left, z up). `wz` positive
turns left. Head yaw positive looks left; head pitch positive looks **down**.
"""
from __future__ import annotations

import abc
from dataclasses import dataclass, field


class Unsupported(Exception):
    """This backend cannot do that."""


@dataclass(frozen=True)
class Snapshot:
    """The newest robot state a backend holds. `age_s` is how old it is; None means never seen."""

    connected: bool = False
    age_s: float | None = None
    policy: str | None = None
    fallen: bool = False
    limp: bool = False
    picked_up: bool = False
    autonomous: bool = False
    battery_pct: float | None = None
    battery_v: float | None = None
    rtt_ms: float | None = None
    healthy: bool | None = None
    detail: str | None = None
    extra: dict = field(default_factory=dict)


@dataclass(frozen=True)
class SkillInfo:
    name: str
    kind: str  # "builtin" | "skill" | "emotion"
    duration_s: float | None = None


@dataclass(frozen=True)
class Frame:
    data: bytes
    mime: str
    width: int
    height: int
    age_s: float


@dataclass(frozen=True)
class DoResult:
    accepted: bool
    reason: str | None = None


class Backend(abc.ABC):
    name = "backend"
    # What this backend has no way to learn about the robot; shown as a standing warning.
    cannot_see: tuple[str, ...] = ()

    @abc.abstractmethod
    async def connect(self) -> None: ...

    @abc.abstractmethod
    async def close(self) -> None: ...

    @abc.abstractmethod
    async def set_twist(self, vx: float, wz: float) -> None:
        """Ask for this velocity now. The robot forgets it within 500 ms unless asked again."""

    @abc.abstractmethod
    async def halt(self) -> None:
        """Zero the velocity now. Must be safe to call at any time, connected or not."""

    async def keepalive(self) -> None:
        """Called every tick while nothing is moving. Most transports have nothing to send."""

    async def set_head(self, yaw: float, pitch: float) -> None:
        raise Unsupported(f"{self.name} cannot aim the head")

    async def set_mouth(self, opening: float) -> None:
        raise Unsupported(f"{self.name} cannot move the mouth")

    async def enable(self) -> DoResult:
        raise Unsupported(f"{self.name} cannot start the policy")

    async def do(self, skill: str) -> DoResult:
        raise Unsupported(f"{self.name} cannot run skills")

    async def skills(self) -> list[SkillInfo]:
        return []

    async def frame(self) -> Frame | None:
        return None

    def tof(self) -> dict | None:
        return None

    @abc.abstractmethod
    def snapshot(self) -> Snapshot: ...
