#!/usr/bin/env python3
"""Probe a duck-sim robotd over its unix socket. Stage-2 tool, stdlib only.

    python3 sim_probe.py [--sock ~/.cache/duck-sim/duck-a.sock] <command>

Commands:
    info                    hello, robot.policies, robot.health, robot.mode, robot.skills
    state [seconds]         print a thinned robot.state stream
    pulse VX WZ DUR         walk for DUR seconds at 30 Hz, report odometry travel
    sweep                   find the smallest vx / wz that actually moves the duck
    do SKILL                robot.do and watch the policy label until it settles
    look X Y Z              robot.look, print the joints it answers with
    head YAW PITCH          robot.head (delta from home), hold 2 s
    frame OUT.png [PORT]    one frame from the body server's raw camera port (needs Pillow or writes .ppm)
"""
from __future__ import annotations

import argparse
import json
import math
import os
import socket
import struct
import sys
import time


class Rpc:
    def __init__(self, path: str):
        self.s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.s.connect(os.path.expanduser(path))
        self.buf = b""
        self.next_id = 1
        self.notes: list[dict] = []

    def _send(self, obj: dict) -> None:
        self.s.sendall(json.dumps(obj).encode() + b"\n")

    def notify(self, method: str, params: dict | None = None) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def _read(self, timeout: float) -> dict | None:
        deadline = time.monotonic() + timeout
        while b"\n" not in self.buf:
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            self.s.settimeout(left)
            try:
                chunk = self.s.recv(65536)
            except socket.timeout:
                return None
            if not chunk:
                raise ConnectionError("robotd closed the socket")
            self.buf += chunk
        line, self.buf = self.buf.split(b"\n", 1)
        return json.loads(line)

    def call(self, method: str, params: dict | None = None, timeout: float = 5.0) -> dict:
        rid = self.next_id
        self.next_id += 1
        t0 = time.monotonic()
        self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
        while True:
            msg = self._read(timeout)
            if msg is None:
                raise TimeoutError(method)
            if msg.get("id") == rid:
                msg["_rtt_ms"] = (time.monotonic() - t0) * 1000
                return msg
            self.notes.append(msg)

    def pump(self, timeout: float) -> dict | None:
        if self.notes:
            return self.notes.pop(0)
        return self._read(timeout)

    def latest_state(self, wait: float = 0.5) -> dict | None:
        """Drain everything queued and return the newest robot.state."""
        newest = None
        deadline = time.monotonic() + wait
        while True:
            msg = self.pump(max(0.0, deadline - time.monotonic()) if newest is None else 0.0)
            if msg is None:
                return newest
            if msg.get("method") == "robot.state":
                newest = msg["params"]


def brief(st: dict) -> str:
    mv = st["move"]
    sf = st["safety"]
    od = st.get("odom", {})
    pos = od.get("position", [0, 0, 0])
    return (
        f"t={st['t']:.2f} policy={st['policy']:<12} req={[round(v, 3) for v in mv['requested']]} "
        f"app={[round(v, 3) for v in mv['applied']]} lim={mv.get('limited_by', [])} "
        f"fallen={sf['fallen']} limp={sf['limp']} held={sf['picked_up']} "
        f"odom=({pos[0]:.3f},{pos[1]:.3f}) yaw={math.degrees(od.get('yaw', 0)):.1f}"
    )


def cmd_info(r: Rpc, _a) -> None:
    for m, p in [
        ("hello", {"api_version": 79, "client": "duck-bridge-probe"}),
        ("robot.policies", {}),
        ("robot.health", {}),
        ("robot.mode", {}),
        ("robot.skills", {}),
    ]:
        out = r.call(m, p)
        print(f"--- {m}  ({out.pop('_rtt_ms'):.1f} ms)")
        print(json.dumps(out.get("result", out.get("error")), indent=1)[:3000])
    ack = r.call("robot.subscribe", {"hz": 2})
    print("--- robot.subscribe ack")
    print(json.dumps(ack.get("result"), indent=1))
    st = r.latest_state(1.5)
    if st:
        print("--- robot.state keys:", sorted(st.keys()))
        print(brief(st))


def cmd_state(r: Rpc, a) -> None:
    r.call("robot.subscribe", {"hz": 5})
    end = time.monotonic() + a.seconds
    while time.monotonic() < end:
        st = r.latest_state(0.4)
        if st:
            print(brief(st))


def ensure_driving(r: Rpc) -> None:
    r.call("robot.subscribe", {"hz": 10})
    st = r.latest_state(1.0)
    if st and st["policy"] not in ("held", "homing", "rest", "limp_fall", "limp_pose"):
        return
    print("enable:", r.call("robot.enable", {"on": True}).get("result"))
    end = time.monotonic() + 15
    while time.monotonic() < end:
        st = r.latest_state(0.5)
        if st and st["policy"] in ("walk", "stand"):
            time.sleep(1.5)
            return
    raise SystemExit(f"robot never reached walk/stand; last: {st and brief(st)}")


def pulse(r: Rpc, vx: float, wz: float, dur: float, settle: float = 1.5) -> dict:
    a = r.latest_state(0.5)
    t0 = time.monotonic()
    while time.monotonic() - t0 < dur:
        r.notify("robot.move", {"vx": vx, "vy": 0.0, "vyaw": wz})
        time.sleep(1 / 30)
    r.notify("robot.move", {"vx": 0.0, "vy": 0.0, "vyaw": 0.0})
    r.call("robot.stop")
    time.sleep(settle)
    b = r.latest_state(0.5)
    pa, pb = a["odom"]["position"], b["odom"]["position"]
    ya, yb = a["odom"]["yaw"], b["odom"]["yaw"]
    dx, dy = pb[0] - pa[0], pb[1] - pa[1]
    fwd = dx * math.cos(ya) + dy * math.sin(ya)
    dyaw = math.atan2(math.sin(yb - ya), math.cos(yb - ya))
    return {
        "vx": vx, "wz": wz, "dur": dur,
        "forward_m": round(fwd, 4), "yaw_deg": round(math.degrees(dyaw), 1),
        "eff_vx": round(fwd / dur, 3), "eff_wz": round(dyaw / dur, 3),
        "fallen": b["safety"]["fallen"], "policy": b["policy"],
    }


def cmd_pulse(r: Rpc, a) -> None:
    ensure_driving(r)
    print(json.dumps(pulse(r, a.vx, a.wz, a.dur)))


def cmd_sweep(r: Rpc, _a) -> None:
    ensure_driving(r)
    for dur in (0.5, 1.0, 2.0):
        for vx in (0.05, 0.10, 0.15, 0.20, 0.25, 0.30, 0.40, -0.15, -0.30):
            print(json.dumps(pulse(r, vx, 0.0, dur)), flush=True)
    for dur in (0.5, 1.0, 2.0):
        for wz in (0.2, 0.4, 0.6, 0.8, 1.0, -0.8):
            print(json.dumps(pulse(r, 0.0, wz, dur)), flush=True)


def cmd_do(r: Rpc, a) -> None:
    ensure_driving(r)
    t0 = time.monotonic()
    print("do:", r.call("robot.do", {"skill": a.skill}).get("result"))
    last = None
    while time.monotonic() - t0 < a.wait:
        st = r.latest_state(0.3)
        if st and st["policy"] != last:
            last = st["policy"]
            print(f"  +{time.monotonic() - t0:5.2f}s  {brief(st)}")


def cmd_look(r: Rpc, a) -> None:
    ensure_driving(r)
    print(json.dumps(r.call("robot.look", {"x": a.x, "y": a.y, "z": a.z, "neck_pitch": 0.0}).get("result")))
    time.sleep(1.5)
    st = r.latest_state(0.5)
    print("head cmd:", st["head"], "joints[head]:", st["joints"][-5:])


def cmd_head(r: Rpc, a) -> None:
    ensure_driving(r)
    t0 = time.monotonic()
    while time.monotonic() - t0 < 2.0:
        r.notify("robot.head", {"neck_pitch": 0.0, "head_pitch": a.pitch, "head_yaw": a.yaw, "head_roll": 0.0})
        time.sleep(0.1)
    st = r.latest_state(0.5)
    print("head cmd:", st["head"], "joints[-5:]:", [round(j, 3) for j in st["joints"][-5:]])
    print("frames:", json.dumps(st.get("frames"))[:600])


def cmd_frame(_r, a) -> None:
    w, h = 640, 360
    s = socket.create_connection(("127.0.0.1", a.port), timeout=5)
    def read(n: int) -> bytes:
        out = b""
        while len(out) < n:
            c = s.recv(n - len(out))
            if not c:
                raise ConnectionError("camera closed")
            out += c
        return out
    (n,) = struct.unpack("<I", read(4))
    raw = read(n)
    print("frame bytes:", n)
    rgb = bytearray(w * h * 3)
    for i in range(0, w * h * 2, 4):
        u, y0, v, y1 = raw[i], raw[i + 1], raw[i + 2], raw[i + 3]
        for k, y in enumerate((y0, y1)):
            c, d, e = y - 16, u - 128, v - 128
            px = (i // 2 + k) * 3
            rgb[px] = max(0, min(255, (298 * c + 409 * e + 128) >> 8))
            rgb[px + 1] = max(0, min(255, (298 * c - 100 * d - 208 * e + 128) >> 8))
            rgb[px + 2] = max(0, min(255, (298 * c + 516 * d + 128) >> 8))
    try:
        from PIL import Image
        Image.frombytes("RGB", (w, h), bytes(rgb)).save(a.out)
    except ImportError:
        a.out = os.path.splitext(a.out)[0] + ".ppm"
        with open(a.out, "wb") as f:
            f.write(f"P6 {w} {h} 255\n".encode() + bytes(rgb))
    print("wrote", a.out)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sock", default="~/.cache/duck-sim/duck-a.sock")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("info")
    p = sub.add_parser("state"); p.add_argument("seconds", type=float, nargs="?", default=5)
    p = sub.add_parser("pulse"); p.add_argument("vx", type=float); p.add_argument("wz", type=float); p.add_argument("dur", type=float)
    sub.add_parser("sweep")
    p = sub.add_parser("do"); p.add_argument("skill"); p.add_argument("--wait", type=float, default=8)
    p = sub.add_parser("look"); [p.add_argument(n, type=float) for n in "xyz"]
    p = sub.add_parser("head"); p.add_argument("yaw", type=float); p.add_argument("pitch", type=float)
    p = sub.add_parser("frame"); p.add_argument("out"); p.add_argument("port", type=int, nargs="?", default=7901)
    a = ap.parse_args()
    r = None if a.cmd == "frame" else Rpc(a.sock)
    globals()[f"cmd_{a.cmd}"](r, a)


if __name__ == "__main__":
    main()
