"""The MCP server: the eight DuckLink tools over Streamable HTTP, for Muse and any other MCP client.

    POST http://127.0.0.1:8766/mcp      Authorization: Bearer <token>

What this file adds on top of `tools.call_tool` is only the door: who may knock, from where, and
how big the knock may be. The tools themselves, and every cap, live in tools.py and controller.py.

Two modes, chosen by `[mcp] public` at start():

- local (default): for clients on this machine. Host must be loopback:port (DNS rebinding), a
  browser Origin must be this server, and anything that came through a proxy or tunnel is refused.
  The token is DUCK_BRIDGE_MCP_TOKEN, or a fresh one per run that the Settings page shows.
- public: a tunnel (Cloudflare, Tailscale Funnel) points at the loopback port. The Host is the
  tunnel's name, so it is not checked; the token must come from the environment and be long; and
  every move is held to `Config.public_limits()`.

Runs inside the caller's asyncio loop: start() and close(), no asyncio.run, no signal handlers.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import time
from typing import Any, Callable

import mcp_types as types
import uvicorn
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings

from . import __version__
from .config import Config
from .controller import Controller, clamp_move, plan_phases
from .tools import INSTRUCTIONS, TOOL_NAMES, TOOLS, ToolResult, call_tool, tool_specs

log = logging.getLogger("duck_bridge.mcp")

TOKEN_ENV = "DUCK_BRIDGE_MCP_TOKEN"
MIN_PUBLIC_TOKEN = 24
PATH = "/mcp"
# A tool call is a few hundred bytes. Anything near this is not a tool call.
MAX_BODY = 64 * 1024
# On close, a request still running (a move) gets this long before it is cancelled. The controller
# owns the robot either way: cancelling the wait does not leave anything moving.
GRACE_S = 1
# Headers that a reverse proxy or tunnel adds. Their presence means the request did not come from
# this machine directly, whatever the socket says (a tunnel connects from 127.0.0.1 too).
TUNNEL_HEADERS = ("x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "forwarded", "cf-connecting-ip", "cf-ray", "cdn-loop", "x-real-ip")
TUNNEL_PREFIXES = ("tailscale-",)
LOCAL_ONLY = "this server is in local mode; set [mcp] public = true to use it through a tunnel"
# What a header value may hold (RFC 9110 visible characters). A token outside this could not be sent.
TOKEN_CHARS = re.compile(r"^[\x21-\x7e]+$")


class McpError(RuntimeError):
    """The MCP server cannot start as configured. The message says what to change."""


class _QuietServer(uvicorn.Server):
    # uvicorn would take over SIGINT/SIGTERM. The loop belongs to the app, and so do its signals.
    @contextlib.contextmanager
    def capture_signals(self):
        yield


def _schema_problem(name: str, args: Any) -> str | None:
    """Why `args` does not fit the tool's schema, or None. Malformed calls never reach the controller."""
    spec = next((t for t in TOOLS if t["name"] == name), None)
    if spec is None:
        return f"no tool named {name[:64]!r}; the tools are {', '.join(TOOL_NAMES)}"
    if args is None:
        args = {}
    if not isinstance(args, dict):
        return "arguments must be an object"
    props, required = spec["parameters"]["properties"], spec["parameters"]["required"]
    extra = sorted(set(args) - set(props))
    if extra:
        return f"unknown argument: {', '.join(extra)}; {name} takes {', '.join(props) or 'no arguments'}"
    missing = [k for k in required if k not in args]
    if missing:
        return f"missing argument: {', '.join(missing)}"
    for key, value in args.items():
        kind = props[key]["type"]
        if kind == "number" and (isinstance(value, bool) or not isinstance(value, (int, float))):
            return f"{key} must be a number, got {json.dumps(value)[:40]}"
        if kind == "boolean" and not isinstance(value, bool):
            return f"{key} must be true or false"
        if kind == "string" and not isinstance(value, str):
            return f"{key} must be a string"
    return None


def _public_kick_problem(args: dict | None, cfg: Config) -> str | None:
    """A backstop: why a public move's plan would break the public caps, or None.

    The controller plans the start kick inside the caps it is given (plan_phases takes `limits`), so
    this should find nothing. It runs the same planning once more, for the worst case (gait not
    running), and refuses rather than trusts if the plan ever comes out above the public caps.
    """
    if not isinstance(args, dict) or not cfg.kick.enabled:
        return None
    try:
        vx, wz, duration_s = (float(args[k]) for k in ("vx", "wz", "duration_s"))
        if vx == 0.0 and wz == 0.0:
            return None  # a zero move is a stop, and a stop is never refused
        pub = cfg.public_limits()
        vx, wz, duration_s, _ = clamp_move(vx, wz, duration_s, cfg, pub)
        phases, _ = plan_phases(vx, wz, duration_s, False, cfg, pub)
    except (KeyError, TypeError, ValueError):
        return None  # call_tool gives the model the precise reason
    fastest = max((p.vx for p in phases), default=0.0)
    total = sum(p.duration_s for p in phases)
    if fastest <= pub.vx_forward_max + 1e-9 and total <= pub.max_duration_s + 1e-9:
        return None
    hint = f"use vx between {cfg.kick.min_start_vx:g} and {pub.vx_forward_max:g} m/s" if cfg.kick.min_start_vx <= pub.vx_forward_max + 1e-9 else "no slow, backward or on-the-spot move is possible in public mode with this config"
    return (
        f"rejected: from standing this move needs a start kick at {fastest:g} m/s for {total:g} s in all, "
        f"above the public caps ({pub.vx_forward_max:g} m/s, {pub.max_duration_s:g} s). Nothing was sent; {hint}"
    )


def _loopback(host: str) -> bool:
    try:
        return host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class McpServer:
    def __init__(self, get_controller: Callable[[], Controller | None], cfg: Config, temporary_token: str | None = None):
        """`temporary_token`: the one to use when DUCK_BRIDGE_MCP_TOKEN is not set. The app keeps it
        for the whole run, so a client set up from the Settings page outlives an MCP restart."""
        # A callable, not a controller: the app swaps the controller on reconnect, and the server
        # must always talk to the current one.
        self._get_controller = get_controller
        self._cfg = cfg
        self._public = cfg.mcp.public
        self._temporary = temporary_token or secrets.token_urlsafe(32)
        self._token: str | None = None
        self._token_source: str | None = None
        self._port = cfg.mcp.port
        self._uv: _QuietServer | None = None
        self._task = None
        self._calls = 0
        self._last: dict | None = None  # {tool, ok, at}
        self._problem: str | None = None
        self._closing = asyncio.Event()
        self._resolve_token()

    # ── what the settings page reads ──────────────────────────────────────────
    @property
    def url(self) -> str:
        host = self._cfg.mcp.host
        host = f"[{host}]" if ":" in host else host
        return f"http://{host}:{self._port}{PATH}"

    @property
    def token_source(self) -> str | None:
        """"env" (DUCK_BRIDGE_MCP_TOKEN) or "temporary" (made for this run)."""
        return self._token_source

    @property
    def token(self) -> str | None:
        """The token itself. For the settings page only: never log it, never put it in status()."""
        return self._token

    @property
    def running(self) -> bool:
        return self._uv is not None and self._uv.started and self._task is not None and not self._task.done()

    def status(self) -> dict:
        last = None
        if self._last is not None:
            last = {"tool": self._last["tool"], "ok": self._last["ok"], "at_age_s": round(time.monotonic() - self._last["at"], 1)}
        return {
            "running": self.running,
            "url": self.url,
            "public": self._public,
            "token_source": self._token_source,
            "calls": self._calls,
            "last_call": last,
            "problem": self._problem,
        }

    # ── lifecycle ─────────────────────────────────────────────────────────────
    def _resolve_token(self) -> None:
        env = os.environ.get(TOKEN_ENV, "").strip()
        if env:
            self._token, self._token_source = env, "env"
        else:
            self._token, self._token_source = self._temporary, "temporary"

    def _fail(self, message: str) -> McpError:
        self._problem = message
        return McpError(message)

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._problem = None
        self._closing = asyncio.Event()
        self._public = self._cfg.mcp.public
        self._resolve_token()
        if self._token_source == "env" and not TOKEN_CHARS.match(self._token or ""):
            raise self._fail(f"{TOKEN_ENV} holds a space or a character a header cannot carry; use letters, digits and - _ . ~")
        if self._public:
            if self._token_source != "env":
                raise self._fail(f"[mcp] public = true needs a token from the environment: set {TOKEN_ENV} (at least {MIN_PUBLIC_TOKEN} characters) and start again")
            if len(self._token) < MIN_PUBLIC_TOKEN:
                raise self._fail(f"{TOKEN_ENV} is too short for public mode: it has {len(self._token)} characters, at least {MIN_PUBLIC_TOKEN} are needed")
        host = self._cfg.mcp.host
        if not _loopback(host):
            raise self._fail(f"mcp.host {host!r} is not a loopback address; a tunnel connects to 127.0.0.1 too")

        # Bind here rather than inside uvicorn: uvicorn turns a busy port into sys.exit().
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1" if host == "localhost" else host, self._cfg.mcp.port))
            sock.listen(64)
            sock.setblocking(False)
        except OSError as exc:
            sock.close()
            raise self._fail(f"cannot listen on {host}:{self._cfg.mcp.port} ({exc.strerror or exc}); is another duck-bridge running? Change [mcp] port") from None
        self._port = sock.getsockname()[1]

        manager = StreamableHTTPSessionManager(
            app=self._build_mcp(),
            # Stateless: every POST stands alone. A tunnel that reconnects, or a bridge that restarts,
            # leaves no session behind for the client to trip over.
            stateless=True,
            # Plain JSON answers, no SSE: Cloudflare quick tunnels do not carry SSE, and buffering
            # proxies handle JSON better. Nothing here streams: one call, one answer.
            json_response=True,
            # Host and Origin are checked in _door, where the mode is known; the SDK's check would
            # refuse every tunnel.
            security_settings=TransportSecuritySettings(enable_dns_rebinding_protection=False),
            max_request_body_size=MAX_BODY,
        )
        config = uvicorn.Config(
            self._door(manager),
            lifespan="off",       # the session manager is run by serve() below, not by uvicorn
            log_config=None,      # leave the app's logging alone
            access_log=False,     # paths only, but nothing here needs a log line per call
            log_level="warning",
            ws="none",
            timeout_graceful_shutdown=GRACE_S,
        )
        self._uv = _QuietServer(config)

        async def serve() -> None:
            try:
                async with manager.run():
                    await self._uv.serve(sockets=[sock])
            except asyncio.CancelledError:
                raise
            except (Exception, SystemExit) as exc:
                # SystemExit too: uvicorn uses it for startup failures, and a task that lets it out
                # would stop the app's whole loop.
                self._problem = self._scrub(f"the MCP server stopped: {exc or type(exc).__name__}")
                log.warning("%s", self._problem)
            finally:
                sock.close()

        self._task = asyncio.create_task(serve(), name="duck-mcp")
        for _ in range(500):
            if self._uv.started or self._task.done():
                break
            await asyncio.sleep(0.01)
        if not self._uv.started:
            await self.close()
            raise self._fail(self._problem or "the MCP server did not start within 5 s")
        log.info("MCP server on %s (%s mode, %s token)", self.url, "public" if self._public else "local", self._token_source)

    async def close(self) -> None:
        task, uv = self._task, self._uv
        if task is None:
            return
        # Calls still waiting (a move) answer now, so their responses end cleanly instead of being
        # cut off by uvicorn's shutdown.
        self._closing.set()
        if uv is not None:
            uv.should_exit = True
        try:
            # uvicorn ends idle connections at once and gives running requests GRACE_S.
            await asyncio.wait_for(asyncio.shield(task), GRACE_S + 0.5)
        except asyncio.TimeoutError:
            task.cancel()
        except Exception:  # noqa: BLE001 - already recorded in _problem
            pass
        if not task.done():
            with contextlib.suppress(BaseException):
                await task
        self._task = None

    # ── the door ──────────────────────────────────────────────────────────────
    def _door(self, inner):
        """ASGI app in front of the SDK: path, tunnel headers, Host, Origin, then the token."""

        async def app(scope, receive, send) -> None:
            if scope["type"] != "http":
                return
            if scope["path"].rstrip("/") != PATH:
                await _reply(send, 404, f"nothing here; the MCP endpoint is {PATH}")
                return
            headers: dict[str, list[str]] = {}
            for k, v in scope["headers"]:
                headers.setdefault(k.decode("latin-1").lower(), []).append(v.decode("latin-1"))
            refusal = self._check_local(headers) if not self._public else self._check_public(headers)
            if refusal:
                await _reply(send, *refusal)
                return
            if not self._authorized(headers.get("authorization", [])):
                await _reply(send, 401, "missing or wrong token: send Authorization: Bearer <token>", [(b"www-authenticate", b'Bearer realm="duck-bridge"')])
                return
            await inner.handle_request(scope, receive, send)

        return app

    def _check_local(self, headers: dict[str, list[str]]) -> tuple[int, str] | None:
        if any(h in headers for h in TUNNEL_HEADERS) or any(h.startswith(TUNNEL_PREFIXES) for h in headers):
            return 403, LOCAL_ONLY
        hosts = headers.get("host", [])
        # The configured host too: start() accepts any loopback address (127.0.0.2, ::1, ...) and
        # the url it reports uses that host, so requests to that url must pass.
        bound = self._cfg.mcp.host.lower()
        names = {"127.0.0.1", "localhost", "[::1]", f"[{bound}]" if ":" in bound else bound}
        allowed = {f"{h}:{self._port}" for h in names}
        if len(hosts) != 1 or hosts[0].lower() not in allowed:
            # A web page that rebinds its own name to 127.0.0.1 still sends its own name here.
            return 403, f"Host must be 127.0.0.1:{self._port} or localhost:{self._port}; {LOCAL_ONLY}"
        origins = headers.get("origin", [])
        if origins and (len(origins) > 1 or origins[0].lower() not in {f"http://{h}" for h in allowed}):
            return 403, "requests from a web page on another site are refused"
        return None

    def _check_public(self, headers: dict[str, list[str]]) -> tuple[int, str] | None:
        # The tunnel's hostname arrives as Host, so Host says nothing here; the token is the defence.
        # A browser page could still try, so an Origin must at least be the same host the request
        # was sent to. Server-side clients (Muse's cloud, the SDK) send no Origin at all.
        origins = headers.get("origin", [])
        if origins:
            hosts = headers.get("host", [""])
            same = {f"https://{hosts[0]}".lower(), f"http://{hosts[0]}".lower()}
            if len(origins) > 1 or origins[0].lower() not in same:
                return 403, "requests from a web page on another site are refused"
        return None

    def _authorized(self, values: list[str]) -> bool:
        if len(values) != 1 or not self._token:
            return False
        scheme, _, given = values[0].strip().partition(" ")
        if scheme.lower() != "bearer":
            return False
        return hmac.compare_digest(given.strip().encode("utf-8", "replace"), self._token.encode())

    def _scrub(self, text: str) -> str:
        return text.replace(self._token, "<token>") if self._token else text

    # ── the tools ─────────────────────────────────────────────────────────────
    def _build_mcp(self) -> Server:
        async def list_tools(ctx, params) -> types.ListToolsResult:
            # Built when asked, from the caps that apply to this server's callers right now.
            limits = self._cfg.public_limits() if self._public else self._cfg.limits
            return types.ListToolsResult(tools=[types.Tool(name=t["name"], description=t["description"], input_schema=t["parameters"]) for t in tool_specs(limits)])

        async def call(ctx, params: types.CallToolRequestParams) -> types.CallToolResult:
            return await self._call(params.name, params.arguments)

        return Server("duck-bridge", version=__version__, instructions=INSTRUCTIONS, on_list_tools=list_tools, on_call_tool=call)

    async def _call(self, name: str, args: dict | None) -> types.CallToolResult:
        self._calls += 1
        problem = _schema_problem(name, args)
        if problem is not None:
            # A malformed call is the caller's mistake, not the robot's answer: isError says so.
            self._last = {"tool": name[:64], "ok": False, "at": time.monotonic()}
            return _text({"ok": False, "message": f"rejected: {problem}"}, error=True)
        if self._public and name == "move":
            kick = _public_kick_problem(args, self._cfg)
            if kick is not None:
                # A refusal, not a malformed call: isError stays False, like any other refused action.
                self._last = {"tool": name, "ok": False, "at": time.monotonic()}
                return _text({"ok": False, "action": "move", "message": kick, "clamped": []})
        controller = self._get_controller()
        if controller is None:
            self._last = {"tool": name, "ok": False, "at": time.monotonic()}
            return _text({"ok": False, "message": "the bridge has no robot connection right now; try again in a moment"})
        limits = self._cfg.public_limits() if self._public else None
        try:
            result = await self._unless_closing(call_tool(controller, name, args, limits=limits))
            if result is None:
                self._last = {"tool": name, "ok": False, "at": time.monotonic()}
                return _text({"ok": False, "message": "the MCP server is shutting down; this call was not waited for. The bridge's own limits still end any motion"})
        except Exception as exc:  # noqa: BLE001 - the caller is a model; give it a reason, not a trace
            log.exception("tool %s failed", name)
            self._last = {"tool": name, "ok": False, "at": time.monotonic()}
            return _text({"ok": False, "message": self._scrub(f"the bridge failed while running {name}: {exc or type(exc).__name__}")})
        self._last = {"tool": name, "ok": result.ok, "at": time.monotonic()}
        # A refused action is still a proper answer (ok:false and why), so isError stays False.
        if result.image is not None:
            frame = result.image
            return types.CallToolResult(
                content=[
                    types.ImageContent(data=base64.b64encode(frame.data).decode("ascii"), mime_type=frame.mime),
                    types.TextContent(text=result.text()),
                ]
            )
        return types.CallToolResult(content=[types.TextContent(text=result.text())])


    async def _unless_closing(self, coro) -> ToolResult | None:
        # Only the wait is dropped: the controller owns the motion and ends it by itself.
        call = asyncio.ensure_future(coro)
        closing = asyncio.ensure_future(self._closing.wait())
        try:
            await asyncio.wait({call, closing}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            closing.cancel()
            if not call.done():
                call.cancel()
        return call.result() if call.done() and not call.cancelled() else None


def _text(data: dict, error: bool = False) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(text=json.dumps(data, ensure_ascii=False, separators=(",", ":")))], is_error=error)


async def _reply(send, status: int, message: str, extra: list[tuple[bytes, bytes]] | None = None) -> None:
    body = json.dumps({"error": message}).encode()
    headers = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())] + (extra or [])
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})
