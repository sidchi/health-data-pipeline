"""Data-quality checks: plausibility, overlaps, coverage gaps and freshness.

See :mod:`health_pipeline.quality.checks` for what is checked and why, and run
``python -m health_pipeline.quality --help`` for the command-line gate.
"""

from .checks import (
    CHECKS,
    PLAUSIBLE_RANGES,
    QUALITY_REPORT_VERSION,
    FailOn,
    Issue,
    PlausibleRange,
    QualityOptions,
    QualityReport,
    Severity,
    SourceCoverage,
    check_dataset,
)

__all__ = [
    "CHECKS",
    "PLAUSIBLE_RANGES",
    "QUALITY_REPORT_VERSION",
    "FailOn",
    "Issue",
    "PlausibleRange",
    "QualityOptions",
    "QualityReport",
    "Severity",
    "SourceCoverage",
    "check_dataset",
]
