"""The Muse runner: give Meta's model one instruction and let it drive the duck through the eight tools.

This is the Chat Completions tool loop described in NOTES.md section 14:
  - tools in the nested format {"type":"function","function":{name, description, parameters}};
  - tool_choice "auto" (the only value the API accepts);
  - the whole assistant message goes back into the history before its role:"tool" answers (leaving it
    out is a 400);
  - several tool calls in one turn are run in order, one after the other, never at the same time:
    they are physical actions on one robot.

Everything goes through duck_bridge.tools.call_tool, so the safety layer sees every command. Whatever
way a run ends (answer, max_turns, error, STOP, a fallen robot), it ends with controller.stop.

The key is read from MODEL_API_KEY when the client is made. It is never stored on this object, never
logged, never put in status() or in an error message.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
from typing import Any, Callable

from .. import tools
from ..config import Config, Limits
from ..controller import Controller

log = logging.getLogger("duck_bridge.muse")

KEY_ENV = "MODEL_API_KEY"
ACTION_TOOLS = ("move", "look", "mouth", "do_skill", "stop")
LOG_KEEP = 30
LAST_TEXT_CHARS = 400
LOG_TEXT_CHARS = 300
KEEP_IMAGES = 2
OLD_PICTURE = "[older picture removed]"
NO_PICTURE = "[picture removed: the API did not accept pictures in this form]"
# After the robot is seen FALLEN or OFFLINE the model gets this many more turns to tell the person.
TURNS_AFTER_FALL = 2
STOP_REASON = "STOP (muse)"


def key_present() -> bool:
    return bool(os.environ.get(KEY_ENV, "").strip())


def redact(text: str) -> str:
    """`text` with the API key taken out, in case a server or a library ever echoes it back."""
    key = os.environ.get(KEY_ENV, "").strip()
    if key and key in text:
        text = text.replace(key, "***")
    return text


def trim(text: str, limit: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def nested_tools(limits: Limits | None = None) -> list[dict]:
    """The tools in the Chat Completions format (nested under "function"), described with `limits`."""
    specs = tools.tool_specs(limits or Limits())
    return [{"type": "function", "function": {"name": t["name"], "description": t["description"], "parameters": t["parameters"]}} for t in specs]


def flat_tools(limits: Limits | None = None) -> list[dict]:
    """The tools in the Responses format the voice delegation uses (flat, no "function" level)."""
    specs = tools.tool_specs(limits or Limits())
    return [{"type": "function", "name": t["name"], "description": t["description"], "parameters": t["parameters"]} for t in specs]


def parse_arguments(raw: Any) -> tuple[dict | None, str | None]:
    """The model's argument string as a dict, or (None, why not) written for the model to read."""
    if isinstance(raw, dict):
        return raw, None
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return {}, None  # some models send "" for a tool without arguments
    try:
        args = json.loads(raw)
    except (TypeError, ValueError) as exc:
        return None, f"rejected: the arguments were not valid JSON ({exc}). Send one JSON object, for example {{\"vx\": 0.2, \"wz\": 0, \"duration_s\": 1}}. Nothing was done."
    if not isinstance(args, dict):
        return None, "rejected: the arguments must be a JSON object, not a list or a single value. Nothing was done."
    return args, None


def status_of(controller: Controller) -> str | None:
    try:
        return controller.get_state().get("status")
    except Exception:  # noqa: BLE001 - a broken link reads as no status, and stop still runs
        return None


class Log:
    """The last LOG_KEEP things that happened, numbered, for the panel."""

    def __init__(self) -> None:
        self.entries: list[dict] = []
        self.n = 0

    def add(self, kind: str, text: str) -> None:
        self.n += 1
        self.entries.append({"n": self.n, "kind": kind, "text": trim(redact(text), LOG_TEXT_CHARS)})
        del self.entries[:-LOG_KEEP]

    def clear(self) -> None:
        self.entries = []  # n keeps counting so the panel can tell new entries from old


def _get(obj: Any, name: str, default: Any = None) -> Any:
    """Read a field from an SDK object or a plain dict alike (the tests use plain objects)."""
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _has_images(messages: list[dict]) -> bool:
    return any(isinstance(m.get("content"), list) and any(p.get("type") == "image_url" for p in m["content"]) for m in messages)


def _replace_images(messages: list[dict], keep: int, text: str) -> None:
    """Keep only the newest `keep` pictures in the history; older ones become a short text part."""
    seen = 0
    for message in reversed(messages):
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for i in range(len(content) - 1, -1, -1):
            if content[i].get("type") == "image_url":
                seen += 1
                if seen > keep:
                    content[i] = {"type": "text", "text": text}


class MuseRunner:
    """One instruction at a time, driven by Meta's Muse model over Chat Completions.

    get_controller: zero-argument callable returning the current Controller (it can change on reconnect).
    cfg: the Config (cfg.muse holds base_url, model, max_turns, send_frames).
    client: an AsyncOpenAI-like object, for tests; by default one is made on first use.
    limits: optional lower caps for every move (e.g. cfg.public_limits()); None means cfg.limits.
    """

    def __init__(self, get_controller: Callable[[], Controller], cfg: Config, client: Any = None, limits: Limits | None = None):
        self._get_controller = get_controller
        self.cfg = cfg
        self._client = client
        self._own_client = False
        self.limits = limits
        self._task: asyncio.Task | None = None
        self._running = False
        self._stopped = False
        self._instruction: str | None = None
        self._turn = 0
        self._last_text = ""
        self._problem: str | None = None
        self._images_ok = True
        self.log = Log()

    # ── public ────────────────────────────────────────────────────────────────
    def key_present(self) -> bool:
        return key_present()

    @property
    def busy(self) -> bool:
        """True while a run is going. The caller uses this to keep the runner and the voice link apart."""
        return self._running

    async def start(self, instruction: str) -> dict:
        """Start a run in the background and return at once: {"ok": bool, "message": str}."""
        refusal = self._refusal(instruction)
        if refusal:
            return {"ok": False, "message": refusal}
        self._running = True  # claimed now, so a second start in the same tick is refused
        self._stopped = False
        self._task = asyncio.create_task(self._background(instruction), name="muse-run")
        return {"ok": True, "message": f"started: {trim(instruction, 120)}"}

    async def stop(self) -> dict:
        """End the run now and stop the robot. Always allowed, also when nothing is running."""
        self._stopped = True
        # The run to end is the one going now. Taken before the halt below, so a run started by
        # someone else while this halt is under way is not cancelled by this older STOP.
        task = self._task
        # The robot first: cancelling the task can take a moment, the stop must not wait for it.
        await self._stop_robot()
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except BaseException:  # noqa: BLE001 - the task's own end is recorded in the log
                pass
        # A task cancelled before it ever ran never reaches its finally, so the claim start() made
        # would stay forever. The task is done now, so the claim can be dropped here in every case.
        if self._task is task:
            self._task = None
            self._running = False
        return {"ok": True, "message": "stopped"}

    async def close(self) -> None:
        await self.stop()
        if self._own_client and self._client is not None:
            try:
                await self._client.close()
            except Exception:  # noqa: BLE001
                pass
            self._client = None
            self._own_client = False

    def status(self) -> dict:
        return {
            "running": self._running,
            "model": self.cfg.muse.model,
            "key_present": key_present(),
            "instruction": self._instruction,
            "turn": self._turn,
            "max_turns": self.cfg.muse.max_turns,
            "last_text": trim(self._last_text, LAST_TEXT_CHARS),
            "log": [dict(e) for e in self.log.entries],
            "problem": self._problem,
        }

    async def run(self, instruction: str) -> dict:
        """Run one instruction to its end and return {"ok", "ended", "text", "turns", "problem"}.

        ended is one of: answered, max_turns, fallen, stopped, error.
        """
        refusal = self._refusal(instruction)
        if refusal:
            return {"ok": False, "ended": "refused", "text": "", "turns": 0, "problem": refusal}
        self._running = True
        self._stopped = False
        # The run goes in its own task so stop() can cancel it (and only it, not the caller's task).
        task = asyncio.create_task(self._run_claimed(instruction), name="muse-run")
        self._task = task
        try:
            return await task
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise  # our caller was cancelled, not just the run: pass it on
            return self._result("stopped")

    async def _run_claimed(self, instruction: str) -> dict:
        self._begin(instruction)
        ended = "error"
        try:
            ended = await self._loop(instruction)
        except asyncio.CancelledError:
            ended = "stopped"
            self.log.add("note", "stopped by STOP")
            raise
        except Exception as exc:  # noqa: BLE001 - every failure becomes a readable problem, and the robot stops
            self._problem = redact(f"the run failed: {type(exc).__name__}: {exc}")
            self.log.add("error", self._problem)
            log.warning("muse run failed: %s", self._problem)
        finally:
            # Simpler and safer than deciding whether the robot is already still: always stop.
            # stop() may cancel us while we are in here; shield the halt so it completes, and drop
            # the claim in an inner finally so a cancel can never leave the runner busy for good.
            try:
                await asyncio.shield(self._stop_robot())
            finally:
                self._running = False
                self._task = None
        return self._result(ended)

    def _result(self, ended: str) -> dict:
        return {"ok": ended == "answered", "ended": ended, "text": self._last_text, "turns": self._turn, "problem": self._problem}

    # ── the loop ──────────────────────────────────────────────────────────────
    def _refusal(self, instruction: str) -> str | None:
        if self._running:
            return "refused: a Muse run is already going; STOP it first or wait for it to end"
        if not isinstance(instruction, str) or not instruction.strip():
            return "refused: the instruction is empty"
        if self._client is None and not key_present():
            return f"refused: no API key. Set the {KEY_ENV} environment variable before starting duck-bridge"
        return None

    def _begin(self, instruction: str) -> None:
        self._instruction = instruction
        self._turn = 0
        self._last_text = ""
        self._problem = None
        self._images_ok = self.cfg.muse.send_frames
        self.log.clear()

    def _client_now(self) -> Any:
        if self._client is None:
            import openai  # imported here so the rest of the bridge starts without touching it

            # The SDK does not read MODEL_API_KEY by itself; it is passed here and kept by the client only.
            self._client = openai.AsyncOpenAI(base_url=self.cfg.muse.base_url, api_key=os.environ[KEY_ENV].strip(), timeout=60.0, max_retries=1)
            self._own_client = True
        return self._client

    def _system(self, turns_left: int) -> dict:
        note = f" This run has {turns_left} turn(s) left; each turn is one reply from you." if turns_left > 1 else (
            " This is your last turn: after it the run ends and the robot is stopped, so say what you did and what you saw."
        )
        return {"role": "system", "content": tools.INSTRUCTIONS + note}

    async def _loop(self, instruction: str) -> str:
        muse = self.cfg.muse
        messages: list[dict] = [self._system(muse.max_turns), {"role": "user", "content": instruction}]
        last_turn = muse.max_turns
        fall_seen = False
        while self._turn < last_turn:
            if self._stopped:
                return "stopped"
            self._turn += 1
            messages[0] = self._system(last_turn - self._turn + 1)
            reply = await self._ask(messages)
            if reply is None:
                return "error"
            if self._stopped:  # STOP came while the model was thinking: its answer is not used
                return "stopped"
            message = _get(_get(reply, "choices")[0], "message")
            text = _get(message, "content") or ""
            calls = list(_get(message, "tool_calls") or [])
            if text:
                self._last_text = text
                self.log.add("say", text)
            if not calls:
                return "answered"
            messages.append(self._assistant_message(text, calls))
            picture, acted = None, False
            for call in calls:
                # Each call is a physical action: check for STOP before every one, not once per turn.
                if self._stopped:
                    return "stopped"
                content, frame, name = await self._run_call(call)
                if not fall_seen and status_of(self._get_controller()) in ("FALLEN", "OFFLINE"):
                    fall_seen = True
                    word = status_of(self._get_controller())
                    content += (
                        f"\nNOTE from the bridge: the robot is now {word}. Do not try to move it. Tell the person what happened. "
                        f"This run ends within {TURNS_AFTER_FALL} turn(s)."
                    )
                    last_turn = min(last_turn, self._turn + TURNS_AFTER_FALL)
                    self.log.add("note", f"robot is {word}; ending within {TURNS_AFTER_FALL} turns")
                messages.append({"role": "tool", "tool_call_id": _get(call, "id"), "content": content})
                if frame is not None:
                    picture = frame
                elif name in ACTION_TOOLS:
                    # The robot acted after that picture was taken, so it no longer shows the scene;
                    # _add_picture takes a fresh one instead.
                    picture = None
                acted = acted or name in ACTION_TOOLS
            # Tool results are text only in Chat Completions, so the picture rides in one user message
            # after the tool answers (which must follow the assistant message directly).
            if self._images_ok and (picture is not None or acted):
                await self._add_picture(messages, picture)
        if fall_seen:
            return "fallen"
        self.log.add("note", f"reached max_turns ({muse.max_turns}); the robot was stopped")
        return "max_turns"

    async def _ask(self, messages: list[dict]) -> Any:
        """One request. A 400 on a request with pictures is retried once without them (see NOTES 14)."""
        client = self._client_now()
        try:
            return await client.chat.completions.create(model=self.cfg.muse.model, messages=messages, tools=nested_tools(self.limits or self.cfg.limits), tool_choice="auto")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            first = exc
        # How Meta wants pictures is unconfirmed: the image_url + base64 data URL form is the usual
        # OpenAI-compatible one. If it is refused, the run goes on blind rather than failing.
        if getattr(first, "status_code", None) == 400 and _has_images(messages):
            self._images_ok = False
            _replace_images(messages, 0, NO_PICTURE)
            self.log.add("note", "the API refused a request with a picture (400); retrying without pictures, and none will be sent for the rest of this run")
            try:
                return await client.chat.completions.create(model=self.cfg.muse.model, messages=messages, tools=nested_tools(self.limits or self.cfg.limits), tool_choice="auto")
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                first = exc
        self._problem = self._describe(first)
        self.log.add("error", self._problem)
        return None

    @staticmethod
    def _describe(exc: Exception) -> str:
        code = getattr(exc, "status_code", None)
        hint = {401: " (the key in MODEL_API_KEY was refused)", 404: " (no such model: check muse.model)", 429: " (rate limited: wait and try again)"}.get(code, "")
        head = f"Model API error {code}" if code else f"Model API error ({type(exc).__name__})"
        return redact(trim(f"{head}{hint}: {getattr(exc, 'message', None) or exc}", 500))

    @staticmethod
    def _assistant_message(text: str, calls: list) -> dict:
        """The whole assistant message, rebuilt as a plain dict so it goes back exactly as it came."""
        return {
            "role": "assistant",
            "content": text or None,
            "tool_calls": [
                {
                    "id": _get(c, "id"),
                    "type": _get(c, "type") or "function",
                    "function": {"name": _get(_get(c, "function"), "name"), "arguments": _get(_get(c, "function"), "arguments") or ""},
                }
                for c in calls
            ],
        }

    async def _run_call(self, call: Any) -> tuple[str, Any, str | None]:
        """Run one tool call; returns (text for the model, frame if one was taken, tool name)."""
        function = _get(call, "function")
        name = _get(function, "name") if function is not None else None
        if _get(call, "type", "function") != "function" or not name:
            self.log.add("error", "a tool call that is not a function call")
            return "rejected: only function tools exist here", None, None
        args, why = parse_arguments(_get(function, "arguments"))
        if args is None:
            self.log.add("error", f"{name}: bad arguments")
            return why, None, name
        result = await tools.call_tool(self._get_controller(), name, args, self.limits)
        brief = result.data.get("message") or ("ok" if result.ok else "failed")
        self.log.add("tool", f"{name} {json.dumps(args, separators=(',', ':'))} -> {brief}")
        text = result.text()
        if name == "get_frame" and result.image is not None:
            text += "\nThe picture follows in the next message." if self._images_ok else "\nPictures are not being sent in this run; you only get this description."
        return text, result.image, name

    async def _add_picture(self, messages: list[dict], frame: Any) -> None:
        """Add the newest camera picture as one user message, and drop all but the latest pictures."""
        if frame is None:
            frame = await self._get_controller().get_frame()
            if frame is None:
                return
        encoded = base64.b64encode(frame.data).decode("ascii")
        messages.append({
            "role": "user",
            "content": [
                {"type": "text", "text": f"[from the bridge, not the person] The newest camera picture, {frame.width}x{frame.height}, {round(frame.age_s, 1)} s old."},
                {"type": "image_url", "image_url": {"url": f"data:{frame.mime or 'image/jpeg'};base64,{encoded}"}},
            ],
        })
        _replace_images(messages, KEEP_IMAGES, OLD_PICTURE)

    # ── helpers ───────────────────────────────────────────────────────────────
    async def _background(self, instruction: str) -> None:
        try:
            await self._run_claimed(instruction)
        except asyncio.CancelledError:
            pass  # stop() cancelled us; run() already stopped the robot and logged it

    async def _stop_robot(self) -> None:
        try:
            await self._get_controller().stop(STOP_REASON)
        except Exception as exc:  # noqa: BLE001 - the robot's own deadman still stops it within 0.5 s
            log.warning("muse: stop failed: %s", exc)


__all__ = ["MuseRunner", "key_present", "nested_tools", "flat_tools"]
