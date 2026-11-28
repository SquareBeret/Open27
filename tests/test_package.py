# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""Package-level checks (CR1 validation v2)."""

from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

import open27
from open27 import cli

ROOT = Path(__file__).resolve().parents[1]
HEADER = (
    "# This Source Code Form is subject to the terms of the Mozilla Public",
    "# License, v. 2.0.",
    "# Copyright (c) 2026 Square Beret",
)


class PackageTests(unittest.TestCase):
    def test_version_and_exports(self):
        self.assertTrue(open27.__version__)
        for name in ("DeviceClient", "DeviceCredentials", "CredentialStore", "Open27Error"):
            self.assertTrue(hasattr(open27, name), name)

    def test_cli_version(self):
        with self.assertRaises(SystemExit) as ctx:
            cli.main(["--version"])
        self.assertEqual(ctx.exception.code, 0)

    def test_console_script_resolves(self):
        out = subprocess.run([sys.executable, "-m", "open27.cli", "--version"], capture_output=True, text=True, cwd=ROOT)
        self.assertEqual(out.returncode, 0)
        self.assertIn("open27", out.stdout)

    def test_every_source_file_carries_the_mpl_header(self):
        files = sorted([*ROOT.joinpath("open27").rglob("*.py"), *ROOT.joinpath("tests").rglob("*.py")])
        self.assertTrue(files)
        for path in files:
            head = path.read_text(encoding="utf-8")[:600]
            for line in HEADER:
                self.assertIn(line, head, f"{path.relative_to(ROOT)} is missing: {line}")


if __name__ == "__main__":
    unittest.main()
