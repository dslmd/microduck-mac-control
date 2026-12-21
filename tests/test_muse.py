"""The Muse runner, against a scripted fake of the Chat Completions client. No network."""
import asyncio
import copy
import json
import time
from types import SimpleNamespace

from duck_bridge.backends.fake import FakeBackend
from duck_bridge.config import Config
from duck_bridge.controller import Controller
from duck_bridge.muse.runner import OLD_PICTURE, MuseRunner

from conftest import run

SECRET = "sk-test-SECRET-do-not-show-1234"


def call(name: str, args, id: str | None = None):
    raw = args if isinstance(args, str) else json.dumps(args)
    return SimpleNamespace(id=id or f"call_{name}", type="function", function=SimpleNamespace(name=name, arguments=raw))


def reply(text: str | None = None, *calls):
    message = SimpleNamespace(content=text, tool_calls=list(calls) or None)
    return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="tool_calls" if calls else "stop")])


class FakeChat:
    """Answers with the scripted replies in order, and keeps a copy of every request."""

    def __init__(self, replies, fail=None):
        self.replies = list(replies)
        self.requests: list[dict] = []
        self.fail = fail  # fail(request) -> Exception | None
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    async def create(self, **request):
        self.requests.append(copy.deepcopy(request))
        if self.fail:
            exc = self.fail(request)
            if exc is not None:
                raise exc
        if not self.replies:
            return reply("done")
        r = self.replies.pop(0)
        return r() if callable(r) else r


class HttpError(Exception):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def images_in(messages) -> int:
    return sum(1 for m in messages if isinstance(m.get("content"), list) for p in m["content"] if p.get("type") == "image_url")


def with_runner(body, replies, monkeypatch, fail=None, key=True, **muse):
    if key:
        monkeypatch.setenv("MODEL_API_KEY", SECRET)
    else:
        monkeypatch.delenv("MODEL_API_KEY", raising=False)

    async def go():
        cfg = Config()
        cfg.kick.enabled = False
        for k, v in muse.items():
            setattr(cfg.muse, k, v)
        robot = FakeBackend()
        duck = Controller(robot, cfg)
        await duck.start()
        client = FakeChat(replies, fail)
        runner = MuseRunner(lambda: duck, cfg, client=client)
        try:
            await body(runner, client, robot, duck)
        finally:
            await runner.close()
            await duck.close()

    run(go())


def test_single_tool_call_then_answer(monkeypatch):
    async def body(runner, client, robot, duck):
        result = await runner.run("say hello with the beak")
        assert result["ended"] == "answered" and result["ok"]
        assert robot.mouths and robot.mouths[0] == 1.0
        first = client.requests[0]
        assert first["tool_choice"] == "auto" and first["model"] == "muse-spark-1.3"
        assert {t["function"]["name"] for t in first["tools"]} >= {"move", "get_frame"} and first["tools"][0]["type"] == "function"
        second = client.requests[1]["messages"]
        # the whole assistant message, then the tool answer with the same id
        assistant = next(m for m in second if m["role"] == "assistant")
        assert assistant["tool_calls"][0]["id"] == "call_mouth"
        tool = next(m for m in second if m["role"] == "tool")
        assert tool["tool_call_id"] == "call_mouth" and json.loads(tool["content"])["ok"] is True
        assert second.index(assistant) + 1 == second.index(tool)
        status = runner.status()
        assert status["running"] is False and status["last_text"] == "Hello!" and status["turn"] == 2
        assert [e["kind"] for e in status["log"]] == ["tool", "say"]
        # every run ends with a stop
        assert duck.get_state()["last_command"]["action"] == "STOP (muse)"

    with_runner(body, [reply(None, call("mouth", {"open": True})), reply("Hello!")], monkeypatch, send_frames=False)


def test_several_calls_in_one_turn_run_in_order_one_at_a_time(monkeypatch):
    async def body(runner, client, robot, duck):
        order = []
        real_move, real_look = duck.move, duck.look

        async def move(*a, **k):
            order.append("move start")
            r = await real_move(*a, **k)
            order.append("move end")
            return r

        async def look(*a, **k):
            order.append("look")
            return await real_look(*a, **k)

        duck.move, duck.look = move, look
        await runner.run("walk then look left")
        assert order == ["move start", "move end", "look"]
        tools = [m for m in client.requests[1]["messages"] if m["role"] == "tool"]
        assert [t["tool_call_id"] for t in tools] == ["a", "b"]

    turn = reply(None, call("move", {"vx": 0.3, "wz": 0, "duration_s": 0.3}, "a"), call("look", {"yaw": 30, "pitch": 0}, "b"))
    with_runner(body, [turn, reply("ok")], monkeypatch, send_frames=False)


def test_bad_json_arguments_are_answered_not_run(monkeypatch):
    async def body(runner, client, robot, duck):
        await runner.run("go")
        tool = next(m for m in client.requests[1]["messages"] if m["role"] == "tool")
        assert "not valid JSON" in tool["content"] and "Nothing was done" in tool["content"]
        assert not [t for t in robot.twists if t[1] != 0.0]

    with_runner(body, [reply(None, call("move", "{vx: 0.3,")), reply("sorry")], monkeypatch, send_frames=False)


def test_max_turns_ends_the_run_and_stops(monkeypatch):
    async def body(runner, client, robot, duck):
        result = await runner.run("keep checking")
        assert result["ended"] == "max_turns" and len(client.requests) == 3
        assert "last turn" in client.requests[2]["messages"][0]["content"]
        assert any("max_turns" in e["text"] for e in runner.status()["log"])
        assert duck.get_state()["last_command"]["action"] == "STOP (muse)"

    endless = [lambda: reply(None, call("get_state", {}))] * 10
    with_runner(body, endless, monkeypatch, max_turns=3, send_frames=False)


def test_stop_mid_move_stops_the_robot_and_ends_the_run(monkeypatch):
    async def body(runner, client, robot, duck):
        started = await runner.start("walk forward")
        assert started["ok"] and runner.busy
        assert not (await runner.start("again"))["ok"]  # one run at a time
        for _ in range(100):
            if duck.get_state()["status"] == "MOVING":
                break
            await asyncio.sleep(0.01)
        assert duck.get_state()["status"] == "MOVING"
        t0 = time.monotonic()
        await runner.stop()
        assert time.monotonic() - t0 < 0.5
        assert duck.get_state()["status"] != "MOVING" and not runner.busy
        status = runner.status()
        assert status["running"] is False and any("STOP" in e["text"] for e in status["log"])
        assert len(client.requests) == 1  # the model was not asked again
        moving_after = [t for t in robot.twists if t[1] != 0.0]
        await asyncio.sleep(0.2)
        assert [t for t in robot.twists if t[1] != 0.0] == moving_after

    with_runner(body, [reply(None, call("move", {"vx": 0.3, "wz": 0, "duration_s": 2.0})), reply("more")], monkeypatch, send_frames=False)


def test_missing_key_refuses(monkeypatch):
    async def go():
        monkeypatch.delenv("MODEL_API_KEY", raising=False)
        cfg = Config()
        duck = Controller(FakeBackend(), cfg)
        runner = MuseRunner(lambda: duck, cfg)
        assert runner.key_present() is False
        out = await runner.start("walk")
        assert out["ok"] is False and "MODEL_API_KEY" in out["message"] and not runner.busy
        assert (await runner.run("walk"))["ended"] == "refused"
        assert runner.status()["key_present"] is False
        await runner.close()

    run(go())


def test_400_with_pictures_retries_once_without_them(monkeypatch):
    def fail(request):
        if images_in(request["messages"]):
            return HttpError(400, "invalid content part")
        return None

    async def body(runner, client, robot, duck):
        result = await runner.run("look around")
        assert result["ended"] == "answered", runner.status()
        # 1: get_frame; 2: with picture -> 400; 3: same request without it; 4: after the second get_frame
        assert len(client.requests) == 4
        assert images_in(client.requests[1]["messages"]) == 1 and images_in(client.requests[2]["messages"]) == 0
        assert images_in(client.requests[3]["messages"]) == 0  # no more pictures this run
        assert any(e["kind"] == "note" and "400" in e["text"] for e in runner.status()["log"])
        assert runner.status()["problem"] is None

    with_runner(body, [reply(None, call("get_frame", {})), reply(None, call("get_frame", {}, "c2")), reply("seen")], monkeypatch, fail=fail)


def test_history_keeps_at_most_two_pictures(monkeypatch):
    async def body(runner, client, robot, duck):
        await runner.run("look a lot")
        assert len(client.requests) == 5
        for request in client.requests:
            assert images_in(request["messages"]) <= 2
        last = client.requests[-1]["messages"]
        assert images_in(last) == 2
        assert any(p.get("text") == OLD_PICTURE for m in last if isinstance(m.get("content"), list) for p in m["content"])
        image = next(p for m in last if isinstance(m.get("content"), list) for p in m["content"] if p.get("type") == "image_url")
        assert image["image_url"]["url"].startswith("data:image/jpeg;base64,/9j/")

    script = [reply(None, call("get_frame", {}, f"f{i}")) for i in range(4)] + [reply("four pictures")]
    with_runner(body, script, monkeypatch)


def test_api_error_ends_the_run_with_a_readable_problem_and_no_key(monkeypatch):
    async def body(runner, client, robot, duck):
        result = await runner.run("go")
        assert result["ended"] == "error"
        status = runner.status()
        assert "401" in status["problem"] and "MODEL_API_KEY" in status["problem"]
        assert SECRET not in json.dumps(status) and SECRET not in json.dumps(result)

    with_runner(body, [], monkeypatch, fail=lambda r: HttpError(401, f"bad key {SECRET}"))


def test_key_never_in_status(monkeypatch):
    async def body(runner, client, robot, duck):
        await runner.run(f"walk")
        assert SECRET not in json.dumps(runner.status())
        assert runner.status()["key_present"] is True

    with_runner(body, [reply(None, call("get_state", {})), reply("fine")], monkeypatch, send_frames=False)


def test_fallen_robot_ends_within_two_turns(monkeypatch):
    async def body(runner, client, robot, duck):
        robot.set(fallen=True)
        result = await runner.run("walk")
        assert result["ended"] == "fallen" and len(client.requests) == 3
        tool = next(m for m in client.requests[1]["messages"] if m["role"] == "tool")
        assert "FALLEN" in tool["content"] and "Tell the person" in tool["content"]

    endless = [lambda: reply(None, call("get_state", {}))] * 10
    with_runner(body, endless, monkeypatch, send_frames=False)


class SlowHaltBackend(FakeBackend):
    """A slow robot link: halting takes 0.2 s (under the controller's 0.25 s cap)."""

    async def halt(self):
        await asyncio.sleep(0.2)
        await super().halt()


def test_stop_landing_in_the_runs_own_final_stop_does_not_leave_it_busy(monkeypatch):
    monkeypatch.setenv("MODEL_API_KEY", SECRET)

    async def go():
        cfg = Config()
        cfg.kick.enabled = False
        duck = Controller(SlowHaltBackend(), cfg)
        await duck.start()

        async def slow_answer():
            await asyncio.sleep(0.1)
            return reply("done")

        client = FakeChat([])
        client.chat.completions.create = lambda **kw: slow_answer()
        runner = MuseRunner(lambda: duck, cfg, client=client)
        try:
            assert (await runner.start("hi"))["ok"]
            await asyncio.sleep(0.05)
            # STOP's own halt is still going when the run ends and starts its final halt; the cancel
            # then lands inside that halt.
            await runner.stop()
            assert not runner.busy and runner._task is None
            assert (await runner.start("again"))["ok"]
        finally:
            await runner.close()
            await duck.close()

    run(go())


def test_stop_in_the_same_tick_as_start_frees_the_runner(monkeypatch):
    async def body(runner, client, robot, duck):
        assert (await runner.start("hi"))["ok"]
        await runner.stop()  # the background task never got to run
        assert not runner.busy and runner.status()["running"] is False
        assert (await runner.start("again"))["ok"]

    with_runner(body, [reply("done")], monkeypatch, send_frames=False)


def test_stop_ends_a_run_started_with_run(monkeypatch):
    async def body(runner, client, robot, duck):
        async def slow(**kw):
            await asyncio.sleep(2)
            return reply("done")

        client.chat.completions.create = slow
        task = asyncio.create_task(runner.run("hi"))
        await asyncio.sleep(0.05)
        assert runner.busy
        await runner.stop()
        assert not runner.busy
        result = await asyncio.wait_for(task, 0.5)
        assert result["ended"] == "stopped" and result["ok"] is False

    with_runner(body, [], monkeypatch, send_frames=False)


def test_answer_arriving_after_stop_is_not_used(monkeypatch):
    async def body(runner, client, robot, duck):
        async def answer_after_stop(**kw):
            runner._stopped = True  # STOP pressed while the model was thinking
            return reply(None, call("move", {"vx": 0.3, "wz": 0, "duration_s": 1}))

        client.chat.completions.create = answer_after_stop
        result = await runner.run("go")
        assert result["ended"] == "stopped" and not [t for t in robot.twists if t[1] != 0.0]

    with_runner(body, [], monkeypatch, send_frames=False)


def test_picture_after_a_move_is_taken_after_the_move(monkeypatch):
    async def body(runner, client, robot, duck):
        await runner.run("look then walk")
        # one frame for get_frame, and a fresh one after the move: the pre-move one is not reused
        assert robot.frames == 2
        assert images_in(client.requests[1]["messages"]) == 1

    turn = reply(None, call("get_frame", {}, "f"), call("move", {"vx": 0.2, "wz": 0, "duration_s": 0.2}, "m"))
    with_runner(body, [turn, reply("done")], monkeypatch)
