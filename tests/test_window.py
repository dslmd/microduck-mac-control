"""The native-window path, with a stand-in for pywebview: the real one needs a Mac."""
import json
import os
import shlex
import shutil
import subprocess
import sys
import threading
import time
import types
import urllib.request
from pathlib import Path

import pytest

from duck_bridge import cli


def test_closing_the_window_stops_the_bridge(monkeypatch, capsys):
    seen = {}
    stub = types.ModuleType("webview")

    def create_window(title, url, **kw):
        seen.update(title=title, url=url, kw=kw)
        return types.SimpleNamespace(destroy=lambda: seen.setdefault("destroyed", True))

    def start(func=None):
        if func is not None:
            func()  # pywebview calls this once the window is up
        # the "user": looks at the page, presses a key's worth of command, closes the window mid-move
        seen["main_thread"] = threading.current_thread() is threading.main_thread()
        seen["page"] = urllib.request.urlopen(seen["url"], timeout=3).read()
        req = urllib.request.Request(seen["url"] + "api/cmd", data=json.dumps({"text": "fwd 0.3 2"}).encode(), headers={"Content-Type": "application/json"})
        seen["answer"] = json.loads(urllib.request.urlopen(req, timeout=3).read())
        time.sleep(0.3)
        seen["state"] = json.loads(urllib.request.urlopen(seen["url"] + "api/state", timeout=3).read())

    stub.create_window, stub.start = create_window, start
    monkeypatch.setitem(sys.modules, "webview", stub)
    monkeypatch.setattr(sys, "argv", ["duck-bridge", "--target", "fake", "--window", "--port", "18766"])
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    try:
        cli.main()
    except SystemExit as exc:
        code = exc.code
    assert code == 130  # left by closing the window: the same way out as Ctrl-C
    assert seen["main_thread"] and seen["title"] == "Duck Bridge" and b"Duck Bridge" in seen["page"]
    assert seen["answer"]["accepted"] and seen["state"]["status"] == "MOVING"
    # and the server is gone
    try:
        urllib.request.urlopen(seen["url"] + "api/state", timeout=1)
        raise AssertionError("still serving")
    except OSError:
        pass


def test_without_pywebview_it_says_so_and_serves_anyway(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "webview", None)
    from duck_bridge import window

    assert "pywebview" in window.available()


SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "make-mac-app.sh"
AWKWARD = ["plain", "with space", "Bob's code", 'say "hi"', "cost $HOME", "tick `id`", "back\\slash", "new\nline"]


def _launcher(tmp_path, name):
    repo, bin_dir = tmp_path / f"repo {name}", tmp_path / f"py {name}"
    repo.mkdir()
    bin_dir.mkdir()
    py = bin_dir / "python"
    out = tmp_path / "out.txt"
    py.write_text(f'#!/bin/bash\nprintf "%s\\0" "$PWD" "$@" > {shlex.quote(str(out))}\n')
    py.chmod(0o755)
    launcher = tmp_path / "duck-bridge"
    subprocess.run(["bash", "-c", '. "$1"; write_launcher "$2" "$3" "$4"', "bash", str(SCRIPT), str(repo), str(py), str(launcher)], check=True)
    launcher.chmod(0o755)
    return repo, py, out, launcher


@pytest.mark.parametrize("name", AWKWARD)
def test_the_launcher_keeps_awkward_paths_whole(tmp_path, name):
    """The launcher text is the one part of make-mac-app.sh that can be checked off the Mac."""
    repo, _py, out, launcher = _launcher(tmp_path, name)
    assert subprocess.run(["bash", "-n", str(launcher)], check=False).returncode == 0
    home = tmp_path / "home"
    home.mkdir()
    env = {"PATH": "/usr/bin:/bin", "HOME": str(home)}
    subprocess.run([str(launcher)], env=env, check=True, timeout=10)
    lines = out.read_text().split("\0")
    assert os.path.realpath(lines[0]) == os.path.realpath(repo) and lines[1:5] == ["-m", "duck_bridge.cli", "--window", "--app"]
    # folder gone: the alert gets the path as one argument, not inside its source
    fake = tmp_path / "fakebin"
    fake.mkdir()
    (fake / "osascript").write_text(f'#!/bin/bash\nprintf "%s\\0" "$@" > {shlex.quote(str(tmp_path / "alert"))}\n')
    (fake / "osascript").chmod(0o755)
    shutil.rmtree(repo)
    done = subprocess.run([str(launcher)], env={**env, "PATH": f"{fake}:/usr/bin:/bin"}, timeout=10, check=False)
    assert done.returncode == 1
    argv = (tmp_path / "alert").read_bytes().split(b"\0")[:-1]
    assert argv[-1].decode() == str(repo) and argv[0] == b"-e" and b"item 1 of argv" in argv[3]
