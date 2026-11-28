# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""LocalHMAC request signing.

From the Local Network API specification:

* key: the UTF-8 bytes of the ``local_secret`` returned by pairing confirm;
* canonical string: ``METHOD|PATH|TIMESTAMP|NONCE|PAYLOAD_MODE|BODY_HASH|USER_ID``,
  where PATH is the URL-decoded path without the query string;
* signature: hex HMAC-SHA256 of the canonical string;
* timestamp: Unix seconds, accepted within 300 seconds of the device clock;
* nonce: fresh per request, 1-128 characters, no pipe or newline;
* body hash: hex SHA-256 of the exact body bytes (the empty-byte hash for an
  empty body).

The specification does not list the payload-mode tokens or the query
parameter names used to sign WebSocket upgrades. Those live in
:class:`SigningProfile` so they can be corrected without code changes once
they're confirmed on hardware.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from dataclasses import dataclass, field
from typing import Mapping
from urllib.parse import unquote, urlsplit

MAX_SKEW_SECONDS = 300
EMPTY_BODY_HASH = hashlib.sha256(b"").hexdigest()

HEADER_SIG = "X-Local-Sig"
HEADER_TIMESTAMP = "X-Local-Timestamp"
HEADER_NONCE = "X-Local-Nonce"
HEADER_PAYLOAD_MODE = "X-Local-Payload-Mode"
HEADER_BODY_HASH = "X-Local-Body-Hash"
HEADER_USER_ID = "X-Local-User-Id"
HEADER_SESSION_ID = "X-Local-Session-Id"


def _default_ws_params() -> dict[str, str]:
    return {
        "sig": "sig",
        "timestamp": "timestamp",
        "nonce": "nonce",
        "payload_mode": "payload_mode",
        "body_hash": "body_hash",
        "user_id": "user_id",
        "session_id": "session_id",
    }


@dataclass(frozen=True)
class SigningProfile:
    """Details the specification leaves open. **Unconfirmed defaults.**

    ``payload_*`` are the values sent in ``X-Local-Payload-Mode`` for each kind
    of body. ``ws_params`` maps each signing field to the query-parameter name
    used when signing a WebSocket upgrade.
    """

    payload_json: str = "json"
    payload_empty: str = "empty"
    payload_multipart: str = "multipart"
    payload_chunk: str = "chunk"
    ws_params: Mapping[str, str] = field(default_factory=_default_ws_params)
    # Multipart bodies aren't hashed; the body-hash field carries this literal instead.
    # Confirmed on a real device (fw 261125204); first documented by a community project.
    multipart_body_hash: str = "UNSIGNED-PAYLOAD"


DEFAULT_PROFILE = SigningProfile()


@dataclass(frozen=True)
class SignedParts:
    """The values that go into one signed request."""

    timestamp: str
    nonce: str
    payload_mode: str
    body_hash: str
    signature: str


def body_hash(body: bytes) -> str:
    """Hex SHA-256 of the exact body bytes."""
    return hashlib.sha256(body).hexdigest()


def canonical_path(path: str) -> str:
    """URL-decoded path without the query string."""
    return unquote(urlsplit(path).path)


def new_nonce() -> str:
    """A fresh random nonce (32 hex characters)."""
    return secrets.token_hex(16)


def _check_nonce(nonce: str) -> None:
    if not 1 <= len(nonce) <= 128 or any(c in nonce for c in "|\r\n"):
        raise ValueError("Nonce must be 1-128 characters with no pipe or newline")


def canonical_string(
    method: str,
    path: str,
    timestamp: str,
    nonce: str,
    payload_mode: str,
    body_sha256: str,
    user_id: str,
) -> str:
    """Build ``METHOD|PATH|TIMESTAMP|NONCE|PAYLOAD_MODE|BODY_HASH|USER_ID``."""
    _check_nonce(nonce)
    return "|".join(
        [method.upper(), canonical_path(path), timestamp, nonce, payload_mode, body_sha256, user_id]
    )


def compute_signature(local_secret: str, canonical: str) -> str:
    """Hex HMAC-SHA256 of ``canonical`` keyed with the UTF-8 bytes of ``local_secret``."""
    return hmac.new(local_secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()


def sign(
    local_secret: str,
    user_id: str,
    method: str,
    path: str,
    *,
    body: bytes = b"",
    payload_mode: str,
    now: float | None = None,
    nonce: str | None = None,
    body_sha256: str | None = None,
) -> SignedParts:
    """Sign one request. ``now`` and ``nonce`` are injectable for tests.

    ``body_sha256`` overrides the computed body hash (used for multipart, which signs a literal).
    """
    timestamp = str(int(time.time() if now is None else now))
    nonce = nonce or new_nonce()
    digest = body_sha256 if body_sha256 is not None else body_hash(body)
    canonical = canonical_string(method, path, timestamp, nonce, payload_mode, digest, user_id)
    return SignedParts(timestamp, nonce, payload_mode, digest, compute_signature(local_secret, canonical))


def signed_headers(parts: SignedParts, user_id: str, session_id: str = "") -> dict[str, str]:
    """HTTP headers for a signed request. The session ID is sent only when non-empty."""
    headers = {
        HEADER_SIG: parts.signature,
        HEADER_TIMESTAMP: parts.timestamp,
        HEADER_NONCE: parts.nonce,
        HEADER_PAYLOAD_MODE: parts.payload_mode,
        HEADER_BODY_HASH: parts.body_hash,
        HEADER_USER_ID: user_id,
    }
    if session_id:
        headers[HEADER_SESSION_ID] = session_id
    return headers


def signed_query(
    parts: SignedParts, user_id: str, session_id: str = "", profile: SigningProfile = DEFAULT_PROFILE
) -> dict[str, str]:
    """Query parameters for a signed WebSocket upgrade (names from ``profile``)."""
    names = profile.ws_params
    query = {
        names["sig"]: parts.signature,
        names["timestamp"]: parts.timestamp,
        names["nonce"]: parts.nonce,
        names["payload_mode"]: parts.payload_mode,
        names["body_hash"]: parts.body_hash,
        names["user_id"]: user_id,
    }
    if session_id:
        query[names["session_id"]] = session_id
    return query


def verify(
    local_secret: str,
    method: str,
    path: str,
    *,
    timestamp: str,
    nonce: str,
    payload_mode: str,
    body_sha256: str,
    user_id: str,
    signature: str,
) -> bool:
    """Constant-time check of a signature (used by the simulated device)."""
    try:
        canonical = canonical_string(method, path, timestamp, nonce, payload_mode, body_sha256, user_id)
    except ValueError:
        return False
    return hmac.compare_digest(compute_signature(local_secret, canonical), signature)
