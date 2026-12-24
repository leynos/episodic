"""Persist source uploads across the database and object-store boundaries.

``register_upload`` runs three steps, each a transaction or an object-store call:
it commits a pending upload row, stores the bytes through ``ObjectStorePort``
(from ``episodic.canonical.object_store``) with the SHA-256 it has already
computed, then commits the row as ready. If storing or the ready commit fails,
the pending row remains for recovery, so a ready row always has its object. The
source-intake API resource in ``episodic.api.resources.source_intake`` calls it.
"""

import asyncio
import dataclasses as dc
import hashlib
import typing as typ

from episodic.logging import get_logger, log_info, log_warning
from episodic.observability import operation_span

from .source_intake_errors import UploadHashMismatchError, UploadSizeMismatchError
from .source_intake_runtime import SourceIntakeRuntime, source_intake_runtime
from .uploads import Upload, UploadState

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid

    from .object_store import ObjectStorePort, StoredObject
    from .source_intake_types import UploadBytesRequest
    from .unit_of_work_protocols import CanonicalUnitOfWork

    type UowFactory = cabc.Callable[[], CanonicalUnitOfWork]

_UPLOAD_STORAGE_PREFIX = "uploads"
logger = get_logger(__name__)


async def register_upload(
    uow_factory: UowFactory,
    object_store: ObjectStorePort,
    request: UploadBytesRequest,
    *,
    runtime: SourceIntakeRuntime | None = None,
) -> Upload:
    """Persist upload bytes after committing a recoverable pending row.

    Parameters
    ----------
    uow_factory : UowFactory
        Create a unit of work for each upload transaction.
    object_store : ObjectStorePort
        Store the upload payload.
    request : UploadBytesRequest
        Upload bytes and their declared metadata.
    runtime : SourceIntakeRuntime, optional
        Clock, identifier and observability providers for the operation.

    Returns
    -------
    Upload
        The committed upload in the ready state.
    """
    providers = source_intake_runtime(runtime)
    with operation_span(providers.tracer, "source_intake.upload.register") as span:
        payload_sha256 = hashlib.sha256(request.payload).hexdigest()
        _validate_declared_upload(request, payload_sha256)
        started_at = providers.monotonic_clock.monotonic_seconds()
        upload = _new_pending_upload(request, providers)
        await _commit_pending_upload(uow_factory, upload, providers)
        stored_upload = await _store_upload_bytes(
            object_store,
            _UploadStorageInput(
                ref=_UploadRef(id=upload.id, storage_key=upload.storage_key),
                request=request,
                precomputed_sha256=payload_sha256,
            ),
            providers,
        )
        ready_upload = await _commit_ready_upload(
            uow_factory, stored_upload, started_at, providers
        )
        _report_upload_ready(stored_upload, started_at, providers)
        span.set_attribute("outcome", "ready")
        return ready_upload


def _new_pending_upload(
    request: UploadBytesRequest,
    providers: SourceIntakeRuntime,
) -> Upload:
    """Build the pending row for a validated upload request."""
    upload_id = providers.uuid_factory()
    now = providers.clock()
    return Upload(
        id=upload_id,
        owner_principal_id=request.owner_principal_id,
        content_type=request.content_type,
        declared_size=request.declared_size,
        actual_size=None,
        declared_sha256=request.declared_sha256,
        content_hash=None,
        storage_key=f"{_UPLOAD_STORAGE_PREFIX}/{upload_id}",
        state=UploadState.PENDING,
        metadata=request.metadata,
        created_at=now,
        updated_at=now,
    )


def _report_upload_ready(
    stored_upload: _StoredUpload,
    started_at: float,
    providers: SourceIntakeRuntime,
) -> None:
    """Log and measure a committed ready upload."""
    log_info(
        logger,
        "source_intake_upload_ready upload_id=%s storage_key=%s actual_size=%s",
        stored_upload.ref.id,
        stored_upload.ref.storage_key,
        stored_upload.stored.size,
    )
    providers.metrics.increment_counter(
        "source_intake_upload_events_total",
        labels={"event": "ready"},
    )
    providers.metrics.observe_latency_ms(
        "source_intake_upload_register_latency_ms",
        (providers.monotonic_clock.monotonic_seconds() - started_at) * 1000,
        labels={"outcome": "ready"},
    )


async def _commit_pending_upload(
    uow_factory: UowFactory,
    upload: Upload,
    providers: SourceIntakeRuntime,
) -> None:
    """Commit a recoverable pending upload row."""
    with operation_span(
        providers.tracer, "source_intake.upload.commit_pending"
    ) as span:
        async with uow_factory() as uow:
            await uow.uploads.add(upload)
            await uow.commit()
        log_info(
            logger,
            (
                "source_intake_upload_pending upload_id=%s "
                "content_type=%s declared_size=%s"
            ),
            upload.id,
            upload.content_type,
            upload.declared_size,
        )
        providers.metrics.increment_counter(
            "source_intake_upload_events_total",
            labels={"event": "pending_committed"},
        )
        span.set_attribute("outcome", "pending_committed")


@dc.dataclass(frozen=True, slots=True)
class _UploadRef:
    """Identify one upload row and its object-store key."""

    id: uuid.UUID
    storage_key: str


@dc.dataclass(frozen=True, slots=True)
class _StoredUpload:
    """Pair an upload reference with the object-store result."""

    ref: _UploadRef
    stored: StoredObject


@dc.dataclass(frozen=True, slots=True)
class _UploadStorageInput:
    """Bundle the inputs needed to store one upload's bytes."""

    ref: _UploadRef
    request: UploadBytesRequest
    precomputed_sha256: str


async def _store_upload_bytes(
    object_store: ObjectStorePort,
    storage_input: _UploadStorageInput,
    providers: SourceIntakeRuntime,
) -> _StoredUpload:
    """Store upload bytes through the object-store port."""
    with operation_span(providers.tracer, "source_intake.object_store.put") as span:
        stored = await object_store.put(
            storage_input.ref.storage_key,
            _single_chunk_stream(storage_input.request.payload),
            max_bytes=storage_input.request.max_bytes,
            precomputed_sha256=storage_input.precomputed_sha256,
        )
        log_info(
            logger,
            (
                "source_intake_upload_stored upload_id=%s storage_key=%s "
                "actual_size=%s content_hash=%s"
            ),
            storage_input.ref.id,
            storage_input.ref.storage_key,
            stored.size,
            f"sha256:{stored.sha256}",
        )
        providers.metrics.increment_counter(
            "source_intake_upload_events_total",
            labels={"event": "object_stored"},
        )
        span.set_attribute("outcome", "object_stored")
        return _StoredUpload(ref=storage_input.ref, stored=stored)


async def _commit_ready_upload(
    uow_factory: UowFactory,
    stored_upload: _StoredUpload,
    started_at: float,
    providers: SourceIntakeRuntime,
) -> Upload:
    """Mark a stored upload ready or preserve recovery signals on failure."""
    with operation_span(providers.tracer, "source_intake.upload.commit_ready") as span:
        upload_id = stored_upload.ref.id
        storage_key = stored_upload.ref.storage_key
        stored = stored_upload.stored
        async with uow_factory() as uow:
            ready_upload = await uow.uploads.mark_ready(
                upload_id,
                content_hash=f"sha256:{stored.sha256}",
                actual_size=stored.size,
            )
            try:
                await uow.commit()
            except Exception:
                span.set_attribute("outcome", "ready_commit_failed")
                log_warning(
                    logger,
                    (
                        "source_intake_upload_ready_commit_failed upload_id=%s "
                        "storage_key=%s actual_size=%s"
                    ),
                    upload_id,
                    storage_key,
                    stored.size,
                    exc_info=True,
                )
                providers.metrics.increment_counter(
                    "source_intake_upload_events_total",
                    labels={"event": "ready_commit_failed"},
                )
                providers.metrics.observe_latency_ms(
                    "source_intake_upload_register_latency_ms",
                    (providers.monotonic_clock.monotonic_seconds() - started_at) * 1000,
                    labels={"outcome": "ready_commit_failed"},
                )
                raise
        span.set_attribute("outcome", "ready")
        return ready_upload


def _validate_declared_upload(
    request: UploadBytesRequest,
    payload_sha256: str | None = None,
) -> None:
    """Check client-declared size and hash against the supplied payload."""
    actual_size = len(request.payload)
    if actual_size != request.declared_size:
        raise UploadSizeMismatchError(str(request.declared_size))
    if request.declared_sha256 is None:
        return
    actual_hash = payload_sha256 or hashlib.sha256(request.payload).hexdigest()
    if request.declared_sha256 != actual_hash:
        raise UploadHashMismatchError(request.declared_sha256)


async def _single_chunk_stream(payload: bytes) -> cabc.AsyncIterator[bytes]:
    """Yield a bytes payload through the object-store streaming port."""
    await asyncio.sleep(0)
    yield payload
