# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""The host contract: a Python API (:mod:`.api`) and a local service (:mod:`.server`)."""

from .api import COMMANDS, CommandResult, Device

__all__ = ["COMMANDS", "CommandResult", "Device"]
