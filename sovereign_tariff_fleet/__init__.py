"""Sovereign Tariff, Drawback & Cross-Border Procurement Arbitrage Fleet (v2.0.0)."""

from .models import (
    TAA_DESIGNATED_ISO2,
    BOMComponent,
    DrawbackExportLot,
    DrawbackImportLot,
    FTZScenario,
    GovConOpportunity,
    OriginSplitScenario,
    USITCRateSchedule,
)
from .z3_core import (
    evaluate_ftz_inverted_tariff,
    evaluate_loper_bright_and_corridor,
    invert_tariff_tree,
    prove_drawback_match_and_optimize,
    solve_hts_drawback_statutory_frontier,
    solve_hts_rate_inversion_frontier,
    solve_taa_rfi_arbitrage,
)

__version__ = "2.0.0"

__all__ = [
    "BOMComponent",
    "DrawbackExportLot",
    "DrawbackImportLot",
    "FTZScenario",
    "GovConOpportunity",
    "OriginSplitScenario",
    "TAA_DESIGNATED_ISO2",
    "USITCRateSchedule",
    "evaluate_ftz_inverted_tariff",
    "evaluate_loper_bright_and_corridor",
    "invert_tariff_tree",
    "prove_drawback_match_and_optimize",
    "solve_hts_drawback_statutory_frontier",
    "solve_hts_rate_inversion_frontier",
    "solve_taa_rfi_arbitrage",
]
