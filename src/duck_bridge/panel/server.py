"""The panel: one local web page a vision model can drive with single clicks and single keys.

A small HTTP server on the loopback interface, nothing else. It has no login, so it trusts nothing
that could come from another web page: the Host must be this server, a POST must be JSON and must
not carry a foreign Origin. A page on some other site that tries to reach it gets refused before the
robot hears of it.

    GET  /              the page
    GET  /api/state     what the page shows (polled)
    GET  /frame.jpg     the newest camera frame, upright
    POST /api/cmd       {"text": "fwd 0.3 1"}   answers at once; the outcome arrives in /api/state
    POST /api/stop      stop, now
    GET  /settings      the Settings page          GET  /api/app        what it shows
    POST /api/settings  {"target": "sim", ...}     POST /api/brain      {"which": "muse", "action": "start", "instruction": "..."}
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import time
from importlib import resources

from ..backends.base import Frame
from ..commands import ALIASES, CommandError, run_command
from ..config import Config
from ..controller import ActionResult, Controller

log = logging.getLogger("duck_bridge.panel")

MAX_HEAD = 16 * 1024
MAX_BODY = 4 * 1024
READ_TIMEOUT_S = 5.0
SKILLS_EVERY_S = 5.0
FRAME_MIN_INTERVAL_S = 0.08
# Skills get a key each, in this order. The letters are the ones no fixed button uses.
SKILL_KEYS = "1234567890qryfhzxc"
# Skills that already have a button of their own.
OWN_BUTTON = ("sit_toggle", "ground_pick")
STOP_WORDS = {"stop"} | {alias for alias, target in ALIASES.items() if target == "stop"}
ASK_WORDS = ("state", "skills", "help")


class Panel:
    def __init__(self, controller: Controller, cfg: Config, bridge=None):
        self.controller = controller
        self.cfg = cfg
        self.bridge = bridge  # the app around the panel, when there is one: settings, Muse, MCP
        self._writers: set[asyncio.StreamWriter] = set()
        self._hidden_skills = 0
        self._frame_bytes: bytes | None = None
        self.host = cfg.panel.host
        self.port = cfg.panel.port
        self._server: asyncio.base_events.Server | None = None
        files = resources.files(__package__)
        self._page = files.joinpath("index.html").read_bytes()
        self._settings_page = files.joinpath("settings.html").read_bytes()
        self._icon = files.joinpath("icon.png").read_bytes()
        self._n = 0
        self._last: dict | None = None
        self._active: dict | None = None
        self._tasks: set[asyncio.Task] = set()
        self._skills: list[dict] = []
        self._skills_task: asyncio.Task | None = None
        self._frame: Frame | None = None
        self._frame_at = 0.0
        self._frame_lock = asyncio.Lock()
        self._frame_n = 0
        self._frame_changed_at = 0.0
        self.hotkey_on = False  # set by whoever started the global key
        self.hotkey_problem: str | None = None

    @property
    def url(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"http://{host}:{self.port}/"

    # ── lifecycle ─────────────────────────────────────────────────────────────
    async def start(self) -> None:
        self._server = await asyncio.start_server(self._client, self.host, self.port, limit=MAX_HEAD)
        self._skills_task = asyncio.create_task(self._watch_skills(), name="panel-skills")

    async def close(self) -> None:
        if self._skills_task:
            self._skills_task.cancel()
        for task in list(self._tasks):
            task.cancel()
        if self._server:
            self._server.close()
        # Not wait_closed(): since Python 3.12 it waits for every open connection, and a browser's idle
        # spare socket would hold the shutdown (and the robot's last stop) for seconds.
        for writer in list(self._writers):
            try:
                writer.transport.abort()
            except Exception:  # noqa: BLE001
                pass

    def switch(self, controller: Controller) -> None:
        """The bridge connected to another robot: forget what was known about the old one."""
        self.controller = controller
        self._skills, self._hidden_skills = [], 0
        self._frame = self._frame_bytes = None
        self._active = None

    async def _watch_skills(self) -> None:
        while True:
            try:
                if self.controller.get_state()["connected"]:
                    names = [s for s in await self.controller.list_skills() if s.name not in OWN_BUTTON]
                    if names:
                        # A skill keeps its key for as long as the page lives: a button that moved
                        # would be a button pressed by mistake.
                        keys = {s["name"]: s["key"] for s in self._skills}
                        free = [k for k in SKILL_KEYS if k not in keys.values()]
                        out = []
                        for skill in names:
                            key = keys.get(skill.name) or (free.pop(0) if free else "")
                            if key:  # a skill with no key left has no button; the page says how many
                                out.append({"name": skill.name, "kind": skill.kind, "key": key, "seconds": skill.duration_s})
                        self._skills, self._hidden_skills = out, len(names) - len(out)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.debug("skills: %s", exc)
            await asyncio.sleep(SKILLS_EVERY_S if self._skills else 0.5)

    # ── what the page asks for ────────────────────────────────────────────────
    def state(self) -> dict:
        d, lim = self.cfg.defaults, self.cfg.limits
        state = self.controller.get_state()
        if self._hidden_skills:
            state["warnings"].append(f"{self._hidden_skills} more skills have no button; type: do NAME")
        state["panel"] = {
            "brains": None if self.bridge is None else self.bridge.brains(),
            "target": None if self.bridge is None else self.bridge.target,
            "busy": None if self._active is None else self._active["text"],
            "last": self._last,
            "skills": self._skills,
            "tof": self.controller.get_tof(),
            # age_s: how long ago the picture last changed, as far as the bridge can tell.
            "frame": None if self._frame is None else {
                "n": self._frame_n,
                "age_s": round(max(time.monotonic() - self._frame_at + self._frame.age_s, 0.0), 2),
                "same_for_s": round(time.monotonic() - self._frame_changed_at, 2),
            },
            # What a press really does: the default, cut down to its cap (the page shows these numbers).
            "defaults": {
                "forward_vx": min(d.forward_vx, lim.vx_forward_max), "back_vx": min(d.back_vx, lim.vx_back_max),
                "turn_wz": min(d.turn_wz, lim.wz_max), "duration_s": min(d.duration_s, lim.max_duration_s),
                "look_step_deg": d.look_step_deg,
            },
            # "" when a walk key would be taken, else the controller's own reason for refusing it.
            "walk_blocked": self.controller.walk_refusal(),
            # The same for a skill button (G and the skill grid).
            "skill_blocked": self.controller.skill_refusal(),
            # "" normally; what is not as the person asked (e.g. the robot could not be reached at start).
            "notice": "" if self.bridge is None else self.bridge.notice,
            "notice_detail": "" if self.bridge is None else self.bridge.notice_detail,
            "hotkey": self.cfg.panel.stop_hotkey,
            "hotkey_on": self.hotkey_on,
            "hotkey_problem": self.hotkey_problem,
        }
        return state

    def _record(self, n: int, text: str, ok: bool, message: str) -> None:
        # A STOP pressed while a move runs is numbered after it and stays on show when the move
        # then reports that it was stopped.
        if self._last is None or n >= self._last["n"]:
            self._last = {"n": n, "text": text, "ok": ok, "message": message}

    def _next(self) -> int:
        self._n += 1
        return self._n

    async def stop(self, source: str = "STOP") -> dict:
        n = self._next()
        if self.bridge is not None:
            result = await self.bridge.operator_stop(source)
        else:
            result = await self.controller.stop(source)
        self._record(n, source, result.ok, result.message)
        return {"accepted": True, "n": n, "message": result.message}

    def command(self, text: str) -> tuple[dict, asyncio.Task | None]:
        """Start one line. Returns at once; the outcome is in `state()["panel"]["last"]`."""
        text = " ".join(str(text).split())[:120]
        word = text.split()[0].lower() if text else ""
        if not word:
            return {"accepted": False, "message": "empty command"}, None
        if word in STOP_WORDS:
            task = asyncio.ensure_future(self.stop("STOP"))
            return {"accepted": True, "message": "stopping"}, task
        if word in ASK_WORDS:
            return {"accepted": False, "message": f"{word} is shown on the page already"}, None
        if self._active is not None:
            # One thing at a time. Not recorded as the last result: that place belongs to the
            # action that is running.
            return {"accepted": False, "message": f"busy: {self._active['text']} is still running"}, None
        n = self._next()
        self._active = {"n": n, "text": text}
        task = asyncio.create_task(self._run(n, text), name=f"panel-cmd-{n}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return {"accepted": True, "n": n, "message": "started"}, task

    async def _run(self, n: int, text: str) -> None:
        try:
            result = await run_command(self.controller, text)
            if isinstance(result, ActionResult):
                message = result.message
                if result.clamped:
                    message += f" [capped: {'; '.join(result.clamped)}]"
                self._record(n, text, result.ok, message)
            else:
                self._record(n, text, True, "done")
        except CommandError as exc:
            self._record(n, text, False, f"not understood: {exc}")
        except asyncio.CancelledError:
            self._record(n, text, False, "cancelled: the bridge is closing")
            raise
        except Exception as exc:  # noqa: BLE001
            log.exception("command failed: %s", text)
            self._record(n, text, False, f"failed: {exc}")
        finally:
            if self._active is not None and self._active["n"] == n:
                self._active = None

    async def frame(self) -> Frame | None:
        async with self._frame_lock:
            now = time.monotonic()
            if now - self._frame_at >= FRAME_MIN_INTERVAL_S:
                frame = await self.controller.get_frame()
                self._frame_at = now
                # The number counts pictures, not requests: a camera that froze keeps its last number.
                if frame is not None and frame.data != self._frame_bytes:
                    self._frame_n += 1
                    self._frame_bytes = frame.data
                    self._frame_changed_at = now
                self._frame = frame
            return self._frame

    # ── HTTP ──────────────────────────────────────────────────────────────────
    def _host_ok(self, value: str | None) -> bool:
        if not value:
            return False
        name, _, port = value.strip().lower().rpartition(":")
        if not name or port != str(self.port):
            return False
        if name == "localhost":
            return True
        try:
            return ipaddress.ip_address(name.strip("[]")).is_loopback
        except ValueError:
            return False

    def _post_ok(self, headers: dict[str, str]) -> str | None:
        """Why this POST is not from the panel's own page (or a local tool), or None."""
        origin = headers.get("origin")
        if origin is not None:
            scheme, _, rest = origin.partition("://")
            if scheme != "http" or not self._host_ok(rest):
                return "foreign origin"
        if headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none"):
            return "cross-site request"
        if headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            return "content-type must be application/json"
        return None

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.add(writer)
        try:
            try:
                # The time limit covers reading the request only. What it asks for, a STOP above all,
                # then runs to its end whatever the client does.
                request = await asyncio.wait_for(self._read(reader), READ_TIMEOUT_S + 2)
                status, ctype, body = await self._handle(*request)
            except (asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError, ValueError):
                status, ctype, body = 400, "text/plain", b"bad request"
            except Exception:  # noqa: BLE001
                log.exception("panel request failed")
                status, ctype, body = 500, "text/plain", b"error"
            reason = {200: "OK", 400: "Bad Request", 403: "Forbidden", 404: "Not Found", 405: "Method Not Allowed", 500: "Error", 503: "Unavailable"}.get(status, "OK")
            head = (
                f"HTTP/1.1 {status} {reason}\r\nContent-Type: {ctype}\r\nContent-Length: {len(body)}\r\n"
                "Cache-Control: no-store\r\nX-Content-Type-Options: nosniff\r\nX-Frame-Options: DENY\r\n"
                "Cross-Origin-Resource-Policy: same-origin\r\nReferrer-Policy: no-referrer\r\n"
                "Content-Security-Policy: default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src 'self' blob: data:\r\n"
                "Connection: close\r\n\r\n"
            )
            try:
                writer.write(head.encode("ascii") + body)
                await writer.drain()
            except ConnectionError:
                pass
        finally:
            self._writers.discard(writer)
            writer.close()

    async def _read(self, reader: asyncio.StreamReader) -> tuple[str, str, dict[str, str], bytes]:
        raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), READ_TIMEOUT_S)
        lines = raw.decode("latin-1").split("\r\n")
        method, target, _version = lines[0].split(" ", 2)
        headers: dict[str, str] = {}
        for line in lines[1:]:
            if line:
                name, _, value = line.partition(":")
                headers[name.strip().lower()] = value.strip()
        body = b""
        if method == "POST":
            length = int(headers.get("content-length", "0"))
            if not 0 <= length <= MAX_BODY:
                raise ValueError("body too large")
            body = await asyncio.wait_for(reader.readexactly(length), READ_TIMEOUT_S) if length else b""
        return method, target, headers, body

    async def _handle(self, method: str, target: str, headers: dict[str, str], body: bytes) -> tuple[int, str, bytes]:
        if not self._host_ok(headers.get("host")):
            # A name that is not this machine's loopback: a page elsewhere pointing its own name here.
            return 403, "text/plain", b"wrong host"
        path = target.split("?", 1)[0]

        def as_json(value: object) -> tuple[int, str, bytes]:
            return 200, "application/json", json.dumps(value).encode()

        if method == "GET":
            # Another site may not even load these as a picture or a script.
            if headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none"):
                return 403, "text/plain", b"cross-site request"
            if path in ("/", "/index.html"):
                return 200, "text/html; charset=utf-8", self._page
            if path == "/settings":
                return 200, "text/html; charset=utf-8", self._settings_page
            if path == "/icon.png":
                return 200, "image/png", self._icon
            if path == "/api/state":
                return as_json(self.state())
            if path == "/api/app" and self.bridge is not None:
                return as_json(self.bridge.app_state())
            if path == "/frame.jpg":
                frame = await self.frame()
                if frame is None:
                    return 404, "text/plain", b"no camera"
                return 200, frame.mime, frame.data
            return 404, "text/plain", b"not found"
        if method != "POST":
            return 405, "text/plain", b"method not allowed"
        refused = self._post_ok(headers)
        if refused:
            return 403, "text/plain", refused.encode()
        if path == "/api/stop":
            return as_json(await asyncio.shield(asyncio.ensure_future(self.stop("STOP"))))
        try:
            data = json.loads(body or b"{}")
        except json.JSONDecodeError:
            return 400, "text/plain", b"not JSON"
        if not isinstance(data, dict):
            return 400, "text/plain", b"not a JSON object"
        if path == "/api/cmd":
            text = data.get("text")
            if not isinstance(text, str):
                return 400, "text/plain", b"text must be a string"
            answer, task = self.command(text)
            if task is not None and text.split() and text.split()[0].lower() in STOP_WORDS:
                answer = await asyncio.shield(task)
            return as_json(answer)
        if self.bridge is not None:
            if path == "/api/settings":
                return as_json(await self.bridge.apply(data))
            if path == "/api/brain":
                return as_json(await self.bridge.brain(str(data.get("which")), str(data.get("action")), str(data.get("instruction") or "")[:2000]))
            if path == "/api/mcp-token":
                # A POST, so that no other page can ask for it; shown only when the person clicks.
                # Only the temporary token is ever handed out: one from the environment is the
                # person's own secret (and the public-mode key), and stays where they put it.
                mcp = self.bridge.mcp
                if mcp is None:
                    return as_json({"ok": False, "token": None, "message": "the MCP server is off"})
                if mcp.token_source == "env":
                    return as_json({"ok": True, "token": None, "message": "the token is set in DUCK_BRIDGE_MCP_TOKEN"})
                return as_json({"ok": True, "token": mcp.token, "message": "temporary token for this run"})
        return 404, "text/plain", b"not found"
