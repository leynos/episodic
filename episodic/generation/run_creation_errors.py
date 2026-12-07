"""Application errors for generation-run creation and access policy.

The classes live apart from the creation service so the episode-access policy
can raise ``EpisodeNotOwnedError`` without importing the service that also
depends on that policy.
"""

import uuid  # ruff: ignore[typing-only-standard-library-import]  # constructor signatures expose uuid.UUID.


class EpisodeRunCreationError(Exception):
    """Base class for episode regeneration creation failures."""


class EpisodeNotOwnedError(EpisodeRunCreationError):
    """Raised when the episode is absent or records no run for the actor."""

    def __init__(self, episode_id: uuid.UUID) -> None:
        """Record the concealed episode identifier."""
        super().__init__(f"episode is not available: {episode_id}")
        self.episode_id = episode_id


class RunPrerequisiteError(EpisodeRunCreationError):
    """Raised when an owned episode has no usable successful predecessor."""

    def __init__(self, episode_id: uuid.UUID) -> None:
        """Record the episode that cannot be regenerated yet."""
        super().__init__(
            f"episode has no successful generation run to reuse: {episode_id}"
        )
        self.episode_id = episode_id


class RunRequestConflictError(EpisodeRunCreationError):
    """Raised when a durable key is reused with different request meaning."""

    def __init__(self, episode_id: uuid.UUID) -> None:
        """Record the target episode whose durable key collided."""
        super().__init__(f"generation-run request conflicts for episode: {episode_id}")
        self.episode_id = episode_id


class RunScopeConflictError(EpisodeRunCreationError):
    """Raised when an ingestion key collides with a regeneration-scope run."""

    def __init__(self, episode_id: uuid.UUID) -> None:
        """Record the episode whose creation scopes collided."""
        super().__init__(
            f"generation-run creation scopes conflict for episode: {episode_id}"
        )
        self.episode_id = episode_id


class LauncherUnavailableError(EpisodeRunCreationError):
    """Raised when fresh work would be created without a launcher."""

    def __init__(self, episode_id: uuid.UUID) -> None:
        """Record the target episode that has no launcher to run the work."""
        super().__init__(f"generation launcher is not configured: {episode_id}")
        self.episode_id = episode_id


class RunSchedulingError(EpisodeRunCreationError):
    """Raised when a persisted run cannot be offered to the launcher."""

    def __init__(
        self,
        run_id: uuid.UUID,
        *,
        category: str,
        message: str,
    ) -> None:
        """Record the run, its bounded failure category, and the launcher detail."""
        super().__init__(message)
        self.run_id = run_id
        self.category = category


class LaunchFailureRecordingError(EpisodeRunCreationError):
    """Raised when a launch failure could not be recorded; the run stays pending."""

    def __init__(
        self,
        run_id: uuid.UUID,
        *,
        category: str,
        message: str,
    ) -> None:
        """Record the run, the original launch category, and the recording detail."""
        super().__init__(message)
        self.run_id = run_id
        self.category = category
