"""Release helpers used by ``.github/workflows/release.yml``.

    python -m tools.release check v1.0.0     # tag, pyproject, packages and CHANGELOG agree
    python -m tools.release notes 1.0.0      # print that version's CHANGELOG section

A release is cut by pushing a ``vX.Y.Z`` tag. The workflow refuses to publish
unless every place that states the version agrees with the tag and the
changelog has a dated entry for it, so a release can never ship with a stale
version string or empty notes.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tomllib
from collections.abc import Sequence
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CHANGELOG = "CHANGELOG.md"

_SEMVER = r"\d+\.\d+\.\d+"
_HEADING = re.compile(rf"^## \[({_SEMVER})\](?: - (\d{{4}}-\d{{2}}-\d{{2}}))?\s*$", re.MULTILINE)
_PY_VERSION = re.compile(r'^__version__ = "([^"]+)"$', re.MULTILINE)


class ReleaseError(Exception):
    """The repository is not in a releasable state for the requested version."""


def declared_versions(root: Path = REPO_ROOT) -> dict[str, str]:
    """Every place the project states its version, keyed by where it was found."""
    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    init = (root / "whoop_exporter" / "__init__.py").read_text(encoding="utf-8")
    match = _PY_VERSION.search(init)
    package = json.loads((root / "dashboard" / "package.json").read_text(encoding="utf-8"))
    lock = json.loads((root / "dashboard" / "package-lock.json").read_text(encoding="utf-8"))
    return {
        "pyproject.toml": pyproject["project"]["version"],
        "whoop_exporter/__init__.py": match.group(1) if match else "<missing>",
        "dashboard/package.json": package["version"],
        "dashboard/package-lock.json": lock["version"],
        'dashboard/package-lock.json packages[""]': lock["packages"][""]["version"],
    }


def release_notes(version: str, changelog: str) -> str:
    """The body of ``## [version] - date`` up to the next version heading."""
    headings = list(_HEADING.finditer(changelog))
    for i, heading in enumerate(headings):
        if heading.group(1) != version:
            continue
        if not heading.group(2):
            raise ReleaseError(f"{CHANGELOG}: [{version}] has no release date")
        end = headings[i + 1].start() if i + 1 < len(headings) else len(changelog)
        # Link reference definitions ("[1.0.0]: https://...") belong to the file, not the notes.
        body = re.sub(r"^\[[^\]]+\]: \S+\s*$", "", changelog[heading.end() : end], flags=re.M)
        body = body.strip()
        if not body:
            raise ReleaseError(f"{CHANGELOG}: [{version}] has no notes")
        return body + "\n"
    raise ReleaseError(f"{CHANGELOG}: no entry for [{version}]")


def check(tag: str, root: Path = REPO_ROOT) -> str:
    """Validate ``tag`` against the repository; returns the bare version."""
    if not re.fullmatch(rf"v{_SEMVER}", tag):
        raise ReleaseError(f"tag {tag!r} is not of the form vMAJOR.MINOR.PATCH")
    version = tag[1:]
    wrong = {where: v for where, v in declared_versions(root).items() if v != version}
    if wrong:
        detail = ", ".join(f"{where} = {v}" for where, v in wrong.items())
        raise ReleaseError(f"tag {tag} does not match: {detail}")
    release_notes(version, (root / CHANGELOG).read_text(encoding="utf-8"))
    return version


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tools.release", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check", help="validate a release tag").add_argument("tag")
    sub.add_parser("notes", help="print a version's changelog section").add_argument("version")
    args = parser.parse_args(argv)
    try:
        if args.command == "check":
            print(f"ok: releasing {check(args.tag)}")
        else:
            changelog = (REPO_ROOT / CHANGELOG).read_text(encoding="utf-8")
            sys.stdout.write(release_notes(args.version, changelog))
    except ReleaseError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
