"""Upgrade existing data files to the current schema version.

    python -m health_pipeline.upgrade unified.json health.duckdb
    python -m health_pipeline.upgrade --dry-run unified.json health.duckdb

* ``*.json`` — a serialised dataset (``HealthDataset.to_dict``). v1 files gain the
  v2 ``units`` and ``counts`` blocks; the records are untouched.
* ``*.duckdb`` — a store. Pending migrations are applied (opening a
  :class:`~health_pipeline.store.HealthStore` does this anyway; this command makes
  it explicit, reports it and takes a backup first).

Unless ``--no-backup`` is given, the original is copied to ``<name>.v<N>.bak`` before
anything is changed, and an up-to-date file is never touched. A failure on one file
does not stop the others; the exit code is 1 if any failed.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from collections.abc import Sequence
from pathlib import Path

import duckdb

from .schema import SCHEMA_VERSION as JSON_VERSION
from .schema import SchemaError, upgrade_payload
from .store import SCHEMA_VERSION as STORE_VERSION
from .store import HealthStore


def store_version(path: Path) -> int:
    """The schema version recorded in a DuckDB file, without migrating it (0 if none)."""
    with duckdb.connect(str(path), read_only=True) as con:
        tables = {r[0] for r in con.execute("SELECT table_name FROM duckdb_tables()").fetchall()}
        if "schema_migrations" not in tables:
            return 0
        row = con.execute("SELECT coalesce(max(version), 0) FROM schema_migrations").fetchone()
        return int(row[0]) if row else 0


def _backup(path: Path, version: int) -> Path:
    target = path.with_name(f"{path.name}.v{version}.bak")
    shutil.copy2(path, target)
    return target


def upgrade_json(path: Path, *, dry_run: bool = False, backup: bool = True) -> str:
    data = json.loads(path.read_text(encoding="utf-8"))
    version = data.get("schema_version") if isinstance(data, dict) else None
    if version == JSON_VERSION:
        upgrade_payload(data)  # still validates the counts
        return f"{path}: already v{JSON_VERSION}"
    upgraded = upgrade_payload(data)  # raises SchemaError for unknown versions
    if dry_run:
        return f"{path}: would upgrade v{version} -> v{JSON_VERSION}"
    if backup:
        _backup(path, version)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(upgraded, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)
    return f"{path}: upgraded v{version} -> v{JSON_VERSION}"


def upgrade_store(path: Path, *, dry_run: bool = False, backup: bool = True) -> str:
    version = store_version(path)
    if version > STORE_VERSION:
        raise SchemaError(
            f"{path} is at schema v{version}, newer than this code (v{STORE_VERSION})"
        )
    if version == STORE_VERSION:
        return f"{path}: already v{STORE_VERSION}"
    if dry_run:
        return f"{path}: would migrate v{version} -> v{STORE_VERSION}"
    if backup:
        _backup(path, version)
    with HealthStore(path) as store:
        now = store.schema_version()  # opening the store ran the pending migrations
    return f"{path}: migrated v{version} -> v{now}"


def upgrade_file(path: Path, *, dry_run: bool = False, backup: bool = True) -> str:
    if path.suffix == ".json":
        return upgrade_json(path, dry_run=dry_run, backup=backup)
    if path.suffix in (".duckdb", ".db"):
        return upgrade_store(path, dry_run=dry_run, backup=backup)
    raise SchemaError(f"{path}: expected a .json or .duckdb file")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m health_pipeline.upgrade",
        description="Upgrade unified JSON files and DuckDB stores to the current schema version.",
    )
    parser.add_argument("paths", nargs="+", type=Path, metavar="FILE")
    parser.add_argument("--dry-run", action="store_true", help="report what would change")
    parser.add_argument("--no-backup", action="store_true", help="do not keep a .v<N>.bak copy")
    args = parser.parse_args(argv)

    failed = 0
    for path in args.paths:
        try:
            if not path.is_file():
                raise FileNotFoundError(f"{path}: no such file")
            print(upgrade_file(path, dry_run=args.dry_run, backup=not args.no_backup))
        except (SchemaError, OSError, ValueError, duckdb.Error) as exc:
            print(f"error: {exc}", file=sys.stderr)
            failed += 1
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
