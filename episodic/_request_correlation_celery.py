"""Celery request-correlation propagation setup.

:func:`configure_celery_correlation` delegates to the upstream
``_configure_celery_correlation`` hook re-exported by
:mod:`episodic._request_correlation_backend`. Callers reach it through the
public facade :mod:`episodic.request_correlation`.
"""

import typing as typ

from episodic._request_correlation_backend import _configure_celery_correlation

if typ.TYPE_CHECKING:
    from celery import Celery


def configure_celery_correlation(app: Celery) -> Celery:
    """Configure Celery correlation propagation for one application.

    Parameters
    ----------
    app : Celery
        Celery application to configure.

    Returns
    -------
    Celery
        The configured application.
    """
    _configure_celery_correlation(app)
    return app
