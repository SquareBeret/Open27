# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""Command-line entry point.

Only ``--version`` exists for now. The full tool (discover, pair, status,
test, mode, unpair, serve) arrives with stage 3 of the roadmap.
"""

from __future__ import annotations

import argparse
import sys

from . import __version__


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="open27", description="Bring your own brain to a CODE27 / CODIE device.")
    parser.add_argument("--version", action="version", version=f"open27 {__version__}")
    parser.parse_args(argv)
    parser.print_help()
    print("\nMore commands are coming in a later release; see Documentation/ROADMAP.md.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
