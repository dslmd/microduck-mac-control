import asyncio
import os

import pytest

from duck_bridge.backends.fake import FakeBackend
from duck_bridge.config import Config
from duck_bridge.controller import Controller


class Clock:
    """Time that moves only when a test says so."""

    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


class Rig:
    def __init__(self, cfg: Config | None = None):
        self.clock = Clock()
        self.cfg = cfg or Config()
        self.robot = FakeBackend(self.clock)
        self.duck = Controller(self.robot, self.cfg, self.clock)

    async def run(self, seconds: float, hz: float = 30.0) -> None:
        """Advance the fake clock, ticking the controller the way its loop would."""
        steps = round(seconds * hz)
        for _ in range(steps):
            self.clock.now += 1.0 / hz
            await self.duck.tick()
            await asyncio.sleep(0)

    def nonzero(self) -> list[tuple[float, float, float]]:
        return [t for t in self.robot.twists if t[1] != 0.0 or t[2] != 0.0]


@pytest.fixture
def rig() -> Rig:
    return Rig()


def run(coro):
    return asyncio.run(coro)


SIM_SOCKET = os.path.expanduser(os.environ.get("DUCK_SIM_STATE", "~/.cache/duck-sim") + "/duck-a.sock")
