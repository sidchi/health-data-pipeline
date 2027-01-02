# Architecture decision records

Why the pipeline is shaped the way it is, including what each choice costs. The
[architecture overview](../architecture.md) describes how the parts fit together.

| ADR | Decision | Status |
| --- | --- | --- |
| [0001](0001-never-blend-sources.md) | Keep sources apart and never blend their values | Accepted |
| [0002](0002-wake-day-attribution.md) | Date a night by the local day the wearer woke | Accepted |
| [0003](0003-duckdb-over-sqlite.md) | Use DuckDB, not SQLite, for local history | Accepted |
| [0004](0004-report-dont-drop.md) | Report suspicious data instead of dropping it | Accepted |
| [0005](0005-template-first-narrative.md) | Write narratives from a template, with the LLM opt-in | Accepted |

## Adding a record

Copy the headings of an existing record (Status, Context, Decision, Consequences, Alternatives
considered, Enforced by), take the next number and add a row above. Accepted records are not
rewritten when the design changes: add a new one and mark the old one `Superseded by ADR NNNN`.

`tests/test_adr.py` checks the numbering, headings and index, and that every test, file and link a
record names still exists.
