# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""Pairing credentials and where they're kept.

Credentials live in the user's config directory, never in a project folder:

* Windows: ``%APPDATA%\\Open27\\credentials.json``
* macOS: ``~/Library/Application Support/Open27/credentials.json``
* Linux and others: ``$XDG_CONFIG_HOME/open27/credentials.json`` (default ``~/.config``)

Set ``OPEN27_CONFIG_DIR`` to override. On POSIX the file is created with
mode 0600. Secrets never appear in ``repr`` or log output.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any, Iterable


def friendly_name(name: str | None) -> str:
    """Devices report names like ``Codie-<64 hex id>-<ip>``; show ``CODIE`` for those."""
    if not name or re.search(r"[0-9a-f]{24,}", name, re.IGNORECASE):
        return "CODIE"
    return name


@dataclass
class DeviceCredentials:
    """Everything needed to sign requests to one paired device."""

    device_id: str
    host: str
    port: int
    user_id: str
    local_secret: str
    local_session_id: str = ""
    session_expires_at_ms: int | None = None
    auth_scope: str = "permanent"
    name: str = ""
    version: str = ""

    def __repr__(self) -> str:
        return (
            f"DeviceCredentials(device_id={self.device_id!r}, host={self.host!r}, port={self.port!r}, "
            f"user_id={self.user_id!r}, auth_scope={self.auth_scope!r}, local_secret='***')"
        )

    __str__ = __repr__

    def session_expired(self, now: float | None = None) -> bool:
        if self.auth_scope != "session" or not self.session_expires_at_ms:
            return False
        return (time.time() if now is None else now) * 1000 >= self.session_expires_at_ms

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DeviceCredentials":
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})


def default_config_dir() -> Path:
    override = os.environ.get("OPEN27_CONFIG_DIR")
    if override:
        return Path(override)
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming") / "Open27"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Open27"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "open27"


class CredentialStore:
    """A small JSON store of paired devices, keyed by ``device_id``."""

    def __init__(self, path: str | os.PathLike[str] | None = None) -> None:
        self.path = Path(path) if path else default_config_dir() / "credentials.json"

    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"version": 1, "devices": {}}
        data = json.loads(self.path.read_text(encoding="utf-8"))
        data.setdefault("devices", {})
        return data

    def _write(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".credentials-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, indent=2)
            if os.name == "posix":
                os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def save(self, credentials: DeviceCredentials) -> None:
        data = self._load()
        data["devices"][credentials.device_id] = credentials.to_dict()
        self._write(data)

    def get(self, device_id: str) -> DeviceCredentials | None:
        entry = self._load()["devices"].get(device_id)
        return DeviceCredentials.from_dict(entry) if entry else None

    def list(self) -> list[DeviceCredentials]:
        return [DeviceCredentials.from_dict(v) for v in self._load()["devices"].values()]

    def remove(self, device_id: str) -> bool:
        data = self._load()
        existed = data["devices"].pop(device_id, None) is not None
        if existed:
            self._write(data)
        return existed


def redact(text: str, secrets: Iterable[str | None]) -> str:
    """Replace every non-empty secret in ``text`` with ``***``."""
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    return text
