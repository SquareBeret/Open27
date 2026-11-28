# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""Pairing: request a code on the device, confirm it, get credentials.

Flow: :func:`request_pairing` makes the device show a six-digit code (valid
for 5 minutes and only when the device is logged in). The user reads it and
:func:`confirm_pairing` exchanges it for credentials. :func:`cancel_pairing`
abandons the attempt.

``auth_scope``: ``permanent`` (default) or ``session``. Session credentials
last 12 hours, expire when the device service restarts, and can't use admin
endpoints.

The specification has no device-side "unpair" call. :func:`unpair` forgets
the credentials locally; removing the app on the device revokes them there.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from ..credentials import CredentialStore, DeviceCredentials
from . import errors
from .client import DeviceClient

_CODE = re.compile(r"^\d{6}$")


@dataclass(frozen=True)
class PairingChallenge:
    challenge_id: str
    expires_at_ms: int | None


async def bootstrap(client: DeviceClient) -> dict[str, Any]:
    """Pre-pairing info: ``user_id``, ``language``, ``ai_language``, ``device_logged_in``."""
    result = await client.get("/auth/bootstrap", signed=False)
    return result.data or {}


async def request_pairing(client: DeviceClient) -> PairingChallenge:
    """Ask the device to show a pairing code."""
    info = await bootstrap(client)
    if info.get("device_logged_in") is False:
        raise errors.Unauthorized("The device must be logged in before it can pair", code="DEVICE_NOT_LOGGED_IN")
    result = await client.post("/auth/pair/request", json={}, signed=False)
    data = result.data or {}
    if not data.get("challenge_id"):
        raise errors.Open27Error("The device did not return a pairing challenge", details=result.payload)
    return PairingChallenge(data["challenge_id"], data.get("expires_at_ms"))


async def confirm_pairing(
    client: DeviceClient,
    challenge: PairingChallenge,
    code: str,
    *,
    scope: str = "permanent",
) -> DeviceCredentials:
    """Exchange the code shown on the device for credentials (also set on ``client``)."""
    code = code.strip().replace(" ", "")
    if not _CODE.match(code):
        raise errors.InvalidRequest("The pairing code is the six digits shown on the device")
    if scope not in {"permanent", "session"}:
        raise ValueError("scope must be 'permanent' or 'session'")
    user_id = (await bootstrap(client)).get("user_id")
    if not user_id:
        raise errors.Open27Error("The device did not report a user ID")
    result = await client.post(
        "/auth/pair/confirm",
        json={"challenge_id": challenge.challenge_id, "pairing_code": code, "auth_scope": scope},
        signed=False,
    )
    data = result.data or {}
    if not data.get("local_secret") or not data.get("device_id"):
        raise errors.Open27Error("Pairing response is missing credentials")
    credentials = DeviceCredentials(
        device_id=data["device_id"],
        host=client.host,
        port=client.port,
        user_id=user_id,
        local_secret=data["local_secret"],
        local_session_id=data.get("local_session_id") or "",
        session_expires_at_ms=data.get("local_session_expires_at_ms") or None,
        auth_scope=data.get("auth_scope") or scope,
        name=data.get("name") or "",
        version=data.get("version") or "",
    )
    client.credentials = credentials
    return credentials


async def cancel_pairing(client: DeviceClient, challenge: PairingChallenge) -> bool:
    """Abandon a pairing attempt. Returns True if the device cancelled a pending request."""
    result = await client.post("/auth/pair/cancel", json={"challenge_id": challenge.challenge_id}, signed=False)
    return bool((result.data or {}).get("transitioned"))


def unpair(store: CredentialStore, device_id: str) -> bool:
    """Forget a device's credentials locally. Returns True if any were stored."""
    return store.remove(device_id)
