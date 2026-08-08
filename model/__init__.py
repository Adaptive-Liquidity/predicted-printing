"""Fair value, volatility, and calibration for short-duration up/down windows.

Three layers, in dependency order:

* `volatility` -- sigma per sqrt(second) from 1-second data. No dependencies.
* `fair_value` -- P(settlement TWAP >= open) given a spot price and a sigma.
* `calibration` -- does any of it beat the market midpoint on settled windows.

Nothing here touches the network, the recorder, or a wallet. Everything is a
pure function of numbers the caller supplies.
"""

from __future__ import annotations

from .calibration import (
    ReliabilityCurve,
    ScoredPoint,
    SettledWindow,
    Verdict,
    brier_score,
    compare,
    log_loss,
    reliability_curve,
    score_windows,
    skill_score,
)
from .fair_value import WindowSpec, effective_tau, prob_up, settlement_moments
from .volatility import (
    ewma_sigma,
    log_returns,
    parkinson_sigma,
    realized_sigma,
    subsampled_realized_sigma,
)

__all__ = [
    "WindowSpec",
    "effective_tau",
    "settlement_moments",
    "prob_up",
    "log_returns",
    "realized_sigma",
    "subsampled_realized_sigma",
    "ewma_sigma",
    "parkinson_sigma",
    "SettledWindow",
    "ScoredPoint",
    "ReliabilityCurve",
    "Verdict",
    "score_windows",
    "brier_score",
    "log_loss",
    "skill_score",
    "reliability_curve",
    "compare",
]
