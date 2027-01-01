"""Fan-out adapters that deliver one snapshot or heartbeat to several adapters.

The log adapter and an external provider are both installed at composition,
so fan-out combines their per-adapter receipts into one combined receipt with
a fixed failure code. One adapter's failure does not stop later adapters.
"""

import dataclasses as dc
import uuid

from episodic.alerting.ports import (
    DeliveryReceipt,
    FindingSnapshot,
    HeartbeatCheck,
    HeartbeatPort,
    HeartbeatToken,
    OperationalAlertPort,
)


@dc.dataclass(frozen=True, slots=True)
class FanoutAlertAdapter:
    """Publish a finding snapshot to every configured alert adapter.

    Attributes
    ----------
    adapters : tuple[OperationalAlertPort, ...]
        Adapters that each receive every snapshot.
    provider : str
        Provider label placed on the combined receipt.
    """

    adapters: tuple[OperationalAlertPort, ...]
    provider: str = "fanout"

    def __post_init__(self) -> None:
        """Require at least one adapter and a non-empty provider label."""
        _validate_fanout(self.adapters, self.provider, noun="alerting")

    async def publish(
        self,
        snapshot: FindingSnapshot,
    ) -> DeliveryReceipt:
        """Publish the snapshot to every adapter and combine their receipts.

        Parameters
        ----------
        snapshot : FindingSnapshot
            Snapshot delivered unchanged to each adapter.

        Returns
        -------
        DeliveryReceipt
            Combined receipt carrying the first failed receipt's fixed code.
        """
        receipts: list[DeliveryReceipt] = []
        for adapter in self.adapters:
            try:
                receipts.append(await adapter.publish(snapshot))
            except Exception:  # ruff: ignore[catch-exception-or-base-exception] - one adapter must not starve the others
                receipts.append(
                    DeliveryReceipt(
                        provider=self.provider,
                        delivered=False,
                        failure="adapter_error",
                    )
                )
        return _combine_receipts(receipts, provider=self.provider)


@dc.dataclass(frozen=True, slots=True)
class FanoutHeartbeatAdapter:
    """Send heartbeat start and finish to every configured heartbeat adapter.

    Attributes
    ----------
    adapters : tuple[HeartbeatPort, ...]
        Adapters that each receive every heartbeat transition.
    provider : str
        Provider label placed on the combined receipt.
    """

    adapters: tuple[HeartbeatPort, ...]
    provider: str = "fanout"

    def __post_init__(self) -> None:
        """Require at least one adapter and a non-empty provider label."""
        _validate_fanout(self.adapters, self.provider, noun="heartbeat")

    async def begin(self, check: HeartbeatCheck) -> HeartbeatToken:
        """Start every heartbeat adapter and return a composite token.

        Parameters
        ----------
        check : HeartbeatCheck
            Heartbeat definition sent to each adapter.

        Returns
        -------
        HeartbeatToken
            Composite token carrying each child token and the combined start
            receipt.
        """
        tokens: list[HeartbeatToken] = []
        for adapter in self.adapters:
            try:
                tokens.append(await adapter.begin(check))
            except Exception:  # ruff: ignore[catch-exception-or-base-exception] - one adapter must not starve the others
                tokens.append(
                    HeartbeatToken(
                        name=check.name,
                        scope=check.scope,
                        check_in_id=uuid.uuid7(),
                        begin_receipt=DeliveryReceipt(
                            provider=self.provider,
                            delivered=False,
                            failure="adapter_error",
                        ),
                    )
                )
        return HeartbeatToken(
            name=check.name,
            scope=check.scope,
            check_in_id=uuid.uuid7(),
            begin_receipt=_combine_receipts(
                [token.begin_receipt for token in tokens],
                provider=self.provider,
            ),
            children=tuple(tokens),
        )

    async def finish(
        self,
        token: HeartbeatToken,
        *,
        succeeded: bool,
    ) -> DeliveryReceipt:
        """Finish every heartbeat adapter and combine their receipts.

        Parameters
        ----------
        token : HeartbeatToken
            Composite token returned by :meth:`begin`, or one shared token
            forwarded to every adapter when it has no children.
        succeeded : bool
            Whether the job outcome was successful.

        Returns
        -------
        DeliveryReceipt
            Combined receipt carrying the first failed receipt's fixed code.

        Raises
        ------
        ValueError
            If the token's child count does not match the adapter count.
        """
        children = token.children or tuple(token for _ in self.adapters)
        if len(children) != len(self.adapters):
            msg = "heartbeat token does not match the fan-out adapter count."
            raise ValueError(msg)
        receipts: list[DeliveryReceipt] = []
        for adapter, child in zip(self.adapters, children, strict=True):
            try:
                receipts.append(await adapter.finish(child, succeeded=succeeded))
            except Exception:  # ruff: ignore[catch-exception-or-base-exception] - one adapter must not starve the others
                receipts.append(
                    DeliveryReceipt(
                        provider=self.provider,
                        delivered=False,
                        failure="adapter_error",
                    )
                )
        return _combine_receipts(receipts, provider=self.provider)


def _validate_fanout(
    adapters: tuple[object, ...],
    provider: str,
    *,
    noun: str,
) -> None:
    """Require at least one adapter and a non-empty provider label."""
    if not adapters:
        msg = f"fan-out {noun} requires at least one adapter."
        raise ValueError(msg)
    if not provider:
        msg = "fan-out provider label must not be empty."
        raise ValueError(msg)


def _combine_receipts(
    receipts: list[DeliveryReceipt],
    *,
    provider: str,
) -> DeliveryReceipt:
    """Combine receipts, preserving the first fixed failure code."""
    for receipt in receipts:
        if not receipt.delivered:
            failure = receipt.failure or "delivery_failed"
            return DeliveryReceipt(
                provider=provider,
                delivered=False,
                failure=failure,
            )
    return DeliveryReceipt(provider=provider, delivered=True)


__all__ = [
    "FanoutAlertAdapter",
    "FanoutHeartbeatAdapter",
]
