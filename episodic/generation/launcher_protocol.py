"""The scheduling port implemented by generation-run launchers.

Kept apart from :mod:`episodic.generation.launcher` so the concrete launcher
module stays inside the module-size limit and API layers can depend on the
narrow scheduling contract alone.
"""

import typing as typ

if typ.TYPE_CHECKING:
    import uuid

__all__ = ["GenerationRunLauncher"]


class GenerationRunLauncher(typ.Protocol):
    """Port for scheduling asynchronous generation-run execution."""

    async def launch(self, run_id: uuid.UUID) -> None:
        """Schedule generation for one run."""
        ...
