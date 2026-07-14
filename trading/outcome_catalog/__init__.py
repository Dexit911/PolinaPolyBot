"""Self-computed/backfilled outcome history for the market a bot process
is trading -- see catalog.py (plain data), backfill.py (one-time startup
Gamma seed), and gap_repair.py (ongoing Gamma patch for a live RTDS miss).

Re-exports all three modules' public names so existing callers keep
importing from `trading.outcome_catalog` (now a package, was a single
file) without change: `from trading.outcome_catalog import OutcomeCatalog,
OutcomeSource, backfill_outcome_catalog, retry_catalog_gaps`.
"""

from .backfill import backfill_outcome_catalog
from .catalog import OutcomeCatalog, OutcomeSource
from .gap_repair import retry_catalog_gaps

__all__ = [
    "OutcomeCatalog",
    "OutcomeSource",
    "backfill_outcome_catalog",
    "retry_catalog_gaps",
]
