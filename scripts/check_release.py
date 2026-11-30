# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""Check that Open27 is ready to release, then print the commands that start the release.

Run from the project folder:  python scripts/check_release.py
Add --allow-dirty to try it with uncommitted changes (the real release still needs them committed).

It checks: the version is the same everywhere, the release notes and changelog entry exist, the tag
isn't taken, everything is committed, the tests pass, and the package builds and installs cleanly in a
fresh environment. Nothing is pushed: pushing the tag (the printed commands) is what starts the release
on GitHub (.github/workflows/release.yml).
"""

from __future__ import annotations

import re
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
problems: list[str] = []


def step(text: str) -> None:
    print(f"\n== {text}")


def run(*cmd: str, cwd: Path = ROOT) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)


def check(ok: bool, good: str, bad: str) -> bool:
    print(("  ok   " if ok else "  FAIL ") + (good if ok else bad))
    if not ok:
        problems.append(bad)
    return ok


def main() -> int:
    allow_dirty = "--allow-dirty" in sys.argv

    step("Version")
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    init = re.search(r'__version__ = "([^"]+)"', (ROOT / "open27" / "__init__.py").read_text(encoding="utf-8"))
    tag = f"v{version}"
    check(bool(init) and init.group(1) == version, f"{version} in pyproject.toml and open27/__init__.py",
          f"pyproject.toml says {version} but open27/__init__.py says {init.group(1) if init else '?'}")

    step("Release notes and changelog")
    notes = ROOT / "Documentation" / "releases" / f"{tag}.md"
    check(notes.exists() and notes.stat().st_size > 50, f"Documentation/releases/{tag}.md", f"write Documentation/releases/{tag}.md")
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8") if (ROOT / "CHANGELOG.md").exists() else ""
    check(f"## {version}" in changelog, f"CHANGELOG.md has a {version} section", f"add a '## {version}' section to CHANGELOG.md")
    if notes.exists():
        text = notes.read_text(encoding="utf-8")
        mentioned = set(re.findall(r"open27-(\d+\.\d+\.\d+)-py3", text)) | set(re.findall(r"/download/v(\d+\.\d+\.\d+)/", text))
        check(mentioned <= {version}, "install links in the notes point at this version",
              f"the release notes link to version(s) {', '.join(sorted(mentioned - {version}))}")

    step("Git")
    tags = run("git", "tag", "--list", tag).stdout.strip()
    check(not tags, f"tag {tag} is free", f"tag {tag} already exists; bump the version")
    dirty = run("git", "status", "--porcelain").stdout.strip()
    if dirty and allow_dirty:
        print("  note uncommitted changes (allowed for this try; commit them before the real release)")
    else:
        check(not dirty, "everything is committed", "commit or discard the uncommitted changes first")
    branch = run("git", "branch", "--show-current").stdout.strip()
    print(f"  on branch {branch or '(detached)'}, commit {run('git', 'rev-parse', '--short', 'HEAD').stdout.strip()}")

    step("Tests")
    tests = run(sys.executable, "-m", "pytest", "-q")
    summary = (tests.stdout.strip().splitlines() or ["(no output)"])[-1]
    check(tests.returncode == 0, summary, f"tests failed: {summary}")

    step("Build and install in a fresh environment")
    with tempfile.TemporaryDirectory(prefix="open27-release-") as tmp:
        out = Path(tmp) / "dist"
        built = run(sys.executable, "-m", "build", "--outdir", str(out), ".")
        if check(built.returncode == 0, "wheel and source package built",
                 "build failed: " + (built.stderr.strip().splitlines() or ["?"])[-1]):
            wheels = list(out.glob("*.whl"))
            for f in sorted(out.iterdir()):
                print(f"       {f.name}  {f.stat().st_size // 1024} KB")
            venv = Path(tmp) / "venv"
            run(sys.executable, "-m", "venv", str(venv))
            py = venv / ("Scripts" if sys.platform == "win32" else "bin") / "python"
            installed = run(str(py), "-m", "pip", "install", "-q", str(wheels[0]))
            if check(installed.returncode == 0, "installs into a fresh environment",
                     "install failed: " + (installed.stderr.strip().splitlines() or ["?"])[-1]):
                reported = run(str(py), "-m", "open27.cli", "--version").stdout.strip()
                check(reported == f"open27 {version}", f"`open27 --version` says {reported}",
                      f"`open27 --version` says {reported!r}")
                page = run(str(py), "-c", "import open27, pathlib; p = pathlib.Path(open27.__file__).parent / 'setup_ui';"
                           "print(len(list((p / 'fonts').glob('*.woff2'))), (p / 'index.html').exists())").stdout.split()
                check(page == ["10", "True"], "setup page and fonts are in the package", f"setup page or fonts missing: {page}")

    print()
    if problems:
        print(f"Not ready: {len(problems)} problem(s) above.")
        return 1
    print(f"Ready to release {tag}. To start it:")
    print(f"  git tag {tag}")
    print(f"  git push origin {tag}")
    print("Then watch the Actions tab on GitHub, and publish the draft on the Releases page.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
