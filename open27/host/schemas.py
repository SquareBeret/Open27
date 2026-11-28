# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""Versioned JSON schemas for the host contract (Documentation/HOST_CONTRACT.md)."""

from __future__ import annotations

CONTRACT_VERSION = "1"

RESULT_STATES = ("accepted", "completed", "cancelled", "failed", "unknown")
ERROR_KINDS = ("offline", "busy", "timeout", "unauthorized", "signature", "clock_skew", "model_changed",
               "conflict", "unsupported", "invalid", "not_ready", "device")

ERROR = {
    "type": "object",
    "required": ["kind", "message"],
    "properties": {
        "code": {"type": ["string", "null"]},
        "kind": {"enum": list(ERROR_KINDS)},
        "message": {"type": "string"},
        "retryable": {"type": "boolean"},
    },
}

COMMAND = {
    "type": "object",
    "required": ["command"],
    "properties": {
        "command": {"type": "string"},
        "params": {"type": "object"},
        "correlation_id": {"type": ["string", "null"], "maxLength": 128},
    },
}

RESULT = {
    "type": "object",
    "required": ["correlation_id", "state"],
    "properties": {
        "correlation_id": {"type": "string"},
        "state": {"enum": list(RESULT_STATES)},
        "data": {},
        "error": {"anyOf": [ERROR, {"type": "null"}]},
    },
}

EVENT = {
    "type": "object",
    "required": ["source", "topic", "at_ms"],
    "properties": {
        "device_id": {"type": "string"},
        "source": {"enum": ["device", "open27"]},
        "topic": {"type": "string"},
        "data": {},
        "correlation_id": {"type": ["string", "null"]},
        "at_ms": {"type": "integer"},
    },
}

CAPABILITY_REPORT = {
    "type": "object",
    "required": ["capabilities"],
    "properties": {
        "device_id": {"type": "string"},
        "firmware": {"type": "string"},
        "api_version": {"type": "string"},
        "capabilities": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["id", "category", "status"],
                "properties": {
                    "id": {"type": "string"},
                    "category": {"enum": ["voice", "expression", "movement", "screen", "system"]},
                    "status": {"enum": ["verified", "documented_untested", "unsupported"]},
                    "device_supported": {"type": "boolean"},
                    "description": {"type": "string"},
                    "notes": {"type": "string"},
                },
            },
        },
    },
}

ALL = {"command": COMMAND, "result": RESULT, "event": EVENT, "error": ERROR, "capability_report": CAPABILITY_REPORT}
