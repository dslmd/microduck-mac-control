"""Configuration: one TOML file, defaults built in, secrets from the environment only."""
from __future__ import annotations

import dataclasses
import ipaddress
import math
import os
import tomllib
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# The official gamepad at full stick (`[pad_drive]` in robotd-params). The bridge's own caps may be
# lower than these and never higher.
OFFICIAL_VX_FORWARD = 0.40
OFFICIAL_VX_BACK = 0.30
OFFICIAL_WZ = 1.00
HARD_MAX_DURATION_S = 2.0
MAX_IDLE_TIMEOUT_S = 5.0
MAX_STATE_STALE_S = 2.0


class ConfigError(ValueError):
    pass


LOCAL_HOSTS = ("127.0.0.1", "::1", "localhost")


def key_safe_url(url: str, secure: str, plain: str) -> bool:
    """True if an API key may be sent to `url`: the `secure` scheme, or the `plain` one only to this
    machine. Parsed, not prefix-matched: http://127.0.0.1.example.com is somewhere else."""
    try:
        parts = urllib.parse.urlsplit(str(url).strip())
        host = parts.hostname
        parts.port  # noqa: B018 - raises ValueError on a port that is not a number
    except ValueError:
        return False
    if not host or parts.username is not None or parts.password is not None or "@" in parts.netloc:
        return False
    scheme = parts.scheme.lower()
    return scheme == secure or (scheme == plain and host in LOCAL_HOSTS)


@dataclass
class Limits:
    vx_forward_max: float = 0.40
    vx_back_max: float = 0.30
    wz_max: float = 1.00
    max_duration_s: float = 2.0
    min_duration_s: float = 0.1


@dataclass
class Defaults:
    forward_vx: float = 0.30
    back_vx: float = 0.30
    turn_wz: float = 0.80
    duration_s: float = 1.0
    look_step_deg: float = 15.0


@dataclass
class Kick:
    enabled: bool = True
    vx: float = 0.40
    duration_s: float = 0.3
    min_start_vx: float = 0.20
    gait_memory_s: float = 0.4


@dataclass
class Head:
    yaw_limit_deg: float = 90.0
    pitch_up_limit_deg: float = 35.0
    pitch_down_limit_deg: float = 45.0
    hold_refresh_s: float = 1.0


@dataclass
class Safety:
    keepalive_hz: float = 30.0
    idle_timeout_s: float = 5.0
    state_stale_s: float = 1.0
    refuse_when_autonomous: bool = True
    refuse_when_picked_up: bool = False
    stop_closes_mouth: bool = True


@dataclass
class Sim:
    state_dir: str = "~/.cache/duck-sim"
    duck: str = "duck-a"
    camera: str = "raw"
    camera_port: int = 7901
    frame_url: str = "http://127.0.0.1:8080/frame"


@dataclass
class Robot:
    backend: str = "udp-pad"
    udp_port: int = 4210


@dataclass
class UdpPad:
    vx_max: float = 0.40
    vx_min: float = -0.30
    vyaw_max: float = 1.00
    vyaw_min: float = -1.00
    deadzone: float = 0.10
    sender_sounds: bool = True
    allow_bumpers: bool = False
    bindings: dict[str, str] = field(
        default_factory=lambda: {"sit_toggle": "a", "ground_pick": "b", "excited": "y", "yes": "lb", "no": "rb"}
    )


@dataclass
class Panel:
    host: str = "127.0.0.1"
    port: int = 8765
    stop_hotkey: str = "<ctrl>+<alt>+<cmd>+s"


@dataclass
class App:
    target: str = "sim"


@dataclass
class Mcp:
    """The MCP server (tools for Muse and any other MCP client). The token comes from the environment."""

    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = 8766
    # True when a tunnel (Cloudflare, Tailscale Funnel) points at the server. Then a token from the
    # environment is required and every move is held to the lower caps below.
    public: bool = False
    public_vx_forward_max: float = 0.20
    public_vx_back_max: float = 0.15
    public_wz_max: float = 0.60
    public_max_duration_s: float = 1.0


@dataclass
class Muse:
    """Meta's Model API. The key comes from the environment (MODEL_API_KEY), never from this file."""

    base_url: str = "https://api.meta.ai/v1"
    model: str = "muse-spark-1.3"
    max_turns: int = 30
    send_frames: bool = True
    voice_url: str = "wss://api.meta.ai/v1/voice/realtime"
    voice_model: str = "muse-realtime-voice-1.0"
    voice: str = "jade"


@dataclass
class Config:
    limits: Limits = field(default_factory=Limits)
    defaults: Defaults = field(default_factory=Defaults)
    kick: Kick = field(default_factory=Kick)
    head: Head = field(default_factory=Head)
    safety: Safety = field(default_factory=Safety)
    sim: Sim = field(default_factory=Sim)
    robot: Robot = field(default_factory=Robot)
    udp_pad: UdpPad = field(default_factory=UdpPad)
    panel: Panel = field(default_factory=Panel)
    app: App = field(default_factory=App)
    mcp: Mcp = field(default_factory=Mcp)
    muse: Muse = field(default_factory=Muse)

    def public_limits(self) -> Limits:
        """The caps for commands that arrive from the internet: one step below the local ones."""
        lim, m = self.limits, self.mcp
        # "One step lower" is a rule, not a taste: whatever the file says, never more than three
        # quarters of the local cap.
        step = 0.75
        duration = min(lim.max_duration_s * step, m.public_max_duration_s)
        return Limits(
            vx_forward_max=min(lim.vx_forward_max * step, m.public_vx_forward_max),
            vx_back_max=min(lim.vx_back_max * step, m.public_vx_back_max),
            wz_max=min(lim.wz_max * step, m.public_wz_max),
            max_duration_s=duration,
            min_duration_s=min(lim.min_duration_s, duration),
        )

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Config":
        cfg = cls()
        sections = {f.name: f for f in dataclasses.fields(cls)}
        for name, values in raw.items():
            if name not in sections:
                raise ConfigError(f"unknown section [{name}]")
            if not isinstance(values, dict):
                raise ConfigError(f"[{name}] must be a table")
            section = getattr(cfg, name)
            known = {f.name: f for f in dataclasses.fields(section)}
            for key, value in values.items():
                if key not in known:
                    raise ConfigError(f"unknown key {name}.{key}")
                current = getattr(section, key)
                if isinstance(current, bool):
                    if not isinstance(value, bool):
                        raise ConfigError(f"{name}.{key} must be true or false")
                elif isinstance(current, (int, float)):
                    if isinstance(value, bool) or not isinstance(value, (int, float)):
                        raise ConfigError(f"{name}.{key} must be a number")
                    value = type(current)(value)
                elif isinstance(current, str) and not isinstance(value, str):
                    raise ConfigError(f"{name}.{key} must be a string")
                elif isinstance(current, dict) and not isinstance(value, dict):
                    raise ConfigError(f"{name}.{key} must be a table")
                setattr(section, key, value)
        cfg.validate()
        return cfg

    @classmethod
    def load(cls, path: str | os.PathLike[str] | None = None) -> "Config":
        """Load `path`, or `./duck-bridge.toml` when it exists, or the defaults."""
        if path is None:
            candidate = Path("duck-bridge.toml")
            if not candidate.exists():
                cfg = cls()
                cfg.validate()
                return cfg
            path = candidate
        with open(path, "rb") as fh:
            try:
                raw = tomllib.load(fh)
            except tomllib.TOMLDecodeError as exc:
                raise ConfigError(f"{path}: {exc}") from exc
        return cls.from_dict(raw)

    def validate(self) -> None:
        def positive(name: str, value: float) -> None:
            if not math.isfinite(value) or value <= 0:
                raise ConfigError(f"{name} must be a positive number, got {value!r}")

        lim, d, k, s = self.limits, self.defaults, self.kick, self.safety
        for name in ("vx_forward_max", "vx_back_max", "wz_max", "max_duration_s", "min_duration_s"):
            positive(f"limits.{name}", getattr(lim, name))
        # The caps are the point of the whole layer: refuse to start rather than run above them.
        if lim.vx_forward_max > OFFICIAL_VX_FORWARD + 1e-9:
            raise ConfigError(f"limits.vx_forward_max {lim.vx_forward_max} is above the official gamepad's {OFFICIAL_VX_FORWARD} m/s")
        if lim.vx_back_max > OFFICIAL_VX_BACK + 1e-9:
            raise ConfigError(f"limits.vx_back_max {lim.vx_back_max} is above the official gamepad's {OFFICIAL_VX_BACK} m/s")
        if lim.wz_max > OFFICIAL_WZ + 1e-9:
            raise ConfigError(f"limits.wz_max {lim.wz_max} is above the official gamepad's {OFFICIAL_WZ} rad/s")
        if lim.max_duration_s > HARD_MAX_DURATION_S + 1e-9:
            raise ConfigError(f"limits.max_duration_s {lim.max_duration_s} is above {HARD_MAX_DURATION_S} s")
        if lim.min_duration_s > lim.max_duration_s:
            raise ConfigError("limits.min_duration_s is above limits.max_duration_s")
        for name in ("forward_vx", "back_vx", "turn_wz", "duration_s", "look_step_deg"):
            positive(f"defaults.{name}", getattr(d, name))
        for name in ("vx", "duration_s", "min_start_vx"):
            positive(f"kick.{name}", getattr(k, name))
        if k.vx > OFFICIAL_VX_FORWARD + 1e-9:
            raise ConfigError(f"kick.vx {k.vx} is above the official gamepad's {OFFICIAL_VX_FORWARD} m/s")
        if not math.isfinite(k.gait_memory_s) or k.gait_memory_s < 0:
            raise ConfigError("kick.gait_memory_s must be zero or more")
        for name in ("yaw_limit_deg", "pitch_up_limit_deg", "pitch_down_limit_deg", "hold_refresh_s"):
            positive(f"head.{name}", getattr(self.head, name))
        for name in ("keepalive_hz", "idle_timeout_s", "state_stale_s"):
            positive(f"safety.{name}", getattr(s, name))
        # "Still after 5 s without a command" and "do not act on old state" are rules, not tastes:
        # both can be made stricter, neither looser.
        if s.idle_timeout_s > MAX_IDLE_TIMEOUT_S + 1e-9:
            raise ConfigError(f"safety.idle_timeout_s {s.idle_timeout_s} is above {MAX_IDLE_TIMEOUT_S} s")
        if s.state_stale_s > MAX_STATE_STALE_S + 1e-9:
            raise ConfigError(f"safety.state_stale_s {s.state_stale_s} is above {MAX_STATE_STALE_S} s")
        if not 10 <= s.keepalive_hz <= 100:
            raise ConfigError("safety.keepalive_hz must be between 10 and 100 (the robot's deadman is 500 ms)")
        if self.sim.camera not in ("raw", "http", "none"):
            raise ConfigError('sim.camera must be "raw", "http" or "none"')
        if self.robot.backend not in ("udp-pad",):
            raise ConfigError('robot.backend must be "udp-pad" (the WebRTC backend is not built yet)')
        # The panel has no login. It is for this machine only, whatever the file says.
        try:
            loopback = self.panel.host == "localhost" or ipaddress.ip_address(self.panel.host).is_loopback
        except ValueError:
            loopback = False
        if not loopback:
            raise ConfigError(f"panel.host {self.panel.host!r} is not a loopback address; the panel has no login and stays on this machine")
        if not 1024 <= self.panel.port <= 65535:
            raise ConfigError("panel.port must be between 1024 and 65535")
        m = self.mcp
        try:
            loopback = m.host == "localhost" or ipaddress.ip_address(m.host).is_loopback
        except ValueError:
            loopback = False
        if not loopback:
            # A tunnel connects to the loopback address too, so there is never a reason to open it wider.
            raise ConfigError(f"mcp.host {m.host!r} is not a loopback address; to reach it from outside, point a tunnel at it and set mcp.public = true")
        if not 1024 <= m.port <= 65535 or m.port == self.panel.port:
            raise ConfigError("mcp.port must be between 1024 and 65535 and differ from panel.port")
        for name in ("public_vx_forward_max", "public_vx_back_max", "public_wz_max", "public_max_duration_s"):
            positive(f"mcp.{name}", getattr(m, name))
        if not 1 <= self.muse.max_turns <= 200:
            raise ConfigError("muse.max_turns must be between 1 and 200")
        if not key_safe_url(self.muse.base_url, "https", "http"):
            raise ConfigError("muse.base_url must be https, or http to 127.0.0.1, ::1 or localhost (the key travels with every request)")
        if not key_safe_url(self.muse.voice_url, "wss", "ws"):
            raise ConfigError("muse.voice_url must be wss, or ws to 127.0.0.1, ::1 or localhost (the key travels in the first frame)")
        pad = self.udp_pad
        if not (pad.vx_max > 0 > pad.vx_min and pad.vyaw_max > 0 > pad.vyaw_min):
            raise ConfigError("udp_pad: maxima must be positive and minima negative")
        # The stick is velocity / range, and the robot multiplies it by its own range. A range set
        # below the official one would push the stick further and the robot past the caps.
        for name, value, floor in (
            ("vx_max", pad.vx_max, OFFICIAL_VX_FORWARD),
            ("vx_min", -pad.vx_min, OFFICIAL_VX_BACK),
            ("vyaw_max", pad.vyaw_max, OFFICIAL_WZ),
            ("vyaw_min", -pad.vyaw_min, OFFICIAL_WZ),
        ):
            if value < floor - 1e-9:
                raise ConfigError(
                    f"udp_pad.{name}: magnitude {value} is below the official {floor}. This is the robot's own stick range, "
                    "not a cap (caps go in [limits]); a smaller number here would make the robot go faster"
                )
        if not 0 <= pad.deadzone < 1:
            raise ConfigError("udp_pad.deadzone must be in [0, 1)")
        for skill, button in pad.bindings.items():
            if button not in ("a", "b", "x", "y", "lb", "rb"):
                raise ConfigError(f"udp_pad.bindings.{skill}: {button!r} is not one of a, b, x, y, lb, rb")
