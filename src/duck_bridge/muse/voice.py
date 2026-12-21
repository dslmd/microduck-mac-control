"""Talk to the duck: Meta's realtime voice link, with server-side delegation driving the eight tools.

Protocol as written down in NOTES.md section 14 (official page /docs/muse-realtime-voice):
  - the key does not travel in an HTTP header: the first frame after connecting is bare JSON
    {model, authorization: {access_token: <key, no "Bearer">}, session: {...}}, and the first reply
    must be session.created;
  - every other event is {"event_id", "type", "message": {"type": <same>, ...}};
  - audio is PCM16 mono 24 kHz, base64, 40 ms frames, sent at real-time pace (too fast: close 1008;
    nothing for ~2 min: closed, so silence is sent between turns);
  - the voice model does not call tools itself: it delegates to cfg.muse.model, and the server sends
    delegation.tool_call; each call is answered with delegation.item.create, and once all calls of
    the step are answered, delegation.response.create;
  - tool results are text only, so in voice mode the model cannot see the camera;
  - one text item is at most 1,024 tokens, tool results included; a session lasts at most 60 minutes.

Points the notes leave open are marked UNCONFIRMED below and kept in one place each, so they are easy
to change once someone has tried the real server.

Every way a session ends (close(), stop(), 60 minutes, an error, the server hanging up) ends with
controller.stop. The key is read from the environment for the handshake frame only: it is not stored
on this object, not logged, and taken out of any text that reaches status().
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import time
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

from .. import tools
from ..config import Config, Limits
from ..controller import Controller
from .audio import FRAME_BYTES, FRAME_S, RATE, SILENCE, Audio, AudioUnavailable, open_default_audio
from .runner import KEY_ENV, Log, flat_tools, key_present, parse_arguments, redact, status_of, trim

log = logging.getLogger("duck_bridge.muse.voice")

SESSION_LIMIT_S = 60 * 60  # the server's own limit; we end it ourselves rather than be cut off
HANDSHAKE_TIMEOUT_S = 15.0  # the server allows 30 s for the first frame; we send it at once
# UNCONFIRMED: the protocol has no "this step's calls are all sent" marker that the notes mention.
# We answer each call as soon as it has run, and send delegation.response.create once no further call
# of the same delegation has arrived for this long after the last answer. A call of a different
# delegation, or the end of the session, closes the step at once.
STEP_DEBOUNCE_S = 0.25
# One text item is at most 1,024 tokens, tool results included. JSON is dense in tokens, so stay
# well under: about 3 characters a token.
VOICE_TEXT_LIMIT = 2800
STOP_REASON = "STOP (voice)"
VOICE_NOTE = (
    " You are speaking with the person through a voice link. Keep spoken replies short. "
    "Pictures cannot be sent over the voice link: get_frame tells you only that a picture exists and how old it is."
)


def _event(kind: str, n: int, **fields: Any) -> str:
    return json.dumps({"event_id": f"evt_{n}", "type": kind, "message": {"type": kind, **fields}}, separators=(",", ":"))


def _message(event: dict) -> dict:
    """The event's payload. Fields are read from "message", falling back to the top level."""
    inner = event.get("message")
    return inner if isinstance(inner, dict) else event


def server_words(event: Any) -> str:
    """What the server said, for a person or a model to read, from an error event or anything else."""
    if not isinstance(event, dict):
        return trim(str(event), 300)
    for place in (_message(event), event):
        err = place.get("error")
        if isinstance(err, dict) and (err.get("message") or err.get("code")):
            return trim(" ".join(str(err.get(k)) for k in ("code", "message") if err.get(k)), 300)
        if isinstance(err, str):
            return trim(err, 300)
        if isinstance(place.get("message"), str):
            return trim(place["message"], 300)
    return trim(json.dumps(event, ensure_ascii=False), 300)


def compact_state(state: Any) -> Any:
    """The state with only what a speaking model needs, to fit the 1,024-token item limit."""
    if not isinstance(state, dict):
        return state
    last = state.get("last_command") or {}
    return {
        "status": state.get("status"),
        "battery_pct": state.get("battery_pct"),
        "moving": state.get("moving"),
        "skill": state.get("skill"),
        "head": {k: v for k, v in (state.get("head") or {}).items() if k != "held"},
        "mouth": state.get("mouth"),
        "last_command": {"action": last.get("action"), "ok": last.get("ok"), "message": trim(last.get("message") or "", 200)} if last else None,
        "warnings": [trim(w, 120) for w in (state.get("warnings") or [])][:5],
    }


def voice_text(name: str, result: tools.ToolResult) -> str:
    """A tool result as text under VOICE_TEXT_LIMIT characters: full when it fits, else compacted, else cut."""
    data = dict(result.data)
    if name == "get_frame" and data.get("ok"):
        data["note"] = "pictures cannot be sent over the voice link; this is only what is known about the newest picture"
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    if len(text) > VOICE_TEXT_LIMIT:
        if name == "get_state":
            data = compact_state(data)
        elif "state" in data:
            data["state"] = compact_state(data["state"])
        text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    if len(text) > VOICE_TEXT_LIMIT:
        text = text[: VOICE_TEXT_LIMIT - 20] + "…(cut to fit)"
    return text


def _default_connect(url: str) -> Awaitable[Any]:
    from websockets.asyncio.client import connect

    # The machine's proxy settings are used for the real server; a local test server is reached directly.
    host = urlsplit(url).hostname
    options: dict[str, Any] = {"open_timeout": HANDSHAKE_TIMEOUT_S, "max_size": 8 * 2**20}
    # proxy= exists only from websockets 15; older versions connect directly and reject the keyword.
    if _websockets_major() >= 15:
        options["proxy"] = None if host in ("127.0.0.1", "localhost", "::1") else True
    return connect(url, **options)


def _websockets_major() -> int:
    import websockets

    try:
        return int(str(getattr(websockets, "__version__", "0")).split(".")[0])
    except ValueError:
        return 0


class MuseVoice:
    """A realtime voice session that drives the duck through server-side delegation.

    get_controller: zero-argument callable returning the current Controller.
    cfg: the Config (cfg.muse.voice_url, voice_model, voice, model).
    audio: an Audio; by default the machine's mic and speaker, opened at start().
    connect: callable(url) -> awaitable WebSocket (send/recv/close), for tests; default websockets.
    limits: optional lower caps for every move; None means cfg.limits.
    """

    def __init__(
        self,
        get_controller: Callable[[], Controller],
        cfg: Config,
        audio: Audio | None = None,
        connect: Callable[[str], Awaitable[Any]] | None = None,
        limits: Limits | None = None,
    ):
        self._get_controller = get_controller
        self.cfg = cfg
        self._audio = audio
        self._own_audio = False
        self._connect = connect or _default_connect
        self.limits = limits
        self._task: asyncio.Task | None = None
        self._running = False
        self._connected = False
        self._problem: str | None = None
        self._calls = 0
        self._last_tool: str | None = None
        self._since: float | None = None
        self._ended_at: float | None = None
        self._ws: Any = None
        self._send_lock = asyncio.Lock()
        self._n = 0
        self.session_limit_s = SESSION_LIMIT_S
        self.log = Log()

    # ── public ────────────────────────────────────────────────────────────────
    def key_present(self) -> bool:
        return key_present()

    @property
    def busy(self) -> bool:
        return self._running

    async def start(self) -> dict:
        """Open the voice session in the background: {"ok": bool, "message": str}."""
        if self._running:
            return {"ok": False, "message": "refused: the voice link is already on"}
        if not key_present():
            return {"ok": False, "message": f"refused: no API key. Set the {KEY_ENV} environment variable before starting duck-bridge"}
        if self._audio is None:
            try:
                self._audio = open_default_audio()
                self._own_audio = True
            except AudioUnavailable as exc:
                self._problem = str(exc)
                return {"ok": False, "message": f"refused: {exc}"}
        self._running = True
        self._connected = False
        self._problem = None
        self._calls = 0
        self._last_tool = None
        self._since = None
        self._ended_at = None
        self.log.clear()
        self._task = asyncio.create_task(self._session(), name="muse-voice")
        return {"ok": True, "message": "connecting"}

    async def stop(self) -> dict:
        """End the session and stop the robot. Always allowed."""
        task = self._task  # taken before the halt: a session started during it is not ours to end
        await self._stop_robot()
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except BaseException:  # noqa: BLE001
                pass
        # A task cancelled before it ever ran never reaches its finally: release what start() took
        # (the claim and an audio device it opened) here, so the link is not left busy with the mic open.
        if self._task is task:
            try:
                await self._release_audio()
            finally:
                self._task = None
                self._running = False
                self._connected = False
        return {"ok": True, "message": "voice link closed"}

    async def close(self) -> None:
        await self.stop()
        if self._audio is not None:
            try:
                await self._audio.close()
            except Exception:  # noqa: BLE001
                pass
            if self._own_audio:
                self._audio = None
                self._own_audio = False

    def status(self) -> dict:
        seconds = 0.0
        if self._since is not None:
            seconds = (self._ended_at or time.monotonic()) - self._since
        return {
            "running": self._running,
            "connected": self._connected,
            "problem": self._problem,
            "calls": self._calls,
            "last_tool": self._last_tool,
            "seconds": round(seconds, 1),
            "model": self.cfg.muse.voice_model,
            "key_present": key_present(),
            "log": [dict(e) for e in self.log.entries],
        }

    # ── session ───────────────────────────────────────────────────────────────
    def _handshake(self) -> str:
        muse = self.cfg.muse
        instructions = tools.INSTRUCTIONS + VOICE_NOTE
        pcm = {"type": "audio/pcm", "rate": RATE}
        return json.dumps({
            "model": muse.voice_model,
            # No "Bearer " in front: the docs say the bare key.
            "authorization": {"access_token": os.environ[KEY_ENV].strip()},
            "session": {
                "instructions": instructions,
                "audio": {
                    # UNCONFIRMED: the notes name native_vad (with an optional endpointing_delay_ms) but
                    # not the exact shape; {"type": "native_vad"} follows the format objects' style.
                    "input": {"format": pcm, "turn_detection": {"type": "native_vad"}},
                    "output": {"format": pcm, "voice": muse.voice},
                },
                "delegation": {
                    "type": "RESPONSES",
                    "responses": {"model": muse.model, "instructions": instructions, "tools": flat_tools(self.limits or self.cfg.limits)},
                },
            },
        })

    def _fail(self, text: str) -> None:
        self._problem = redact(text)
        self.log.add("error", self._problem)
        log.warning("voice: %s", self._problem)

    async def _session(self) -> None:
        try:
            self._ws = await self._connect(self.cfg.muse.voice_url)
            try:
                await self._ws.send(self._handshake())
                first = await asyncio.wait_for(self._ws.recv(), HANDSHAKE_TIMEOUT_S)
                try:
                    event = json.loads(first)
                except (TypeError, ValueError):
                    event = first
                if not isinstance(event, dict) or event.get("type") != "session.created":
                    self._fail(f"the voice server did not accept the session: {server_words(event)}")
                    return
                self._connected = True
                self._since = time.monotonic()
                self.log.add("note", "voice link open")
                await self._run_tasks()
            finally:
                self._connected = False
                try:
                    await self._ws.close()
                except Exception:  # noqa: BLE001
                    pass
                self._ws = None
        except asyncio.CancelledError:
            self.log.add("note", "voice link closed by STOP")
            raise
        except TimeoutError:
            self._fail("the voice server did not answer the handshake in time")
        except Exception as exc:  # noqa: BLE001
            self._fail(self._describe(exc))
        finally:
            self._ended_at = time.monotonic() if self._since is not None else None
            # stop() may cancel us while we are in here. Shield each step so it completes, and drop
            # the claim in the innermost finally so a cancel can never leave the link busy for good.
            try:
                await asyncio.shield(self._stop_robot())
            finally:
                try:
                    await asyncio.shield(self._release_audio())
                finally:
                    self._running = False
                    self._task = None

    async def _release_audio(self) -> None:
        """Close the audio device if we opened it. Safe to call twice: the first call takes it."""
        audio, own = self._audio, self._own_audio
        if not own or audio is None:
            return
        self._audio = None
        self._own_audio = False
        try:
            await audio.close()
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _describe(exc: Exception) -> str:
        rcvd = getattr(exc, "rcvd", None)
        if rcvd is not None or type(exc).__name__.startswith("ConnectionClosed"):
            code = getattr(rcvd, "code", None)
            reason = getattr(rcvd, "reason", "") or ""
            hint = {1008: " (policy: a bad message, or audio sent faster than real time)", 1011: " (server error)", 1013: " (server busy, try again later)"}.get(code, "")
            return f"the voice server closed the link (code {code}{hint}{': ' + reason if reason else ''})"
        return f"the voice link failed: {type(exc).__name__}: {exc}"

    async def _run_tasks(self) -> None:
        """Mic, server events and tools side by side; the first to end (or 60 minutes) ends them all."""
        calls: asyncio.Queue = asyncio.Queue()
        tasks = [
            asyncio.create_task(self._pump(), name="voice-mic"),
            asyncio.create_task(self._receive(calls), name="voice-recv"),
            asyncio.create_task(self._tool_worker(calls), name="voice-tools"),
        ]
        try:
            done, _ = await asyncio.wait(tasks, timeout=self.session_limit_s, return_when=asyncio.FIRST_COMPLETED)
            if not done:
                self.log.add("note", "the session reached 60 minutes and was closed")
                self._problem = "the voice session reached its 60-minute limit; start it again to go on"
            for task in done:
                if not task.cancelled() and task.exception() is not None:
                    raise task.exception()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _send(self, kind: str, **fields: Any) -> None:
        async with self._send_lock:  # three tasks send; one message at a time on the wire
            self._n += 1
            await self._ws.send(_event(kind, self._n, **fields))

    async def _pump(self) -> None:
        """Send the mic at real-time pace, 40 ms a frame, silence when it has nothing.

        Frame k leaves no earlier than start + k * 40 ms. If the loop falls behind, the schedule is
        restarted from now instead of catching up in a burst: never faster than real time.
        """
        loop = asyncio.get_running_loop()
        due = loop.time()
        while True:
            wait = due - loop.time()
            if wait > 0:
                await asyncio.sleep(wait)
            elif wait < -FRAME_S:
                due = loop.time()
            frame = await self._audio.read_frame() if self._audio is not None else None
            if not frame:
                frame = SILENCE
            elif len(frame) != FRAME_BYTES:
                frame = (frame + SILENCE)[:FRAME_BYTES]
            await self._send("input_audio_buffer.append", audio=base64.b64encode(frame).decode("ascii"))
            due += FRAME_S

    async def _receive(self, calls: asyncio.Queue) -> None:
        while True:
            raw = await self._ws.recv()
            try:
                event = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if not isinstance(event, dict):
                continue
            kind = event.get("type")
            msg = _message(event)
            if kind == "response.output_audio.delta":
                delta = msg.get("delta")
                if delta and self._audio is not None:
                    try:
                        self._audio.write(base64.b64decode(delta))
                    except (ValueError, TypeError):
                        pass
            elif kind == "input_audio_buffer.speech_started":
                # The person is talking: stop playing and drop what is buffered.
                if self._audio is not None:
                    self._audio.flush()
            elif kind == "delegation.tool_call":
                await calls.put(msg)
            elif kind == "error":
                # Not every error ends the session; a fatal one is followed by a close from the server.
                self._fail(f"the voice server reported: {server_words(event)}")

    async def _tool_worker(self, calls: asyncio.Queue) -> None:
        """Run delegated calls one at a time, in the order they came, and close each step.

        open_steps holds the delegations whose calls are answered but whose step is not yet closed
        with delegation.response.create (see STEP_DEBOUNCE_S for how a step is known to be complete).
        """
        # A step still open when the session ends needs no answer: the link is going away.
        open_steps: list[str] = []
        while True:
            if open_steps:
                try:
                    call = await asyncio.wait_for(calls.get(), STEP_DEBOUNCE_S)
                except TimeoutError:
                    await self._close_steps(open_steps)
                    continue
            else:
                call = await calls.get()
            delegation = call.get("delegation_id")
            others = [d for d in open_steps if d != delegation]
            if others:  # a call of a new delegation: the older steps are complete
                for d in others:
                    open_steps.remove(d)
                await self._close_steps(others)
            await self._answer(call)
            if delegation not in open_steps:
                open_steps.append(delegation)

    async def _close_steps(self, steps: list[str]) -> None:
        for delegation in list(steps):
            # UNCONFIRMED: the notes do not say which fields delegation.response.create carries;
            # the delegation_id is the only thing that ties it to the step.
            await self._send("delegation.response.create", delegation_id=delegation)
        steps.clear()

    async def _answer(self, call: dict) -> None:
        name = call.get("name")
        call_id = call.get("call_id")
        args, why = parse_arguments(call.get("arguments"))
        if not isinstance(name, str) or not name:
            text = "rejected: the call has no tool name"
        elif args is None:
            text = why
        else:
            try:
                result = await tools.call_tool(self._get_controller(), name, args, self.limits)
                text = voice_text(name, result)
            except Exception as exc:  # noqa: BLE001 - the call is answered either way, so the step can close
                text = f"failed: the bridge could not run {name} ({type(exc).__name__}: {trim(str(exc), 200)})"
            word = status_of(self._get_controller())
            if word in ("FALLEN", "OFFLINE"):
                text = text[: VOICE_TEXT_LIMIT - 160] + f" NOTE from the bridge: the robot is {word}. Do not move it; tell the person."
        self._calls += 1
        self._last_tool = name if isinstance(name, str) else None
        self.log.add("tool", f"{name} {call.get('arguments') or ''} -> {trim(text, 120)}")
        await self._send(
            "delegation.item.create",
            # UNCONFIRMED: delegation_id next to the item is our addition; the notes list only the item.
            delegation_id=call.get("delegation_id"),
            item={"type": "function_call_output", "call_id": call_id, "output": {"type": "text", "value": text}},
        )

    async def _stop_robot(self) -> None:
        try:
            await self._get_controller().stop(STOP_REASON)
        except Exception as exc:  # noqa: BLE001 - the robot's deadman still stops it within 0.5 s
            log.warning("voice: stop failed: %s", exc)


__all__ = ["MuseVoice", "voice_text", "compact_state"]
