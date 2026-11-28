# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""Typed errors.

Every failure carries a stable ``kind`` (see Documentation/HOST_CONTRACT.md),
the device's own ``code`` when it gave one, and the caller's correlation ID.
Messages are diagnostic only. They never contain credentials.
"""

from __future__ import annotations

from typing import Any


class Open27Error(Exception):
    """Base class for every Open27 failure."""

    kind = "device"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        status: int | None = None,
        retryable: bool = False,
        correlation_id: str | None = None,
        details: Any = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status
        self.retryable = retryable
        self.correlation_id = correlation_id
        self.details = details

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "kind": self.kind, "message": self.message, "retryable": self.retryable}

    def __repr__(self) -> str:
        return f"{type(self).__name__}(kind={self.kind!r}, code={self.code!r}, status={self.status!r}, message={self.message!r})"


class DeviceOffline(Open27Error):
    """The device couldn't be reached."""

    kind = "offline"


class DeviceBusy(Open27Error):
    """The device is busy (its own conversation, a block, or rate limiting)."""

    kind = "busy"


class RequestTimeout(Open27Error):
    """No response in time. For a write, the outcome is unknown and it was not retried."""

    kind = "timeout"


class Unauthorized(Open27Error):
    """Not paired, session expired, or credentials not accepted."""

    kind = "unauthorized"


class PairingRevoked(Unauthorized):
    """The device no longer accepts the stored credentials. Pair again."""


class SignatureRejected(Open27Error):
    """The device rejected the request signature (bad signature, reused nonce, payload mode)."""

    kind = "signature"


class ClockSkew(SignatureRejected):
    """The host and device clocks differ by more than the allowed 300 seconds."""

    kind = "clock_skew"

    def __init__(self, message: str, *, offset_seconds: float | None = None, **kwargs: Any) -> None:
        super().__init__(message, **kwargs)
        self.offset_seconds = offset_seconds


class ModelChanged(Open27Error):
    """The character model changed since it was read; re-read before retrying."""

    kind = "model_changed"


class Conflict(Open27Error):
    """The request conflicts with current device state."""

    kind = "conflict"


class Unsupported(Open27Error):
    """The device, its firmware or its capabilities don't support this."""

    kind = "unsupported"


class InvalidRequest(Open27Error):
    """The request was malformed or too large."""

    kind = "invalid"


class NotReady(Open27Error):
    """A device service isn't ready yet."""

    kind = "not_ready"


_CODE_MAP: dict[str, type[Open27Error]] = {
    "UNAUTHORIZED": Unauthorized,
    "MASTER_CREDENTIAL_REQUIRED": Unauthorized,
    "LOCAL_SESSION_EXPIRED": Unauthorized,
    "LOCAL_SECRET_NOT_INITIALIZED": Unauthorized,
    "LOCAL_SECRET_MISMATCH": PairingRevoked,
    "LOCAL_USER_MISMATCH": PairingRevoked,
    "INVALID_SIGNATURE": SignatureRejected,
    "NONCE_REUSED": SignatureRejected,
    "PAYLOAD_MODE_MISMATCH": SignatureRejected,
    "REQUEST_EXPIRED": SignatureRejected,
    "INVALID_BODY": InvalidRequest,
    "BODY_TOO_LARGE": InvalidRequest,
    "INVALID_INPUT": InvalidRequest,
    "REQUEST_TOO_LARGE": InvalidRequest,
    "ATTACHMENT_TOO_LARGE": InvalidRequest,
    "CAPABILITY_REQUIRED": Unsupported,
    "UNSUPPORTED_INPUT": Unsupported,
    "UNSUPPORTED_OUTPUT": Unsupported,
    "UNSUPPORTED_AUDIO_FORMAT": Unsupported,
    "UNSUPPORTED_MEDIA_TYPE": Unsupported,
    "DEVICE_BUSY": DeviceBusy,
    "DEVICE_BLOCKED": DeviceBusy,
    "AMBIENT_MODE_BLOCKED": DeviceBusy,
    "TURN_LIMIT": DeviceBusy,
    "SERVICE_NOT_READY": NotReady,
    "MODEL_CHANGED": ModelChanged,
    "REQUEST_ID_CONFLICT": Conflict,
    "SLOT_MISMATCH": Conflict,
    "INVALID_TURN_STATE": Conflict,
}

_STATUS_MAP: dict[int, type[Open27Error]] = {
    400: InvalidRequest,
    401: Unauthorized,
    403: Unauthorized,
    404: Unsupported,
    409: Conflict,
    413: InvalidRequest,
    422: InvalidRequest,
    429: DeviceBusy,
    503: NotReady,
}


def from_response(status: int, payload: Any, *, correlation_id: str | None = None) -> Open27Error:
    """Turn an error response into the matching typed error."""
    body = payload if isinstance(payload, dict) else {}
    code = body.get("code") if isinstance(body.get("code"), str) else None
    message = body.get("message") or body.get("error") or f"Device returned HTTP {status}"
    if not isinstance(message, str):
        message = f"Device returned HTTP {status}"
    retryable = body.get("retryable") is True or status == 429
    cls = _CODE_MAP.get(code or "") or _STATUS_MAP.get(status) or Open27Error
    return cls(message, code=code, status=status, retryable=retryable, correlation_id=correlation_id, details=body or None)
