"""A global STOP key: works whatever window has the keyboard.

The page's own keys only work while the window has focus, and a model driving the screen can leave
it. This listens system-wide instead. Two ways in:

  * `CocoaStopKey` — inside the Mac app, on the app's own main thread, with AppKit's event monitors.
  * `StopHotkey`   — from a terminal, on a thread of its own: a Quartz event tap on macOS, pynput
                     elsewhere. (pynput's macOS listener asks for the keyboard layout off the main
                     thread, which recent macOS versions are reported to kill the process for.)

Both need macOS to trust the program that runs the bridge (System Settings › Privacy & Security ›
Accessibility, and Input Monitoring). macOS does not raise an error when it does not: the listener
just hears nothing. So both ask the system whether they are trusted and report "off" when not; a
STOP key that claims to work and does not is worse than none.
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys
import threading
from typing import Awaitable, Callable

log = logging.getLogger("duck_bridge.hotkey")

MODIFIERS = {"ctrl": 1 << 18, "alt": 1 << 19, "cmd": 1 << 20, "shift": 1 << 17}
MODIFIER_MASK = sum(MODIFIERS.values())
# US ANSI key positions (Carbon kVK_ANSI_*), for the terminal tap on macOS, which matches key codes.
ANSI_KEYCODES = {
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9, "b": 11, "q": 12,
    "w": 13, "e": 14, "r": 15, "y": 16, "t": 17, "1": 18, "2": 19, "3": 20, "4": 21, "6": 22, "5": 23,
    "9": 25, "7": 26, "8": 28, "0": 29, "o": 31, "u": 32, "i": 34, "p": 35, "l": 37, "j": 38, "k": 40,
    "n": 45, "m": 46,
}  # fmt: skip
KEYCODES = {"space": 49, "esc": 53, "f13": 105, "f14": 107, "f15": 113, "f16": 106, "f17": 64, "f18": 79, "f19": 80}
# Shortcuts macOS itself owns by default. A STOP key on one of these may never arrive.
TAKEN = {
    frozenset(("ctrl", "space")): "switches the input source",
    frozenset(("ctrl", "alt", "space")): "switches the input source",
    frozenset(("cmd", "space")): "opens Spotlight",
    frozenset(("cmd", "alt", "space")): "opens a Finder search",
    frozenset(("cmd", "q")): "quits the app",
    frozenset(("cmd", "tab")): "switches apps",
}


def parse_combo(combo: str) -> tuple[frozenset[str], str]:
    """`<ctrl>+<alt>+<cmd>+s` -> ({"ctrl", "alt", "cmd"}, "s"). Raises ValueError when it is not that."""
    parts = [p.strip().lower().strip("<>") for p in combo.split("+") if p.strip()]
    mods = frozenset(p for p in parts if p in MODIFIERS)
    keys = [p for p in parts if p not in MODIFIERS]
    if len(keys) != 1 or not mods:
        raise ValueError(f"{combo!r} must be one key with at least one of <ctrl>, <alt>, <cmd>, <shift>")
    if len(keys[0]) != 1 and keys[0] not in KEYCODES:
        raise ValueError(f"{combo!r}: {keys[0]!r} is not a key this can listen for")
    return mods, keys[0]


def clash(combo: str) -> str | None:
    """What macOS already does with this combination, if anything."""
    try:
        mods, key = parse_combo(combo)
    except ValueError:
        return None
    return TAKEN.get(mods | {key})


def trusted() -> bool | None:
    """Whether macOS lets this process watch the keyboard. None when that cannot be asked here."""
    if sys.platform != "darwin":
        return None
    try:
        from ApplicationServices import AXIsProcessTrusted  # pyobjc, comes with pywebview / pynput

        return bool(AXIsProcessTrusted())
    except Exception:  # noqa: BLE001
        return None


def not_trusted(who: str = "Duck Bridge") -> str:
    """What to allow. macOS may judge the Python program the app runs rather than the app itself,
    so this names that program's real path too (sys.executable is a link into uv's own Python)."""
    python = os.path.realpath(sys.executable)
    log.warning("not trusted by macOS; the Python program to allow is %s", python)
    return (
        f"macOS has not allowed it: add {who} under Privacy & Security › Accessibility and Input Monitoring; "
        f"if it stays off, add this Python program there too: {python}; then start it again"
    )


def tap_codes(combo: str) -> tuple[int, int]:
    """`<ctrl>+<alt>+<cmd>+s` -> (key code 1, the ctrl|alt|cmd flag bits). ValueError when the key has
    no fixed key code here (punctuation moves between layouts)."""
    mods, key = parse_combo(combo)
    code = KEYCODES.get(key, ANSI_KEYCODES.get(key))
    if code is None:
        raise ValueError(f"{combo!r}: {key!r} cannot be listened for from a terminal; use a letter, a digit, space, esc or f13-f19")
    return code, sum(MODIFIERS[m] for m in mods)


def tap_matches(code: int, flags: int, want_code: int, want_flags: int) -> bool:
    return code == want_code and (flags & MODIFIER_MASK) == want_flags


class QuartzTap:
    """A listen-only key-down event tap on its own thread and its own CFRunLoop. It needs no keyboard
    layout, so nothing in it has to run on the main thread. Looks like a pynput listener to StopHotkey."""

    def __init__(self, code: int, flags: int, fire: Callable[[], None], quartz=None):
        self._want = (code, flags)
        self._fire = fire
        self._quartz = quartz
        self._tap = None
        self._loop = None
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None
        self.running = False

    def start(self) -> bool:
        """True once the tap exists and its loop runs; False when macOS refused it."""
        if self._quartz is None:
            import Quartz  # pyobjc, comes with pynput on macOS

            self._quartz = Quartz
        self._thread = threading.Thread(target=self._run, name="duck-bridge-stop-key", daemon=True)
        self._thread.start()
        self._ready.wait(5)
        return self.running

    def _run(self) -> None:
        Q = self._quartz
        try:
            def callback(_proxy, kind, event, _refcon):
                try:
                    if kind in (Q.kCGEventTapDisabledByTimeout, Q.kCGEventTapDisabledByUserInput):
                        Q.CGEventTapEnable(self._tap, True)  # macOS switched it off; switch it back on
                    elif kind == Q.kCGEventKeyDown:
                        code = int(Q.CGEventGetIntegerValueField(event, Q.kCGKeyboardEventKeycode))
                        if tap_matches(code, int(Q.CGEventGetFlags(event)), *self._want):
                            self._fire()
                except Exception as exc:  # noqa: BLE001 - an error must not reach the tap
                    log.warning("stop key: %r", exc)
                return event

            self._tap = Q.CGEventTapCreate(
                Q.kCGSessionEventTap, Q.kCGHeadInsertEventTap, Q.kCGEventTapOptionListenOnly,
                Q.CGEventMaskBit(Q.kCGEventKeyDown), callback, None,
            )
            if self._tap is None:  # no permission
                return
            source = Q.CFMachPortCreateRunLoopSource(None, self._tap, 0)
            self._loop = Q.CFRunLoopGetCurrent()
            Q.CFRunLoopAddSource(self._loop, source, Q.kCFRunLoopDefaultMode)
            Q.CGEventTapEnable(self._tap, True)
            self.running = True
            self._ready.set()
            Q.CFRunLoopRun()  # until stop()
        except Exception as exc:  # noqa: BLE001
            log.warning("stop key tap: %r", exc)
        finally:
            self.running = False
            self._ready.set()

    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def stop(self) -> None:
        Q, tap, loop = self._quartz, self._tap, self._loop
        self.running = False
        if Q is None:
            return
        try:
            if tap is not None:
                Q.CGEventTapEnable(tap, False)
            if loop is not None:
                Q.CFRunLoopStop(loop)
        except Exception:  # noqa: BLE001
            pass


class StopHotkey:
    """For a bridge started from a terminal: QuartzTap on macOS, pynput elsewhere."""

    def __init__(self, combo: str, on_stop: Callable[[], Awaitable[object]]):
        self.combo = combo
        self._on_stop = on_stop
        self._listener = None
        self.active = False
        self.problem: str | None = None

    def start(self) -> bool:
        if not self.combo:
            self.problem = "no hotkey configured"
            return False
        try:
            parse_combo(self.combo)
        except ValueError as exc:
            self.problem = str(exc)
            return False
        if sys.platform == "darwin":
            return self._start_tap()
        try:
            from pynput import keyboard
        except Exception as exc:  # noqa: BLE001 - not installed, or no display to listen on
            self.problem = f"pynput is not usable here ({type(exc).__name__}: {exc})"
            return False
        if trusted() is False:
            self.problem = not_trusted("your terminal app")
            return False
        loop = asyncio.get_running_loop()

        def fire() -> None:
            loop.call_soon_threadsafe(lambda: asyncio.ensure_future(self._on_stop()))

        try:
            self._listener = keyboard.GlobalHotKeys({self.combo: fire})
            self._listener.start()
            # start() returns before the event tap exists, and a refused tap ends the thread without
            # an error. Wait for it, then look at what actually happened.
            self._listener.wait()
        except Exception as exc:  # noqa: BLE001
            self.problem = f"could not listen for {self.combo} ({exc})"
            return False
        if not self.alive():
            self.problem = "the key listener stopped right after it started"
            return False
        self.active = True
        return True

    def _start_tap(self) -> bool:
        try:
            code, flags = tap_codes(self.combo)
        except ValueError as exc:
            self.problem = str(exc)
            return False
        if trusted() is False:
            self.problem = not_trusted("your terminal app")
            return False
        loop = asyncio.get_running_loop()

        def fire() -> None:
            loop.call_soon_threadsafe(lambda: asyncio.ensure_future(self._on_stop()))

        try:
            self._listener = QuartzTap(code, flags, fire)
            started = self._listener.start()
        except Exception as exc:  # noqa: BLE001 - pyobjc Quartz missing or broken
            self.problem = f"could not listen for {self.combo} ({type(exc).__name__}: {exc})"
            return False
        if not started:
            self._listener.stop()
            self.problem = not_trusted("your terminal app")
            return False
        self.active = True
        return True

    def alive(self) -> bool:
        listener = self._listener
        if listener is None:
            return False
        if getattr(listener, "IS_TRUSTED", True) is False:
            return False
        return bool(getattr(listener, "running", True)) and bool(getattr(listener, "is_alive", lambda: True)())

    def stop(self) -> None:
        self.active = False
        if self._listener is not None:
            try:
                self._listener.stop()
            except Exception:  # noqa: BLE001
                pass


class CocoaStopKey:
    """AppKit event monitors, for the Mac app. Must be installed on the main thread."""

    def __init__(self, combo: str, fire: Callable[[], None]):
        self.combo = combo
        self._fire = fire
        self._monitors: list = []
        self.active = False
        self.problem: str | None = None

    def install(self) -> bool:
        try:
            mods, key = parse_combo(self.combo)
            import AppKit

            want = sum(MODIFIERS[m] for m in mods)

            def matches(event) -> bool:
                if int(event.modifierFlags()) & MODIFIER_MASK != want:
                    return False
                if key in KEYCODES:
                    return int(event.keyCode()) == KEYCODES[key]
                return (event.charactersIgnoringModifiers() or "").lower() == key

            def seen_elsewhere(event) -> None:
                if matches(event):
                    self._fire()

            def seen_here(event):
                if matches(event):
                    self._fire()
                    return None  # swallowed: the page must not also read it as a letter
                return event

            mask = AppKit.NSEventMaskKeyDown
            # The local one needs no permission, so the key works at least while this window is in front.
            self._monitors.append(AppKit.NSEvent.addLocalMonitorForEventsMatchingMask_handler_(mask, seen_here))
            if trusted() is False:
                self.problem = not_trusted()
                return False
            self._monitors.append(AppKit.NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(mask, seen_elsewhere))
        except Exception as exc:  # noqa: BLE001
            self.problem = f"could not listen for {self.combo} ({type(exc).__name__}: {exc})"
            return False
        self.active = True
        return True

    def remove(self) -> None:
        self.active = False
        try:
            import AppKit

            for monitor in self._monitors:
                if monitor is not None:
                    AppKit.NSEvent.removeMonitor_(monitor)
        except Exception:  # noqa: BLE001
            pass
        self._monitors.clear()
