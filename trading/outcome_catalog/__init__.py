"""Self-computed/backfilled outcome history for the market a bot process
is trading -- see catalog.py and backfill.py for the two halves.

Re-exports both modules' public names so existing callers keep importing
from `trading.outcome_catalog` (now a package, was a single file) without
change: `from trading.outcome_catalog import OutcomeCatalog, OutcomeSource,
backfill_outcome_catalog`.
"""

from .backfill import backfill_outcome_catalog
from .catalog import OutcomeCatalog, OutcomeSource

__all__ = ["OutcomeCatalog", "OutcomeSource", "backfill_outcome_catalog"]
