"""Release tooling: the tag, every declared version and the changelog must agree."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from tools.release import ReleaseError, check, declared_versions, main, release_notes

REPO_ROOT = Path(__file__).resolve().parent.parent

CHANGELOG = """# Changelog

## [Unreleased]

## [1.1.0] - 2027-01-10

### Added

- Garmin connector.

## [1.0.0] - 2026-12-02

First release.

## [0.9.0]

- Never released.

[Unreleased]: https://example.invalid/compare/v1.1.0...HEAD
[1.1.0]: https://example.invalid/releases/tag/v1.1.0
"""


def test_the_repository_declares_one_version_and_documents_it() -> None:
    versions = set(declared_versions().values())
    assert len(versions) == 1, declared_versions()
    (version,) = versions
    assert check(f"v{version}") == version


def test_notes_are_the_section_body_only() -> None:
    assert release_notes("1.1.0", CHANGELOG) == "### Added\n\n- Garmin connector.\n"
    assert release_notes("1.0.0", CHANGELOG) == "First release.\n"


def test_link_definitions_are_not_part_of_the_last_section() -> None:
    text = "## [2.0.0] - 2027-02-01\n\nBig.\n\n[2.0.0]: https://example.invalid/v2\n"
    assert release_notes("2.0.0", text) == "Big.\n"


@pytest.mark.parametrize(
    ("version", "message"),
    [
        ("2.0.0", "no entry"),
        ("0.9.0", "no release date"),
    ],
)
def test_notes_refuse_missing_or_undated_entries(version: str, message: str) -> None:
    with pytest.raises(ReleaseError, match=message):
        release_notes(version, CHANGELOG)


def test_notes_refuse_an_empty_entry() -> None:
    with pytest.raises(ReleaseError, match="no notes"):
        release_notes("1.0.0", "## [1.0.0] - 2026-12-02\n\n## [0.1.0] - 2026-01-01\n\nx\n")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A copy of just the files that state the version."""
    for rel in (
        "pyproject.toml",
        "CHANGELOG.md",
        "whoop_exporter/__init__.py",
        "dashboard/package.json",
        "dashboard/package-lock.json",
    ):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO_ROOT / rel, tmp_path / rel)
    return tmp_path


@pytest.mark.parametrize("tag", ["1.0.0", "v1.0", "v1.0.0-rc1", "release-1"])
def test_malformed_tags(tag: str, repo: Path) -> None:
    with pytest.raises(ReleaseError, match="not of the form"):
        check(tag, repo)


def test_a_stale_version_string_blocks_the_release(repo: Path) -> None:
    version = declared_versions(repo)["pyproject.toml"]
    package = repo / "dashboard" / "package.json"
    doc = json.loads(package.read_text())
    doc["version"] = "0.0.1"
    package.write_text(json.dumps(doc))

    with pytest.raises(ReleaseError, match=r"dashboard/package\.json = 0\.0\.1"):
        check(f"v{version}", repo)


def test_a_tag_ahead_of_the_code_is_refused(repo: Path) -> None:
    with pytest.raises(ReleaseError, match="does not match"):
        check("v99.0.0", repo)


def test_cli(capsys: pytest.CaptureFixture[str]) -> None:
    version = declared_versions()["pyproject.toml"]
    assert main(["check", f"v{version}"]) == 0
    assert f"releasing {version}" in capsys.readouterr().out

    assert main(["notes", version]) == 0
    assert capsys.readouterr().out.strip()

    assert main(["check", "v99.0.0"]) == 1
    assert "does not match" in capsys.readouterr().err
