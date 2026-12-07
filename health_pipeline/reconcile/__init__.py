"""Cross-source reconciliation: one "best available" daily view with per-field provenance.

See :mod:`health_pipeline.reconcile.core` for the selection and comparison
rules, and run ``python -m health_pipeline.reconcile --help`` for the CLI.
"""

from .core import (
    DEFAULT_PREFERENCES,
    DEFAULT_PRIORITY,
    GROUPS,
    METRICS,
    RECONCILE_REPORT_VERSION,
    DayView,
    Disagreement,
    MetricKind,
    MetricPolicy,
    ReconcileOptions,
    Reconciliation,
    Tolerance,
    reconcile,
    reconcile_daily,
    selection_units,
)

__all__ = [
    "DEFAULT_PREFERENCES",
    "DEFAULT_PRIORITY",
    "GROUPS",
    "METRICS",
    "RECONCILE_REPORT_VERSION",
    "DayView",
    "Disagreement",
    "MetricKind",
    "MetricPolicy",
    "ReconcileOptions",
    "Reconciliation",
    "Tolerance",
    "reconcile",
    "reconcile_daily",
    "selection_units",
]
