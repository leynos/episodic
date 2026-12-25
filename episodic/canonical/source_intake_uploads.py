"""Persist source uploads across the database and object-store boundaries.

``register_upload`` runs three steps, each a transaction or an object-store call:
it commits a pending upload row, stores the bytes through ``ObjectStorePort``
(from ``episodic.canonical.object_store``) with the SHA-256 it has already
computed, then commits the row as ready. If storing or the ready commit fails,
the pending row remains for recovery, so a ready row always has its object.
Each step has its own span, and ``UploadObserver`` reports its result. The
source-intake API resource in ``episodic.api.resources.source_intake`` calls it.
"""

import asyncio
import functools
import hashlib
import typing as typ

from episodic.observability import operation_span

from .source_intake_errors import UploadHashMismatchError, UploadSizeMismatchError
from .source_intake_runtime import SourceIntakeRuntime, source_intake_runtime
from .source_intake_upload_observation import UploadObserver
from .uploads import Upload, UploadState

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid

    from .object_store import ObjectStorePort, StoredObject
    from .source_intake_types import UploadBytesRequest
    from .unit_of_work_protocols import CanonicalUnitOfWork

    type UowFactory = cabc.Callable[[], CanonicalUnitOfWork]

_UPLOAD_STORAGE_PREFIX = "uploads"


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
        observer = UploadObserver(
            providers, started_at=providers.monotonic_clock.monotonic_seconds()
        )
        upload = _new_pending_upload(request, providers)
        with operation_span(
            providers.tracer, "source_intake.upload.commit_pending"
        ) as phase:
            await _commit_pending_upload(uow_factory, upload)
            observer.pending_committed(phase, upload)
        with operation_span(
            providers.tracer, "source_intake.object_store.put"
        ) as phase:
            stored = await _store_upload_bytes(
                object_store, upload.storage_key, request, payload_sha256
            )
            observer.object_stored(phase, upload, stored)
        with operation_span(
            providers.tracer, "source_intake.upload.commit_ready"
        ) as phase:
            ready_upload = await _commit_ready_upload(
                uow_factory,
                upload.id,
                stored,
                functools.partial(observer.ready_commit_failed, phase, upload, stored),
            )
            phase.set_attribute("outcome", "ready")
        observer.registered(span, upload, stored)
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


async def _commit_pending_upload(uow_factory: UowFactory, upload: Upload) -> None:
    """Commit a recoverable pending upload row."""
    async with uow_factory() as uow:
        await uow.uploads.add(upload)
        await uow.commit()


async def _store_upload_bytes(
    object_store: ObjectStorePort,
    storage_key: str,
    request: UploadBytesRequest,
    precomputed_sha256: str,
) -> StoredObject:
    """Store upload bytes through the object-store port."""
    return await object_store.put(
        storage_key,
        _single_chunk_stream(request.payload),
        max_bytes=request.max_bytes,
        precomputed_sha256=precomputed_sha256,
    )


async def _commit_ready_upload(
    uow_factory: UowFactory,
    upload_id: uuid.UUID,
    stored: StoredObject,
    on_commit_failure: cabc.Callable[[], None],
) -> Upload:
    """Mark a stored upload ready, leaving it pending if the commit fails."""
    async with uow_factory() as uow:
        ready_upload = await uow.uploads.mark_ready(
            upload_id,
            content_hash=f"sha256:{stored.sha256}",
            actual_size=stored.size,
        )
        try:
            await uow.commit()
        except Exception:
            on_commit_failure()
            raise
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
