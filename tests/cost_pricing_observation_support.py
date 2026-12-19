"""Expected bounded labels for pricing-discovery observability tests."""


def expected_labels(
    outcome: str,
    *,
    binding: str | None = None,
    failure_category: str | None = None,
) -> dict[str, str]:
    """Return the bounded labels an operation outcome should emit."""
    labels = {"outcome": outcome}
    if binding is not None:
        labels["binding"] = binding
    if failure_category is not None:
        labels["failure_category"] = failure_category
    return labels


def expected_attributes(
    operation: str,
    *,
    outcome: str,
    binding: str | None = None,
    failure_category: str | None = None,
) -> dict[str, str]:
    """Return the bounded span attributes an operation outcome should emit."""
    return {
        "operation": operation,
        **expected_labels(
            outcome,
            binding=binding,
            failure_category=failure_category,
        ),
    }
