# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""A simulated CODE27 device for tests and for host developers without hardware."""

from .fake_device import FakeDevice, FakeHandshakeRejected

__all__ = ["FakeDevice", "FakeHandshakeRejected"]
