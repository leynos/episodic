"""Plans-document builders for pricing-source discovery BDD scenarios.

These pure helpers render research-dialect plans documents used by the shared
discovery step support. Keeping them here keeps the shared step module under
the repository file-size limit while preserving its public re-exports.
"""

import json
import pathlib

_FIXTURES = pathlib.Path(__file__).parents[1] / "fixtures" / "sla4oai"
METERED_PLANS = (_FIXTURES / "metered-plans.yaml").read_bytes()
OPENAPI_PREFIX = (
    '{"openapi": "3.0.3", "info": {"title": "Pedante", "version": "1.0.0", "x-sla": '
)
OPENAPI_SUFFIX = (
    '}, "paths": {"/evaluations": {"post": {"responses": '
    '{"200": {"description": "Accepted"}}}}}}'
)


def openapi_document(reference: str) -> bytes:
    """Build an OpenAPI document whose info.x-sla names *reference*.

    Parameters
    ----------
    reference : str
        SLA4OAI plans reference stored under ``info.x-sla``.

    Returns
    -------
    bytes
        UTF-8 encoded OpenAPI 3.0.3 JSON document.
    """
    return (OPENAPI_PREFIX + json.dumps(reference) + OPENAPI_SUFFIX).encode("utf-8")


def included_quota_plans(plan: str) -> bytes:
    """Build a research-dialect document whose *plan* includes 20 requests.

    Parameters
    ----------
    plan : str
        Plan name included in the rendered ``plans`` mapping.

    Returns
    -------
    bytes
        UTF-8 encoded plans document whose quota includes 20 requests per
        second with an overage price.
    """
    return (
        "context:\n"
        "  id: pedante-service-plans\n"
        '  version: "0.10"\n'
        "  type: plans\n"
        "pricing:\n"
        "  currency: USD\n"
        "plans:\n"
        f"  {plan}:\n"
        "    quotas:\n"
        "      /evaluations:\n"
        "        post:\n"
        "          requests:\n"
        "            - max: 20\n"
        "              period: {amount: 1, unit: second}\n"
        "              cost:\n"
        "                overage:\n"
        "                  overage: 1\n"
        "                  cost: 0.01\n"
    ).encode()


def custom_pricing_plans() -> bytes:
    """Return the metered fixture republished with unsupported custom pricing.

    Returns
    -------
    bytes
        Metered fixture bytes with a ``pricing: {custom: true}`` block.
    """
    return METERED_PLANS.replace(
        b"    quotas:",
        b"    pricing:\r\n      custom: true\r\n      currency: USD\r\n    quotas:",
    )


def changed_price_plans(new_price: bytes) -> bytes:
    """Return the metered fixture with its request price replaced.

    Parameters
    ----------
    new_price : bytes
        Replacement decimal price bytes for ``cost``.

    Returns
    -------
    bytes
        Metered fixture bytes with the price replaced.
    """
    return METERED_PLANS.replace(b"cost: 0.01", b"cost: " + new_price)
