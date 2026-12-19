"""Typed pricing refusals for SLA4OAI plan ingestion.

Refusals carry the plan, operation, metric, JSON pointer, and deterministic
reason code so callers and logs can report why a discovered plan was rejected.
"""

import dataclasses as dc
import typing as typ

from episodic.cost.primitives import CostAccountingError
from episodic.cost.sla4oai_document import json_pointer

if typ.TYPE_CHECKING:
    from episodic.cost.sla4oai_terms import PlanBinding

__all__ = ["Sla4OaiPricingError"]


@dc.dataclass(frozen=True, slots=True)
class _RefusalExtra:
    """Optional metric and explanatory detail for one pricing refusal."""

    metric: str | None = None
    detail: str | None = None


class Sla4OaiPricingError(CostAccountingError):
    """Raised when a plan cannot be priced exactly by today's engine.

    Attributes
    ----------
    plan : str
        Plan key that was being priced.
    path : str
        Bound OpenAPI path.
    method : str
        Bound lower-case HTTP method.
    operation : str
        ``METHOD path`` of the bound operation.
    metric : str
        Metric that failed, or ``"-"`` when no metric applies.
    pointer : str
        RFC 6901 JSON pointer into the plans document.
    reason : str
        Deterministic snake-case reason code.
    category : str
        Bounded refusal category, equal to ``reason``.
    """

    def __init__(
        self,
        *,
        binding: PlanBinding,
        reason: str,
        pointer: str,
        extra: _RefusalExtra | None = None,
    ) -> None:
        """Record the refusal location and reason in the message."""
        metric = None if extra is None else extra.metric
        detail = None if extra is None else extra.detail
        self.plan = binding.plan
        self.path = binding.path
        self.method = binding.method
        self.operation = f"{binding.method.upper()} {binding.path}"
        self.metric = metric if metric is not None else "-"
        self.pointer = pointer
        self.reason = reason
        self.category = reason
        message = detail if detail is not None else reason.replace("_", " ")
        super().__init__(
            f"SLA4OAI plan {binding.plan!r} cannot price {self.operation} for metric "
            f"{self.metric!r} at {pointer or '/'}: {message} ({reason})."
        )


def _refuse(
    binding: PlanBinding,
    *,
    reason: str,
    pointer: str,
    extra: _RefusalExtra | None = None,
) -> typ.NoReturn:
    """Raise the typed pricing refusal for one binding."""
    raise Sla4OaiPricingError(
        binding=binding,
        reason=reason,
        pointer=pointer,
        extra=extra,
    )


def _at(pointer: str, *tokens: str | int) -> str:
    """Append JSON pointer tokens to an existing pointer."""
    return f"{pointer}{json_pointer(*tokens)}"
