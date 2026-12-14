"""Read-only analyst cockpit for the fictional credit portfolio.

The package only reads the simulated warehouse built in memory by
:mod:`analyst_copilot.cockpit.warehouse`. No production data, no upstream
strategy generation, and no final risk decision is performed here.
"""

from analyst_copilot.cockpit.catalog import Catalog, Metric, RiskBucket, load_catalog

__all__ = ["Catalog", "Metric", "RiskBucket", "load_catalog"]
