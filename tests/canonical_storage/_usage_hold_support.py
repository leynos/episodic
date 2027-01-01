"""Explicit usage-hold fixtures for generation-run race tests."""

import typing as typ

from episodic.canonical.storage.usage_hold import SqlAlchemyUsageHolds


def holds_of(launcher: object) -> SqlAlchemyUsageHolds:
    """Return the SQLAlchemy usage-hold port wired into *launcher*.

    Parameters
    ----------
    launcher : object
        Launcher instance whose ``usage_holds`` field is inspected.

    Returns
    -------
    SqlAlchemyUsageHolds
        The hold port instance the launcher was constructed with.

    Raises
    ------
    TypeError
        If the launcher was not wired with SQLAlchemy usage holds.
    """
    holds = typ.cast("typ.Any", launcher).usage_holds
    if not isinstance(holds, SqlAlchemyUsageHolds):
        msg = "launcher was not wired with SQLAlchemy usage holds"
        raise TypeError(msg)
    return holds
