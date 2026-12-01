"""Application policy for scheduling fresh generation work.

The creation service must refuse to persist a pending run that no launcher
could pick up, while still allowing a durable replay. The policy keeps that
decision in the application layer and lets creation-only tests supply a
permissive default.
"""

import dataclasses as dc
import typing as typ

if typ.TYPE_CHECKING:
    from episodic.generation.launcher import GenerationRunLauncher

__all__ = ["LauncherSchedulingPolicy", "SchedulingPolicy"]


@typ.runtime_checkable
class SchedulingPolicy(typ.Protocol):
    """Application policy for whether fresh work may be persisted."""

    def can_schedule(self) -> bool:
        """Return whether a launcher can pick up fresh work."""
        raise NotImplementedError


@dc.dataclass(frozen=True, slots=True)
class LauncherSchedulingPolicy:
    """Policy backed by the configured launcher port."""

    launcher: GenerationRunLauncher | None

    def can_schedule(self) -> bool:
        """Return whether a launcher is configured."""
        return self.launcher is not None
