# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""Double-click launcher (``open27-app``): start the service if needed and open the setup page.

Runs without a console window. If Open27 is already running it just opens
the page. Output goes to ``open27.log`` in the config directory. Stop the
service from the dashboard's "Stop Open27" button.
"""

from __future__ import annotations

import json
import sys
import urllib.request
import webbrowser

from .credentials import default_config_dir

PORT = 2727


def _health(port: int) -> dict | None:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/health", timeout=1.5) as response:
            return json.loads(response.read())
    except Exception:
        return None


def _port_busy(port: int) -> bool:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex(("127.0.0.1", port)) == 0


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


def main(port: int = PORT) -> int:
    _redirect_output()
    url = f"http://127.0.0.1:{port}/"
    health = _health(port)
    if health and health.get("ok"):
        webbrowser.open(url)
        return 0
    if _port_busy(port):
        _notify(f"Port {port} is already used by another program, so Open27 can't start.")
        return 1
    try:
        from .host.server import serve
    except ImportError:
        _notify("Open27's service isn't installed. Run: pip install open27[serve]")
        return 1
    serve(port=port, on_ready=lambda: webbrowser.open(url))
    return 0


if __name__ == "__main__":
    sys.exit(main())
