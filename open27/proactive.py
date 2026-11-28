# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""Suspend and restore the device's own proactive conversation.

In body mode the host decides when the device speaks, so the device's own
triggers (greetings, idle recovery, smile, proximity, gesture...) should be
off. ``PUT /proactive/config`` replaces the whole configuration, so Open27:

1. reads the complete configuration;
2. writes a backup file *before* changing anything (so a crash can't lose it);
3. writes the same configuration with ``enabled: false``;
4. on restore, writes the backup back exactly and deletes the file.

Suspending twice keeps the original backup, so a second suspend can't
overwrite the real settings with already-suspended ones.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from .credentials import default_config_dir
from .transport.client import DeviceClient

_PATH = "/data/user/proactive/config"


class ProactiveControl:
    def __init__(self, client: DeviceClient, *, backup_dir: str | os.PathLike[str] | None = None) -> None:
        self.client = client
        device = client.credentials.device_id if client.credentials else f"{client.host}-{client.port}"
        self.backup_path = Path(backup_dir or default_config_dir()) / f"proactive-backup-{device}.json"

    async def read(self) -> dict[str, Any]:
        """The device's complete proactive configuration."""
        data = (await self.client.get(_PATH)).data or {}
        return data.get("config", data)

    def suspended(self) -> bool:
        """True while a backup is waiting to be restored."""
        return self.backup_path.exists()

    def _save_backup(self, config: dict[str, Any]) -> None:
        self.backup_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.backup_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(config, indent=2), encoding="utf-8")
        os.replace(tmp, self.backup_path)

    async def suspend(self, *, correlation_id: str | None = None) -> dict[str, Any]:
        """Turn proactive conversation off. Returns the configuration that will be restored."""
        if self.suspended():
            original = json.loads(self.backup_path.read_text(encoding="utf-8"))
        else:
            original = await self.read()
            self._save_backup(original)
        await self.client.put(_PATH, json={"config": {**original, "enabled": False}}, correlation_id=correlation_id)
        return original

    async def restore(self, *, correlation_id: str | None = None) -> bool:
        """Put the saved configuration back exactly. Returns False if nothing was suspended."""
        if not self.suspended():
            return False
        original = json.loads(self.backup_path.read_text(encoding="utf-8"))
        await self.client.put(_PATH, json={"config": original}, correlation_id=correlation_id)
        self.backup_path.unlink()
        return True
