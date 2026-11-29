"""Wire representations for generation runs, events, and checkpoints.

These serializers live apart from the catalogue serializers because they
share one server-owned concern: the run's configuration marker is stripped
before it reaches a client, and the event and checkpoint shapes carry the
run's review provenance.
"""

import typing as typ

from episodic.generation.run_creation import client_configuration

if typ.TYPE_CHECKING:
    import datetime as dt

    from episodic.canonical.domain import Checkpoint, GenerationEvent, GenerationRun

__all__ = [
    "serialize_generation_checkpoint",
    "serialize_generation_event",
    "serialize_generation_run",
]


def _isoformat_or_none(value: dt.datetime | None) -> str | None:
    """Serialize an optional timestamp."""
    return None if value is None else value.isoformat()


def _enum_value_or_none(value: object) -> str | None:
    """Serialize an optional string enum member."""
    return None if value is None else typ.cast("typ.Any", value).value


def serialize_generation_run(run: GenerationRun) -> dict[str, typ.Any]:
    """Serialize a generation-run polling resource."""
    return {
        "id": str(run.id),
        "episode_id": str(run.episode_id),
        "source_bundle_id": str(run.source_bundle_id),
        "actor": run.actor,
        "status": run.status.value,
        "current_node": run.current_node,
        "budget_snapshot": run.budget_snapshot,
        "configuration": client_configuration(run.configuration),
        "quality_mode": run.quality_mode.value,
        "qa_status": None if run.qa_status is None else run.qa_status.value,
        "skip_qa_rationale": run.skip_qa_rationale,
        "error_message": run.error_message,
        "error_category": run.error_category,
        "started_at": _isoformat_or_none(run.started_at),
        "ended_at": _isoformat_or_none(run.ended_at),
        "created_at": run.created_at.isoformat(),
        "updated_at": run.updated_at.isoformat(),
    }


def serialize_generation_checkpoint(checkpoint: Checkpoint) -> dict[str, typ.Any]:
    """Serialize a resolved review checkpoint."""
    return {
        "id": str(checkpoint.id),
        "generation_run_id": str(checkpoint.generation_run_id),
        "node": checkpoint.node,
        "prompt": checkpoint.prompt,
        "options": list(checkpoint.options),
        "status": checkpoint.status.value,
        "created_at": checkpoint.created_at.isoformat(),
        "responded_at": _isoformat_or_none(checkpoint.responded_at),
        "responded_by": checkpoint.responded_by,
        "response_action": _enum_value_or_none(checkpoint.response_action),
        "response_payload": checkpoint.response_payload,
    }


def serialize_generation_event(event: GenerationEvent) -> dict[str, typ.Any]:
    """Serialize one append-only generation event."""
    return {
        "id": str(event.id),
        "generation_run_id": str(event.generation_run_id),
        "seq": int(event.seq),
        "kind": event.kind,
        "payload": event.payload,
        "occurred_at": event.occurred_at.isoformat(),
        "created_at": event.created_at.isoformat(),
    }
