"""The realtime voice client, against a local WebSocket server on 127.0.0.1 (a free port). No network."""
import asyncio
import base64
import json
import time

from websockets.asyncio.server import serve

from duck_bridge.backends.fake import FakeBackend
from duck_bridge.config import Config
from duck_bridge.controller import Controller
from duck_bridge.muse.audio import FRAME_BYTES, NullAudio
from duck_bridge.muse.voice import MuseVoice, compact_state, voice_text
from duck_bridge.tools import ToolResult

from conftest import run

SECRET = "sk-voice-SECRET-5678"


def event(kind: str, **fields) -> str:
    return json.dumps({"event_id": "srv", "type": kind, "message": {"type": kind, **fields}})


async def until(test, seconds: float = 5.0):
    for _ in range(int(seconds / 0.01)):
        if test():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("never happened")


def with_server(handler, body, monkeypatch):
    monkeypatch.setenv("MODEL_API_KEY", SECRET)

    async def go():
        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            cfg = Config()
            cfg.kick.enabled = False
            cfg.muse.voice_url = f"ws://127.0.0.1:{port}"
            robot = FakeBackend()
            duck = Controller(robot, cfg)
            await duck.start()
            audio = NullAudio()
            voice = MuseVoice(lambda: duck, cfg, audio=audio)
            try:
                await body(voice, robot, duck, audio)
            finally:
                await voice.close()
                await duck.close()

    run(go())


def test_handshake_delegation_and_audio_pacing(monkeypatch):
    seen: dict = {"appends": [], "answers": [], "done": None}

    async def handler(ws):
        seen["done"] = asyncio.Event()
        seen["hello"] = json.loads(await ws.recv())
        await ws.send(event("session.created", session={"id": "s1"}))

        async def read():
            async for raw in ws:
                msg = json.loads(raw)
                assert msg["message"]["type"] == msg["type"]
                if msg["type"] == "input_audio_buffer.append":
                    seen["appends"].append((time.monotonic(), len(base64.b64decode(msg["message"]["audio"]))))
                else:
                    seen["answers"].append(msg["message"])

        reader = asyncio.create_task(read())
        await ws.send(event("response.output_audio.delta", delta=base64.b64encode(b"\x01\x02" * 50).decode()))
        args = json.dumps({"vx": 0.3, "wz": 0.0, "duration_s": 0.3})
        await ws.send(event("delegation.tool_call", delegation_id="d1", call_id="c1", name="move", arguments=args))
        await until(lambda: any(a["type"] == "delegation.response.create" for a in seen["answers"]))
        # two calls in one step: both answered in order, then one response.create
        await ws.send(event("delegation.tool_call", delegation_id="d2", call_id="c2", name="look", arguments='{"yaw": 20, "pitch": 0}'))
        await ws.send(event("delegation.tool_call", delegation_id="d2", call_id="c3", name="get_frame", arguments="{}"))
        await until(lambda: sum(a["type"] == "delegation.response.create" for a in seen["answers"]) == 2)
        await ws.send(event("input_audio_buffer.speech_started"))
        await asyncio.sleep(0.6)
        reader.cancel()
        seen["done"].set()
        await ws.close()

    async def body(voice, robot, duck, audio):
        assert (await voice.start())["ok"]
        assert not (await voice.start())["ok"]  # one session at a time
        await until(lambda: seen["done"] is not None and seen["done"].is_set(), 10)
        await until(lambda: not voice.busy)

        hello = seen["hello"]
        assert hello["model"] == "muse-realtime-voice-1.0"
        assert hello["authorization"] == {"access_token": SECRET}  # bare key, no "Bearer"
        session = hello["session"]
        assert session["audio"]["input"]["format"] == {"type": "audio/pcm", "rate": 24000}
        assert session["audio"]["output"] == {"format": {"type": "audio/pcm", "rate": 24000}, "voice": "jade"}
        assert session["audio"]["input"]["turn_detection"]["type"] == "native_vad"
        delegation = session["delegation"]
        assert delegation["type"] == "RESPONSES" and delegation["responses"]["model"] == "muse-spark-1.3"
        tools = delegation["responses"]["tools"]
        assert tools[0]["type"] == "function" and "name" in tools[0] and "function" not in tools[0]  # flat format

        kinds = [(a["type"], a.get("item", {}).get("call_id") or a.get("delegation_id")) for a in seen["answers"]]
        assert kinds == [
            ("delegation.item.create", "c1"), ("delegation.response.create", "d1"),
            ("delegation.item.create", "c2"), ("delegation.item.create", "c3"), ("delegation.response.create", "d2"),
        ]
        first = seen["answers"][0]["item"]
        assert first["type"] == "function_call_output" and first["output"]["type"] == "text"
        moved = json.loads(first["output"]["value"])
        assert moved["ok"] is True and moved["action"].startswith("move")
        frame_text = seen["answers"][3]["item"]["output"]["value"]
        assert "cannot be sent over the voice link" in frame_text and "base64" not in frame_text
        assert all(len(a["item"]["output"]["value"]) < 3000 for a in seen["answers"] if a["type"] == "delegation.item.create")

        appends = seen["appends"]
        assert len(appends) >= 10 and all(n == FRAME_BYTES for _, n in appends)
        span = appends[-1][0] - appends[0][0]
        # never faster than real time (one frame of slack for timer jitter), and not starving either
        assert len(appends) - 1 <= span / 0.040 + 1, (len(appends), span)
        assert len(appends) - 1 >= span / 0.040 * 0.5

        assert audio.flushes == 1  # speech_started flushed the playback
        status = voice.status()
        assert status["running"] is False and status["connected"] is False
        assert status["calls"] == 3 and status["last_tool"] == "get_frame" and status["seconds"] > 0.5
        assert SECRET not in json.dumps(status)
        assert duck.get_state()["last_command"]["action"] == "STOP (voice)"

    with_server(handler, body, monkeypatch)


def test_bad_handshake_fails_with_the_servers_words(monkeypatch):
    async def handler(ws):
        await ws.recv()
        await ws.send(json.dumps({"type": "error", "message": {"type": "error", "error": {"code": "unauthorized", "message": "invalid access token"}}}))
        await ws.close(1008, "auth")

    async def body(voice, robot, duck, audio):
        assert (await voice.start())["ok"]
        await until(lambda: not voice.busy)
        status = voice.status()
        assert "did not accept the session" in status["problem"] and "invalid access token" in status["problem"]
        assert status["connected"] is False and SECRET not in json.dumps(status)
        assert duck.get_state()["last_command"]["action"] == "STOP (voice)"

    with_server(handler, body, monkeypatch)


def test_stop_ends_the_session_and_stops_the_robot(monkeypatch):
    async def handler(ws):
        await ws.recv()
        await ws.send(event("session.created"))
        await ws.send(event("delegation.tool_call", delegation_id="d1", call_id="c1", name="move", arguments='{"vx":0.3,"wz":0,"duration_s":2}'))
        async for _ in ws:
            pass

    async def body(voice, robot, duck, audio):
        await voice.start()
        await until(lambda: duck.get_state()["status"] == "MOVING")
        await voice.stop()
        assert not voice.busy and duck.get_state()["status"] != "MOVING"
        assert duck.get_state()["last_command"]["action"] == "STOP (voice)"

    with_server(handler, body, monkeypatch)


def test_missing_key_refuses(monkeypatch):
    async def go():
        monkeypatch.delenv("MODEL_API_KEY", raising=False)
        cfg = Config()
        voice = MuseVoice(lambda: None, cfg, audio=NullAudio())
        out = await voice.start()
        assert out["ok"] is False and "MODEL_API_KEY" in out["message"] and not voice.busy

    run(go())


def test_long_state_is_trimmed_for_the_voice_link():
    state = {"status": "IDLE", "battery_pct": 80, "warnings": ["x" * 500] * 20, "detail": "y" * 4000, "head": {"yaw_deg": 0, "pitch_deg": 0, "held": False}}
    text = voice_text("get_state", ToolResult(state))
    assert len(text) < 3000 and json.loads(text)["status"] == "IDLE"
    action = voice_text("move", ToolResult({"ok": True, "action": "move", "message": "completed", "state": state}))
    assert len(action) < 3000 and json.loads(action)["state"]["status"] == "IDLE"
    assert compact_state(None) is None


def test_stop_in_the_same_tick_as_start_frees_the_link_and_closes_audio(monkeypatch):
    monkeypatch.setenv("MODEL_API_KEY", SECRET)

    class OwnedAudio(NullAudio):
        closed = 0

        async def close(self):
            OwnedAudio.closed += 1

    async def never(url):
        await asyncio.sleep(100)

    async def go():
        cfg = Config()
        cfg.kick.enabled = False
        duck = Controller(FakeBackend(), cfg)
        await duck.start()
        import duck_bridge.muse.voice as voice_mod

        monkeypatch.setattr(voice_mod, "open_default_audio", OwnedAudio)
        voice = MuseVoice(lambda: duck, cfg, connect=never)  # no audio given: start() opens its own
        try:
            assert (await voice.start())["ok"]
            await voice.stop()  # the session task never got to run
            assert not voice.busy and OwnedAudio.closed == 1
            assert (await voice.start())["ok"]
            await voice.stop()
            assert not voice.busy and OwnedAudio.closed == 2
        finally:
            await voice.close()
            await duck.close()

    run(go())


def test_stop_landing_in_the_sessions_final_stop_does_not_leave_it_busy(monkeypatch):
    class SlowHalt(FakeBackend):
        async def halt(self):
            await asyncio.sleep(0.2)
            await super().halt()

    async def handler(ws):
        await ws.recv()
        await ws.send(event("session.created"))
        await asyncio.sleep(0.1)  # the server hangs up while STOP's own halt is under way

    monkeypatch.setenv("MODEL_API_KEY", SECRET)

    async def go():
        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            cfg = Config()
            cfg.kick.enabled = False
            cfg.muse.voice_url = f"ws://127.0.0.1:{port}"
            duck = Controller(SlowHalt(), cfg)
            await duck.start()
            voice = MuseVoice(lambda: duck, cfg, audio=NullAudio())
            try:
                await voice.start()
                await until(lambda: voice.status()["connected"])
                await voice.stop()
                assert not voice.busy and voice._task is None
            finally:
                await voice.close()
                await duck.close()

    run(go())


def test_mic_backlog_after_a_stall_is_dropped():
    import collections

    from duck_bridge.muse.audio import MIC_QUEUE_FRAMES, take_frame

    queue = collections.deque([bytes([i]) * FRAME_BYTES for i in range(MIC_QUEUE_FRAMES)], maxlen=MIC_QUEUE_FRAMES)
    newest = queue[-1]
    assert take_frame(queue) == newest and not queue  # back to one frame of latency
    queue.extend([b"a", b"b"])  # normal jitter: two waiting is kept
    assert take_frame(queue) == b"a" and take_frame(queue) == b"b" and take_frame(queue) is None
    assert MIC_QUEUE_FRAMES <= 3
