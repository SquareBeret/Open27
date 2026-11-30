# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""Double-click launcher (``open27-app``): start the service if needed and open the setup page.

Runs without a console window. If Open27 is already running on the same
code it just opens the page; if the running service is older than the code
on disk (Open27 was updated), it restarts it first. Output goes to
``open27.log`` in the config directory.

Also holds the small process helpers shared by the service, the CLI and this
launcher: the build fingerprint, talking to a running service, restarting
and stopping it, and starting a detached copy.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

from .credentials import default_config_dir

PORT = 2727
PACKAGE_DIR = Path(__file__).resolve().parent
_BUILD_SUFFIXES = {".py", ".js", ".css", ".html", ".json"}


# ----- build fingerprint -----
def build_fingerprint(root: Path = PACKAGE_DIR) -> str:
    """A short id of the code on disk: file names, sizes and modification times (cheap; no hashing of contents)."""
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if path.suffix not in _BUILD_SUFFIXES or "__pycache__" in path.parts or not path.is_file():
            continue
        try:
            st = path.stat()
        except OSError:
            continue
        digest.update(f"{path.relative_to(root).as_posix()}:{st.st_size}:{st.st_mtime_ns}\n".encode())
    return digest.hexdigest()[:12]


# ----- talking to a running service -----
def health(port: int = PORT, timeout: float = 1.5) -> dict | None:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/health", timeout=timeout) as response:
            return json.loads(response.read())
    except Exception:
        return None


def _token() -> str:
    from .settings import Settings

    return Settings().token


def service_request(port: int, method: str, path: str, timeout: float = 5.0) -> tuple[int, dict]:
    """Call the running service on this computer with the local token. Returns (status, body); status 0 if unreachable."""
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method, data=b"" if method != "GET" else None,
                                     headers={"Authorization": f"Bearer {_token()}"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read() or b"{}")
        except Exception:
            return exc.code, {}
    except Exception:
        return 0, {}


def _port_busy(port: int) -> bool:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex(("127.0.0.1", port)) == 0


def _wait(condition, timeout: float, step: float = 0.25) -> bool:  # type: ignore[no-untyped-def]
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(step)
    return condition()


def stop_service(port: int = PORT, timeout: float = 10.0) -> bool:
    """Ask the running service to stop and wait until its port is free. True if nothing is running afterwards."""
    if health(port) is None:
        return not _port_busy(port)
    status, _ = service_request(port, "POST", "/v1/shutdown")
    if status not in (200, 0):
        return False
    return _wait(lambda: not _port_busy(port), timeout)


def restart_service(port: int = PORT, timeout: float = 20.0, lan: bool = False) -> bool:
    """Restart the running service (same options) and wait for the new one. Starts it if nothing is running.

    Services from before restart existed (no ``/v1/restart``) are stopped and started again here instead.
    """
    before = health(port)
    if before is None:
        if _port_busy(port):
            return False
        spawn_service(port, lan=lan)
        return _wait(lambda: (health(port) or {}).get("ok", False), timeout)
    status, _ = service_request(port, "POST", "/v1/restart")
    if status == 200:
        old_pid = before.get("pid")
        return _wait(lambda: _is_new(health(port), old_pid), timeout)
    if status in (404, 405):  # older service without restart: stop it, then start a fresh one
        if not stop_service(port):
            return False
        spawn_service(port, lan=lan)
        return _wait(lambda: (health(port) or {}).get("ok", False), timeout)
    return False


def _is_new(info: dict | None, old_pid: object) -> bool:
    return bool(info and info.get("ok") and (old_pid is None or info.get("pid") != old_pid))


# ----- starting a detached copy -----
def _windowless_python() -> str:
    exe = Path(sys.executable)
    if sys.platform == "win32" and exe.name.lower() == "python.exe":
        candidate = exe.with_name("pythonw.exe")
        if candidate.exists():
            return str(candidate)
    return str(exe)


def service_command(port: int, lan: bool = False) -> list[str]:
    command = [_windowless_python(), "-m", "open27.launcher", "--port", str(port), "--no-browser"]
    return command + (["--lan"] if lan else [])


def spawn_service(port: int, lan: bool = False) -> None:
    """Start the service as a separate process with no console window, outliving the caller."""
    env = dict(os.environ)
    package_parent = str(PACKAGE_DIR.parent)  # works for an installed package and a source checkout alike
    env["PYTHONPATH"] = package_parent + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    kwargs: dict = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
                    "env": env, "close_fds": True}
    if sys.platform == "win32":
        kwargs["creationflags"] = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
                                   | subprocess.CREATE_NO_WINDOW)  # type: ignore[attr-defined]
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen(service_command(port, lan), **kwargs)  # noqa: S603


# ----- launcher -----
def _notify(message: str) -> None:
    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(None, message, "Open27", 0x40)
            return
        except Exception:
            pass
    print(message, file=sys.stderr)


def _redirect_output() -> None:
    """Windowless launches have no console; send output to a log file instead."""
    if sys.stdout is None or sys.stderr is None:
        log_dir = default_config_dir()
        log_dir.mkdir(parents=True, exist_ok=True)
        log = open(log_dir / "open27.log", "a", encoding="utf-8", buffering=1)  # noqa: SIM115
        sys.stdout = sys.stdout or log
        sys.stderr = sys.stderr or log


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="open27-app", description="Start Open27 and open the setup page.")
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--lan", action="store_true", help="allow other computers (token required)")
    parser.add_argument("--no-browser", action="store_true", help="don't open the setup page")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    _redirect_output()
    port = args.port
    url = f"http://127.0.0.1:{port}/"
    open_page = (lambda: None) if args.no_browser else (lambda: webbrowser.open(url))
    running = health(port)
    if running and running.get("ok"):
        if running.get("build") != build_fingerprint():  # older code (or a service from before builds were reported)
            if not restart_service(port):
                _notify("Open27 was updated, but the running copy couldn't be restarted. "
                        "Use Restart in the setup page, or run: open27 restart")
        open_page()
        return 0
    if _port_busy(port):
        _notify(f"Port {port} is already used by another program, so Open27 can't start.")
        return 1
    try:
        from .host.server import serve
    except ImportError:
        _notify("Open27's service isn't installed. Run: pip install open27[serve]")
        return 1
    serve(port=port, lan=args.lan, on_ready=None if args.no_browser else open_page)
    return 0


if __name__ == "__main__":
    sys.exit(main())
