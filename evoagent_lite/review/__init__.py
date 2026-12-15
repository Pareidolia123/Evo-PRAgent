from .gates import FindingGate
from .memory import MemoryManager
from .tools import ReviewTools, ToolError, ToolRegistry

__all__ = [
    "FindingGate",
    "MemoryManager",
    "ReviewConfig",
    "ReviewPipeline",
    "ReviewTools",
    "ToolError",
    "ToolRegistry",
]


def __getattr__(name: str):
    # Imported lazily because the pipeline imports the agents package, which
    # in turn imports review.tools; eager import here forms an import cycle.
    if name in ("ReviewConfig", "ReviewPipeline"):
        from . import pipeline

        return getattr(pipeline, name)
    raise AttributeError(name)
