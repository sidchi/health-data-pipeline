"""Keeps the decision records in ``docs/adr`` from drifting away from the code.

A record is only useful while it is true. These checks cannot judge the prose,
but they fail when a record cites a test or file that has been renamed or
removed, links nowhere, or is missing from the index.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
ADR_DIR = ROOT / "docs" / "adr"
RECORDS = sorted(ADR_DIR.glob("[0-9]*.md"))

SECTIONS = [
    "Status",
    "Context",
    "Decision",
    "Consequences",
    "Alternatives considered",
    "Enforced by",
]

_LINK = re.compile(r"\]\((?!https?://|#)([^)#]+)(?:#[^)]*)?\)")
_TEST_REF = re.compile(r"`(tests/[\w/]+\.py)::(\w+(?:::\w+)?)`")
_PATH_REF = re.compile(r"`((?:health_pipeline|whoop_exporter|tests|tools|docs)/[\w/.-]+)`")


def _sections(text: str) -> dict[str, str]:
    parts = re.split(r"^## (.+)$", text, flags=re.MULTILINE)
    return {title: body.strip() for title, body in zip(parts[1::2], parts[2::2], strict=True)}


def _title(text: str) -> str:
    return text.splitlines()[0]


def _test_ids(path: Path) -> set[str]:
    """``test_name`` and ``TestClass::test_name``, as pytest spells node ids."""
    ids: set[str] = set()
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.FunctionDef):
            ids.add(node.name)
        elif isinstance(node, ast.ClassDef):
            ids |= {f"{node.name}::{m.name}" for m in node.body if isinstance(m, ast.FunctionDef)}
    return ids


def test_records_are_numbered_without_gaps() -> None:
    assert RECORDS, "no decision records found"
    assert [p.name[:4] for p in RECORDS] == [f"{n:04d}" for n in range(1, len(RECORDS) + 1)]


@pytest.mark.parametrize("record", RECORDS, ids=lambda p: p.stem)
def test_record_follows_the_template(record: Path) -> None:
    text = record.read_text(encoding="utf-8")
    assert re.fullmatch(rf"# ADR {record.name[:4]}: .+", _title(text))
    sections = _sections(text)
    assert list(sections) == SECTIONS
    assert all(sections.values()), "every section needs content"
    assert re.match(r"(Accepted|Superseded by ADR \d{4})\b", sections["Status"])


@pytest.mark.parametrize("record", RECORDS, ids=lambda p: p.stem)
def test_cited_tests_exist(record: Path) -> None:
    refs = _TEST_REF.findall(_sections(record.read_text(encoding="utf-8"))["Enforced by"])
    assert refs, "a decision needs at least one test that would notice it being undone"
    missing = [f"{f}::{name}" for f, name in refs if name not in _test_ids(ROOT / f)]
    assert not missing


@pytest.mark.parametrize("record", RECORDS, ids=lambda p: p.stem)
def test_cited_files_exist(record: Path) -> None:
    text = record.read_text(encoding="utf-8")
    assert not [ref for ref in _PATH_REF.findall(text) if not (ROOT / ref).is_file()]


@pytest.mark.parametrize("page", sorted(ADR_DIR.glob("*.md")), ids=lambda p: p.stem)
def test_relative_links_resolve(page: Path) -> None:
    links = _LINK.findall(page.read_text(encoding="utf-8"))
    assert not [link for link in links if not (page.parent / link).is_file()]


def test_index_lists_every_record_with_its_title_and_status() -> None:
    index = (ADR_DIR / "README.md").read_text(encoding="utf-8")
    rows = re.findall(r"^\| \[(\d{4})\]\(([^)]+)\) \| (.+?) \| (.+?) \|$", index, re.MULTILINE)
    expected = []
    for record in RECORDS:
        text = record.read_text(encoding="utf-8")
        number = record.name[:4]
        title = _title(text).removeprefix(f"# ADR {number}: ")
        status = _sections(text)["Status"].split(".")[0]
        expected.append((number, record.name, title, status))
    assert rows == expected
