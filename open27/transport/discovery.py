# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""Finding devices on the LAN.

:func:`probe` checks a known address and always works. :func:`discover`
browses mDNS and needs the optional ``zeroconf`` dependency
(``pip install open27[discovery]``).

The specification doesn't name the device's mDNS service type. A real device
advertises ``_codie-config._tcp.local.`` (observed 2026-11-28), which is
the default. Callers can pass their own list. Every mDNS result is confirmed
with :func:`probe` before it's returned.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

import httpx

from . import errors
from .client import DEFAULT_PORT, DeviceClient

# Observed on a real device. Whether it is the API's own advertisement or a
# setup/config service on another port is confirmed by probing the result.
DEFAULT_SERVICE_TYPES = ("_codie-config._tcp.local.",)


@dataclass
class DiscoveredDevice:
    host: str
    port: int
    name: str = ""
    user_id: str = ""
    logged_in: bool | None = None
    source: str = "manual"  # manual | mdns
    properties: dict[str, Any] = field(default_factory=dict)


async def probe(
    host: str,
    port: int = DEFAULT_PORT,
    *,
    timeout: float = 3.0,
    transport: httpx.AsyncBaseTransport | None = None,
    source: str = "manual",
    name: str = "",
) -> DiscoveredDevice | None:
    """Return device info if a CODE27 Local Network API answers at ``host:port``, else None."""
    async with DeviceClient(host, port, timeout=timeout, transport=transport, read_retries=0) as client:
        try:
            await client.ping()
            info = (await client.get("/auth/bootstrap", signed=False)).data or {}
        except errors.Open27Error:
            return None
    return DiscoveredDevice(host, port, name=name, user_id=info.get("user_id", ""),
                            logged_in=info.get("device_logged_in"), source=source)


async def discover(
    timeout: float = 3.0,
    service_types: tuple[str, ...] = DEFAULT_SERVICE_TYPES,
) -> list[DiscoveredDevice]:
    """Browse mDNS for ``timeout`` seconds and return devices that answered a probe."""
    try:
        from zeroconf import ServiceStateChange
        from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo, AsyncZeroconf
    except ImportError as exc:
        raise errors.Unsupported("mDNS discovery needs the optional dependency: pip install open27[discovery]") from exc

    found: dict[str, tuple[str, str]] = {}

    def on_change(zeroconf: Any, service_type: str, name: str, state_change: Any) -> None:
        if state_change is ServiceStateChange.Added:
            found[name] = (service_type, name)

    azc = AsyncZeroconf()
    browser = AsyncServiceBrowser(azc.zeroconf, list(service_types), handlers=[on_change])
    try:
        await asyncio.sleep(timeout)
        candidates: list[tuple[str, int, str, dict[str, Any]]] = []
        for service_type, name in found.values():
            info = AsyncServiceInfo(service_type, name)
            if await info.async_request(azc.zeroconf, 1500):
                txt = {
                    k.decode(errors="replace"): v.decode(errors="replace") if isinstance(v, bytes) else v
                    for k, v in (info.properties or {}).items()
                }
                for address in info.parsed_addresses():
                    candidates.append((address, info.port or DEFAULT_PORT, name, txt))
    finally:
        await browser.async_cancel()
        await azc.async_close()

    results = await asyncio.gather(*(probe(h, p, source="mdns", name=n) for h, p, n, _ in candidates))
    unique: dict[tuple[str, int], DiscoveredDevice] = {}
    for device, (_, _, _, txt) in zip(results, candidates):
        if device:
            device.properties = txt  # advertised device_id, name, version, ipv4
            unique.setdefault((device.host, device.port), device)
    return list(unique.values())
