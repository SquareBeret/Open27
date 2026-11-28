# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""Open27: bring your own brain to a CODE27 / CODIE companion device."""

__version__ = "0.0.1"

from .credentials import CredentialStore, DeviceCredentials
from .transport.client import DeviceClient, Result
from .transport.errors import Open27Error

__all__ = [
    "__version__",
    "CredentialStore",
    "DeviceCredentials",
    "DeviceClient",
    "Open27Error",
    "Result",
]
