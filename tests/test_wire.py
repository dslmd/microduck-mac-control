"""The UDP pad's bytes, against the layout in microduck's pad-map/src/wire.rs."""
import json
import struct

import pytest

from duck_bridge.backends import wire


def test_pad_datagram_layout():
    state = wire.PadState(lx=-1.0, ly=1.0, rx=0.5, ry=-0.25, lt=0.0, rt=1.0, buttons=wire.button_mask("a", "left"))
    data = wire.encode_pad(state, seq=0x01020304, t_ms=0x0A0B0C0D, flags=wire.FLAG_SENDER_SOUNDS)
    assert len(data) == 28
    assert data[0:4] == b"DKPD"
    assert data[4] == 1                       # version
    assert data[5] == 1                       # flags: bit 0, the sender plays the sounds
    assert data[6:10] == bytes([0x04, 0x03, 0x02, 0x01])      # seq, little-endian
    assert data[10:14] == bytes([0x0D, 0x0C, 0x0B, 0x0A])     # t_ms, little-endian
    axes = struct.unpack_from("<6h", data, 14)
    assert axes == (-32767, 32767, 16384, -8192, 0, 32767)    # lx ly rx ry lt rt
    (buttons,) = struct.unpack_from("<H", data, 26)
    assert buttons == (1 << 0) | (1 << 10)


def test_button_bits_match_the_robot():
    expected = ["a", "b", "x", "y", "lb", "rb", "start", "select", "up", "down", "left", "right", "home"]
    assert [name for name, _ in sorted(wire.BUTTONS.items(), key=lambda kv: kv[1])] == expected
    assert wire.KNOWN_BUTTONS == 0x1FFF


def test_select_is_never_sent():
    # Select held 2 s rests the robot and 4 s powers it off.
    data = wire.encode_pad(wire.PadState(buttons=0xFFFF), seq=1, t_ms=1)
    (buttons,) = struct.unpack_from("<H", data, 26)
    assert buttons & (1 << 7) == 0
    assert buttons == 0x1FFF & ~(1 << 7)      # and the reserved bits 13-15 are masked off


def test_axes_are_clamped_and_triggers_never_negative():
    data = wire.encode_pad(wire.PadState(lx=5.0, ly=-5.0, lt=-1.0, rt=9.0, rx=float("nan")), seq=1, t_ms=1)
    assert struct.unpack_from("<6h", data, 14) == (32767, -32767, 0, 0, 0, 32767)


def test_clock_of_zero_is_avoided_and_fields_wrap():
    # t_ms == 0 tells the robot the sender has no clock and switches its lateness check off.
    assert wire.decode_pad(wire.encode_pad(wire.PadState(), seq=1, t_ms=0)).t_ms == 1
    assert wire.decode_pad(wire.encode_pad(wire.PadState(), seq=1, t_ms=1 << 32)).t_ms == 1
    assert wire.decode_pad(wire.encode_pad(wire.PadState(), seq=(1 << 32) + 7, t_ms=5)).seq == 7


def test_pad_round_trip_and_rejections():
    decoded = wire.decode_pad(wire.encode_pad(wire.PadState(ly=0.5), seq=42, t_ms=1234) + b"tail is ignored")
    assert (decoded.seq, decoded.t_ms, decoded.axes[1]) == (42, 1234, 16384)
    with pytest.raises(ValueError):
        wire.decode_pad(b"DKPD")
    with pytest.raises(ValueError):
        wire.decode_pad(b"XXXX" + bytes(24))
    with pytest.raises(ValueError):
        wire.decode_pad(b"DKPD\x02" + bytes(23))


def test_status_layout():
    raw = b"DKST" + bytes([1, 2]) + struct.pack("<IIII", 77, 1000, 3, 1) + b"\x00\x00"
    assert len(raw) == 24
    status = wire.decode_status(raw)
    assert (status.verdict, status.seq, status.accepted, status.stale, status.malformed) == (2, 77, 1000, 3, 1)
    assert not status.driving
    assert wire.encode_status(status) == raw
    assert wire.decode_status(wire.encode_status(wire.Status(1, 5, 1, 0, 0))).driving


def test_report_layout():
    body = {"posture": {"policy": "walk", "fallen": False, "limp": False, "picked_up": False}, "health": {"battery": {"percent": 61.0}}}
    raw = b"DKRB\x01" + json.dumps(body).encode()
    assert wire.classify(raw) == "report"
    assert wire.decode_report(raw) == body
    with pytest.raises(ValueError):
        wire.decode_report(b"DKRB\x02{}")
    assert wire.classify(b"DKST....") == "status"
    assert wire.classify(b"nope") is None


@pytest.mark.parametrize(
    "velocity, expected",
    [
        (0.4, 1.0), (0.2, 0.5), (-0.3, -1.0), (-0.15, -0.5),   # linear either side of centre
        (9.0, 1.0), (-9.0, -1.0),                              # never past full stick
        (0.03, 0.0), (-0.02, 0.0), (0.0, 0.0),                 # inside the robot's deadzone reads as zero
        (float("nan"), 0.0),
    ],
)
def test_stick_for_velocity(velocity, expected):
    assert wire.stick_for_velocity(velocity, 0.4, -0.3, 0.1) == pytest.approx(expected)
