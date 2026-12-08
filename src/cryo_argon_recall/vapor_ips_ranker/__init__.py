"""IPS propensity debiasing, shifted LogSumExp/Softmax, and batch-invariant scoring subpackage."""

from .contracts import (
    BatchScoreItem,
    BatchScoreOutput,
    RankCandidateInput,
    RankedTankScore,
    RankerDiagnostics,
)
from .service import (
    VaporIpsRankerService,
    decimal_logsumexp_oracle,
    decimal_softmax_oracle,
    stable_logsumexp,
    stable_softmax,
)

__all__ = [
    "BatchScoreItem",
    "BatchScoreOutput",
    "RankCandidateInput",
    "RankedTankScore",
    "RankerDiagnostics",
    "VaporIpsRankerService",
    "decimal_logsumexp_oracle",
    "decimal_softmax_oracle",
    "stable_logsumexp",
    "stable_softmax",
]
