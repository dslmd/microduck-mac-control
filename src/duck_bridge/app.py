"""The whole bridge as one object: the robot link, the panel, the MCP server, the Muse runner.

Everything that can drive the duck is started, stopped and reconnected from here, so there is one
place that knows what is running and one way out: `close()`, which stops the robot first.
"""
from __future__ import annotations

import asyncio
import dataclasses
import ipaddress
import logging
import secrets
import time

from .backends.base import Backend
from .config import Config, ConfigError
from .controller import ActionResult, Controller

log = logging.getLogger("duck_bridge.app")

# After a person presses STOP, commands from outside (MCP) are refused for this long. A stop that the
# remote model overrides half a second later is not a stop.
HOLD_AFTER_STOP_S = 10.0
SETTINGS = {
    # what the Settings page may change: name -> (section, key, type)
    "target": ("app", "target", str),
    "forward_vx": ("defaults", "forward_vx", float),
    "back_vx": ("defaults", "back_vx", float),
    "turn_wz": ("defaults", "turn_wz", float),
    "duration_s": ("defaults", "duration_s", float),
    "look_step_deg": ("defaults", "look_step_deg", float),
    "mcp_enabled": ("mcp", "enabled", bool),
    "mcp_public": ("mcp", "public", bool),
    "muse_model": ("muse", "model", str),
    "muse_send_frames": ("muse", "send_frames", bool),
}
# A default above its cap would only be cut down at every press: the Settings page refuses it.
CAPS = {
    # setting -> (limit field, unit)
    "forward_vx": ("vx_forward_max", "m/s"),
    "back_vx": ("vx_back_max", "m/s"),
    "turn_wz": ("wz_max", "rad/s"),
    "duration_s": ("max_duration_s", "s"),
}


def check_target(target: str) -> str:
    target = str(target).strip()
    if target in ("sim", "fake"):
        return target
    try:
        address = ipaddress.ip_address(target)
    except ValueError as exc:
        raise ConfigError(f"the target must be sim, fake or an IP address, not {target!r}") from exc
    # The drive stream goes to one robot. An address that means "any", "everyone" or "nobody" is refused.
    if address.is_unspecified or address.is_multicast or address.is_reserved or str(address) == "255.255.255.255":
        raise ConfigError(f"{address} is not the address of one robot (unspecified, broadcast, multicast or reserved)")
    return str(address)


def _zero(value) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and value == 0


def build_backend(cfg: Config, target: str) -> Backend:
    target = check_target(target)
    if target == "fake":
        from .backends.fake import FakeBackend

        return FakeBackend()
    if target == "sim":
        from .backends.rpc import RpcBackend
        from .frames import HttpFrame, SimRawCamera

        frames = None
        if cfg.sim.camera == "raw":
            frames = SimRawCamera("127.0.0.1", cfg.sim.camera_port)
        elif cfg.sim.camera == "http":
            frames = HttpFrame(cfg.sim.frame_url)
        return RpcBackend.for_sim(cfg.sim.state_dir, cfg.sim.duck, frames)
    from .backends.udp_pad import UdpPadBackend

    return UdpPadBackend(target, cfg.robot.udp_port, cfg.udp_pad)


class Remote:
    """The controller as commands from outside see it: the same, except while a person's STOP holds."""

    def __init__(self, bridge: "Bridge"):
        self._bridge = bridge

    def __getattr__(self, name: str):
        return getattr(self._bridge.controller, name)

    def _held(self, action: str) -> ActionResult | None:
        left = self._bridge.hold_left()
        if left <= 0:
            return None
        c = self._bridge.controller
        return ActionResult(False, action, f"rejected: the operator pressed STOP; commands from outside are paused for another {left:.0f} s", [], c.get_state())

    async def move(self, vx, wz, duration_s=None, **kw):
        if _zero(vx) and _zero(wz):
            # A zero move is a stop, and a stop is never refused, not even during the hold.
            return await self._bridge.controller.move(vx, wz, duration_s, **kw)
        return self._held("move") or await self._bridge.controller.move(vx, wz, duration_s, **kw)

    async def look(self, yaw, pitch, **kw):
        return self._held("look") or await self._bridge.controller.look(yaw, pitch, **kw)

    async def mouth(self, opening):
        return self._held("mouth") or await self._bridge.controller.mouth(opening)

    async def do_skill(self, name, **kw):
        return self._held(f"do {name}") or await self._bridge.controller.do_skill(name, **kw)


class Bridge:
    def __init__(self, cfg: Config, config_path: str | None = None, target: str | None = None, overrides: dict | None = None):
        """`overrides` are settings given on the command line ({(section, key): value}). They hold for
        this run and are not written to the file; a save from the Settings page must not undo them,
        unless it changes that very setting."""
        self.cfg = cfg
        self.overrides = dict(overrides or {})
        for (section, key), value in self.overrides.items():
            setattr(getattr(cfg, section), key, value)
        self.config_path = config_path
        self.target = check_target(target or cfg.app.target)
        self.controller = Controller(build_backend(cfg, self.target), cfg)
        self.panel = None
        self.mcp = None
        self.muse = None    # the text runner, made when first used
        self.voice = None
        self.mcp_problem: str | None = None
        # Made once per run: a client set up with it keeps working when MCP is switched off and on.
        self.mcp_temporary_token = secrets.token_urlsafe(32)
        # Shown at the top of the panel when something is not as the person asked ("" when all is well).
        # `notice` is short (it must fit a chip in the panel); `notice_detail` says why, in full.
        self.notice = ""
        self.notice_detail = ""
        self._hold_until = 0.0
        self._lock = asyncio.Lock()
        self._remote = Remote(self)
        self._closed = False

    # ── lifecycle ─────────────────────────────────────────────────────────────
    async def start(self, panel: bool = True, fallback: bool = False) -> None:
        """`fallback`: when the robot cannot be reached, run on the fake target and say so in the panel
        rather than fail (for the app and the window, where a failed start leaves nothing to fix it with)."""
        try:
            await self.controller.start()
        except Exception as exc:  # noqa: BLE001
            await self._quiet(self.controller.backend.close(), "closing the link that failed")
            if not fallback:
                raise
            problem = str(exc) or type(exc).__name__
            log.warning("could not connect to %s: %s", self.target, problem)
            self.notice = f"FAKE ROBOT · {self.target} unreachable"
            self.notice_detail = f"could not connect to {self.target} ({problem}); on the built-in fake robot, nothing real moves. Set the robot in Settings"
            self.controller, self.target = await self._connect("fake"), "fake"
        if panel:
            from .panel.server import Panel

            self.panel = Panel(self.controller, self.cfg, self)
            await self.panel.start()
        if self.cfg.mcp.enabled:
            await self._start_mcp()

    async def close(self) -> None:
        """Stop the robot first, then take everything down. Nothing here may delay that first stop."""
        self._closed = True
        # From here on no new motion starts, from anywhere; stop is still taken.
        self.controller.refuse_new()
        try:
            await asyncio.shield(self.controller.stop("shutdown"))
        except Exception:  # noqa: BLE001
            log.exception("the shutdown stop failed")
        for part in (self.muse, self.voice, self.mcp, self.panel):
            if part is not None:
                try:
                    await asyncio.wait_for(part.close(), 3.0)
                except Exception as exc:  # noqa: BLE001 - a part that will not close must not keep the robot link open
                    log.warning("closing %s: %r", type(part).__name__, exc)
        # A robot change from Settings may still be connecting: wait for it, so the controller closed
        # here is the last one there will be.
        try:
            await asyncio.wait_for(self._lock.acquire(), 5.0)
        except Exception:  # noqa: BLE001
            await self.controller.close()
            return
        try:
            await self.controller.close()
        finally:
            self._lock.release()

    # ── who may drive ─────────────────────────────────────────────────────────
    def remote_controller(self) -> Remote:
        return self._remote

    def local_controller(self) -> Controller:
        return self.controller

    def hold_left(self) -> float:
        return max(0.0, self._hold_until - time.monotonic())

    async def operator_stop(self, source: str) -> ActionResult:
        """A person's STOP: the robot first, then every brain that might start it again."""
        self._hold_until = time.monotonic() + HOLD_AFTER_STOP_S
        result = await self.controller.stop(source)
        for brain in (self.muse, self.voice):
            if brain is not None and brain.status().get("running"):
                asyncio.ensure_future(self._quiet(brain.stop()))
        return result

    @staticmethod
    async def _quiet(coro, what: str = "stopping a brain") -> None:
        try:
            await coro
        except Exception:  # noqa: BLE001
            log.exception("%s failed", what)

    # ── MCP ───────────────────────────────────────────────────────────────────
    async def _start_mcp(self) -> None:
        from .mcp_server import McpServer

        self.mcp_problem = None
        server = McpServer(self.remote_controller, self.cfg, temporary_token=self.mcp_temporary_token)
        try:
            await server.start()
        except Exception as exc:  # noqa: BLE001 - shown on the Settings page; the rest of the bridge runs on
            self.mcp_problem = str(exc) or type(exc).__name__
            log.warning("MCP server not started: %s", self.mcp_problem)
            try:
                await server.close()
            except Exception:  # noqa: BLE001
                pass
            return
        self.mcp = server

    async def _stop_mcp(self) -> None:
        server, self.mcp = self.mcp, None
        if server is not None:
            try:
                await asyncio.wait_for(server.close(), 3.0)
            except Exception as exc:  # noqa: BLE001
                log.warning("closing the MCP server: %r", exc)

    # ── Muse ──────────────────────────────────────────────────────────────────
    def _muse(self):
        if self.muse is None:
            from .muse.runner import MuseRunner

            self.muse = MuseRunner(self.local_controller, self.cfg)
        return self.muse

    def _voice(self):
        if self.voice is None:
            from .muse.voice import MuseVoice

            self.voice = MuseVoice(self.local_controller, self.cfg)
        return self.voice

    def _driving(self) -> str | None:
        for name, brain in (("Muse", self.muse), ("Muse voice", self.voice)):
            if brain is not None and brain.status().get("running"):
                return name
        return None

    async def brain(self, which: str, action: str, instruction: str = "") -> dict:
        """Start or stop the Muse runner ("muse") or the voice session ("voice")."""
        if which not in ("muse", "voice") or action not in ("start", "stop"):
            return {"ok": False, "message": "unknown request"}
        brain = self._muse() if which == "muse" else self._voice()
        if action == "stop":
            await brain.stop()
            return {"ok": True, "message": "stopped"}
        if self._closed:
            return {"ok": False, "message": "the bridge is shutting down"}
        running = self._driving()
        if running:
            return {"ok": False, "message": f"{running} is already driving; stop it first"}
        # The hold after a person's STOP is left alone: it keeps MCP out, and Muse does not need it lifted.
        try:
            answer = brain.start(instruction) if which == "muse" else brain.start()
            if asyncio.iscoroutine(answer):
                answer = await answer
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "message": str(exc) or type(exc).__name__}
        if isinstance(answer, dict):
            return {"ok": bool(answer.get("ok", answer.get("accepted", True))), "message": str(answer.get("message", "started"))}
        return {"ok": True, "message": "started"}

    # ── settings ──────────────────────────────────────────────────────────────
    def app_state(self) -> dict:
        import os

        cfg = self.cfg
        mcp = self.mcp.status() if self.mcp is not None else {"running": False}
        mcp.pop("token", None)
        muse = self.muse.status() if self.muse is not None else {"running": False, "log": []}
        voice = self.voice.status() if self.voice is not None else {"running": False}
        return {
            "target": self.target,
            "saved_target": cfg.app.target,
            "config_file": str(self.config_path or "duck-bridge.toml"),
            "defaults": dataclasses.asdict(cfg.defaults),
            "limits": dataclasses.asdict(cfg.limits),
            "public_limits": dataclasses.asdict(cfg.public_limits()),
            "mcp": {**mcp, "enabled": cfg.mcp.enabled, "public": cfg.mcp.public, "port": cfg.mcp.port, "problem": self.mcp_problem or mcp.get("problem"),
                    "token_env": "DUCK_BRIDGE_MCP_TOKEN", "token_set": bool(os.environ.get("DUCK_BRIDGE_MCP_TOKEN")), "hold_s": round(self.hold_left(), 1)},
            "muse": {**muse, "model": cfg.muse.model, "send_frames": cfg.muse.send_frames, "max_turns": cfg.muse.max_turns,
                     "key_env": "MODEL_API_KEY", "key_present": bool(os.environ.get("MODEL_API_KEY"))},
            "voice": {**voice, "model": cfg.muse.voice_model},
        }

    def brains(self) -> dict:
        """The short version, for the panel's top bar."""
        return {
            "mcp": None if self.mcp is None else {"public": self.cfg.mcp.public, "hold_s": round(self.hold_left(), 1), "calls": self.mcp.status().get("calls", 0)},
            "muse": bool(self.muse is not None and self.muse.status().get("running")),
            "voice": bool(self.voice is not None and self.voice.status().get("running")),
        }

    async def apply(self, changes: dict) -> dict:
        """Save settings to the config file and act on them. Returns {"ok", "message"}.

        A new robot address is connected to first and written to the file only once that worked, so
        the file never holds an address the next start cannot reach."""
        from . import config_edit

        if not isinstance(changes, dict) or not changes:
            return {"ok": False, "message": "nothing to change"}
        edits: dict[tuple[str, str], object] = {}
        try:
            for name, value in changes.items():
                if name not in SETTINGS:
                    raise ConfigError(f"{name} is not a setting")
                section, key, kind = SETTINGS[name]
                if kind is bool:
                    if not isinstance(value, bool):
                        raise ConfigError(f"{name} must be true or false")
                elif kind is float:
                    if isinstance(value, bool) or not isinstance(value, (int, float)):
                        raise ConfigError(f"{name} must be a number")
                    value = float(value)
                    if name in CAPS:
                        field_name, unit = CAPS[name]
                        cap = getattr(self.cfg.limits, field_name)
                        if value > cap + 1e-9:
                            raise ConfigError(f"{name} {value:g} is above its limit, limits.{field_name} = {cap:g} {unit}")
                else:
                    if not isinstance(value, str) or not value.strip() or len(value) > 80:
                        raise ConfigError(f"{name} must be a short text")
                    value = value.strip()
                if name == "target":
                    value = check_target(value)
                edits[(section, key)] = value
            async with self._lock:
                if self._closed:
                    return {"ok": False, "message": "the bridge is shutting down"}
                target = edits.pop(("app", "target"), None)
                notes = []
                if edits:
                    notes.append("saved")
                    new = config_edit.save(self.config_path, edits)
                    old_mcp = dataclasses.replace(self.cfg.mcp)
                    for key in edits:
                        self.overrides.pop(key, None)  # the person just chose this one themselves
                    for (section, key), value in self.overrides.items():
                        setattr(getattr(new, section), key, value)
                    new.validate()
                    for f in dataclasses.fields(Config):
                        setattr(self.cfg, f.name, getattr(new, f.name))
                    if self.cfg.mcp != old_mcp or (self.cfg.mcp.enabled and self.mcp is None):
                        await self._stop_mcp()
                        if self.cfg.mcp.enabled:
                            await self._start_mcp()
                            notes.append("MCP server on" if self.mcp is not None else f"MCP server did not start: {self.mcp_problem}")
                        else:
                            self.mcp_problem = None
                            notes.append("MCP server off")
                if target is not None:
                    connected, note = (True, None) if target == self.target else await self._reconnect(target)
                    if not connected:
                        notes.append(f"robot not saved: {note}")
                        return {"ok": False, "message": " · ".join(notes)}
                    if self.cfg.app.target != target:
                        config_edit.save(self.config_path, {("app", "target"): target})
                        self.cfg.app.target = target
                    self.notice = self.notice_detail = ""  # the person has chosen; an old warning no longer applies
                    notes.append("robot saved" + (f" · {note}" if note else ""))
        except ConfigError as exc:
            return {"ok": False, "message": str(exc)}
        return {"ok": True, "message": " · ".join(notes)}

    async def _connect(self, target: str) -> Controller:
        """A started controller for `target`, or the exception; a link that failed is closed again."""
        controller = Controller(build_backend(self.cfg, target), self.cfg)
        try:
            await controller.start()
        except BaseException:
            await self._quiet(controller.backend.close(), "closing the link that failed")
            raise
        return controller

    async def _reconnect(self, target: str) -> tuple[bool, str]:
        """Leave the current robot (stopped) and connect to another. Called with the lock held.

        Returns (connected, what happened). If neither the new target nor the old one can be reached,
        the bridge ends up on the fake target: never on a closed controller."""
        for brain in (self.muse, self.voice):
            if brain is not None:
                await self._quiet(brain.stop())
        old, old_target = self.controller, self.target
        await old.close()  # stops it first
        if self._closed:
            return False, "the bridge is shutting down"
        try:
            self._use(await self._connect(target), target)
            self.notice = self.notice_detail = ""
            return True, f"connected to {target}"
        except Exception as exc:  # noqa: BLE001
            problem = str(exc) or type(exc).__name__
        try:
            self._use(await self._connect(old_target), old_target)
            return False, f"could not connect to {target} ({problem}); back on {old_target}"
        except Exception as exc:  # noqa: BLE001
            back = str(exc) or type(exc).__name__
        self._use(await self._connect("fake"), "fake")
        self.notice = f"FAKE ROBOT · {target} unreachable"
        self.notice_detail = f"could not connect to {target} ({problem}) nor back to {old_target} ({back}); on the built-in fake robot, nothing real moves. Set the robot in Settings"
        return False, self.notice_detail

    def _use(self, controller: Controller, target: str) -> None:
        if self._closed:
            controller.refuse_new()  # the bridge began to close while this one connected
        self.controller, self.target = controller, target
        if self.panel is not None:
            self.panel.switch(controller)
