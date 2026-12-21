"""The panel in a window of its own: a Mac app's window, not a browser tab.

pywebview puts the page in the system's own web view (WebKit on macOS). The window toolkit wants the
main thread, so the bridge itself — robot link, safety loop, HTTP server — runs on a second thread
and this file is all that stays on the first. However the app is left (the window's close button,
Cmd-Q, Quit in the Dock, logging out, a signal), the bridge is told first and given time to send the
robot its last stop.
"""
from __future__ import annotations

import asyncio
import logging
import signal
import sys
import threading
from importlib import resources
from typing import Awaitable, Callable

log = logging.getLogger("duck_bridge.window")

TITLE = "Duck Bridge"
SIZE = (1440, 928)       # 16:10 content under a standard title bar
MIN_SIZE = (1280, 828)   # the smallest size at which every label is still easy to read
BACKGROUND = "#141416"   # the page's own background, so the window never flashes white
LAST_STOP_S = 3.0        # how long quitting waits for the bridge to stop the robot and close


def available() -> str | None:
    """None when a window can be opened, else why not."""
    try:
        import webview  # noqa: F401
    except Exception as exc:  # noqa: BLE001
        return f"pywebview is not usable here ({type(exc).__name__}: {exc})"
    return None


def _name_the_app() -> None:
    """Menu bar and Dock say "Duck Bridge", not "Python". Before the app object exists."""
    try:
        from Foundation import NSBundle

        info = NSBundle.mainBundle().localizedInfoDictionary() or NSBundle.mainBundle().infoDictionary()
        if info is not None:
            info["CFBundleName"] = TITLE
            info["CFBundleDisplayName"] = TITLE
    except Exception as exc:  # noqa: BLE001 - cosmetic
        log.debug("could not set the app name: %r", exc)


def _dress_the_app() -> None:
    """The duck in the Dock. On the main thread, once the app object exists."""
    try:
        import AppKit

        with resources.as_file(resources.files(__package__).joinpath("panel", "icon-512.png")) as path:
            image = AppKit.NSImage.alloc().initWithContentsOfFile_(str(path))
        if image is not None:
            AppKit.NSApplication.sharedApplication().setApplicationIconImage_(image)
    except Exception as exc:  # noqa: BLE001 - cosmetic
        log.debug("could not set the Dock icon: %r", exc)


def run(serve: Callable[..., Awaitable[int]], hotkey_combo: str = "") -> int:
    """Run `serve(announce)` on a worker thread and show the URL it announces in a window.

    `serve` is the whole bridge. It calls `announce(url, on_stop, report)` once the panel is up:
    `on_stop()` is what the global STOP key runs (on the bridge's loop); `report(active, problem)`
    tells the bridge whether that key is live. Returns the bridge's exit code.
    """
    import webview

    mac = sys.platform == "darwin"
    ready = threading.Event()
    box: dict = {"code": 1}

    def worker() -> None:
        async def main() -> int:
            box["loop"], box["task"] = asyncio.get_running_loop(), asyncio.current_task()

            def announce(url: str, on_stop=None, report=None) -> None:
                box["url"], box["on_stop"], box["report"] = url, on_stop, report
                ready.set()

            return await serve(announce)

        try:
            box["code"] = asyncio.run(main())
        except BaseException as exc:  # noqa: BLE001 - reported by the caller, on the main thread
            box["error"] = exc
        finally:
            box["over"] = True
            ready.set()
            window = box.get("window")
            if window is not None:
                try:
                    window.destroy()  # the bridge ended first (quit typed, or it failed): take the window with it
                    _wake()
                except Exception:  # noqa: BLE001
                    pass

    def leave(*_: object) -> None:
        loop, task = box.get("loop"), box.get("task")
        if loop is not None and task is not None and not box.get("over"):
            try:
                loop.call_soon_threadsafe(task.cancel)
            except RuntimeError:  # the loop is already gone
                pass

    def leave_and_wait(*_: object) -> None:
        """For exits that do not come back to this function: the robot's stop goes out before the process does."""
        leave()
        thread.join(LAST_STOP_S)

    def _wake() -> None:
        # AppKit only notices it was told to stop when an event arrives; with the window gone none will.
        if not mac:
            return
        try:
            import AppKit
            from PyObjCTools import AppHelper

            def poke() -> None:
                app = AppKit.NSApplication.sharedApplication()
                app.stop_(None)
                event = AppKit.NSEvent.otherEventWithType_location_modifierFlags_timestamp_windowNumber_context_subtype_data1_data2_(
                    AppKit.NSEventTypeApplicationDefined, (0, 0), 0, 0, 0, None, 0, 0, 0)
                app.postEvent_atStart_(event, True)

            AppHelper.callAfter(poke)
        except Exception as exc:  # noqa: BLE001
            log.debug("could not wake the app loop: %r", exc)

    def on_shown() -> None:
        """pywebview calls this on a thread of its own once the window is up."""
        if not mac:
            return
        try:
            from PyObjCTools import AppHelper

            AppHelper.callAfter(on_main_thread)
        except Exception as exc:  # noqa: BLE001
            log.warning("mac integration skipped: %r", exc)
            _report(False, f"{type(exc).__name__}: {exc}")

    def _report(active: bool, problem: str | None) -> None:
        report, loop = box.get("report"), box.get("loop")
        if report is not None and loop is not None and not box.get("over"):
            loop.call_soon_threadsafe(report, active, problem)

    def on_main_thread() -> None:
        _dress_the_app()
        try:
            # Cmd-Q, Quit in the Dock and logging out end the process from inside AppKit, without
            # returning to run(). This is the one notice they all give.
            from Foundation import NSNotificationCenter

            box["observer"] = NSNotificationCenter.defaultCenter().addObserverForName_object_queue_usingBlock_(
                "NSApplicationWillTerminateNotification", None, None, lambda _note: leave_and_wait())
        except Exception as exc:  # noqa: BLE001
            log.warning("no quit notice: %r", exc)
        try:
            # Python's own signal handlers wait for the interpreter to run a line, and the app loop
            # can sit in AppKit for a long time. These arrive through the loop itself.
            from PyObjCTools import MachSignals

            def quit_now(_signum: int) -> None:
                leave()
                window = box.get("window")
                if window is not None:
                    window.destroy()
                _wake()

            for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
                MachSignals.signal(sig, quit_now)
        except Exception as exc:  # noqa: BLE001
            log.warning("signals fall back to Python's handlers: %r", exc)
        if hotkey_combo and box.get("on_stop") is not None:
            from .hotkey import CocoaStopKey

            def fire() -> None:
                loop = box.get("loop")
                if loop is not None and not box.get("over"):
                    loop.call_soon_threadsafe(box["on_stop"])

            key = box["hotkey"] = CocoaStopKey(hotkey_combo, fire)
            _report(key.install(), key.problem)
        else:
            _report(False, "no hotkey configured")

    thread = threading.Thread(target=worker, name="duck-bridge", daemon=False)
    thread.start()
    try:
        ready.wait()
        if "url" in box and not box.get("over"):
            for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                try:
                    signal.signal(sig, leave)
                except (ValueError, OSError, AttributeError):
                    pass
            if mac:
                _name_the_app()
            box["window"] = webview.create_window(
                TITLE, box["url"], width=SIZE[0], height=SIZE[1], min_size=MIN_SIZE, background_color=BACKGROUND, text_select=False
            )
            webview.start(on_shown)  # returns when the window is closed
    finally:
        # Whatever happened above — the window closed, it never opened, Ctrl-C during start — the
        # bridge is told to leave and waited for. It is not a daemon thread: its last act is the stop.
        box["window"] = None
        key = box.get("hotkey")
        if key is not None:
            key.remove()
        leave()
        thread.join()
    if "error" in box:
        raise box["error"]
    return box["code"]
