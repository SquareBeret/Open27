# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""Service settings: the host token and the chosen mode.

Stored next to the credentials (see :mod:`open27.credentials`) in ``service.json``.
The token is generated on first use; hosts and the setup page send it with
every service request.
"""

from __future__ import annotations

import json
import os
import secrets
from pathlib import Path
from typing import Any

from .credentials import default_config_dir

MODES = ("body", "provider")


class Settings:
    def __init__(self, path: str | os.PathLike[str] | None = None) -> None:
        self.path = Path(path) if path else default_config_dir() / "service.json"

    def _load(self) -> dict[str, Any]:
        if self.path.exists():
            return json.loads(self.path.read_text(encoding="utf-8"))
        return {}

    def _save(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        if os.name == "posix":
            os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    @property
    def token(self) -> str:
        data = self._load()
        if not data.get("token"):
            data["token"] = "o27_" + secrets.token_urlsafe(32)
            self._save(data)
        return data["token"]

    def rotate_token(self) -> str:
        data = self._load()
        data["token"] = "o27_" + secrets.token_urlsafe(32)
        self._save(data)
        return data["token"]

    def confirm(self, device_id: str, capability: str, works: bool, firmware: str = "") -> None:
        """Record the user's answer to "did it work?" for one capability on one device."""
        import time

        data = self._load()
        data.setdefault("confirmations", {}).setdefault(device_id, {})[capability] = {
            "works": bool(works), "firmware": firmware, "at": int(time.time())}
        self._save(data)

    def confirmations(self, device_id: str) -> dict[str, dict[str, Any]]:
        return self._load().get("confirmations", {}).get(device_id, {})

    def record_run(self, device_id: str, check: str, state: str) -> None:
        """Remember when a test last ran on a device and how it ended (shown as "Last tested")."""
        import time

        data = self._load()
        data.setdefault("runs", {}).setdefault(device_id, {})[check] = {"at": int(time.time()), "state": state}
        self._save(data)

    def runs(self, device_id: str) -> dict[str, dict[str, Any]]:
        return self._load().get("runs", {}).get(device_id, {})

    def forget_device(self, device_id: str) -> None:
        data = self._load()
        removed = data.get("confirmations", {}).pop(device_id, None) is not None
        removed = data.get("runs", {}).pop(device_id, None) is not None or removed
        if device_id in data.get("setup_finished", []):
            data["setup_finished"].remove(device_id)
            removed = True
        if removed:
            self._save(data)

    def setup_finished(self, device_id: str) -> bool:
        """Whether the setup page's wizard was finished for this device (then the page opens on the dashboard)."""
        return device_id in self._load().get("setup_finished", [])

    def set_setup_finished(self, device_id: str, finished: bool) -> None:
        data = self._load()
        done = [d for d in data.get("setup_finished", []) if d != device_id]
        if finished:
            done.append(device_id)
        data["setup_finished"] = done
        self._save(data)

    @property
    def mode(self) -> str:
        return self._load().get("mode", "body")

    @mode.setter
    def mode(self, value: str) -> None:
        if value not in MODES:
            raise ValueError(f"mode must be one of {MODES}")
        data = self._load()
        data["mode"] = value
        self._save(data)

    @property
    def log_interval_s(self) -> int:
        """How often (whole seconds, at least 1) the service looks for new activity log information."""
        return max(1, int(self._load().get("log_interval_s", 30)))

    @log_interval_s.setter
    def log_interval_s(self, value: int) -> None:
        data = self._load()
        data["log_interval_s"] = max(1, int(value))
        self._save(data)

    @property
    def auto_fallback(self) -> bool:
        """Move a job back to CODE27's cloud by itself when its service stops answering. Off by default:
        a silent move would send conversations upstream that the user chose to keep elsewhere."""
        return bool(self._load().get("auto_fallback", False))

    @auto_fallback.setter
    def auto_fallback(self, value: bool) -> None:
        data = self._load()
        data["auto_fallback"] = bool(value)
        self._save(data)

    @property
    def repair_responses(self) -> bool:
        """The maintenance response adapter (CR16): puts CODIE's memory updates back in the form CODIE asked for
        when a model gets the shape wrong. On by default (CR26), so nobody has to find it before memory works;
        an explicit off is kept across restarts."""
        return self._load().get("repair_responses", True) is not False

    @repair_responses.setter
    def repair_responses(self, value: bool) -> None:
        data = self._load()
        data["repair_responses"] = bool(value)
        self._save(data)

    @property
    def speakable_set(self) -> bool:
        """Whether Speakable replies has been stored here yet (before CR26 it lived on each service)."""
        return "speakable_replies" in self._load()

    @property
    def speakable_replies(self) -> bool:
        """Open27's relay takes emoji and markdown out of conversation replies on the way back to CODIE, for every
        service reached through the relay. One switch for all of Open27, on by default."""
        return self._load().get("speakable_replies", True) is not False

    @speakable_replies.setter
    def speakable_replies(self, value: bool) -> None:
        data = self._load()
        data["speakable_replies"] = bool(value)
        self._save(data)

    @property
    def relay_capture(self) -> bool:
        """Traffic capture (CR24): record every byte of each relayed connection, for diagnosis. Off by default:
        the bytes include CODIE's character prompt, chat history and replies."""
        return self._load().get("relay_capture", False) is True

    @relay_capture.setter
    def relay_capture(self, value: bool) -> None:
        data = self._load()
        data["relay_capture"] = bool(value)
        self._save(data)
