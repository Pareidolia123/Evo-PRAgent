"""EvoAgent Lite: a dependency-free multi-agent code review and evolution demo."""

from .evolution import (
    ArtifactEvolutionEngine,
    EvolutionEngine,
    PolicyEvolutionEngine,
    ProposalGenerator,
    ReplayCase,
    evaluate_policy,
    evaluate_strategy,
)
from .infrastructure.sqlite_store import Store
from .review import ReviewConfig, ReviewPipeline
from .runtime import BudgetPaused, RepoVersionConflict, RunConflict

__all__ = [
    "ArtifactEvolutionEngine",
    "BudgetPaused",
    "EvolutionEngine",
    "PolicyEvolutionEngine",
    "ProposalGenerator",
    "ReplayCase",
    "RepoVersionConflict",
    "ReviewConfig",
    "ReviewPipeline",
    "RunConflict",
    "Store",
    "evaluate_policy",
    "evaluate_strategy",
]

__version__ = "0.2.0"
