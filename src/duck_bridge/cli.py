"""Duck Bridge: lets a screen-driving model (through the panel) and tool-calling models (through
MCP or the built-in Muse runner) drive a Microduck, always through the safety layer.

With no arguments it opens the Duck Bridge window (on macOS) and connects to the target named in
duck-bridge.toml. In a terminal you can also type commands: fwd, left, look 20 0, stop, help.
"""
from __future__ import annotations

import argparse
import asyncio
import errno
import json
import logging
import os
import signal
import sys
import threading

from .app import Bridge, build_backend  # noqa: F401 - build_backend is part of this module's face
from .commands import ALIASES, CommandError, run_command
from .config import Config, ConfigError
from .controller import ActionResult, Controller
from .hotkey import StopHotkey, clash, not_trusted


def describe(result: ActionResult | dict | str) -> str:
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        return json.dumps(result, indent=1, ensure_ascii=False)
    state = result.state or {}
    line = f"{'ok ' if result.ok else 'NO '} {result.action}: {result.message}"
    if result.clamped:
        line += f"  [capped: {'; '.join(result.clamped)}]"
    battery = state.get("battery_pct")
    rtt = state.get("link_rtt_ms")
    return f"{line}\n    {state.get('status')} · policy {state.get('policy')} · battery {'?' if battery is None else f'{battery:.0f}%'} · link {'?' if rtt is None else f'{rtt:.1f} ms'}"


STOP_WORDS = {"stop"} | {alias for alias, target in ALIASES.items() if target == "stop"}


def is_stop(line: str) -> bool:
    words = line.strip().split()
    return bool(words) and words[0].lower() in STOP_WORDS


async def repl(source, lines: list[str] | None) -> int:
    """`source` is a Controller, or the Bridge (whose controller changes when it reconnects)."""
    failures = 0

    def controller() -> Controller:
        return source if isinstance(source, Controller) else source.controller

    async def one(line: str) -> None:
        nonlocal failures
        try:
            if is_stop(line) and not isinstance(source, Controller):
                # A person's STOP, like the panel's: it also holds MCP off and ends Muse and voice.
                result = await source.operator_stop("stop (terminal)")
            else:
                result = await run_command(controller(), line)
        except CommandError as exc:
            failures += 1
            print(f"?   {exc}")
            return
        if isinstance(result, ActionResult) and not result.ok:
            failures += 1
        print(describe(result))

    if lines is not None:
        for line in lines:
            await one(line)
        return failures
    print("duck-bridge — type help, or stop at any time. Ctrl-D to leave.")
    lines_in = stdin_lines()
    running: set[asyncio.Task] = set()
    try:
        while True:
            line = await lines_in.get()
            if not line or line.strip() in ("quit", "exit"):
                return 0
            if not line.strip():
                continue
            # A command that waits must not keep `stop` from being read.
            if is_stop(line):
                # Whatever was typed before the stop and has not finished is called off first, so
                # that nothing queued ahead of it can start after it.
                await drop(running)
                await one(line)
            else:
                task = asyncio.create_task(one(line))
                running.add(task)
                task.add_done_callback(running.discard)
    finally:
        await drop(running)  # leaving: nothing typed earlier may run behind the last stop


async def drop(tasks: set[asyncio.Task]) -> None:
    pending = list(tasks)
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)


def stdin_lines() -> asyncio.Queue:
    """Lines typed at the terminal, read on a daemon thread so that leaving never waits for Enter."""
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue()

    def pump() -> None:
        try:
            for line in sys.stdin:
                loop.call_soon_threadsafe(queue.put_nowait, line)
            loop.call_soon_threadsafe(queue.put_nowait, "")
        except RuntimeError:  # the loop is gone: the bridge is leaving
            pass

    threading.Thread(target=pump, name="stdin", daemon=True).start()
    return queue


def in_foreground() -> bool:
    """False for a job put in the background with `&`: reading the terminal there would freeze it."""
    try:
        return sys.stdin.isatty() and os.tcgetpgrp(sys.stdin.fileno()) == os.getpgrp()
    except (OSError, ValueError, AttributeError):
        return False


async def watch_hotkey(hotkey, panel) -> None:
    """A listener that macOS stops trusting dies without a word. Keep the panel's mark honest."""
    while True:
        await asyncio.sleep(5.0)
        if panel.hotkey_on and not hotkey.alive():
            panel.hotkey_on, panel.hotkey_problem = False, "the key listener stopped; " + not_trusted("your terminal app")
            print(f"global STOP key: off ({panel.hotkey_problem})", flush=True)


async def run_muse(bridge: Bridge, instruction: str) -> int:
    answer = await bridge.brain("muse", "start", instruction)
    print(("muse: " if answer["ok"] else "muse: NOT started: ") + answer["message"], flush=True)
    if not answer["ok"]:
        return 1
    shown = 0
    while True:
        status = bridge.muse.status()
        for entry in status.get("log", []):
            if entry.get("n", 0) > shown:
                shown = entry["n"]
                print(f"  [{entry.get('kind')}] {entry.get('text')}", flush=True)
        if not status.get("running"):
            return 1 if status.get("problem") else 0
        await asyncio.sleep(0.3)


async def amain(args: argparse.Namespace, announce=None) -> int:
    cfg = Config.load(args.config)
    overrides: dict = {}
    if args.port:
        overrides[("panel", "port")] = args.port
    if args.mcp:
        overrides[("mcp", "enabled")] = True
    bridge = Bridge(cfg, args.config, args.target, overrides)
    cfg.validate()
    # kill, a closed terminal and Ctrl-C all leave the same way: through the stop in `finally`.
    loop, me = asyncio.get_running_loop(), asyncio.current_task()
    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, me.cancel)
        except (NotImplementedError, AttributeError, ValueError, RuntimeError):  # not here, or not the main thread
            pass
    hotkey = watcher = None
    with_panel = not (args.no_panel or args.command or args.muse)
    try:
        # In the app or the window a robot that cannot be reached must not end the start: the panel
        # comes up on the fake target and says why, so Settings can fix it. A terminal says it and leaves.
        await bridge.start(panel=with_panel, fallback=with_panel and (args.app or announce is not None))
        if bridge.notice:
            print(f"note: {bridge.notice_detail or bridge.notice}", flush=True)
        if bridge.mcp is not None:
            print(f"MCP: {bridge.mcp.url}  (token: {'from DUCK_BRIDGE_MCP_TOKEN' if bridge.mcp.token_source == 'env' else 'temporary, see Settings'}{', public mode' if cfg.mcp.public else ''})", flush=True)
        elif cfg.mcp.enabled:
            print(f"MCP: not started ({bridge.mcp_problem})", flush=True)
        if args.command:
            await asyncio.sleep(args.settle)  # the first state has to arrive before anything may move
            return 1 if await repl(bridge, args.command) else 0
        if args.muse:
            # No panel here, so the global key is the STOP to reach for; Ctrl-C works whatever happens.
            hotkey = StopHotkey(cfg.panel.stop_hotkey, lambda: bridge.operator_stop("STOP (hotkey)"))
            print(f"global STOP key: {cfg.panel.stop_hotkey}" if hotkey.start() else f"global STOP key: off ({hotkey.problem})", flush=True)
            print("Ctrl-C stops the duck and leaves.", flush=True)
            await asyncio.sleep(args.settle)
            return await run_muse(bridge, args.muse)
        panel = bridge.panel
        if panel is not None:
            print(f"panel: {panel.url}", flush=True)

            def report(active: bool, problem: str | None) -> None:
                panel.hotkey_on, panel.hotkey_problem = active, problem
                print(f"global STOP key: {cfg.panel.stop_hotkey}" if active else f"global STOP key: off ({problem})", flush=True)

            def on_stop() -> None:
                asyncio.ensure_future(panel.stop("STOP (hotkey)"))

            taken = clash(cfg.panel.stop_hotkey)
            if taken:
                print(f"note: macOS itself uses {cfg.panel.stop_hotkey} ({taken}); choose another in [panel] stop_hotkey", flush=True)
            if announce is not None and sys.platform == "darwin":
                announce(panel.url, on_stop, report)  # the window installs the key, on the app's main thread
            else:
                hotkey = StopHotkey(cfg.panel.stop_hotkey, lambda: panel.stop("STOP (hotkey)"))
                report(hotkey.start(), hotkey.problem)
                if hotkey.active:
                    watcher = asyncio.create_task(watch_hotkey(hotkey, panel))
                if announce is not None:
                    announce(panel.url, on_stop, None)
        if in_foreground() or args.no_panel:
            return 1 if await repl(bridge, None) else 0
        await asyncio.Event().wait()  # no terminal: serve the panel until told to leave
        return 0
    except asyncio.CancelledError:
        return 130
    finally:
        if watcher is not None:
            watcher.cancel()
        if hotkey is not None:
            hotkey.stop()
        # The robot's stop is the first thing close() does. A second Ctrl-C must not cut it short.
        closing = asyncio.ensure_future(bridge.close())
        while not closing.done():
            try:
                await asyncio.shield(closing)
            except asyncio.CancelledError:
                continue


def main() -> None:
    parser = argparse.ArgumentParser(prog="duck-bridge", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--target", help="sim, fake, or the robot's IP address (default: [app] target in the config)")
    parser.add_argument("--config", help="path to a TOML file (default: ./duck-bridge.toml if present)")
    parser.add_argument("-c", "--command", action="append", help="run this command and leave; repeatable")
    parser.add_argument("--no-panel", action="store_true", help="terminal only, no web page")
    parser.add_argument("--window", action=argparse.BooleanOptionalAction, default=None,
                        help="show the panel in a window of its own (default on macOS; elsewhere open the printed address in a browser)")
    parser.add_argument("--port", type=int, help="port for the panel (default: [panel] port, 8765)")
    parser.add_argument("--mcp", action="store_true", help="start the MCP server for this run (same as [mcp] enabled = true)")
    parser.add_argument("--muse", metavar="INSTRUCTION", help="give Muse one instruction, let it drive until it is done, and leave (needs MODEL_API_KEY)")
    parser.add_argument("--app", action="store_true", help=argparse.SUPPRESS)  # started by Duck Bridge.app: no terminal to print to
    parser.add_argument("--settle", type=float, default=0.6, help=argparse.SUPPRESS)
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    window = args.window if args.window is not None else sys.platform == "darwin"
    if args.command or args.no_panel or args.muse:
        window = False
    try:
        if window:
            from . import window as native

            problem = native.available()
            if problem is None:
                raise SystemExit(native.run(lambda announce: amain(args, announce), Config.load(args.config).panel.stop_hotkey))
            print(f"window: off ({problem}); open the panel address in a browser instead", flush=True)
            if args.app:
                raise StartError(f"The window could not be opened: {problem}")
        raise SystemExit(asyncio.run(amain(args)))
    except ConfigError as exc:
        fail(args, f"There is a mistake in the config file: {exc}")
    except StartError as exc:
        fail(args, str(exc))
    except OSError as exc:
        if exc.errno in (errno.EADDRINUSE, 48, 98):
            fail(args, "Duck Bridge is already running (its port is in use). Look for its window, or quit the other copy first.")
        fail(args, f"{type(exc).__name__}: {exc}")
    except (KeyboardInterrupt, asyncio.CancelledError):
        raise SystemExit(130) from None


class StartError(RuntimeError):
    pass


def fail(args: argparse.Namespace, message: str) -> None:
    """Say why it did not start. From the app there is no terminal, so it is said in an alert."""
    print(f"duck-bridge: {message}", file=sys.stderr, flush=True)
    if args.app and sys.platform == "darwin":
        import subprocess

        script = 'display alert "Duck Bridge could not start" message (item 1 of argv) as critical'
        try:
            subprocess.run(["osascript", "-e", "on run argv", "-e", script, "-e", "end run", message[:600]], timeout=120, check=False)
        except Exception:  # noqa: BLE001
            pass
    raise SystemExit(1)


if __name__ == "__main__":
    main()
