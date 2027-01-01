"""Unit tests for the alerting and heartbeat fan-out adapters."""

import dataclasses as dc
import datetime as dt
import uuid

import pytest

from episodic.alerting.fanout import (
    FanoutAlertAdapter,
    FanoutHeartbeatAdapter,
)
from episodic.alerting.ports import (
    DeliveryReceipt,
    FindingSnapshot,
    HeartbeatCheck,
    HeartbeatToken,
)

NOW = dt.datetime(2026, 12, 18, 10, 0, tzinfo=dt.UTC)
SNAPSHOT = FindingSnapshot(
    source="probe", scope="production", evaluated_at=NOW, findings=()
)
CHECK = HeartbeatCheck(
    name="probe",
    scope="production",
    schedule="*/5 * * * *",
    grace_period=dt.timedelta(minutes=2),
    max_runtime=dt.timedelta(minutes=5),
)


class _Alert:
    """Alert adapter double that records deliveries or fails as configured."""

    def __init__(
        self,
        *,
        receipt: DeliveryReceipt | None = None,
        error: Exception | None = None,
        published: list[FindingSnapshot] | None = None,
    ) -> None:
        """Configure one adapter's delivery behaviour."""
        self._receipt = receipt
        self._error = error
        self.published = [] if published is None else published

    async def publish(self, snapshot: FindingSnapshot) -> DeliveryReceipt:
        """Record the snapshot, then return or raise the configured outcome."""
        self.published.append(snapshot)
        if self._error is not None:
            raise self._error
        if self._receipt is not None:
            return self._receipt
        return DeliveryReceipt(provider="child", delivered=True)


class _Heartbeat:
    """Heartbeat adapter double that records transitions or fails as configured."""

    def __init__(
        self,
        *,
        begin_receipt: DeliveryReceipt | None = None,
        finish_receipt: DeliveryReceipt | None = None,
        begin_error: Exception | None = None,
        finish_error: Exception | None = None,
    ) -> None:
        """Configure one adapter's begin and finish behaviour."""
        self._begin_receipt = begin_receipt
        self._finish_receipt = finish_receipt
        self._begin_error = begin_error
        self._finish_error = finish_error
        self.begins: list[HeartbeatCheck] = []
        self.finishes: list[tuple[HeartbeatToken, bool]] = []

    async def begin(self, check: HeartbeatCheck) -> HeartbeatToken:
        """Record the start check-in, then return or raise the configured outcome."""
        self.begins.append(check)
        if self._begin_error is not None:
            raise self._begin_error
        receipt = self._begin_receipt or DeliveryReceipt(
            provider="child", delivered=True
        )
        return HeartbeatToken(
            name=check.name,
            scope=check.scope,
            check_in_id=uuid.uuid7(),
            begin_receipt=receipt,
        )

    async def finish(
        self,
        token: HeartbeatToken,
        *,
        succeeded: bool,
    ) -> DeliveryReceipt:
        """Record the finish check-in, then return or raise the configured outcome."""
        self.finishes.append((token, succeeded))
        if self._finish_error is not None:
            raise self._finish_error
        if self._finish_receipt is not None:
            return self._finish_receipt
        return DeliveryReceipt(provider="child", delivered=True)


@pytest.mark.parametrize("provider", ["fanout", ""], ids=["provider", "empty-provider"])
def test_fanout_rejects_no_adapters(provider: str) -> None:
    """Both fan-out adapter kinds require at least one adapter."""
    with pytest.raises(ValueError, match="requires at least one adapter"):
        FanoutAlertAdapter(adapters=(), provider=provider)
    with pytest.raises(ValueError, match="requires at least one adapter"):
        FanoutHeartbeatAdapter(adapters=(), provider=provider)


def test_fanout_rejects_an_empty_provider_label() -> None:
    """Both fan-out adapter kinds require a non-empty provider label."""
    alert = FaultAlert()
    heartbeat = FaultHeartbeat()
    with pytest.raises(ValueError, match="provider label must not be empty"):
        FanoutAlertAdapter(adapters=(alert,), provider="")
    with pytest.raises(ValueError, match="provider label must not be empty"):
        FanoutHeartbeatAdapter(adapters=(heartbeat,), provider="")


class FaultAlert(_Alert):
    """A raising alert adapter with no recorded snapshots."""

    def __init__(self) -> None:
        """Fail every delivery."""
        super().__init__(error=RuntimeError("child refused"))


class FaultHeartbeat(_Heartbeat):
    """A raising heartbeat adapter."""

    def __init__(self) -> None:
        """Fail every transition."""
        super().__init__(begin_error=RuntimeError("begin refused"))


@pytest.mark.asyncio
async def test_fanout_alert_delivers_later_adapters_after_a_raising_child() -> None:
    """A raising child records adapter_error and later children still deliver."""
    first = _Alert()
    raising = _Alert(error=RuntimeError("provider outage"))
    last = _Alert()
    fanout = FanoutAlertAdapter(adapters=(first, raising, last))

    receipt = await fanout.publish(SNAPSHOT)

    assert receipt == DeliveryReceipt(
        provider="fanout", delivered=False, failure="adapter_error"
    ), receipt
    assert first.published == [SNAPSHOT], first.published
    assert raising.published == [SNAPSHOT], raising.published
    assert last.published == [SNAPSHOT], last.published


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failed_receipt", "expected_failure"),
    [
        (
            DeliveryReceipt(provider="child", delivered=False, failure="http_500"),
            "http_500",
        ),
        (DeliveryReceipt(provider="child", delivered=False), "delivery_failed"),
    ],
    ids=["fixed-code", "missing-code"],
)
async def test_fanout_alert_preserves_the_first_failure_code(
    failed_receipt: DeliveryReceipt,
    expected_failure: str,
) -> None:
    """The combined receipt carries the first failed child's fixed code."""
    first = _Alert()
    failing = _Alert(receipt=failed_receipt)
    second_failing = _Alert(
        receipt=DeliveryReceipt(provider="child", delivered=False, failure="timeout")
    )
    late = _Alert()
    fanout = FanoutAlertAdapter(adapters=(first, failing, second_failing, late))

    receipt = await fanout.publish(SNAPSHOT)

    assert receipt == DeliveryReceipt(
        provider="fanout", delivered=False, failure=expected_failure
    ), receipt
    assert late.published == [SNAPSHOT], "later adapters still receive the snapshot"


@pytest.mark.asyncio
async def test_fanout_alert_reports_delivery_when_every_child_delivers() -> None:
    """The combined receipt is delivered when every child acknowledged."""
    fanout = FanoutAlertAdapter(adapters=(_Alert(), _Alert()))

    receipt = await fanout.publish(SNAPSHOT)

    assert receipt == DeliveryReceipt(provider="fanout", delivered=True), receipt


@pytest.mark.asyncio
async def test_fanout_heartbeat_begin_and_finish_survive_raising_children() -> None:
    """A raising begin child is recorded and finish delivers to every child."""
    good = _Heartbeat()
    begin_faulty = _Heartbeat(begin_error=RuntimeError("begin refused"))
    finish_faulty = _Heartbeat(finish_error=RuntimeError("finish refused"))
    last = _Heartbeat()
    fanout = FanoutHeartbeatAdapter(adapters=(good, begin_faulty, finish_faulty, last))

    token = await fanout.begin(CHECK)

    assert token.begin_receipt == DeliveryReceipt(
        provider="fanout", delivered=False, failure="adapter_error"
    ), token.begin_receipt
    assert len(token.children) == 4, token.children
    assert next(child.begin_receipt for child in token.children).delivered is True, (
        "the healthy child must deliver"
    )
    assert good.begins == [CHECK], good.begins
    assert last.begins == [CHECK], last.begins

    receipt = await fanout.finish(token, succeeded=True)

    assert receipt == DeliveryReceipt(
        provider="fanout", delivered=False, failure="adapter_error"
    ), receipt
    assert [child for child, _ in good.finishes] == [token.children[0]], good.finishes
    assert [child for child, _ in last.finishes] == [token.children[3]], last.finishes
    assert [child for child, _ in finish_faulty.finishes] == [token.children[2]], (
        finish_faulty.finishes
    )


@pytest.mark.asyncio
async def test_fanout_heartbeat_finish_rejects_mismatched_child_count() -> None:
    """A token whose children do not match the adapter count is refused."""
    fanout = FanoutHeartbeatAdapter(adapters=(_Heartbeat(), _Heartbeat()))
    token = HeartbeatToken(
        name=CHECK.name,
        scope=CHECK.scope,
        check_in_id=uuid.uuid7(),
        begin_receipt=DeliveryReceipt(provider="fanout", delivered=True),
        children=(
            HeartbeatToken(
                name=CHECK.name,
                scope=CHECK.scope,
                check_in_id=uuid.uuid7(),
                begin_receipt=DeliveryReceipt(provider="child", delivered=True),
            ),
        ),
    )

    with pytest.raises(ValueError, match="does not match the fan-out adapter count"):
        await fanout.finish(token, succeeded=False)


@pytest.mark.asyncio
async def test_fanout_heartbeat_finish_uses_one_token_without_children() -> None:
    """A token without children is forwarded unchanged to every child adapter."""
    children = (_Heartbeat(), _Heartbeat())
    fanout = FanoutHeartbeatAdapter(adapters=children)
    shared = HeartbeatToken(
        name=CHECK.name,
        scope=CHECK.scope,
        check_in_id=uuid.uuid7(),
        begin_receipt=DeliveryReceipt(provider="fanout", delivered=True),
    )

    receipt = await fanout.finish(shared, succeeded=False)

    assert receipt == DeliveryReceipt(provider="fanout", delivered=True), receipt
    assert dc.replace(shared, children=()) == shared, "the token must be unchanged"
    for child in children:
        assert child.finishes == [(shared, False)], child.finishes
