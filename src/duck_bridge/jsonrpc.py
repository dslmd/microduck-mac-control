"""A small JSON-RPC 2.0 client over any channel that carries one JSON object per message.

robotd speaks it as NDJSON over a unix socket; the robot's WebRTC `control` datachannel carries the
same objects one per message. The client only needs `send(text)`, `recv() -> text` and `close()`.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Awaitable, Callable, Protocol

log = logging.getLogger("duck_bridge.jsonrpc")


NOTIFY_TIMEOUT_S = 0.2


class Channel(Protocol):
    async def send(self, text: str) -> None: ...
    async def recv(self) -> str: ...
    async def close(self) -> None: ...


class RpcError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(f"{message} (code {code})")
        self.code = code
        self.message = message


class NotConnected(ConnectionError):
    pass


class UnixLineChannel:
    """NDJSON over a unix stream socket."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self._reader = reader
        self._writer = writer

    @classmethod
    async def open(cls, path: str) -> "UnixLineChannel":
        reader, writer = await asyncio.open_unix_connection(path, limit=4 * 1024 * 1024)
        return cls(reader, writer)

    async def send(self, text: str) -> None:
        self._writer.write(text.encode("utf-8") + b"\n")
        await self._writer.drain()

    async def recv(self) -> str:
        line = await self._reader.readline()
        if not line:
            raise ConnectionError("the robot closed the connection")
        return line.decode("utf-8")

    async def close(self) -> None:
        self._writer.close()
        try:
            await self._writer.wait_closed()
        except Exception:  # noqa: BLE001 - closing a dead socket is not an error worth raising
            pass


Opener = Callable[[], Awaitable[Channel]]
Handler = Callable[[dict], None]


class JsonRpcClient:
    """Keeps one channel open, reconnecting with backoff, and matches replies to requests by id."""

    def __init__(self, opener: Opener, on_connect: Callable[["JsonRpcClient"], Awaitable[None]] | None = None, name: str = "rpc"):
        self._opener = opener
        self._on_connect = on_connect
        self._name = name
        self._channel: Channel | None = None
        self._pending: dict[int, asyncio.Future] = {}
        self._handlers: dict[str, Handler] = {}
        self._next_id = 1
        self._task: asyncio.Task | None = None
        self._ready = asyncio.Event()
        self._closed = False
        self.last_error: str | None = None

    @property
    def connected(self) -> bool:
        return self._ready.is_set()

    def on(self, method: str, handler: Handler) -> None:
        self._handlers[method] = handler

    async def start(self, wait_s: float = 3.0) -> None:
        self._task = asyncio.create_task(self._run(), name=f"{self._name}-reader")
        try:
            await asyncio.wait_for(self._ready.wait(), wait_s)
        except asyncio.TimeoutError:
            pass  # stays in the background retrying; `connected` says where it got to

    async def close(self) -> None:
        self._closed = True
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        await self._drop("closed")

    async def _drop(self, why: str) -> None:
        self._ready.clear()
        channel, self._channel = self._channel, None
        if channel is not None:
            try:
                await channel.close()
            except Exception:  # noqa: BLE001
                pass
        for future in self._pending.values():
            if not future.done():
                future.set_exception(NotConnected(why))
        self._pending.clear()

    async def _run(self) -> None:
        backoff = 0.2
        while not self._closed:
            try:
                self._channel = await self._opener()
            except Exception as exc:  # noqa: BLE001
                self.last_error = f"cannot connect: {exc}"
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 2.0)
                continue
            backoff = 0.2
            reader = asyncio.create_task(self._read_loop(self._channel))
            try:
                if self._on_connect is not None:
                    # Mark the channel usable for the handshake itself, then for everyone.
                    self._ready.set()
                    await self._on_connect(self)
                else:
                    self._ready.set()
                self.last_error = None
                await reader
            except asyncio.CancelledError:
                reader.cancel()
                raise
            except Exception as exc:  # noqa: BLE001
                self.last_error = str(exc)
                log.warning("%s: %s", self._name, exc)
            finally:
                reader.cancel()
                await self._drop(self.last_error or "connection lost")
            await asyncio.sleep(backoff)

    async def _read_loop(self, channel: Channel) -> None:
        while True:
            text = await channel.recv()
            try:
                message = json.loads(text)
            except json.JSONDecodeError:
                log.warning("%s: not JSON: %.120s", self._name, text)
                continue
            if not isinstance(message, dict):
                continue
            if "method" in message and "id" not in message:
                handler = self._handlers.get(message["method"])
                if handler is not None:
                    try:
                        handler(message.get("params") or {})
                    except Exception:  # noqa: BLE001
                        log.exception("%s: handler for %s failed", self._name, message["method"])
                continue
            future = self._pending.pop(message.get("id"), None)
            if future is None or future.done():
                continue
            if "error" in message:
                error = message["error"] or {}
                future.set_exception(RpcError(int(error.get("code", 0)), str(error.get("message", "error"))))
            else:
                future.set_result(message.get("result"))

    async def notify(self, method: str, params: dict | None = None) -> None:
        """Fire and forget. Raises NotConnected rather than queueing: a late intent is a wrong intent."""
        channel = self._channel
        if channel is None or not self._ready.is_set():
            raise NotConnected("not connected")
        text = json.dumps({"jsonrpc": "2.0", "method": method, "params": params or {}}, allow_nan=False)
        try:
            # A peer that has stopped reading must not hold the sender: intents go out now or not at all.
            await asyncio.wait_for(channel.send(text), NOTIFY_TIMEOUT_S)
        except asyncio.TimeoutError:
            raise NotConnected(f"the robot is not reading ({method} waited {NOTIFY_TIMEOUT_S:g} s)") from None

    async def call(self, method: str, params: dict | None = None, timeout: float = 5.0) -> Any:
        channel = self._channel
        if channel is None or not self._ready.is_set():
            raise NotConnected("not connected")
        request_id = self._next_id
        self._next_id += 1
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            await channel.send(json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}}, allow_nan=False))
            return await asyncio.wait_for(future, timeout)
        finally:
            self._pending.pop(request_id, None)

    async def timed_call(self, method: str, params: dict | None = None, timeout: float = 5.0) -> tuple[Any, float]:
        started = time.monotonic()
        result = await self.call(method, params, timeout)
        return result, (time.monotonic() - started) * 1000.0
