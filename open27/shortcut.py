# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""``open27 shortcut``: a desktop shortcut that starts Open27 and opens the setup page.

* Windows: ``Open27.lnk`` on the desktop, pointing at the windowless ``open27-app``;
* macOS: ``Open27.command`` on the desktop;
* Linux: ``open27.desktop`` in the applications menu (and on the desktop if there is one).

The hexagon icon is drawn here (no image library needed) and saved in the
config directory.
"""

from __future__ import annotations

import os
import shutil
import struct
import subprocess
import sys
import zlib
from pathlib import Path

from .credentials import default_config_dir

ACCENT = (57, 229, 140)
DARK = (14, 18, 17)


def _hexagon(cx: float, cy: float, r: float) -> list[tuple[float, float]]:
    return [(cx, cy - r), (cx + r * 0.866, cy - r / 2), (cx + r * 0.866, cy + r / 2),
            (cx, cy + r), (cx - r * 0.866, cy + r / 2), (cx - r * 0.866, cy - r / 2)]


def _inside(x: float, y: float, poly: list[tuple[float, float]]) -> bool:
    inside = False
    j = len(poly) - 1
    for i, (xi, yi) in enumerate(poly):
        xj, yj = poly[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def icon_png(size: int = 256) -> bytes:
    """Green hexagon, dark inset hexagon, small green core hexagon: the Open27 mark."""
    c = size / 2
    outer, ring, core = _hexagon(c, c, size * 0.48), _hexagon(c, c, size * 0.34), _hexagon(c, c, size * 0.17)
    rows = []
    for y in range(size):
        row = bytearray([0])
        for x in range(size):
            hits = {"outer": 0, "ring": 0, "core": 0}
            for sx in (0.25, 0.75):  # 2x2 supersampling for smooth edges
                for sy in (0.25, 0.75):
                    px, py = x + sx, y + sy
                    if _inside(px, py, outer):
                        hits["outer"] += 1
                        if _inside(px, py, ring):
                            hits["ring"] += 1
                            if _inside(px, py, core):
                                hits["core"] += 1
            accent = hits["outer"] - hits["ring"] + hits["core"]
            dark = hits["ring"] - hits["core"]
            alpha = hits["outer"]
            if alpha:
                rgb = tuple(round((ACCENT[k] * accent + DARK[k] * dark) / alpha) for k in range(3))
            else:
                rgb = (0, 0, 0)
            row += bytes(rgb) + bytes([round(alpha * 255 / 4)])
        rows.append(bytes(row))

    def chunk(kind: bytes, payload: bytes) -> bytes:
        return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload))

    header = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(b"".join(rows), 9)) + chunk(b"IEND", b"")


def icon_ico(png: bytes) -> bytes:
    """An .ico containing one 256x256 PNG image (supported since Windows Vista)."""
    return struct.pack("<HHH", 0, 1, 1) + struct.pack("<BBBBHHII", 0, 0, 0, 0, 1, 32, len(png), 22) + png


def _launcher_command() -> list[str]:
    scripts = Path(sys.executable).parent
    for name in ("open27-app.exe", "open27-app"):
        candidate = scripts / name
        if candidate.exists():
            return [str(candidate)]
    pythonw = scripts / "pythonw.exe"
    return [str(pythonw if pythonw.exists() else sys.executable), "-m", "open27.launcher"]


def create_shortcut() -> Path:
    """Create the desktop shortcut for this platform and return its path."""
    config = default_config_dir()
    config.mkdir(parents=True, exist_ok=True)
    png = icon_png()
    command = _launcher_command()

    if sys.platform == "win32":
        icon = config / "open27.ico"
        icon.write_bytes(icon_ico(png))
        q = lambda s: str(s).replace("'", "''")  # noqa: E731  (PowerShell single-quote escaping)
        args = " ".join(f'"{a}"' for a in command[1:])
        ps = (
            "$d=[Environment]::GetFolderPath('Desktop');"
            "$p=Join-Path $d 'Open27.lnk';"
            "$s=(New-Object -ComObject WScript.Shell).CreateShortcut($p);"
            f"$s.TargetPath='{q(command[0])}';$s.Arguments='{q(args)}';"
            f"$s.IconLocation='{q(icon)},0';$s.Description='Open27: bring your own brain to CODIE';"
            "$s.Save();Write-Output $p"
        )
        out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                             capture_output=True, text=True, check=True)
        return Path(out.stdout.strip())

    icon = config / "open27.png"
    icon.write_bytes(png)
    if sys.platform == "darwin":
        path = Path.home() / "Desktop" / "Open27.command"
        path.write_text("#!/bin/sh\nexec " + " ".join(f"'{a}'" for a in command) + "\n", encoding="utf-8")
        path.chmod(0o755)
        return path

    entry = ("[Desktop Entry]\nType=Application\nName=Open27\nComment=Bring your own brain to CODIE\n"
             f"Exec={' '.join(command)}\nIcon={icon}\nTerminal=false\nCategories=Utility;\n")
    apps = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "applications"
    apps.mkdir(parents=True, exist_ok=True)
    path = apps / "open27.desktop"
    path.write_text(entry, encoding="utf-8")
    path.chmod(0o755)
    desktop = Path.home() / "Desktop"
    if desktop.is_dir():
        shutil.copy(path, desktop / "open27.desktop")
    return path


# ----- start with this computer -----
AUTOSTART_NAME = "Open27"


def _autostart_command() -> list[str]:
    """The windowless launcher without opening the page (it just starts the background service)."""
    return _launcher_command() + ["--no-browser"]


def autostart_path() -> Path:
    if sys.platform == "win32":
        appdata = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
        return appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / f"{AUTOSTART_NAME}.lnk"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "LaunchAgents" / "com.squareberet.open27.plist"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "autostart" / "open27.desktop"


def autostart_enabled() -> bool:
    return autostart_path().exists()


def set_autostart(enabled: bool) -> Path:
    """Start Open27's background service when the user logs in (or stop doing so). Returns the entry's path."""
    path = autostart_path()
    if not enabled:
        if path.exists():
            path.unlink()
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    command = _autostart_command()
    if sys.platform == "win32":
        q = lambda s: str(s).replace("'", "''")  # noqa: E731
        args = " ".join(f'"{a}"' for a in command[1:])
        ps = (f"$s=(New-Object -ComObject WScript.Shell).CreateShortcut('{q(path)}');"
              f"$s.TargetPath='{q(command[0])}';$s.Arguments='{q(args)}';$s.WindowStyle=7;"
              "$s.Description='Open27 background service';$s.Save()")
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], capture_output=True, text=True, check=True)
    elif sys.platform == "darwin":
        items = "".join(f"<string>{a}</string>" for a in command)
        path.write_text('<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
                        '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n<plist version="1.0"><dict>'
                        "<key>Label</key><string>com.squareberet.open27</string>"
                        f"<key>ProgramArguments</key><array>{items}</array><key>RunAtLoad</key><true/></dict></plist>\n",
                        encoding="utf-8")
    else:
        path.write_text("[Desktop Entry]\nType=Application\nName=Open27\nComment=Open27 background service\n"
                        f"Exec={' '.join(command)}\nTerminal=false\nX-GNOME-Autostart-enabled=true\n", encoding="utf-8")
    return path
