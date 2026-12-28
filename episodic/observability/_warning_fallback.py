"""Best-effort standard-error fallback for failed warning sinks.

Adapters that cannot deliver a warning through the logging port call
:func:`write_warning_fallback` with a fixed, credential-free marker. The helper
never raises, so diagnostic delivery cannot replace the canonical HTTP
response.
"""

import sys


def write_warning_fallback(marker: str) -> None:
    """Write one fixed marker to standard error without raising.

    Parameters
    ----------
    marker : str
        Fixed, credential-free text to write to ``sys.stderr``.

    Notes
    -----
    The helper returns without raising even when standard error is unavailable
    or rejects the write or flush.
    """
    stream = sys.stderr
    if stream is None:
        return
    try:
        stream.write(marker)
        stream.flush()
    except Exception:  # ruff: ignore[catch-exception-or-base-exception]  # Fallback diagnostics must not replace the canonical response.
        return
