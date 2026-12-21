"""The terminal STOP key on macOS, with a stand-in for pyobjc's Quartz: the real one needs a Mac."""
import asyncio
import os
import sys
import threading
import types

import pytest

from duck_bridge import hotkey


def run(coro):
    return asyncio.run(coro)


def fake_quartz(monkeypatch, refuse: bool = False):
    q = types.ModuleType("Quartz")
    q.kCGEventKeyDown, q.kCGEventTapDisabledByTimeout, q.kCGEventTapDisabledByUserInput = 10, -2, -1
    q.kCGSessionEventTap = q.kCGHeadInsertEventTap = q.kCGEventTapOptionListenOnly = q.kCFRunLoopDefaultMode = 0
    q.kCGKeyboardEventKeycode = 9
    q.seen = {"enabled": [], "stopped": threading.Event()}
    q.CGEventMaskBit = lambda kind: 1 << kind

    def create(tap, place, options, mask, callback, refcon):
        q.seen.update(options=options, mask=mask, callback=callback, thread=threading.current_thread())
        return None if refuse else "tap"

    q.CGEventTapCreate = create
    q.CFMachPortCreateRunLoopSource = lambda alloc, port, order: "source"
    q.CFRunLoopGetCurrent = lambda: "loop"
    q.CFRunLoopAddSource = lambda loop, source, mode: None
    q.CGEventTapEnable = lambda tap, on: q.seen["enabled"].append(on)
    q.CFRunLoopRun = lambda: q.seen["stopped"].wait(5)
    q.CFRunLoopStop = lambda loop: q.seen["stopped"].set()
    q.CGEventGetIntegerValueField = lambda event, field: event[0]
    q.CGEventGetFlags = lambda event: event[1]
    monkeypatch.setitem(sys.modules, "Quartz", q)
    monkeypatch.setitem(sys.modules, "pynput", None)  # must not be needed on macOS
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(hotkey, "trusted", lambda: True)
    return q


CMD, CTRL, ALT, SHIFT = 1 << 20, 1 << 18, 1 << 19, 1 << 17
CAPS_LOCK = 1 << 16


def test_combos_become_key_codes_and_flags():
    assert hotkey.tap_codes("<ctrl>+<alt>+<cmd>+s") == (1, CTRL | ALT | CMD)
    assert hotkey.tap_codes("<shift>+<cmd>+a") == (0, SHIFT | CMD)
    assert hotkey.tap_codes("<ctrl>+0") == (29, CTRL)
    assert hotkey.tap_codes("<cmd>+<f13>") == (105, CMD) and hotkey.tap_codes("<ctrl>+<esc>") == (53, CTRL)
    assert set(hotkey.ANSI_KEYCODES) == set("abcdefghijklmnopqrstuvwxyz0123456789")
    assert len(set(hotkey.ANSI_KEYCODES.values())) == 36
    with pytest.raises(ValueError, match="from a terminal"):
        hotkey.tap_codes("<ctrl>+;")


def test_matching_wants_exactly_those_modifiers():
    code, flags = hotkey.tap_codes("<ctrl>+<alt>+<cmd>+s")
    assert hotkey.tap_matches(1, CTRL | ALT | CMD, code, flags)
    assert hotkey.tap_matches(1, CTRL | ALT | CMD | CAPS_LOCK | 0x100, code, flags)  # caps lock, device bits: ignored
    assert not hotkey.tap_matches(1, CTRL | ALT, code, flags)
    assert not hotkey.tap_matches(1, CTRL | ALT | CMD | SHIFT, code, flags)
    assert not hotkey.tap_matches(0, CTRL | ALT | CMD, code, flags)


def test_on_macos_the_terminal_key_is_a_listen_only_tap_on_its_own_thread(monkeypatch):
    q = fake_quartz(monkeypatch)

    async def go():
        stops = []

        async def on_stop():
            stops.append(1)

        key = hotkey.StopHotkey("<ctrl>+<alt>+<cmd>+s", on_stop)
        assert key.start() is True and key.active and key.problem is None and key.alive()
        assert q.seen["thread"] is not threading.main_thread()
        assert q.seen["options"] == q.kCGEventTapOptionListenOnly and q.seen["mask"] == 1 << q.kCGEventKeyDown
        cb = q.seen["callback"]
        assert cb(None, q.kCGEventKeyDown, (1, CTRL | ALT), None) == (1, CTRL | ALT)  # passed on, not swallowed
        await asyncio.sleep(0.05)
        assert stops == []
        cb(None, q.kCGEventKeyDown, (1, CTRL | ALT | CMD), None)
        await asyncio.sleep(0.05)
        assert stops == [1]
        cb(None, q.kCGEventTapDisabledByTimeout, None, None)  # macOS turned it off: it is turned back on
        assert q.seen["enabled"][-1] is True
        key.stop()
        await asyncio.sleep(0.05)
        assert not key.alive() and q.seen["enabled"][-1] is False

    run(go())


def test_a_refused_tap_says_what_to_allow(monkeypatch):
    fake_quartz(monkeypatch, refuse=True)

    async def go():
        key = hotkey.StopHotkey("<ctrl>+<alt>+<cmd>+s", lambda: None)
        assert key.start() is False and not key.active
        assert "Accessibility" in key.problem and os.path.realpath(sys.executable) in key.problem

    run(go())


def test_untrusted_or_unknown_key_or_no_quartz_is_reported(monkeypatch):
    fake_quartz(monkeypatch)

    async def go():
        assert hotkey.StopHotkey("<ctrl>+;", lambda: None).start() is False
        monkeypatch.setattr(hotkey, "trusted", lambda: False)
        key = hotkey.StopHotkey("<ctrl>+<alt>+<cmd>+s", lambda: None)
        assert key.start() is False and "Input Monitoring" in key.problem
        monkeypatch.setattr(hotkey, "trusted", lambda: None)
        monkeypatch.setitem(sys.modules, "Quartz", None)
        key = hotkey.StopHotkey("<ctrl>+<alt>+<cmd>+s", lambda: None)
        assert key.start() is False and "could not listen" in key.problem

    run(go())


def test_the_app_message_names_duck_bridge_and_the_real_python():
    text = hotkey.not_trusted()
    assert "Duck Bridge" in text and os.path.realpath(sys.executable) in text
