"""REST API adapters for Episodic.

This package exposes the Falcon application factory used by runtime adapters
and integration tests, along with the typed dependency contract consumed by
the inbound HTTP adapter.

Examples
--------
>>> from episodic.api import ApiDependencies, create_app
>>> from episodic.generation.episode_run_commands import RunOfferRegistry
>>> dependencies = ApiDependencies(
...     uow_factory=uow_factory, offers=RunOfferRegistry()
... )
>>> app = create_app(dependencies)  # doctest: +SKIP
"""

from .app import create_app
from .authorization import (
    AuthorizationContext,
    AuthorizationDecision,
    AuthorizationPort,
    PermitAll,
)
from .dependencies import ApiDependencies, ReadinessProbe, UnmappedErrorEmitter

__all__ = [
    "ApiDependencies",
    "AuthorizationContext",
    "AuthorizationDecision",
    "AuthorizationPort",
    "PermitAll",
    "ReadinessProbe",
    "UnmappedErrorEmitter",
    "create_app",
]
