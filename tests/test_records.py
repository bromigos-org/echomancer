"""Typed records: the rules and the service, over the in-memory store.

Each test names the rule it proves: a source quote is required, a correction
keeps the original, a contradiction is opened instead of replacing a
confirmed record, corrected and rejected records drop out of reads unless
history is asked for, and nothing crosses a tenant or a space.
"""

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Literal

import pytest
from pydantic import ValidationError

from echomancer.models import (
    ContradictionDetector,
    ContradictionKind,
    ContradictionListRequest,
    ContradictionOutcome,
    ContradictionResolveRequest,
    ContradictionState,
    MemoryScope,
    MemoryVisibility,
    RecordContradiction,
    RecordCorrectRequest,
    RecordCreateRequest,
    RecordExportRequest,
    RecordGetRequest,
    RecordKind,
    RecordListRequest,
    RecordSource,
    RecordStatus,
    RecordStatusChange,
    RecordStatusRequest,
    RecordValue,
    ResolutionSource,
    TypedRecord,
)
from echomancer.record_store import InMemoryRecordStore
from echomancer.records import (
    ContradictionResolution,
    JudgedContradiction,
    RecordConflictError,
    RecordNotFoundError,
    RecordRequestError,
    RecordService,
    StoredContradiction,
    StoredRecord,
    default_contradiction_kind,
    export_filename,
    fuse_record_rankings,
    open_pair_key,
    record_as_of,
    render_record_line,
    rule_contradiction,
    status_at,
    validity_overlaps,
    value_key,
)

type InitialStatus = Literal[RecordStatus.PROPOSED, RecordStatus.CONFIRMED]

_START = datetime(2026, 11, 1, 9, 0, tzinfo=UTC)


@dataclass(slots=True)
class TickingClock:
    """Each call is one minute after the previous one."""

    now: datetime = _START
    calls: int = 0

    def __call__(self) -> datetime:
        self.calls += 1
        return self.now + timedelta(minutes=self.calls)


@dataclass(slots=True)
class FakeJudge:
    verdicts: list[JudgedContradiction] = field(default_factory=list)
    fail: bool = False
    calls: list[tuple[str, list[str]]] = field(default_factory=list)

    async def judge(
        self,
        new: TypedRecord,
        candidates: Sequence[TypedRecord],
    ) -> list[JudgedContradiction]:
        self.calls.append((new.record_id, [c.record_id for c in candidates]))
        if self.fail:
            message = "model endpoint down"
            raise RuntimeError(message)
        return list(self.verdicts)


def _scope(
    *,
    tenant_id: str = "example-co",
    space_id: str = "records",
    user_id: str = "owner",
) -> MemoryScope:
    return MemoryScope(
        tenant_id=tenant_id,
        space_id=space_id,
        agent_id="lead",
        session_id="session-1",
        user_id=user_id,
        visibility=MemoryVisibility.TENANT,
    )


def _source(quote: str = "We agreed the refund window is 30 days.") -> RecordSource:
    return RecordSource(
        uri="meeting://example-co/2026-10-30",
        quote=quote,
        span="00:12:31-00:12:58",
        author="founder",
        captured_at="2026-10-30T17:00:00+00:00",
    )


def _create(  # noqa: PLR0913 - one argument per record field the tests vary.
    *,
    scope: MemoryScope | None = None,
    kind: RecordKind = RecordKind.POLICY,
    subject: str = "example-co",
    attribute: str | None = "refund_window",
    statement: str = "Refunds are accepted within 30 days.",
    value: RecordValue | None = None,
    valid_from: str | None = None,
    valid_to: str | None = None,
    status: InitialStatus = RecordStatus.PROPOSED,
    source: RecordSource | None = None,
) -> RecordCreateRequest:
    return RecordCreateRequest(
        scope=scope or _scope(),
        kind=kind,
        subject=subject,
        attribute=attribute,
        statement=statement,
        value=value if value is not None else RecordValue(value=30, unit="days"),
        source=source or _source(),
        valid_from=valid_from,
        valid_to=valid_to,
        status=status,
        reason="stated by the founder in the weekly meeting",
    )


def _service(
    store: InMemoryRecordStore | None = None,
    *,
    judge: FakeJudge | None = None,
    model_check_enabled: bool = False,
    llm_free_spaces: tuple[str, ...] = (),
) -> RecordService:
    return RecordService(
        store=store or InMemoryRecordStore(),
        judge=judge,
        model_check_enabled=model_check_enabled,
        llm_free_spaces=frozenset(llm_free_spaces),
        clock=TickingClock(),
    )


def _typed(**update: object) -> TypedRecord:
    base = TypedRecord(
        record_id="r-1",
        space_id="records",
        kind=RecordKind.METRIC,
        subject="Example Co",
        attribute="monthly_revenue",
        statement="Monthly revenue was 120k USD.",
        value=RecordValue(value=120_000, unit="USD", period="2026-10"),
        source=_source(),
        status=RecordStatus.CONFIRMED,
        created_at="2026-11-01T09:00:00+00:00",
        created_by="owner",
        agent_id="lead",
    )
    return base.model_copy(update=update)


# --- the contract: a source is required -----------------------------------


def test_a_record_without_a_source_is_refused() -> None:
    with pytest.raises(ValidationError, match="source"):
        _ = RecordCreateRequest.model_validate(
            {
                "scope": _scope().model_dump(),
                "kind": "decision",
                "subject": "example-co",
                "statement": "We switch to annual billing.",
            },
        )


@pytest.mark.parametrize("quote", ["", "   ", "\n\t"])
def test_a_record_with_an_empty_quote_is_refused(quote: str) -> None:
    with pytest.raises(ValidationError, match="quote"):
        _ = RecordSource(uri="doc://example-co/plan", quote=quote)


def test_a_source_needs_a_uri_and_an_offset_capture_time() -> None:
    with pytest.raises(ValidationError, match="uri"):
        _ = RecordSource(uri=" ", quote="a quote")
    with pytest.raises(ValidationError, match="captured_at"):
        _ = RecordSource(uri="doc://x", quote="q", captured_at="2026-10-30T17:00:00")
    assert RecordSource(uri="doc://x", quote="q", captured_at="2026-10-30").captured_at


def test_validity_must_be_ordered_and_unambiguous() -> None:
    with pytest.raises(ValidationError, match="valid_to must be after"):
        _ = _create(valid_from="2026-11-01", valid_to="2026-10-01")
    with pytest.raises(ValidationError, match="offset"):
        _ = _create(valid_from="2026-11-01T00:00:00")


def test_corrected_is_not_settable_through_the_status_route() -> None:
    with pytest.raises(ValidationError):
        _ = RecordStatusRequest.model_validate(
            {"scope": _scope().model_dump(), "status": "corrected", "reason": "x"},
        )
    with pytest.raises(ValidationError):
        _ = RecordStatusRequest(
            scope=_scope(), status=RecordStatus.CONFIRMED, reason="  "
        )


# --- the deterministic rule -----------------------------------------------


def test_rule_flags_same_slot_overlapping_different_value() -> None:
    existing = _typed()
    new = _typed(
        record_id="r-2", value=RecordValue(value=95_000, unit="usd", period="2026-10")
    )
    reason = rule_contradiction(new, existing)
    assert reason is not None
    assert "r-1" in reason
    assert "r-2" in reason


@pytest.mark.parametrize(
    ("update", "why"),
    [
        (
            {"value": RecordValue(value=120_000.0, unit="usd", period="2026-10")},
            "same value",
        ),
        ({"value": RecordValue(value=95_000, unit="USD", period="2026-11")}, "period"),
        ({"attribute": "monthly_costs"}, "attribute"),
        ({"attribute": None}, "no attribute"),
        ({"value": None}, "no value"),
        ({"subject": "Other Co"}, "subject"),
        ({"kind": RecordKind.FACT}, "kind"),
    ],
)
def test_rule_never_flags_what_can_both_be_true(
    update: dict[str, object],
    why: str,
) -> None:
    existing = _typed()
    new = _typed(record_id="r-2", **update)
    assert rule_contradiction(new, existing) is None, why


def test_subjects_compare_normalized() -> None:
    new = _typed(
        record_id="r-2",
        subject="  example   CO ",
        value=RecordValue(value=1, unit="USD", period="2026-10"),
    )
    assert rule_contradiction(new, _typed()) is not None


def test_units_are_part_of_the_value() -> None:
    new = _typed(
        record_id="r-2", value=RecordValue(value=120_000, unit="EUR", period="2026-10")
    )
    assert rule_contradiction(new, _typed()) is not None
    assert value_key(RecordValue(value=True)) != value_key(RecordValue(value=1))


def test_validity_overlap_is_half_open() -> None:
    old = _typed(valid_from="2026-01-01", valid_to="2026-11-01")
    touching = _typed(record_id="r-2", valid_from="2026-11-01")
    overlapping = _typed(record_id="r-3", valid_from="2026-10-15")
    open_ended = _typed(record_id="r-4")
    assert not validity_overlaps(old, touching)
    assert validity_overlaps(old, overlapping)
    assert validity_overlaps(old, open_ended)


def test_contradiction_kind_follows_the_record_kind() -> None:
    assert (
        default_contradiction_kind(RecordKind.POLICY, None)
        is ContradictionKind.TIME_VARYING
    )
    assert (
        default_contradiction_kind(RecordKind.DECISION, None)
        is ContradictionKind.TIME_VARYING
    )
    assert (
        default_contradiction_kind(RecordKind.EXPERIMENT_RESULT, None)
        is ContradictionKind.FIXED
    )
    assert default_contradiction_kind(RecordKind.FACT, None) is ContradictionKind.FIXED
    running = RecordValue(value=10, unit="USD")
    period = RecordValue(value=10, unit="USD", period="2026-10")
    assert (
        default_contradiction_kind(RecordKind.METRIC, running)
        is ContradictionKind.TIME_VARYING
    )
    assert (
        default_contradiction_kind(RecordKind.METRIC, period) is ContradictionKind.FIXED
    )


# --- create, status, history ----------------------------------------------


@pytest.mark.anyio
async def test_create_starts_proposed_and_records_who_and_why() -> None:
    service = _service()
    written = await service.create(_create())
    record = written.record
    assert record.status is RecordStatus.PROPOSED
    assert record.created_by == "owner"
    assert record.agent_id == "lead"
    assert [c.status for c in record.status_history] == [RecordStatus.PROPOSED]
    assert (
        record.status_history[0].reason == "stated by the founder in the weekly meeting"
    )
    assert record.source.quote == "We agreed the refund window is 30 days."
    assert written.contradictions == []


@pytest.mark.anyio
async def test_status_changes_are_appended_with_actor_and_reason() -> None:
    service = _service()
    record = (await service.create(_create())).record
    confirmed = await service.set_status(
        record.record_id,
        RecordStatusRequest(
            scope=_scope(user_id="founder"),
            status=RecordStatus.CONFIRMED,
            reason="owner confirmed in chat",
            source=_source("Yes, 30 days."),
        ),
    )
    history = confirmed.record.status_history
    assert confirmed.record.status is RecordStatus.CONFIRMED
    assert [c.status for c in history] == [
        RecordStatus.PROPOSED,
        RecordStatus.CONFIRMED,
    ]
    assert history[1].previous is RecordStatus.PROPOSED
    assert history[1].changed_by == "founder"
    assert history[1].reason == "owner confirmed in chat"
    assert history[1].source is not None
    assert history[1].source.quote == "Yes, 30 days."


@pytest.mark.anyio
async def test_terminal_statuses_cannot_change() -> None:
    service = _service()
    record = (await service.create(_create())).record
    _ = await service.set_status(
        record.record_id,
        RecordStatusRequest(
            scope=_scope(), status=RecordStatus.REJECTED, reason="wrong"
        ),
    )
    with pytest.raises(RecordConflictError, match="rejected"):
        _ = await service.set_status(
            record.record_id,
            RecordStatusRequest(
                scope=_scope(), status=RecordStatus.CONFIRMED, reason="x"
            ),
        )
    with pytest.raises(RecordConflictError, match="cannot be corrected"):
        _ = await service.correct(
            record.record_id,
            RecordCorrectRequest(scope=_scope(), source=_source(), reason="x"),
        )


# --- corrections ----------------------------------------------------------


@pytest.mark.anyio
async def test_a_correction_is_a_new_record_and_keeps_the_original() -> None:
    store = InMemoryRecordStore()
    service = _service(store)
    original = (await service.create(_create(status=RecordStatus.CONFIRMED))).record
    corrected = await service.correct(
        original.record_id,
        RecordCorrectRequest(
            scope=_scope(),
            source=_source("Correction: the refund window is 14 days."),
            reason="the founder corrected the number",
            statement="Refunds are accepted within 14 days.",
            value=RecordValue(value=14, unit="days"),
        ),
    )
    assert corrected.record.record_id != original.record_id
    assert corrected.record.corrects == original.record_id
    assert corrected.record.status is RecordStatus.CONFIRMED
    assert corrected.record.statement == "Refunds are accepted within 14 days."
    # The original is kept word for word, only its status moved.
    stored = store.records[original.record_id].record
    assert stored.statement == original.statement
    assert stored.value == original.value
    assert stored.source == original.source
    assert stored.status is RecordStatus.CORRECTED
    assert stored.corrected_by == corrected.record.record_id
    last = stored.status_history[-1]
    assert last.status is RecordStatus.CORRECTED
    assert last.related_id == corrected.record.record_id
    assert last.reason == "the founder corrected the number"
    # Correcting the original again is refused: it is history now.
    with pytest.raises(RecordConflictError):
        _ = await service.correct(
            original.record_id,
            RecordCorrectRequest(scope=_scope(), source=_source(), reason="again"),
        )


@pytest.mark.anyio
async def test_correction_chains_read_in_order_from_any_link() -> None:
    service = _service()
    first = (await service.create(_create(status=RecordStatus.CONFIRMED))).record
    second = (
        await service.correct(
            first.record_id,
            RecordCorrectRequest(
                scope=_scope(),
                source=_source("14 days"),
                reason="r1",
                value=RecordValue(value=14, unit="days"),
            ),
        )
    ).record
    third = (
        await service.correct(
            second.record_id,
            RecordCorrectRequest(
                scope=_scope(),
                source=_source("21 days"),
                reason="r2",
                value=RecordValue(value=21, unit="days"),
            ),
        )
    ).record
    from_first = await service.get(
        RecordGetRequest(scope=_scope(), record_id=first.record_id)
    )
    from_last = await service.get(
        RecordGetRequest(scope=_scope(), record_id=third.record_id)
    )
    assert [r.record_id for r in from_first.chain] == [
        second.record_id,
        third.record_id,
    ]
    assert [r.record_id for r in from_last.chain] == [first.record_id, second.record_id]
    assert from_first.record.status is RecordStatus.CORRECTED
    assert from_last.record.status is RecordStatus.CONFIRMED


@pytest.mark.anyio
async def test_a_correction_with_inverted_validity_is_refused() -> None:
    service = _service()
    record = (await service.create(_create(valid_from="2026-06-01"))).record
    with pytest.raises(RecordRequestError, match="valid_to"):
        _ = await service.correct(
            record.record_id,
            RecordCorrectRequest(
                scope=_scope(), source=_source(), reason="x", valid_to="2026-01-01"
            ),
        )


# --- contradictions -------------------------------------------------------


@pytest.mark.anyio
async def test_a_conflicting_record_opens_a_contradiction_instead_of_replacing() -> (
    None
):
    service = _service()
    existing = (await service.create(_create(status=RecordStatus.CONFIRMED))).record
    written = await service.create(
        _create(
            statement="Refunds are accepted within 14 days.",
            value=RecordValue(value=14, unit="days"),
            source=_source("Refunds: two weeks."),
        ),
    )
    assert len(written.contradictions) == 1
    item = written.contradictions[0]
    assert item.existing_record_id == existing.record_id
    assert item.new_record_id == written.record.record_id
    assert item.state is ContradictionState.OPEN
    assert item.kind is ContradictionKind.TIME_VARYING
    assert item.detected_by is ContradictionDetector.RULE
    assert written.record.open_contradictions == [item.contradiction_id]
    # Nothing was replaced: both records stand, the existing one confirmed.
    kept = await service.get(
        RecordGetRequest(scope=_scope(), record_id=existing.record_id)
    )
    assert kept.record.status is RecordStatus.CONFIRMED
    assert kept.record.open_contradictions == [item.contradiction_id]
    listed = await service.list_contradictions(ContradictionListRequest(scope=_scope()))
    assert [c.contradiction_id for c in listed.results] == [item.contradiction_id]


@pytest.mark.anyio
async def test_only_confirmed_records_are_contradicted() -> None:
    service = _service()
    _ = await service.create(_create())  # proposed
    written = await service.create(_create(value=RecordValue(value=14, unit="days")))
    assert written.contradictions == []


@pytest.mark.anyio
async def test_confirming_a_record_checks_it_against_confirmed_ones() -> None:
    service = _service()
    first = (await service.create(_create())).record
    second = (
        await service.create(_create(value=RecordValue(value=14, unit="days")))
    ).record
    confirm = RecordStatusRequest(
        scope=_scope(), status=RecordStatus.CONFIRMED, reason="ok"
    )
    assert (await service.set_status(first.record_id, confirm)).contradictions == []
    opened = (await service.set_status(second.record_id, confirm)).contradictions
    assert [(c.existing_record_id, c.new_record_id) for c in opened] == [
        (first.record_id, second.record_id),
    ]


@pytest.mark.anyio
async def test_a_pair_gets_one_open_contradiction() -> None:
    service = _service()
    _ = await service.create(_create(status=RecordStatus.CONFIRMED))
    new = await service.create(_create(value=RecordValue(value=14, unit="days")))
    assert len(new.contradictions) == 1
    confirmed = await service.set_status(
        new.record.record_id,
        RecordStatusRequest(scope=_scope(), status=RecordStatus.CONFIRMED, reason="ok"),
    )
    assert confirmed.contradictions == []
    listed = await service.list_contradictions(ContradictionListRequest(scope=_scope()))
    assert listed.total == 1


@pytest.mark.anyio
async def test_agreeing_or_non_overlapping_records_open_nothing() -> None:
    service = _service()
    _ = await service.create(
        _create(
            status=RecordStatus.CONFIRMED,
            valid_from="2026-01-01",
            valid_to="2026-11-01",
        ),
    )
    same = await service.create(_create(valid_from="2026-03-01", valid_to="2026-04-01"))
    later = await service.create(
        _create(value=RecordValue(value=14, unit="days"), valid_from="2026-11-01"),
    )
    assert same.contradictions == []
    assert later.contradictions == []


async def _conflict(
    service: RecordService, **new_fields: object
) -> tuple[str, str, str]:
    existing = (
        await service.create(
            _create(status=RecordStatus.CONFIRMED, valid_from="2026-01-01"),
        )
    ).record
    valid_from = new_fields.get("valid_from", "2026-11-01")
    new = await service.create(
        _create(
            value=RecordValue(value=14, unit="days"),
            statement="Refunds are accepted within 14 days.",
            valid_from=valid_from if isinstance(valid_from, str) else None,
            source=_source("From November, refunds within 14 days."),
        ),
    )
    return (
        existing.record_id,
        new.record.record_id,
        new.contradictions[0].contradiction_id,
    )


def _resolve(
    outcome: ContradictionOutcome,
    evidence: RecordSource | None = None,
) -> ContradictionResolveRequest:
    return ContradictionResolveRequest(
        scope=_scope(user_id="founder"),
        outcome=outcome,
        reason="the founder decided",
        resolution_source=ResolutionSource.OWNER,
        evidence=evidence,
    )


@pytest.mark.anyio
async def test_resolve_keep_existing_rejects_the_new_record() -> None:
    service = _service()
    existing_id, new_id, contradiction_id = await _conflict(service)
    resolved = await service.resolve_contradiction(
        contradiction_id, _resolve(ContradictionOutcome.KEEP_EXISTING)
    )
    assert resolved.contradiction.state is ContradictionState.RESOLVED
    assert resolved.contradiction.outcome is ContradictionOutcome.KEEP_EXISTING
    assert resolved.contradiction.resolution_source == "owner"
    assert resolved.contradiction.resolved_by == "founder"
    assert resolved.contradiction.resolution_reason == "the founder decided"
    assert resolved.new_record.status is RecordStatus.REJECTED
    assert resolved.new_record.status_history[-1].related_id == contradiction_id
    assert resolved.existing_record.status is RecordStatus.CONFIRMED
    assert resolved.existing_record.open_contradictions == []
    assert existing_id != new_id


@pytest.mark.anyio
async def test_resolve_keep_new_corrects_the_existing_record() -> None:
    service = _service()
    existing_id, new_id, contradiction_id = await _conflict(service)
    resolved = await service.resolve_contradiction(
        contradiction_id, _resolve(ContradictionOutcome.KEEP_NEW)
    )
    assert resolved.existing_record.status is RecordStatus.CORRECTED
    assert resolved.existing_record.corrected_by == new_id
    assert resolved.new_record.status is RecordStatus.CONFIRMED
    chain = await service.get(RecordGetRequest(scope=_scope(), record_id=existing_id))
    assert [r.record_id for r in chain.chain] == [new_id]


@pytest.mark.anyio
async def test_resolve_keep_both_changes_no_record() -> None:
    service = _service()
    _existing_id, _new_id, contradiction_id = await _conflict(service)
    resolved = await service.resolve_contradiction(
        contradiction_id, _resolve(ContradictionOutcome.KEEP_BOTH)
    )
    assert resolved.existing_record.status is RecordStatus.CONFIRMED
    assert resolved.new_record.status is RecordStatus.PROPOSED
    assert resolved.correction is None


@pytest.mark.anyio
async def test_resolve_close_existing_bounds_the_old_record_by_correction() -> None:
    store = InMemoryRecordStore()
    service = _service(store)
    existing_id, new_id, contradiction_id = await _conflict(service)
    resolved = await service.resolve_contradiction(
        contradiction_id, _resolve(ContradictionOutcome.CLOSE_EXISTING)
    )
    correction = resolved.correction
    assert correction is not None
    assert correction.corrects == existing_id
    assert correction.valid_from == "2026-01-01"
    assert correction.valid_to == "2026-11-01"
    assert correction.value == RecordValue(value=30, unit="days")
    assert correction.status is RecordStatus.CONFIRMED
    # Without evidence, the new record's quote is what ended the old value.
    assert correction.source.quote == "From November, refunds within 14 days."
    assert resolved.existing_record.status is RecordStatus.CORRECTED
    assert resolved.contradiction.correction_record_id == correction.record_id
    assert (
        store.records[existing_id].record.statement
        == "Refunds are accepted within 30 days."
    )
    # The bounded record and the new one no longer overlap: nothing reopens.
    listed = await service.list_contradictions(ContradictionListRequest(scope=_scope()))
    assert listed.total == 0
    assert resolved.new_record.record_id == new_id


@pytest.mark.anyio
async def test_close_existing_needs_a_later_start() -> None:
    service = _service()
    existing = (await service.create(_create(status=RecordStatus.CONFIRMED))).record
    new = await service.create(_create(value=RecordValue(value=14, unit="days")))
    with pytest.raises(RecordRequestError, match="valid_from"):
        _ = await service.resolve_contradiction(
            new.contradictions[0].contradiction_id,
            _resolve(ContradictionOutcome.CLOSE_EXISTING),
        )
    assert existing.status is RecordStatus.CONFIRMED


@pytest.mark.anyio
async def test_a_contradiction_resolves_once() -> None:
    service = _service()
    _existing_id, _new_id, contradiction_id = await _conflict(service)
    _ = await service.resolve_contradiction(
        contradiction_id, _resolve(ContradictionOutcome.KEEP_BOTH)
    )
    with pytest.raises(RecordConflictError, match="already resolved"):
        _ = await service.resolve_contradiction(
            contradiction_id, _resolve(ContradictionOutcome.KEEP_NEW)
        )
    with pytest.raises(RecordNotFoundError):
        _ = await service.resolve_contradiction(
            "missing", _resolve(ContradictionOutcome.KEEP_NEW)
        )
    resolved = await service.list_contradictions(
        ContradictionListRequest(scope=_scope(), state=[ContradictionState.RESOLVED]),
    )
    assert [c.contradiction_id for c in resolved.results] == [contradiction_id]
    assert (
        await service.list_contradictions(ContradictionListRequest(scope=_scope()))
    ).total == 0


@pytest.mark.anyio
async def test_rejecting_a_record_closes_its_open_contradictions() -> None:
    service = _service()
    existing_id, new_id, contradiction_id = await _conflict(service)
    rejected = await service.set_status(
        new_id,
        RecordStatusRequest(
            scope=_scope(user_id="founder"),
            status=RecordStatus.REJECTED,
            reason="the email was a draft",
        ),
    )
    assert rejected.record.open_contradictions == []
    closed = await service.list_contradictions(
        ContradictionListRequest(scope=_scope(), state=[ContradictionState.RESOLVED]),
    )
    [item] = closed.results
    assert item.contradiction_id == contradiction_id
    assert item.outcome is ContradictionOutcome.NO_LONGER_APPLIES
    assert item.resolution_source is ResolutionSource.RULE
    assert item.resolved_by == "founder"
    assert item.resolution_reason == (
        f"record {new_id} became rejected: the email was a draft"
    )
    assert (
        await service.list_contradictions(ContradictionListRequest(scope=_scope()))
    ).total == 0
    # A resolve after the fact is refused: it was closed for a recorded reason.
    with pytest.raises(RecordConflictError, match="already resolved"):
        _ = await service.resolve_contradiction(
            contradiction_id, _resolve(ContradictionOutcome.KEEP_NEW)
        )
    assert existing_id != new_id


@pytest.mark.anyio
async def test_correcting_a_record_closes_its_contradictions_and_rechecks() -> None:
    service = _service()
    existing_id, new_id, contradiction_id = await _conflict(service)
    # Correcting the existing record to the same new value settles it: the
    # old dispute closes and the correction agrees with the new record.
    corrected = await service.correct(
        existing_id,
        RecordCorrectRequest(
            scope=_scope(),
            source=_source("Refunds within 14 days, as of the email."),
            reason="the policy was updated",
            value=RecordValue(value=14, unit="days"),
        ),
    )
    assert corrected.contradictions == []
    got = await service.get(RecordGetRequest(scope=_scope(), record_id=new_id))
    [item] = got.contradictions
    assert item.contradiction_id == contradiction_id
    assert item.outcome is ContradictionOutcome.NO_LONGER_APPLIES
    assert item.resolution_reason is not None
    assert f"corrected by record {corrected.record.record_id}" in item.resolution_reason
    # Correcting it to yet another value re-opens a dispute, on the correction.
    again = await service.correct(
        corrected.record.record_id,
        RecordCorrectRequest(
            scope=_scope(),
            source=_source("Actually 21 days."),
            reason="misread",
            value=RecordValue(value=21, unit="days"),
            valid_from="2026-11-01",
        ),
    )
    assert again.contradictions == []  # the new record is proposed, not confirmed
    confirmed = await service.set_status(
        new_id,
        RecordStatusRequest(scope=_scope(), status=RecordStatus.CONFIRMED, reason="ok"),
    )
    assert [c.existing_record_id for c in confirmed.contradictions] == [
        again.record.record_id,
    ]


@pytest.mark.anyio
async def test_a_resolution_closes_the_losing_records_other_contradictions() -> None:
    service = _service()
    first = (await service.create(_create(status=RecordStatus.CONFIRMED))).record
    second = await service.create(
        _create(
            status=RecordStatus.CONFIRMED, value=RecordValue(value=45, unit="days")
        ),
    )
    new = await service.create(_create(value=RecordValue(value=14, unit="days")))
    assert len(new.contradictions) == 2
    keep_first = next(
        c for c in new.contradictions if c.existing_record_id == first.record_id
    )
    _ = await service.resolve_contradiction(
        keep_first.contradiction_id, _resolve(ContradictionOutcome.KEEP_EXISTING)
    )
    open_items = await service.list_contradictions(
        ContradictionListRequest(scope=_scope())
    )
    # Only the first/second dispute (opened when second was confirmed) is left.
    assert [(c.existing_record_id, c.new_record_id) for c in open_items.results] == [
        (first.record_id, second.record.record_id),
    ]


def test_callers_cannot_use_the_service_outcome() -> None:
    with pytest.raises(ValidationError, match="set by the service"):
        _ = ContradictionResolveRequest(
            scope=_scope(), outcome=ContradictionOutcome.NO_LONGER_APPLIES, reason="x"
        )
    with pytest.raises(ValidationError, match="set by the service"):
        _ = ContradictionResolveRequest(
            scope=_scope(),
            outcome=ContradictionOutcome.KEEP_BOTH,
            reason="x",
            resolution_source=ResolutionSource.RULE,
        )


# --- concurrent writes ------------------------------------------------------


@dataclass(slots=True)
class YieldingStore:
    """The in-memory store, yielding to the event loop around every call.

    ``asyncio.gather`` then interleaves two service calls statement by
    statement, the way two requests interleave against Neo4j.
    """

    inner: InMemoryRecordStore = field(default_factory=InMemoryRecordStore)

    async def create_record(self, record: StoredRecord) -> None:
        await asyncio.sleep(0)
        await self.inner.create_record(record)

    async def create_correction(
        self,
        record: StoredRecord,
        *,
        original_id: str,
        expected_status: RecordStatus,
        original_history: Sequence[RecordStatusChange],
    ) -> bool:
        await asyncio.sleep(0)
        return await self.inner.create_correction(
            record,
            original_id=original_id,
            expected_status=expected_status,
            original_history=original_history,
        )

    async def get_record(
        self, tenant_id: str, space_id: str, record_id: str
    ) -> StoredRecord | None:
        await asyncio.sleep(0)
        return await self.inner.get_record(tenant_id, space_id, record_id)

    async def list_records(  # noqa: PLR0913 - mirrors the store.
        self,
        tenant_id: str,
        space_id: str,
        *,
        subject_key: str | None = None,
        kind: RecordKind | None = None,
        attribute_key: str | None = None,
        record_ids: Sequence[str] | None = None,
        limit: int = 2000,
    ) -> list[StoredRecord]:
        await asyncio.sleep(0)
        return await self.inner.list_records(
            tenant_id,
            space_id,
            subject_key=subject_key,
            kind=kind,
            attribute_key=attribute_key,
            record_ids=record_ids,
            limit=limit,
        )

    async def update_status(  # noqa: PLR0913 - mirrors the store.
        self,
        tenant_id: str,
        space_id: str,
        record_id: str,
        *,
        expected: RecordStatus,
        status: RecordStatus,
        history: Sequence[RecordStatusChange],
        corrected_by: str | None = None,
    ) -> bool:
        await asyncio.sleep(0)
        return await self.inner.update_status(
            tenant_id,
            space_id,
            record_id,
            expected=expected,
            status=status,
            history=history,
            corrected_by=corrected_by,
        )

    async def dense_candidates(
        self,
        tenant_id: str,
        space_id: str,
        embedding: Sequence[float],
        statuses: Sequence[RecordStatus] | None,
        limit: int,
    ) -> list[StoredRecord]:
        await asyncio.sleep(0)
        return await self.inner.dense_candidates(
            tenant_id, space_id, embedding, statuses, limit
        )

    async def lexical_candidates(
        self,
        tenant_id: str,
        space_id: str,
        text: str,
        statuses: Sequence[RecordStatus] | None,
        limit: int,
    ) -> list[StoredRecord]:
        await asyncio.sleep(0)
        return await self.inner.lexical_candidates(
            tenant_id, space_id, text, statuses, limit
        )

    async def create_contradiction(
        self, contradiction: StoredContradiction
    ) -> RecordContradiction:
        await asyncio.sleep(0)
        return await self.inner.create_contradiction(contradiction)

    async def get_contradiction(
        self, tenant_id: str, space_id: str, contradiction_id: str
    ) -> StoredContradiction | None:
        await asyncio.sleep(0)
        return await self.inner.get_contradiction(tenant_id, space_id, contradiction_id)

    async def list_contradictions(  # noqa: PLR0913 - mirrors the store.
        self,
        tenant_id: str,
        space_id: str,
        *,
        states: Sequence[ContradictionState] | None = None,
        subject_key: str | None = None,
        record_ids: Sequence[str] | None = None,
        limit: int = 2000,
    ) -> list[StoredContradiction]:
        await asyncio.sleep(0)
        return await self.inner.list_contradictions(
            tenant_id,
            space_id,
            states=states,
            subject_key=subject_key,
            record_ids=record_ids,
            limit=limit,
        )

    async def resolve_contradiction(
        self,
        tenant_id: str,
        space_id: str,
        contradiction_id: str,
        resolution: ContradictionResolution,
    ) -> bool:
        await asyncio.sleep(0)
        return await self.inner.resolve_contradiction(
            tenant_id, space_id, contradiction_id, resolution
        )


def _yielding_service(store: YieldingStore) -> RecordService:
    return RecordService(store=store, clock=TickingClock())


@pytest.mark.anyio
async def test_two_concurrent_conflicting_writes_open_exactly_one_contradiction() -> (
    None
):
    for _round in range(5):
        store = YieldingStore()
        service = _yielding_service(store)
        first, second = await asyncio.gather(
            service.create(_create(status=RecordStatus.CONFIRMED)),
            service.create(
                _create(
                    status=RecordStatus.CONFIRMED,
                    value=RecordValue(value=14, unit="days"),
                ),
            ),
        )
        # Each write commits before it reads, so at least one sees the
        # other; the open-pair key keeps it to one contradiction.
        listed = await service.list_contradictions(
            ContradictionListRequest(scope=_scope())
        )
        assert listed.total == 1
        assert len(first.contradictions) + len(second.contradictions) == 1


@pytest.mark.anyio
async def test_a_concurrent_reject_never_leaves_a_stale_contradiction() -> None:
    store = YieldingStore()
    service = _yielding_service(store)
    existing = (await service.create(_create(status=RecordStatus.CONFIRMED))).record
    _ = await asyncio.gather(
        service.create(_create(value=RecordValue(value=14, unit="days"))),
        service.set_status(
            existing.record_id,
            RecordStatusRequest(
                scope=_scope(), status=RecordStatus.REJECTED, reason="x"
            ),
        ),
    )
    listed = await service.list_contradictions(ContradictionListRequest(scope=_scope()))
    assert listed.total == 0


def test_the_open_pair_key_is_unordered_and_scoped() -> None:
    assert open_pair_key("t", "s", "a", "b") == open_pair_key("t", "s", "b", "a")
    assert open_pair_key("t", "s", "a", "b") != open_pair_key("t", "other", "a", "b")
    assert open_pair_key("t|s", "x", "a", "b") != open_pair_key("t", "s|x", "a", "b")


# --- the model check ------------------------------------------------------


def _plain(
    statement: str, status: InitialStatus = RecordStatus.PROPOSED
) -> RecordCreateRequest:
    return RecordCreateRequest(
        scope=_scope(),
        kind=RecordKind.COMMITMENT,
        subject="beta launch",
        statement=statement,
        source=_source(statement),
        status=status,
    )


@pytest.mark.anyio
async def test_model_check_judges_only_pairs_the_rule_cannot_decide() -> None:
    judge = FakeJudge()
    service = _service(judge=judge, model_check_enabled=True)
    existing = (
        await service.create(
            _plain("We ship the beta in March.", RecordStatus.CONFIRMED)
        )
    ).record
    judge.verdicts = [
        JudgedContradiction(
            record_id=existing.record_id,
            kind=ContradictionKind.TIME_VARYING,
            reason="March vs May for the beta",
        ),
    ]
    written = await service.create(_plain("The beta ships in May."))
    assert judge.calls[-1] == (written.record.record_id, [existing.record_id])
    assert [c.detected_by for c in written.contradictions] == [
        ContradictionDetector.MODEL
    ]
    assert written.contradictions[0].reason == "March vs May for the beta"
    # Rule-decidable pairs never reach the model.
    calls = len(judge.calls)
    _ = await service.create(_create(status=RecordStatus.CONFIRMED))
    _ = await service.create(_create(value=RecordValue(value=14, unit="days")))
    assert len(judge.calls) == calls


@pytest.mark.anyio
async def test_model_check_is_off_by_default_and_never_blocks_a_write() -> None:
    judge = FakeJudge(fail=True)
    off = _service(judge=judge)
    _ = await off.create(_plain("We ship in March.", RecordStatus.CONFIRMED))
    _ = await off.create(_plain("We ship in May."))
    assert judge.calls == []
    on = _service(judge=judge, model_check_enabled=True)
    _ = await on.create(_plain("We ship in March.", RecordStatus.CONFIRMED))
    written = await on.create(_plain("We ship in May."))
    assert len(judge.calls) == 1
    assert written.contradictions == []


@pytest.mark.anyio
async def test_model_check_skips_llm_free_spaces_and_unknown_ids() -> None:
    judge = FakeJudge(
        verdicts=[
            JudgedContradiction(
                record_id="not-a-candidate", kind=ContradictionKind.FIXED, reason="x"
            ),
        ],
    )
    service = _service(
        judge=judge, model_check_enabled=True, llm_free_spaces=("records",)
    )
    _ = await service.create(_plain("We ship in March.", RecordStatus.CONFIRMED))
    assert (await service.create(_plain("We ship in May."))).contradictions == []
    assert judge.calls == []
    open_space = _service(judge=judge, model_check_enabled=True)
    _ = await open_space.create(_plain("We ship in March.", RecordStatus.CONFIRMED))
    assert (await open_space.create(_plain("We ship in May."))).contradictions == []
    assert len(judge.calls) == 1


# --- reads exclude history unless asked -----------------------------------


async def _history(service: RecordService) -> dict[str, str]:
    confirmed = (await service.create(_create(status=RecordStatus.CONFIRMED))).record
    rejected = (
        await service.create(
            _create(
                attribute="shipping",
                statement="Free shipping over 50 USD.",
                value=RecordValue(value=50, unit="USD"),
            ),
        )
    ).record
    _ = await service.set_status(
        rejected.record_id,
        RecordStatusRequest(
            scope=_scope(), status=RecordStatus.REJECTED, reason="never said"
        ),
    )
    correction = (
        await service.correct(
            confirmed.record_id,
            RecordCorrectRequest(
                scope=_scope(),
                source=_source("The refund window is 14 days."),
                reason="corrected",
                statement="Refunds are accepted within 14 days.",
                value=RecordValue(value=14, unit="days"),
            ),
        )
    ).record
    return {
        "corrected": confirmed.record_id,
        "rejected": rejected.record_id,
        "current": correction.record_id,
    }


@pytest.mark.anyio
async def test_search_excludes_corrected_and_rejected_by_default() -> None:
    service = _service()
    ids = await _history(service)
    current = await service.search(_scope(), "refunds shipping days", limit=10)
    assert [r.record_id for r in current] == [ids["current"]]
    everything = await service.search(
        _scope(), "refunds shipping days", limit=10, include_history=True
    )
    assert {r.record_id for r in everything} == set(ids.values())
    assert {r.status for r in everything} == {
        RecordStatus.CONFIRMED,
        RecordStatus.CORRECTED,
        RecordStatus.REJECTED,
    }


@pytest.mark.anyio
async def test_list_excludes_history_by_default_and_filters() -> None:
    service = _service()
    ids = await _history(service)
    current = await service.list_records(RecordListRequest(scope=_scope()))
    assert [r.record_id for r in current.results] == [ids["current"]]
    assert current.total == 1
    full = await service.list_records(
        RecordListRequest(scope=_scope(), include_history=True)
    )
    assert full.total == 3
    rejected = await service.list_records(
        RecordListRequest(scope=_scope(), status=[RecordStatus.REJECTED]),
    )
    assert [r.record_id for r in rejected.results] == [ids["rejected"]]
    by_attribute = await service.list_records(
        RecordListRequest(
            scope=_scope(), attribute="Refund_Window", include_history=True
        ),
    )
    assert {r.record_id for r in by_attribute.results} == {
        ids["corrected"],
        ids["current"],
    }
    other_kind = await service.list_records(
        RecordListRequest(scope=_scope(), kind=RecordKind.METRIC)
    )
    assert other_kind.total == 0
    page = await service.list_records(
        RecordListRequest(scope=_scope(), include_history=True, page=2, page_size=2),
    )
    assert len(page.results) == 1
    assert page.total == 3


@pytest.mark.anyio
async def test_list_valid_at_and_as_of() -> None:
    service = _service()
    old = (
        await service.create(
            _create(
                status=RecordStatus.CONFIRMED,
                valid_from="2026-01-01",
                valid_to="2026-06-01",
            ),
        )
    ).record
    new = (
        await service.create(_create(attribute="other", valid_from="2026-06-01"))
    ).record
    march = await service.list_records(
        RecordListRequest(scope=_scope(), valid_at="2026-03-01")
    )
    july = await service.list_records(
        RecordListRequest(scope=_scope(), valid_at="2026-07-01T00:00:00Z")
    )
    assert [r.record_id for r in march.results] == [old.record_id]
    assert [r.record_id for r in july.results] == [new.record_id]
    # As of just after the first write, only the first record existed.
    first_written = old.created_at
    as_of = await service.list_records(
        RecordListRequest(scope=_scope(), as_of=first_written)
    )
    assert [r.record_id for r in as_of.results] == [old.record_id]


@pytest.mark.anyio
async def test_as_of_reads_the_status_a_record_had_then() -> None:
    service = _service()
    record = (await service.create(_create())).record
    confirmed = await service.set_status(
        record.record_id,
        RecordStatusRequest(scope=_scope(), status=RecordStatus.CONFIRMED, reason="ok"),
    )
    proposed_at = datetime.fromisoformat(record.created_at)
    confirmed_at = datetime.fromisoformat(
        confirmed.record.status_history[-1].changed_at
    )
    assert status_at(confirmed.record, proposed_at) is RecordStatus.PROPOSED
    assert status_at(confirmed.record, confirmed_at) is RecordStatus.CONFIRMED
    assert status_at(confirmed.record, proposed_at - timedelta(seconds=1)) is None
    then = record_as_of(confirmed.record, proposed_at)
    assert then is not None
    assert then.status is RecordStatus.PROPOSED
    assert len(then.status_history) == 1
    found = await service.search(_scope(), "refunds", limit=5, as_of=proposed_at)
    assert [r.status for r in found] == [RecordStatus.PROPOSED]


# --- isolation ------------------------------------------------------------


@pytest.mark.anyio
async def test_records_never_cross_tenants_or_spaces() -> None:
    store = InMemoryRecordStore()
    service = _service(store)
    mine = (await service.create(_create(status=RecordStatus.CONFIRMED))).record
    other_tenant = _scope(tenant_id="other-co")
    other_space = _scope(space_id="other-records")
    for scope in (other_tenant, other_space):
        with pytest.raises(RecordNotFoundError):
            _ = await service.get(
                RecordGetRequest(scope=scope, record_id=mine.record_id)
            )
        with pytest.raises(RecordNotFoundError):
            _ = await service.set_status(
                mine.record_id,
                RecordStatusRequest(
                    scope=scope, status=RecordStatus.REJECTED, reason="x"
                ),
            )
        with pytest.raises(RecordNotFoundError):
            _ = await service.correct(
                mine.record_id,
                RecordCorrectRequest(scope=scope, source=_source(), reason="x"),
            )
        assert (await service.list_records(RecordListRequest(scope=scope))).total == 0
        assert await service.search(scope, "refunds", limit=5) == []
        # The same slot with another value in another tenant or space is not a
        # contradiction: it never sees this tenant's confirmed record.
        written = await service.create(
            _create(
                scope=scope,
                status=RecordStatus.CONFIRMED,
                value=RecordValue(value=7, unit="days"),
            ),
        )
        assert written.contradictions == []
    export = await service.export(
        RecordExportRequest(scope=other_tenant, subject="example-co")
    )
    assert mine.record_id not in export.markdown
    assert store.records[mine.record_id].record.status is RecordStatus.CONFIRMED


@pytest.mark.anyio
async def test_contradictions_never_cross_tenants() -> None:
    service = _service()
    _existing_id, _new_id, contradiction_id = await _conflict(service)
    other = _scope(tenant_id="other-co")
    assert (
        await service.list_contradictions(ContradictionListRequest(scope=other))
    ).total == 0
    with pytest.raises(RecordNotFoundError):
        _ = await service.resolve_contradiction(
            contradiction_id,
            ContradictionResolveRequest(
                scope=other, outcome=ContradictionOutcome.KEEP_BOTH, reason="x"
            ),
        )


# --- context, export, redaction -------------------------------------------


@pytest.mark.anyio
async def test_context_section_renders_status_and_source() -> None:
    service = _service()
    _ = await service.create(_create(status=RecordStatus.CONFIRMED))
    _ = await service.create(
        _create(
            attribute="shipping", statement="Shipping is free over 50 USD.", value=None
        ),
    )
    section = await service.context_section(_scope(), "refunds shipping", limit=5)
    assert section is not None
    assert section.source == "records"
    assert "[confirmed] policy | example-co | refund_window" in section.content
    assert "[proposed, unconfirmed] policy" in section.content
    assert 'source: "We agreed the refund window is 30 days."' in section.content
    assert "meeting://example-co/2026-10-30" in section.content
    assert {str(fact["status"]) for fact in section.facts} == {"confirmed", "proposed"}
    assert all("source" in fact for fact in section.facts)
    assert await service.context_section(_scope(), "zzz", limit=5) is None


def test_render_marks_disputed_records() -> None:
    line = render_record_line(
        _typed(open_contradictions=["c-1"], valid_from="2026-10-01")
    )
    assert line.startswith(
        "[confirmed, disputed] metric | Example Co | monthly_revenue"
    )
    assert "(value: 120000 USD (2026-10))" in line
    assert "[valid 2026-10-01 to open]" in line
    assert line.endswith("[record r-1]")


@pytest.mark.anyio
async def test_export_is_readable_markdown_of_confirmed_records() -> None:
    service = _service()
    confirmed = (await service.create(_create(status=RecordStatus.CONFIRMED))).record
    proposed = (await service.create(_create(attribute="shipping", value=None))).record
    other_subject = (
        await service.create(_create(subject="widget", status=RecordStatus.CONFIRMED))
    ).record
    _ = await service.create(_create(value=RecordValue(value=14, unit="days")))
    export = await service.export(
        RecordExportRequest(scope=_scope(), subject="Example-Co")
    )
    assert export.filename == "example-co.md"
    assert export.records == 1
    assert export.markdown.startswith("# Example-Co\n")
    assert "## Policies" in export.markdown
    assert confirmed.record_id in export.markdown
    assert proposed.record_id not in export.markdown
    assert other_subject.record_id not in export.markdown
    assert '"We agreed the refund window is 30 days."' in export.markdown
    assert "## Open contradictions" in export.markdown
    assert export_filename("  !!! ") == "subject.md"


@pytest.mark.anyio
async def test_text_is_redacted_but_source_identifiers_survive() -> None:
    store = InMemoryRecordStore()
    service = _service(store)
    commit = "https://git.example.com/example-co/app/commit/9f2c4e1a7b3d5f60a1b2c3d4e5f6a7b8c9d0e1f2"
    written = await service.create(
        _create(
            statement="Deploy key is sk-abcdefghijklmnopqrstuvwxyz123456 for now.",
            source=RecordSource(uri=commit, quote="token=supersecretvalue in config"),
        ),
    )
    stored = store.records[written.record.record_id].record
    assert "sk-abcdefghijklmnop" not in stored.statement
    assert "supersecretvalue" not in stored.source.quote
    assert stored.source.uri == commit
    assert written.record.source.uri == commit


def test_fusion_ranks_records_found_by_both_legs_first() -> None:
    def stored(record_id: str) -> StoredRecord:
        return StoredRecord(tenant_id="example-co", record=_typed(record_id=record_id))

    fused = fuse_record_rankings(
        [stored("a"), stored("b")],
        [stored("b"), stored("c")],
    )
    assert [s.record.record_id for s in fused] == ["b", "a", "c"]
