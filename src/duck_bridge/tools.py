"""The DuckLink as tools: one list, used by the MCP server and by the Muse runner alike.

Eight tools, one per DuckLink call. Action tools return only when the action is over, with the new
state. Nothing here can go around the safety layer: every tool is a call on the Controller.
"""
from __future__ import annotations

import copy
import json
from dataclasses import dataclass

from .backends.base import Frame
from .config import Limits
from .controller import ActionResult, Controller

_NUMBER = {"type": "number"}


def _schema(properties: dict, required: list[str]) -> dict:
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


TOOLS: list[dict] = [
    {
        "name": "move",
        "description": (
            "Walk for a fixed time, then stand still. vx is forward speed in m/s (negative is backward), "
            "wz is turn rate in rad/s (positive turns left), duration_s is seconds. All three are capped by the bridge; "
            "the reply says what was capped. Returns when the move is over. vx=0 and wz=0 is a stop."
        ),
        "parameters": _schema(
            {
                "vx": {**_NUMBER, "description": "forward speed, m/s; negative walks backward"},
                "wz": {**_NUMBER, "description": "turn rate, rad/s; positive turns left"},
                "duration_s": {**_NUMBER, "description": "how long, in seconds (at most 2)"},
            },
            ["vx", "wz", "duration_s"],
        ),
    },
    {
        "name": "look",
        "description": "Point the head, and the camera with it. Degrees, absolute. yaw positive looks left, pitch positive looks up. 0, 0 is straight ahead.",
        "parameters": _schema(
            {"yaw": {**_NUMBER, "description": "degrees, positive left"}, "pitch": {**_NUMBER, "description": "degrees, positive up"}},
            ["yaw", "pitch"],
        ),
    },
    {
        "name": "mouth",
        "description": "Open or close the beak.",
        "parameters": _schema({"open": {"type": "boolean", "description": "true opens, false closes"}}, ["open"]),
    },
    {
        "name": "do_skill",
        "description": "Run one named skill (see list_skills) to its end. A skill cannot be interrupted once it has started, not even by stop.",
        "parameters": _schema({"name": {"type": "string", "description": "a name from list_skills"}}, ["name"]),
    },
    {
        "name": "list_skills",
        "description": "The skills this robot offers right now, with how long each takes when known.",
        "parameters": _schema({}, []),
    },
    {
        "name": "stop",
        "description": "Stand still now. Always allowed. It zeroes the walking speed; it is not an emergency stop and does not interrupt a skill.",
        "parameters": _schema({}, []),
    },
    {
        "name": "get_frame",
        "description": "The newest picture from the robot's camera, upright, as a JPEG. The reply says how old it is.",
        "parameters": _schema({}, []),
    },
    {
        "name": "get_state",
        "description": "Status word (IDLE, MOVING, BUSY, SITTING, HELD, DISABLED, FALLEN, OFFLINE), battery, link delay, head and mouth position, the last command and its result, and any warnings.",
        "parameters": _schema({}, []),
    },
]
TOOL_NAMES = tuple(t["name"] for t in TOOLS)


def tool_specs(limits: Limits) -> list[dict]:
    """TOOLS with the move tool's text giving the caps that apply (local or public), so that a model
    plans with the numbers the bridge will hold it to."""
    lim = limits
    out = copy.deepcopy(TOOLS)
    move = next(t for t in out if t["name"] == "move")
    move["description"] = (
        "Walk for a fixed time, then stand still. vx is forward speed in m/s (negative is backward), "
        "wz is turn rate in rad/s (positive turns left), duration_s is seconds. "
        f"Caps: forward at most {lim.vx_forward_max:g} m/s, backward at most {lim.vx_back_max:g} m/s, "
        f"turn at most {lim.wz_max:g} rad/s, {lim.min_duration_s:g} to {lim.max_duration_s:g} s per call; anything above is cut down "
        "and the reply says what was capped. Returns when the move is over. vx=0 and wz=0 is a stop."
    )
    props = move["parameters"]["properties"]
    props["vx"]["description"] = f"forward speed, m/s; negative walks backward (at most {lim.vx_forward_max:g} forward, {lim.vx_back_max:g} back)"
    props["wz"]["description"] = f"turn rate, rad/s; positive turns left (at most {lim.wz_max:g} either way)"
    props["duration_s"]["description"] = f"how long, in seconds (at most {lim.max_duration_s:g})"
    return out

INSTRUCTIONS = (
    "You drive a small walking duck robot through these tools. Every move has a fixed length and ends by itself; "
    "the bridge caps speed and time and says so in the reply. Take one action, read the reply and the state, then decide the next. "
    "Look at get_frame before walking and again after. If the status is FALLEN or OFFLINE, stop acting and tell the person. "
    "If it is SITTING, run the skill sit_toggle to stand up. stop is always allowed."
)


@dataclass
class ToolResult:
    data: dict
    image: Frame | None = None
    ok: bool = True

    def text(self) -> str:
        return json.dumps(self.data, ensure_ascii=False, separators=(",", ":"))


def _action(result: ActionResult) -> ToolResult:
    return ToolResult(result.to_dict(), ok=result.ok)


def _only(args: dict, allowed: tuple[str, ...]) -> None:
    extra = sorted(set(args) - set(allowed))
    if extra:
        raise ValueError(f"unknown argument: {', '.join(extra)}")
    missing = [name for name in allowed if name not in args]
    if missing:
        raise ValueError(f"missing argument: {', '.join(missing)}")


async def call_tool(controller: Controller, name: str, args: dict | None, limits: Limits | None = None) -> ToolResult:
    """Run one tool. `limits` is the lower set of caps for callers on the internet.

    A bad name or bad arguments come back as a failed result with the reason, never as an exception:
    the caller is a model, and it should read why.
    """
    args = {} if args is None else args
    if not isinstance(args, dict):
        return ToolResult({"ok": False, "message": "rejected: arguments must be an object"}, ok=False)
    try:
        if name == "move":
            _only(args, ("vx", "wz", "duration_s"))
            return _action(await controller.move(args["vx"], args["wz"], args["duration_s"], limits=limits))
        if name == "look":
            _only(args, ("yaw", "pitch"))
            return _action(await controller.look(args["yaw"], args["pitch"]))
        if name == "mouth":
            _only(args, ("open",))
            if not isinstance(args["open"], bool):
                raise ValueError("open must be true or false")
            return _action(await controller.mouth(1.0 if args["open"] else 0.0))
        if name == "do_skill":
            _only(args, ("name",))
            return _action(await controller.do_skill(args["name"]))
        _only(args, ())
        if name == "list_skills":
            skills = await controller.list_skills()
            return ToolResult({"skills": [{"name": s.name, "kind": s.kind, "duration_s": s.duration_s} for s in skills]})
        if name == "stop":
            return _action(await controller.stop("stop"))
        if name == "get_state":
            return ToolResult(controller.get_state())
        if name == "get_frame":
            frame = await controller.get_frame()
            if frame is None:
                return ToolResult({"ok": False, "message": "no camera picture on this link"}, ok=False)
            return ToolResult({"ok": True, "width": frame.width, "height": frame.height, "age_s": round(frame.age_s, 2), "mime": frame.mime}, image=frame)
    except ValueError as exc:
        return ToolResult({"ok": False, "message": f"rejected: {exc}"}, ok=False)
    return ToolResult({"ok": False, "message": f"rejected: no tool named {name!r}"}, ok=False)
