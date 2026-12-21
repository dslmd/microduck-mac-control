"""A robot that is not there: records what it was sent and reports what it is told to report."""
from __future__ import annotations

import io
from dataclasses import replace
from typing import Callable

from .base import Backend, DoResult, Frame, SkillInfo, Snapshot


class FakeBackend(Backend):
    name = "fake"

    def __init__(self, clock: Callable[[], float] | None = None):
        self._clock = clock or (lambda: 0.0)
        self.twists: list[tuple[float, float, float]] = []  # (time, vx, wz)
        self.halts: list[float] = []
        self.heads: list[tuple[float, float, float]] = []
        self.mouths: list[float] = []
        self.done: list[str] = []
        self.keepalives = 0
        self.frames = 0
        self.fail_sends = False
        self.do_result = DoResult(True)
        self.state = Snapshot(connected=True, age_s=0.0, policy="walk", battery_pct=80.0, battery_v=7.9, rtt_ms=1.0, healthy=True)
        self.skill_list = [
            SkillInfo("sit_toggle", "builtin", 2.0),
            SkillInfo("ground_pick", "builtin", 3.0),
            SkillInfo("yes", "emotion", 1.4),
        ]

    def set(self, **changes) -> None:
        self.state = replace(self.state, **changes)

    async def connect(self) -> None: ...

    async def close(self) -> None: ...

    async def set_twist(self, vx: float, wz: float) -> None:
        if self.fail_sends:
            raise ConnectionError("link down")
        self.twists.append((self._clock(), vx, wz))

    async def halt(self) -> None:
        self.halts.append(self._clock())

    async def keepalive(self) -> None:
        self.keepalives += 1

    async def set_head(self, yaw: float, pitch: float) -> None:
        self.heads.append((self._clock(), yaw, pitch))

    async def set_mouth(self, opening: float) -> None:
        self.mouths.append(opening)

    async def enable(self) -> DoResult:
        self.set(policy="walk")
        return DoResult(True, "enabled — driving")

    async def do(self, skill: str) -> DoResult:
        self.done.append(skill)
        return self.do_result

    async def skills(self) -> list[SkillInfo]:
        return list(self.skill_list)

    async def frame(self) -> Frame | None:
        from PIL import Image, ImageDraw

        self.frames += 1
        image = Image.new("RGB", (360, 640), (70, 110, 160))
        draw = ImageDraw.Draw(image)
        draw.rectangle((0, 360, 360, 640), fill=(90, 80, 60))
        x = 40 + (self.frames * 7) % 240
        draw.ellipse((x, 300, x + 80, 380), fill=(230, 200, 40))
        draw.text((12, 40), f"FAKE CAMERA  frame {self.frames}", fill=(255, 255, 255))
        out = io.BytesIO()
        image.save(out, "JPEG")
        return Frame(out.getvalue(), "image/jpeg", 360, 640, 0.0)

    def tof(self) -> dict | None:
        # As the real sensor: row 0 is the top of the view (far), row 7 the floor just ahead (near).
        distance = [1350 - 150 * r + 40 * c for r in range(8) for c in range(8)]
        return {"rows": 8, "cols": 8, "distance_mm": distance, "status": [255] * 4 + [5] * 60, "age_s": 0.0}

    def snapshot(self) -> Snapshot:
        return self.state
