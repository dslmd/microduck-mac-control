"""Text commands: `fwd 0.3 1.0`, `left`, `look 20 -10`, `do yes`, `stop`.

The same words the panel's buttons send, so a person, a script and a vision model all drive the
duck through one grammar.
"""
from __future__ import annotations

from .controller import ActionResult, Controller

HELP = """\
fwd [m/s] [s]        back [m/s] [s]       left [rad/s] [s]     right [rad/s] [s]
move VX WZ [s]       look YAW PITCH       up | down | lookleft | lookright [deg]   center
mouth open|close|0..1                     do SKILL             sit   pick   enable
stop                 state                skills               help
Speeds and durations are capped; every motion ends by itself."""

ALIASES = {
    "f": "fwd", "forward": "fwd", "b": "back", "backward": "back", "l": "left", "r": "right",
    "s": "stop", "x": "stop", "halt": "stop", "stand": "sit", "open": "mouth open", "close": "mouth close",
}


class CommandError(ValueError):
    pass


def _numbers(args: list[str], most: int) -> list[float]:
    if len(args) > most:
        raise CommandError(f"too many arguments (at most {most})")
    try:
        return [float(a) for a in args]
    except ValueError as exc:
        raise CommandError(f"not a number: {exc}") from exc


async def run_command(controller: Controller, text: str) -> ActionResult | dict | str:
    """Run one line. Returns an ActionResult for actions, a dict for `state`/`skills`, a str for help."""
    words = text.strip().split()
    if not words:
        raise CommandError("empty command")
    head = words[0].lower()
    if head in ALIASES:
        words = ALIASES[head].split() + words[1:]
    name, args = words[0].lower(), words[1:]
    d = controller.cfg.defaults

    if name == "stop":
        return await controller.stop("stop")
    if name == "help":
        return HELP
    if name == "state":
        return controller.get_state()
    if name == "skills":
        return {"skills": [{"name": s.name, "kind": s.kind, "duration_s": s.duration_s} for s in await controller.list_skills()]}
    if name == "enable":
        return await controller.enable()
    if name in ("fwd", "back", "left", "right"):
        nums = _numbers(args, 2)
        duration = nums[1] if len(nums) > 1 else d.duration_s
        if name == "fwd":
            return await controller.move(abs(nums[0]) if nums else d.forward_vx, 0.0, duration, label=text.strip())
        if name == "back":
            return await controller.move(-(abs(nums[0]) if nums else d.back_vx), 0.0, duration, label=text.strip())
        speed = abs(nums[0]) if nums else d.turn_wz
        return await controller.move(0.0, speed if name == "left" else -speed, duration, label=text.strip())
    if name == "move":
        nums = _numbers(args, 3)
        if len(nums) < 2:
            raise CommandError("move needs VX and WZ")
        return await controller.move(nums[0], nums[1], nums[2] if len(nums) > 2 else d.duration_s, label=text.strip())
    if name == "look":
        nums = _numbers(args, 2)
        if len(nums) != 2:
            raise CommandError("look needs YAW and PITCH in degrees")
        return await controller.look(nums[0], nums[1])
    if name in ("up", "down", "lookleft", "lookright"):
        nums = _numbers(args, 1)
        step = abs(nums[0]) if nums else d.look_step_deg
        dyaw = {"lookleft": step, "lookright": -step}.get(name, 0.0)
        dpitch = {"up": step, "down": -step}.get(name, 0.0)
        return await controller.look_by(dyaw, dpitch)
    if name == "center":
        return await controller.look(0.0, 0.0)
    if name == "mouth":
        if len(args) != 1:
            raise CommandError("mouth needs open, close or a number from 0 to 1")
        word = args[0].lower()
        if word in ("open", "close"):
            return await controller.mouth(1.0 if word == "open" else 0.0)
        return await controller.mouth(_numbers(args, 1)[0])
    if name == "do":
        if len(args) != 1:
            raise CommandError("do needs one skill name")
        return await controller.do_skill(args[0])
    if name == "sit":
        return await controller.do_skill("sit_toggle")
    if name == "pick":
        return await controller.do_skill("ground_pick")
    raise CommandError(f"unknown command {name!r}; try help")
