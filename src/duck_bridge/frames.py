"""Where pictures come from. Each source hands back an upright JPEG and how old it is."""
from __future__ import annotations

import asyncio
import io
import logging
import struct
import time
import urllib.request

from PIL import Image

from .backends.base import Frame

log = logging.getLogger("duck_bridge.frames")


def uyvy_to_image(raw: bytes, width: int, height: int) -> Image.Image:
    """Packed UYVY 4:2:2 to RGB."""
    if len(raw) != width * height * 2:
        raise ValueError(f"expected {width * height * 2} bytes of UYVY, got {len(raw)}")
    y = Image.frombytes("L", (width, height), raw[1::2])
    u = Image.frombytes("L", (width // 2, height), raw[0::4]).resize((width, height), Image.BILINEAR)
    v = Image.frombytes("L", (width // 2, height), raw[2::4]).resize((width, height), Image.BILINEAR)
    return Image.merge("YCbCr", (y, u, v)).convert("RGB")


def upright(image: Image.Image, rotate_cw_deg: int) -> Image.Image:
    """Turn a frame by the camera mount's angle, given in degrees clockwise as the robot states it."""
    turn = rotate_cw_deg % 360
    if turn == 90:
        return image.transpose(Image.Transpose.ROTATE_270)
    if turn == 180:
        return image.transpose(Image.Transpose.ROTATE_180)
    if turn == 270:
        return image.transpose(Image.Transpose.ROTATE_90)
    return image


def to_jpeg(image: Image.Image, quality: int = 80) -> bytes:
    out = io.BytesIO()
    image.save(out, "JPEG", quality=quality)
    return out.getvalue()


class FrameSource:
    async def start(self) -> None: ...

    async def close(self) -> None: ...

    async def frame(self) -> Frame | None:
        return None


class SimRawCamera(FrameSource):
    """The simulator body's own frame port: u32 LE length, then raw UYVY, sideways like the real mount."""

    def __init__(self, host: str, port: int, width: int = 640, height: int = 360, rotate_cw_deg: int = 90):
        self._host, self._port = host, port
        self._width, self._height, self._rotate = width, height, rotate_cw_deg
        self._raw: bytes | None = None
        self._at = 0.0
        self._task: asyncio.Task | None = None
        self._jpeg: tuple[bytes, bytes, int, int] | None = None  # (raw identity, jpeg, w, h)

    async def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="sim-camera")

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

    async def _run(self) -> None:
        expected = self._width * self._height * 2
        while True:
            try:
                reader, writer = await asyncio.open_connection(self._host, self._port)
            except OSError:
                await asyncio.sleep(1.0)
                continue
            try:
                while True:
                    (length,) = struct.unpack("<I", await reader.readexactly(4))
                    if length != expected:
                        raise ValueError(f"frame of {length} bytes, expected {expected}")
                    self._raw = await reader.readexactly(length)
                    self._at = time.monotonic()
            except (asyncio.IncompleteReadError, OSError, ValueError) as exc:
                log.info("sim camera: %s", exc)
            finally:
                writer.close()
            await asyncio.sleep(1.0)

    async def frame(self) -> Frame | None:
        raw = self._raw
        if raw is None:
            return None
        if self._jpeg is None or self._jpeg[0] is not raw:
            def encode() -> tuple[bytes, int, int]:
                image = upright(uyvy_to_image(raw, self._width, self._height), self._rotate)
                return to_jpeg(image), image.width, image.height
            data, w, h = await asyncio.to_thread(encode)
            self._jpeg = (raw, data, w, h)
        _, data, w, h = self._jpeg
        return Frame(data, "image/jpeg", w, h, time.monotonic() - self._at)


class HttpFrame(FrameSource):
    """mediad's GET /frame: an upright PNG, fetched on demand. Loopback only on a real robot."""

    def __init__(self, url: str, timeout_s: float = 3.0):
        self._url, self._timeout = url, timeout_s

    async def frame(self) -> Frame | None:
        def fetch() -> tuple[bytes, int, int] | None:
            try:
                with urllib.request.urlopen(self._url, timeout=self._timeout) as response:  # noqa: S310 - configured URL
                    data = response.read()
                image = Image.open(io.BytesIO(data))
                return data, image.width, image.height
            except Exception as exc:  # noqa: BLE001
                log.info("frame fetch failed: %s", exc)
                return None
        got = await asyncio.to_thread(fetch)
        if got is None:
            return None
        return Frame(got[0], "image/png", got[1], got[2], 0.0)
