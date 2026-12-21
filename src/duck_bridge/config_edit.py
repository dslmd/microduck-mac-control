"""Change a few values in the TOML file and leave everything else, comments included, as it was.

The Settings page saves through this. The file stays the one place configuration lives; nothing is
written that `Config` would refuse to load.
"""
from __future__ import annotations

import os
import re
import tomllib
from pathlib import Path

from .config import Config, ConfigError

DEFAULT_PATH = "duck-bridge.toml"
_VALUE = r'("(?:[^"\\]|\\.)*"|[^#\s]+)'


def _format(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return f"{value:g}" if isinstance(value, float) else str(value)
    if isinstance(value, str):
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'
    raise ConfigError(f"cannot write a {type(value).__name__} to the config file")


def set_value(text: str, section: str, key: str, value: object) -> str:
    lines = text.split("\n")
    header = re.compile(rf"^\s*\[{re.escape(section)}\]\s*(#.*)?$")
    start = next((i for i, line in enumerate(lines) if header.match(line)), None)
    if start is None:
        tail = [] if not text.strip() else [""]
        return "\n".join(lines[:-1] if lines and lines[-1] == "" else lines) + "\n".join(["", *tail, f"[{section}]", f"{key} = {_format(value)}", ""])
    end = next((i for i in range(start + 1, len(lines)) if re.match(r"^\s*\[", lines[i])), len(lines))
    setting = re.compile(rf"^(\s*{re.escape(key)}\s*=\s*){_VALUE}(.*)$")
    for i in range(start + 1, end):
        m = setting.match(lines[i])
        if m:
            lines[i] = f"{m.group(1)}{_format(value)}{m.group(3)}"
            return "\n".join(lines)
    lines.insert(start + 1, f"{key} = {_format(value)}")
    return "\n".join(lines)


def save(path: str | os.PathLike[str] | None, changes: dict[tuple[str, str], object]) -> Config:
    """Write `changes` ({(section, key): value}) and return the Config the file now holds.

    Raises ConfigError, and writes nothing, if the result would not load.
    """
    target = Path(path or DEFAULT_PATH)
    text = target.read_text(encoding="utf-8") if target.exists() else ""
    for (section, key), value in changes.items():
        text = set_value(text, section, key, value)
    try:
        cfg = Config.from_dict(tomllib.loads(text))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"the file would not parse after this change: {exc}") from exc
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, target)
    return cfg
