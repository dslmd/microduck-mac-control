"""The UDP pad wire format (`pad-map/src/wire.rs` in microduck, HEAD 73e7e31). Little-endian.

    DKPD  28 bytes  laptop -> robot   one full pad state
    DKST  24 bytes  robot -> laptop   an answer to every datagram from the driving client
    DKRB  5+ bytes  robot -> laptop   'DKRB', 0x01, then a JSON health/posture report, once a second
"""
from __future__ import annotations

import json
import struct
from dataclasses import dataclass

PAD_MAGIC = b"DKPD"
STATUS_MAGIC = b"DKST"
REPORT_MAGIC = b"DKRB"
VERSION = 1
PAD_LEN = 28
STATUS_LEN = 24
DEFAULT_PORT = 4210
FULL = 32767

FLAG_SENDER_SOUNDS = 1 << 0

BUTTONS = {
    "a": 0, "b": 1, "x": 2, "y": 3, "lb": 4, "rb": 5, "start": 6, "select": 7,
    "up": 8, "down": 9, "left": 10, "right": 11, "home": 12,
}
KNOWN_BUTTONS = 0x1FFF
# Select held 2 s rests the robot and 4 s powers it off. Nothing the bridge does needs it.
FORBIDDEN_BUTTONS = 1 << BUTTONS["select"]

VERDICT_DRIVING = 1
VERDICT_BUSY = 2

_PAD = struct.Struct("<4sBBII6hH")
_STATUS = struct.Struct("<4sBBIIII2x")
assert _PAD.size == PAD_LEN and _STATUS.size == STATUS_LEN


def button_mask(*names: str) -> int:
    mask = 0
    for name in names:
        mask |= 1 << BUTTONS[name]
    return mask


def _stick(value: float) -> int:
    if value != value:  # NaN
        return 0
    return round(max(-1.0, min(1.0, value)) * FULL)


def _trigger(value: float) -> int:
    if value != value:
        return 0
    return round(max(0.0, min(1.0, value)) * FULL)


@dataclass(frozen=True)
class PadState:
    """Sticks in [-1, 1] with up and right positive; triggers in [0, 1]."""

    lx: float = 0.0
    ly: float = 0.0
    rx: float = 0.0
    ry: float = 0.0
    lt: float = 0.0
    rt: float = 0.0
    buttons: int = 0


def encode_pad(state: PadState, seq: int, t_ms: int, flags: int = 0) -> bytes:
    buttons = state.buttons & KNOWN_BUTTONS & ~FORBIDDEN_BUTTONS
    # t_ms of 0 means "no clock" to the robot and switches its lateness check off.
    t_ms &= 0xFFFFFFFF
    if t_ms == 0:
        t_ms = 1
    return _PAD.pack(
        PAD_MAGIC, VERSION, flags & 0xFF, seq & 0xFFFFFFFF, t_ms,
        _stick(state.lx), _stick(state.ly), _stick(state.rx), _stick(state.ry),
        _trigger(state.lt), _trigger(state.rt), buttons,
    )


@dataclass(frozen=True)
class DecodedPad:
    flags: int
    seq: int
    t_ms: int
    axes: tuple[int, int, int, int, int, int]
    buttons: int


def decode_pad(data: bytes) -> DecodedPad:
    if len(data) < PAD_LEN:
        raise ValueError("short datagram")
    magic, version, flags, seq, t_ms, lx, ly, rx, ry, lt, rt, buttons = _PAD.unpack(data[:PAD_LEN])
    if magic != PAD_MAGIC:
        raise ValueError("not a pad datagram")
    if version != VERSION:
        raise ValueError(f"version {version}")
    return DecodedPad(flags, seq, t_ms, (lx, ly, rx, ry, lt, rt), buttons)


@dataclass(frozen=True)
class Status:
    verdict: int
    seq: int
    accepted: int
    stale: int
    malformed: int

    @property
    def driving(self) -> bool:
        return self.verdict == VERDICT_DRIVING


def decode_status(data: bytes) -> Status:
    if len(data) < STATUS_LEN:
        raise ValueError("short status")
    magic, version, verdict, seq, accepted, stale, malformed = _STATUS.unpack(data[:STATUS_LEN])
    if magic != STATUS_MAGIC or version != VERSION:
        raise ValueError("not a status datagram")
    return Status(verdict, seq, accepted, stale, malformed)


def encode_status(status: Status) -> bytes:
    """Only the robot sends these; this exists for tests and the fake robot."""
    return _STATUS.pack(STATUS_MAGIC, VERSION, status.verdict, status.seq, status.accepted, status.stale, status.malformed)


def decode_report(data: bytes) -> dict:
    if len(data) < 5 or data[:4] != REPORT_MAGIC or data[4] != VERSION:
        raise ValueError("not a report datagram")
    report = json.loads(data[5:].decode("utf-8"))
    if not isinstance(report, dict):
        raise ValueError("report is not an object")
    return report


def classify(data: bytes) -> str | None:
    head = data[:4]
    if head == STATUS_MAGIC:
        return "status"
    if head == REPORT_MAGIC:
        return "report"
    if head == PAD_MAGIC:
        return "pad"
    return None


def stick_for_velocity(value: float, vmax: float, vmin: float, deadzone: float) -> float:
    """The stick deflection the robot turns into `value`: linear either side of centre.

    Inside the robot's deadzone the stick reads as zero, so a velocity too small to clear it is
    sent as zero rather than as a deflection that silently does nothing.
    """
    if value != value or value == 0:
        return 0.0
    stick = value / vmax if value > 0 else -(value / vmin)
    stick = max(-1.0, min(1.0, stick))
    return 0.0 if abs(stick) < deadzone else stick
