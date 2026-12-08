"""Façade re-exporting binding services from focused sub-modules.

All callers should import exclusively from this façade or from
``reference_documents.services`` / ``reference_documents.__init__``.
"""

from ._binding_creation import create_reference_binding
from ._binding_queries import (
    get_reference_binding,
    list_reference_bindings,
    list_reference_bindings_paged,
)

__all__: tuple[str, ...] = (
    "create_reference_binding",
    "get_reference_binding",
    "list_reference_bindings",
    "list_reference_bindings_paged",
)
