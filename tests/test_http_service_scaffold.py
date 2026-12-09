"""Tests for HTTP service dependency validation."""

import asyncio
import typing as typ

import pytest

import tests.test_http_service_scaffold_support as scaffold_support
from episodic.generation.episode_run_commands import RunOfferRegistry

if typ.TYPE_CHECKING:
    from episodic.api.dependencies import (
        ReadinessProbe as ReadinessProbeType,
    )
    from episodic.api.dependencies import (
        UnmappedErrorEmitter,
    )
    from episodic.api.types import UowFactory


def test_api_dependencies_require_callable_uow_factory() -> None:
    """Reject dependency objects without a canonical unit-of-work factory."""
    from episodic.api import ApiDependencies

    with pytest.raises(TypeError, match="uow_factory"):
        ApiDependencies(
            offers=RunOfferRegistry(), uow_factory=typ.cast("UowFactory", None)
        )


def test_api_dependencies_require_authorization_port() -> None:
    """Reject authorization dependencies that do not implement the port."""
    from episodic.api import ApiDependencies

    with pytest.raises(TypeError, match="authorization"):
        ApiDependencies(
            offers=RunOfferRegistry(),
            uow_factory=scaffold_support.unexpected_uow_factory,
            authorization=typ.cast("typ.Any", object()),
        )


def test_api_dependencies_require_callable_unmapped_error_emitter() -> None:
    """Reject non-callable error emitters at the dependency boundary."""
    from episodic.api import ApiDependencies

    with pytest.raises(TypeError, match="unmapped_error_emitter"):
        ApiDependencies(
            offers=RunOfferRegistry(),
            uow_factory=scaffold_support.unexpected_uow_factory,
            unmapped_error_emitter=typ.cast("typ.Any", object()),
        )


def test_api_dependencies_reject_async_unmapped_error_emitters() -> None:
    """Reject asynchronous emitters that the synchronous mapper cannot await."""
    from episodic.api import ApiDependencies

    async def async_emitter(
        _template: str,
        *_args: object,
        exc_info: object | None = None,
    ) -> None:
        """Stand in for a coroutine function supplied as the logging port."""
        await asyncio.sleep(0)
        del exc_info

    class AsyncEmitter:
        """Stand in for an object whose call method is a coroutine."""

        async def __call__(
            self,
            _template: str,
            *_args: object,
            exc_info: object | None = None,
        ) -> None:
            """Stand in for an asynchronous callable object."""
            await asyncio.sleep(0)
            del exc_info

    for emitter in (async_emitter, AsyncEmitter()):
        with pytest.raises(TypeError, match="synchronous callable"):
            ApiDependencies(
                offers=RunOfferRegistry(),
                uow_factory=scaffold_support.unexpected_uow_factory,
                unmapped_error_emitter=typ.cast("UnmappedErrorEmitter", emitter),
            )


def test_readiness_probe_requires_async_check() -> None:
    """Reject sync readiness callbacks that would fail when awaited."""
    from episodic.api import ReadinessProbe

    def check_database() -> bool:
        """Return a healthy result from a synchronous check.

        Returns
        -------
        bool
            Always ``True``.
        """
        return True

    with pytest.raises(TypeError, match="async callable"):
        ReadinessProbe(
            name="database",
            check=typ.cast("typ.Any", check_database),
        )


def test_api_dependencies_validate_readiness_probe_entries() -> None:
    """Reject malformed readiness probe objects at dependency construction."""
    from episodic.api import ApiDependencies

    async def check_database() -> bool:
        """Yield to the event loop, then report a healthy result.

        Returns
        -------
        bool
            Always ``True``.
        """
        await asyncio.sleep(0)
        return True

    invalid_probe = typ.cast(
        "object",
        type(
            "_InvalidProbe",
            (),
            {"name": "database", "check": lambda: True},
        )(),
    )
    nameless_probe = typ.cast(
        "object",
        type("_NamelessProbe", (), {"check": check_database})(),
    )
    checkless_probe = typ.cast(
        "object",
        type("_ChecklessProbe", (), {"name": "database"})(),
    )

    with pytest.raises(TypeError, match="async callable"):
        ApiDependencies(
            offers=RunOfferRegistry(),
            uow_factory=scaffold_support.unexpected_uow_factory,
            readiness_probes=(typ.cast("ReadinessProbeType", invalid_probe),),
        )

    with pytest.raises(TypeError, match="string name"):
        ApiDependencies(
            offers=RunOfferRegistry(),
            uow_factory=scaffold_support.unexpected_uow_factory,
            readiness_probes=(typ.cast("ReadinessProbeType", nameless_probe),),
        )

    with pytest.raises(
        TypeError,
        match=r"readiness_probes entries check must be callable",
    ):
        ApiDependencies(
            offers=RunOfferRegistry(),
            uow_factory=scaffold_support.unexpected_uow_factory,
            readiness_probes=(typ.cast("ReadinessProbeType", checkless_probe),),
        )
