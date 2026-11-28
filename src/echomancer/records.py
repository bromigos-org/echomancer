"""Typed records: sourced, status-tracked statements an agent must cite.

A conversational memory answers "what did this user say?". A business needs a
different store for its decisions, commitments, policies, metrics and
experiment results: each statement says where it came from, who stood behind
it, and whether it still holds. MemoryAgentBench (arXiv 2507.05257) measured
memory products handling corrected facts worse than plain long context or
BM25, so this module keeps corrections structural instead of leaving them to a
model:

- **Every record has a source** (``uri`` plus the exact ``quote``); a record
  with no quote, or a blank one, is refused at the contract.
- **Status** moves ``proposed -> confirmed | corrected | rejected`` and every
  change is appended to the record's history with who made it and why. A
  correction writes a *new* record that points at the one it corrects; the
  original is kept, marked ``corrected``, never overwritten (the claim-book
  rule of Vexa's ``claims.py``: the original stays, the correction is
  recorded beside it).
- **Contradictions are opened, not resolved silently.** When a record
  disagrees with a confirmed record of the same subject and kind, a
  contradiction item is stored for a review step or the owner to resolve (the
  shape follows Cognee's conflict objects: ``time_varying | fixed``, a
  resolution source, a reason, who resolved it). The deterministic rule is in
  :func:`rule_contradiction`; an optional model check
  (``ECHOMANCER_RECORDS_MODEL_CHECK_ENABLED``) covers only pairs the rule cannot
  decide.

Records live per tenant and space: every store call is pinned to both, so a
record never crosses a tenant or a space. ``user_id`` and ``agent_id`` are
stored as who wrote it, not as a filter, because a company's records are
shared by the agents and people working in its space.
"""

import json
import logging
import re
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Final, Literal, Protocol
from uuid import uuid4

from echomancer.json_redaction import (
    JSON_OBJECT_ADAPTER,
    redacted_object,
    redacted_text,
)
from echomancer.models import (
    ContradictionDetector,
    ContradictionKind,
    ContradictionListRequest,
    ContradictionListResponse,
    ContradictionOutcome,
    ContradictionResolveRequest,
    ContradictionResolveResponse,
    ContradictionState,
    JsonObject,
    MemoryContextSection,
    MemoryScope,
    RecordContradiction,
    RecordCorrectRequest,
    RecordCorrectResponse,
    RecordCreateRequest,
    RecordExportRequest,
    RecordExportResponse,
    RecordGetRequest,
    RecordGetResponse,
    RecordKind,
    RecordListRequest,
    RecordListResponse,
    RecordSource,
    RecordStatus,
    RecordStatusChange,
    RecordStatusRequest,
    RecordValue,
    RecordWriteResponse,
    ResolutionSource,
    TypedRecord,
    record_instant,
)
from echomancer.redaction import redact_identifier_text

_LOGGER: Final[logging.Logger] = logging.getLogger(__name__)

# The statuses a record is "current" in: usable as context. A proposed record
# is shown, marked unconfirmed; corrected and rejected ones are history.
CURRENT_STATUSES: Final[tuple[RecordStatus, ...]] = (
    RecordStatus.PROPOSED,
    RecordStatus.CONFIRMED,
)

# Rows one list, detection or export scan reads, newest first (the provider
# list route's cap). ``total`` is exact within this window.
RECORD_SCAN_LIMIT: Final[int] = 2000
# Candidates each search leg fetches before fusion and the status filter.
RECORD_SEARCH_CANDIDATES: Final[int] = 50
# Pairs one model check may judge; the rest wait for the next write.
MODEL_CHECK_MAX_CANDIDATES: Final[int] = 10
# Steps a correction-chain walk takes before it stops (cycle guard).
_CHAIN_MAX_STEPS: Final[int] = 50
_RRF_K: Final[int] = 60

_ALLOWED_TRANSITIONS: Final[dict[RecordStatus, frozenset[RecordStatus]]] = {
    RecordStatus.PROPOSED: frozenset(
        {RecordStatus.CONFIRMED, RecordStatus.REJECTED, RecordStatus.CORRECTED},
    ),
    RecordStatus.CONFIRMED: frozenset(
        {RecordStatus.REJECTED, RecordStatus.CORRECTED},
    ),
    RecordStatus.CORRECTED: frozenset(),
    RecordStatus.REJECTED: frozenset(),
}

_KIND_HEADINGS: Final[dict[RecordKind, str]] = {
    RecordKind.DECISION: "Decisions",
    RecordKind.COMMITMENT: "Commitments",
    RecordKind.POLICY: "Policies",
    RecordKind.METRIC: "Metrics",
    RecordKind.EXPERIMENT_RESULT: "Experiment results",
    RecordKind.FACT: "Facts",
}

_SLUG_PATTERN: Final[re.Pattern[str]] = re.compile(r"[^a-z0-9]+")
_SLUG_MAX: Final[int] = 80

_NOT_FOUND_DETAIL: Final[str] = "record not found in scope"
_CONTRADICTION_NOT_FOUND_DETAIL: Final[str] = "contradiction not found in scope"


class RecordRequestError(Exception):
    """A request the record rules refuse (HTTP 400)."""

    def __init__(self, detail: str) -> None:
        self.detail: str
        self.detail = detail
        super().__init__(detail)


class RecordNotFoundError(Exception):
    """No such record or contradiction in the caller's tenant and space (404).

    Missing and owned-by-another-scope get the same answer, so a caller
    cannot learn that an id exists elsewhere.
    """

    def __init__(self, detail: str = _NOT_FOUND_DETAIL) -> None:
        self.detail: str
        self.detail = detail
        super().__init__(detail)


class RecordConflictError(Exception):
    """The record's state no longer allows the change (HTTP 409)."""

    def __init__(self, detail: str) -> None:
        self.detail: str
        self.detail = detail
        super().__init__(detail)


# --- keys and the deterministic rule ----------------------------------------


def normalize_key(text: str) -> str:
    """Case-folded, whitespace-collapsed: ``Example Co`` and ``example  co`` match."""
    return " ".join(text.casefold().split())


def optional_key(text: str | None) -> str | None:
    return None if text is None else normalize_key(text)


def value_key(value: RecordValue | None) -> str | None:
    """A canonical comparison key for a value and its unit (not its period).

    Numbers compare numerically (``100`` equals ``100.0``), strings compare
    case-folded and whitespace-collapsed, booleans compare as booleans.
    """
    if value is None:
        return None
    scalar = value.value
    if isinstance(scalar, bool):
        canonical: list[str | float | bool] = ["bool", scalar]
    elif isinstance(scalar, int | float):
        canonical = ["number", float(scalar)]
    else:
        canonical = ["text", normalize_key(scalar)]
    canonical.append(normalize_key(value.unit) if value.unit else "")
    return json.dumps(canonical)


def default_contradiction_kind(
    kind: RecordKind,
    value: RecordValue | None,
) -> ContradictionKind:
    """Whether the disputed property can change over time, decided by kind.

    Decisions, commitments and policies get revisited, and a metric without a
    period is a running figure: a later source may correctly state another
    value (``time_varying``). An experiment has one result, a metric for a
    named period has one value, and a fact defaults to one truth (``fixed``):
    a difference means one source is wrong. The model check may override it.
    """
    match kind:
        case RecordKind.DECISION | RecordKind.COMMITMENT | RecordKind.POLICY:
            return ContradictionKind.TIME_VARYING
        case RecordKind.METRIC:
            if value is not None and value.period is not None:
                return ContradictionKind.FIXED
            return ContradictionKind.TIME_VARYING
        case RecordKind.EXPERIMENT_RESULT | RecordKind.FACT:
            return ContradictionKind.FIXED


def validity_overlaps(first: TypedRecord, second: TypedRecord) -> bool:
    """Whether the two validity intervals ``[valid_from, valid_to)`` overlap.

    A missing bound is open on that side; touching intervals (one ends when
    the other starts) do not overlap.
    """
    first_start = _bound(first.valid_from)
    first_end = _bound(first.valid_to)
    second_start = _bound(second.valid_from)
    second_end = _bound(second.valid_to)
    starts_before_second_ends = (
        second_end is None or first_start is None or first_start < second_end
    )
    second_starts_before_first_ends = (
        first_end is None or second_start is None or second_start < first_end
    )
    return starts_before_second_ends and second_starts_before_first_ends


def rule_decidable(first: TypedRecord, second: TypedRecord) -> bool:
    """Whether :func:`rule_contradiction` can settle this pair on its own.

    It can when both records name an attribute and either the attributes
    differ (different properties never contradict) or both carry a value.
    """
    first_attribute = optional_key(first.attribute)
    second_attribute = optional_key(second.attribute)
    if first_attribute is None or second_attribute is None:
        return False
    if first_attribute != second_attribute:
        return True
    return first.value is not None and second.value is not None


def rule_contradiction(new: TypedRecord, existing: TypedRecord) -> str | None:
    """The deterministic contradiction rule; the reason, or ``None``.

    Two records contradict when they share the subject, the kind, the
    attribute and the value's period, their validity overlaps, and their
    values (with units) differ. Anything less specific is never flagged by
    this rule: Graphiti's guidance is that a contradiction needs the two to
    be unable to both be true, never mere recency or a progress update.
    """
    if not _same_slot(new, existing) or not validity_overlaps(new, existing):
        return None
    if value_key(new.value) == value_key(existing.value):
        return None
    return (
        f"{new.kind.value} '{new.attribute}' of {new.subject}: "
        f"{format_value(existing.value)} (record {existing.record_id}) vs "
        f"{format_value(new.value)} (record {new.record_id}) over overlapping "
        "validity"
    )


def _same_slot(new: TypedRecord, existing: TypedRecord) -> bool:
    """Same subject, kind, attribute and value period, both carrying a value."""
    attribute = optional_key(new.attribute)
    return (
        normalize_key(new.subject) == normalize_key(existing.subject)
        and new.kind is existing.kind
        and attribute is not None
        and attribute == optional_key(existing.attribute)
        and new.value is not None
        and existing.value is not None
        and optional_key(new.value.period) == optional_key(existing.value.period)
    )


def open_pair_key(
    tenant_id: str,
    space_id: str,
    first_record_id: str,
    second_record_id: str,
) -> str:
    """An unambiguous key for an unordered record pair within one space."""
    low, high = sorted((first_record_id, second_record_id))
    return json.dumps([tenant_id, space_id, low, high])


def allowed_transition(current: RecordStatus, target: RecordStatus) -> bool:
    return target in _ALLOWED_TRANSITIONS[current]


def record_valid_at(record: TypedRecord, instant: datetime) -> bool:
    start = _bound(record.valid_from)
    end = _bound(record.valid_to)
    return (start is None or start <= instant) and (end is None or instant < end)


def status_at(record: TypedRecord, as_of: datetime) -> RecordStatus | None:
    """The record's status at ``as_of``, or ``None`` before it was written."""
    created = _bound(record.created_at)
    if created is None or created > as_of:
        return None
    status: RecordStatus | None = None
    for change in record.status_history:
        changed = _bound(change.changed_at)
        if changed is not None and changed <= as_of:
            status = change.status
    return status


def record_as_of(record: TypedRecord, as_of: datetime | None) -> TypedRecord | None:
    """The record as a reader at ``as_of`` would have seen it (None: unseen)."""
    if as_of is None:
        return record
    status = status_at(record, as_of)
    if status is None:
        return None
    history = [
        change
        for change in record.status_history
        if (changed := _bound(change.changed_at)) is not None and changed <= as_of
    ]
    corrected_by = record.corrected_by if status is RecordStatus.CORRECTED else None
    return record.model_copy(
        update={
            "status": status,
            "status_history": history,
            "corrected_by": corrected_by,
        },
    )


def contradiction_open_at(
    contradiction: RecordContradiction,
    as_of: datetime | None,
) -> bool:
    if as_of is None:
        return contradiction.state is ContradictionState.OPEN
    created = _bound(contradiction.created_at)
    if created is None or created > as_of:
        return False
    resolved = _bound(contradiction.resolved_at)
    return resolved is None or resolved > as_of


# --- rendering ----------------------------------------------------------------


def format_value(value: RecordValue | None) -> str:
    if value is None:
        return "no value"
    scalar = value.value
    text = ("true" if scalar else "false") if isinstance(scalar, bool) else str(scalar)
    if value.unit:
        text = f"{text} {value.unit}"
    if value.period:
        text = f"{text} ({value.period})"
    return text


def render_record_line(record: TypedRecord) -> str:
    """One prompt-ready line: status, kind, subject, statement, validity, source."""
    marker = record.status.value
    if record.status is RecordStatus.PROPOSED:
        marker = "proposed, unconfirmed"
    if record.open_contradictions:
        marker = f"{marker}, disputed"
    head = f"[{marker}] {record.kind.value} | {record.subject}"
    if record.attribute:
        head = f"{head} | {record.attribute}"
    line = f"{head}: {record.statement}"
    if record.value is not None:
        line = f"{line} (value: {format_value(record.value)})"
    validity = _validity_text(record)
    if validity:
        line = f"{line} [valid {validity}]"
    source = _single_line(record.source.quote)
    line = f'{line} -- source: "{source}" ({_source_reference(record.source)})'
    return f"{line} [record {record.record_id}]"


def export_filename(subject: str) -> str:
    slug = _SLUG_PATTERN.sub("-", subject.casefold()).strip("-")[:_SLUG_MAX]
    return f"{slug.strip('-') or 'subject'}.md"


def records_markdown(  # noqa: PLR0913 - one argument per header field.
    *,
    subject: str,
    space_id: str,
    records: Sequence[TypedRecord],
    contradictions: Sequence[RecordContradiction],
    exported_at: str,
    as_of: str | None,
) -> str:
    """A subject's confirmed records as one readable Markdown file.

    A mirror for people and agents to read and diff (the idea of Letta's
    MemFS); ECHOMANCER stays the store, so the file says how to change it.
    """
    moment = f" as of {as_of}" if as_of else ""
    lines = [
        f"# {subject}",
        "",
        (
            f"Confirmed records about `{subject}` in space `{space_id}`{moment}, "
            f"exported {exported_at}. This file is generated by ECHOMANCER: "
            "change the records through its API, not here."
        ),
    ]
    if not records:
        lines += ["", "No confirmed records."]
    for kind in RecordKind:
        of_kind = [record for record in records if record.kind is kind]
        if not of_kind:
            continue
        lines += ["", f"## {_KIND_HEADINGS[kind]}", ""]
        for record in of_kind:
            lines.extend(_markdown_record(record))
    if contradictions:
        lines += ["", "## Open contradictions", ""]
        lines.extend(
            (
                f"- {_single_line(item.reason)} (`{item.contradiction_id}`, "
                f"{item.kind.value}): records `{item.existing_record_id}` and "
                f"`{item.new_record_id}`"
            )
            for item in contradictions
        )
    return "\n".join(lines) + "\n"


def _markdown_record(record: TypedRecord) -> list[str]:
    label = f"**{record.attribute}**: " if record.attribute else ""
    first = f"- {label}{_single_line(record.statement)}"
    if record.value is not None:
        first = f"{first} (value: {format_value(record.value)})"
    lines = [first]
    validity = _validity_text(record)
    if validity:
        lines.append(f"  - valid: {validity}")
    quote = _single_line(record.source.quote)
    lines.append(f'  - source: "{quote}" ({_source_reference(record.source)})')
    confirmed = next(
        (
            change
            for change in reversed(record.status_history)
            if change.status is RecordStatus.CONFIRMED
        ),
        None,
    )
    confirmation = (
        f", confirmed {confirmed.changed_at} by {confirmed.changed_by}"
        if confirmed is not None
        else ""
    )
    lines.append(f"  - record: `{record.record_id}`{confirmation}")
    return lines


def _validity_text(record: TypedRecord) -> str:
    if record.valid_from is None and record.valid_to is None:
        return ""
    return f"{record.valid_from or 'open'} to {record.valid_to or 'open'}"


def _source_reference(source: RecordSource) -> str:
    parts = [source.uri]
    if source.span:
        parts.append(source.span)
    if source.author:
        parts.append(f"by {source.author}")
    if source.captured_at:
        parts.append(f"captured {source.captured_at}")
    return ", ".join(parts)


def _single_line(text: str) -> str:
    return " ".join(text.split())


def _bound(value: str | None) -> datetime | None:
    if value is None:
        return None
    return record_instant(value)


# --- storage contract -----------------------------------------------------------


@dataclass(frozen=True, slots=True)
class StoredRecord:
    """A record as the store keeps it: the contract model plus its tenant."""

    tenant_id: str
    record: TypedRecord
    embedding: list[float] | None = None

    @property
    def subject_key(self) -> str:
        return normalize_key(self.record.subject)

    @property
    def attribute_key(self) -> str | None:
        return optional_key(self.record.attribute)


@dataclass(frozen=True, slots=True)
class StoredContradiction:
    tenant_id: str
    contradiction: RecordContradiction

    @property
    def open_pair_key(self) -> str:
        """The key no two open contradictions of one record pair may share."""
        return open_pair_key(
            self.tenant_id,
            self.contradiction.space_id,
            self.contradiction.existing_record_id,
            self.contradiction.new_record_id,
        )

    @property
    def subject_key(self) -> str:
        return normalize_key(self.contradiction.subject)


@dataclass(frozen=True, slots=True)
class ContradictionResolution:
    """The fields a resolve writes onto an open contradiction."""

    outcome: ContradictionOutcome
    resolution_source: ResolutionSource
    resolution_reason: str
    resolution_evidence: RecordSource | None
    resolved_by: str
    resolved_at: str
    correction_record_id: str | None


class RecordStore(Protocol):
    """Persistence for records and contradictions, pinned to tenant and space.

    Every method takes the tenant and space and must never return or touch a
    row outside them. Status updates are compare-and-set on the expected
    current status, so two concurrent changes cannot both apply.
    """

    async def create_record(self, record: StoredRecord) -> None: ...

    async def create_correction(
        self,
        record: StoredRecord,
        *,
        original_id: str,
        expected_status: RecordStatus,
        original_history: Sequence[RecordStatusChange],
    ) -> bool: ...

    async def get_record(
        self,
        tenant_id: str,
        space_id: str,
        record_id: str,
    ) -> StoredRecord | None: ...

    async def list_records(  # noqa: PLR0913 - one argument per filter.
        self,
        tenant_id: str,
        space_id: str,
        *,
        subject_key: str | None = None,
        kind: RecordKind | None = None,
        attribute_key: str | None = None,
        record_ids: Sequence[str] | None = None,
        limit: int = RECORD_SCAN_LIMIT,
    ) -> list[StoredRecord]: ...

    async def update_status(  # noqa: PLR0913 - one argument per written field.
        self,
        tenant_id: str,
        space_id: str,
        record_id: str,
        *,
        expected: RecordStatus,
        status: RecordStatus,
        history: Sequence[RecordStatusChange],
        corrected_by: str | None = None,
    ) -> bool: ...

    async def dense_candidates(
        self,
        tenant_id: str,
        space_id: str,
        embedding: Sequence[float],
        statuses: Sequence[RecordStatus] | None,
        limit: int,
    ) -> list[StoredRecord]: ...

    async def lexical_candidates(
        self,
        tenant_id: str,
        space_id: str,
        text: str,
        statuses: Sequence[RecordStatus] | None,
        limit: int,
    ) -> list[StoredRecord]: ...

    async def create_contradiction(
        self, contradiction: StoredContradiction
    ) -> RecordContradiction: ...

    async def get_contradiction(
        self,
        tenant_id: str,
        space_id: str,
        contradiction_id: str,
    ) -> StoredContradiction | None: ...

    async def list_contradictions(  # noqa: PLR0913 - one argument per filter.
        self,
        tenant_id: str,
        space_id: str,
        *,
        states: Sequence[ContradictionState] | None = None,
        subject_key: str | None = None,
        record_ids: Sequence[str] | None = None,
        limit: int = RECORD_SCAN_LIMIT,
    ) -> list[StoredContradiction]: ...

    async def resolve_contradiction(
        self,
        tenant_id: str,
        space_id: str,
        contradiction_id: str,
        resolution: ContradictionResolution,
    ) -> bool: ...


@dataclass(frozen=True, slots=True)
class JudgedContradiction:
    """One pair the model check says cannot both be true."""

    record_id: str
    kind: ContradictionKind
    reason: str


class ContradictionJudge(Protocol):
    async def judge(
        self,
        new: TypedRecord,
        candidates: Sequence[TypedRecord],
    ) -> list[JudgedContradiction]: ...


type RecordEmbedder = Callable[[str], Awaitable[list[float] | None]]
type Clock = Callable[[], datetime]


def utc_now() -> datetime:
    return datetime.now(UTC)


async def _no_embedding(text: str) -> list[float] | None:
    _ = text
    return None


# --- the service ----------------------------------------------------------------


@dataclass(slots=True)
class RecordService:
    """The record rules over a :class:`RecordStore`.

    ``judge`` is consulted only when ``model_check_enabled`` and the space may
    call a model; any judge failure is logged and the write keeps the rule's
    result, so a model outage never blocks or alters a record write.
    """

    store: RecordStore
    embed: RecordEmbedder = _no_embedding
    judge: ContradictionJudge | None = None
    model_check_enabled: bool = False
    llm_free_spaces: frozenset[str] = field(default_factory=frozenset)
    clock: Clock = utc_now

    async def create(self, request: RecordCreateRequest) -> RecordWriteResponse:
        now = self._now()
        record = TypedRecord(
            record_id=str(uuid4()),
            space_id=request.scope.space_id,
            kind=request.kind,
            subject=redact_identifier_text(request.subject),
            attribute=_redacted_identifier(request.attribute),
            statement=redacted_text(request.statement),
            value=_redacted_value(request.value),
            source=_redacted_source(request.source),
            valid_from=request.valid_from,
            valid_to=request.valid_to,
            status=request.status,
            status_history=[
                _change(
                    request.scope,
                    status=request.status,
                    previous=None,
                    at=now,
                    reason=request.reason,
                ),
            ],
            created_at=now,
            created_by=request.scope.user_id,
            agent_id=request.scope.agent_id,
            metadata=redacted_object(request.metadata),
        )
        await self.store.create_record(
            StoredRecord(
                tenant_id=request.scope.tenant_id,
                record=record,
                embedding=await self._embedding(record),
            ),
        )
        contradictions = await self._detect(request.scope, record)
        _LOGGER.info(
            "record written",
            extra={
                "tenant_id": request.scope.tenant_id,
                "space_id": request.scope.space_id,
                "record_id": record.record_id,
                "kind": record.kind.value,
                "status": record.status.value,
                "contradictions": len(contradictions),
            },
        )
        return RecordWriteResponse(
            record=_with_open(record, contradictions),
            contradictions=contradictions,
        )

    async def get(self, request: RecordGetRequest) -> RecordGetResponse:
        record = await self._require(request.scope, request.record_id)
        chain = await self._chain(request.scope, record)
        contradictions = [
            stored.contradiction
            for stored in await self.store.list_contradictions(
                request.scope.tenant_id,
                request.scope.space_id,
                record_ids=[record.record_id],
            )
        ]
        decorated = await self._decorate(request.scope, [record, *chain])
        by_id = {item.record_id: item for item in decorated}
        return RecordGetResponse(
            record=by_id[record.record_id],
            chain=[by_id[item.record_id] for item in chain],
            contradictions=[_redacted_contradiction(item) for item in contradictions],
        )

    async def list_records(self, request: RecordListRequest) -> RecordListResponse:
        as_of = _bound(request.as_of)
        valid_at = _bound(request.valid_at)
        statuses = _requested_statuses(request.status, request.include_history)
        rows = await self.store.list_records(
            request.scope.tenant_id,
            request.scope.space_id,
            subject_key=optional_key(request.subject),
            kind=request.kind,
            attribute_key=optional_key(request.attribute),
        )
        matches: list[TypedRecord] = []
        for stored in rows:
            record = record_as_of(stored.record, as_of)
            if record is None or record.status not in statuses:
                continue
            if valid_at is not None and not record_valid_at(record, valid_at):
                continue
            matches.append(record)
        start = (request.page - 1) * request.page_size
        page = matches[start : start + request.page_size]
        return RecordListResponse(
            results=await self._decorate(request.scope, page, as_of=as_of),
            total=len(matches),
            page=request.page,
            page_size=request.page_size,
        )

    async def set_status(
        self,
        record_id: str,
        request: RecordStatusRequest,
    ) -> RecordWriteResponse:
        record = await self._require(request.scope, record_id)
        target = RecordStatus(request.status)
        if not allowed_transition(record.status, target):
            detail = f"record is {record.status.value}; it cannot become {target.value}"
            raise RecordConflictError(detail)
        change = _change(
            request.scope,
            status=target,
            previous=record.status,
            at=self._now(),
            reason=request.reason,
            source=_redacted_optional_source(request.source),
        )
        updated = await self._transition(request.scope, record, change)
        contradictions: list[RecordContradiction] = []
        if target is RecordStatus.CONFIRMED:
            contradictions = await self._detect(request.scope, updated)
        _LOGGER.info(
            "record status changed",
            extra={
                "tenant_id": request.scope.tenant_id,
                "space_id": request.scope.space_id,
                "record_id": record_id,
                "status": target.value,
                "previous": record.status.value,
                "user_id": request.scope.user_id,
            },
        )
        decorated = await self._decorate(request.scope, [updated])
        return RecordWriteResponse(record=decorated[0], contradictions=contradictions)

    async def correct(
        self,
        record_id: str,
        request: RecordCorrectRequest,
    ) -> RecordCorrectResponse:
        original = await self._require(request.scope, record_id)
        corrected, correction = await self._write_correction(
            request.scope,
            original,
            request,
            related_id=None,
        )
        contradictions = await self._detect(request.scope, correction)
        decorated = await self._decorate(request.scope, [corrected, correction])
        return RecordCorrectResponse(
            corrected=decorated[0],
            record=decorated[1],
            contradictions=contradictions,
        )

    async def list_contradictions(
        self,
        request: ContradictionListRequest,
    ) -> ContradictionListResponse:
        states = request.state or [ContradictionState.OPEN]
        rows = await self.store.list_contradictions(
            request.scope.tenant_id,
            request.scope.space_id,
            states=states,
            subject_key=optional_key(request.subject),
            record_ids=None if request.record_id is None else [request.record_id],
        )
        start = (request.page - 1) * request.page_size
        page = rows[start : start + request.page_size]
        return ContradictionListResponse(
            results=[_redacted_contradiction(item.contradiction) for item in page],
            total=len(rows),
            page=request.page,
            page_size=request.page_size,
        )

    async def resolve_contradiction(
        self,
        contradiction_id: str,
        request: ContradictionResolveRequest,
    ) -> ContradictionResolveResponse:
        scope = request.scope
        stored = await self.store.get_contradiction(
            scope.tenant_id,
            scope.space_id,
            contradiction_id,
        )
        if stored is None:
            raise RecordNotFoundError(_CONTRADICTION_NOT_FOUND_DETAIL)
        contradiction = stored.contradiction
        if contradiction.state is not ContradictionState.OPEN:
            detail = "contradiction is already resolved"
            raise RecordConflictError(detail)
        existing = await self._require(scope, contradiction.existing_record_id)
        new = await self._require(scope, contradiction.new_record_id)
        _require_resolvable(request.outcome, existing=existing, new=new)
        now = self._now()
        correction_id = (
            str(uuid4())
            if request.outcome is ContradictionOutcome.CLOSE_EXISTING
            else None
        )
        evidence = _redacted_optional_source(request.evidence)
        resolved = await self.store.resolve_contradiction(
            scope.tenant_id,
            scope.space_id,
            contradiction_id,
            ContradictionResolution(
                outcome=request.outcome,
                resolution_source=request.resolution_source,
                resolution_reason=redacted_text(request.reason),
                resolution_evidence=evidence,
                resolved_by=scope.user_id,
                resolved_at=now,
                correction_record_id=correction_id,
            ),
        )
        if not resolved:
            detail = "contradiction is already resolved"
            raise RecordConflictError(detail)
        existing, new, correction = await self._apply_outcome(
            request,
            contradiction_id,
            existing=existing,
            new=new,
            correction_id=correction_id,
            evidence=evidence,
        )
        _LOGGER.info(
            "record contradiction resolved",
            extra={
                "tenant_id": scope.tenant_id,
                "space_id": scope.space_id,
                "contradiction_id": contradiction_id,
                "outcome": request.outcome.value,
                "resolution_source": request.resolution_source.value,
                "user_id": scope.user_id,
            },
        )
        after = await self.store.get_contradiction(
            scope.tenant_id,
            scope.space_id,
            contradiction_id,
        )
        decorated = await self._decorate(
            scope,
            [existing, new] + ([correction] if correction is not None else []),
        )
        return ContradictionResolveResponse(
            contradiction=_redacted_contradiction(
                (after or stored).contradiction,
            ),
            existing_record=decorated[0],
            new_record=decorated[1],
            correction=decorated[2] if correction is not None else None,
        )

    async def search(
        self,
        scope: MemoryScope,
        query: str,
        *,
        limit: int,
        include_history: bool = False,
        as_of: datetime | None = None,
    ) -> list[TypedRecord]:
        """Records of the scope's space that match ``query``, best first.

        Dense (cosine over the stored embeddings, exact within the space) and
        BM25 legs are fused with reciprocal rank fusion. Each leg degrades to
        empty on failure, so a read never fails because of records.
        """
        statuses = (
            None if include_history or as_of is not None else list(CURRENT_STATUSES)
        )
        embedding = await self._query_embedding(query)
        dense: list[StoredRecord] = []
        if embedding is not None:
            dense = await self.store.dense_candidates(
                scope.tenant_id,
                scope.space_id,
                embedding,
                statuses,
                RECORD_SEARCH_CANDIDATES,
            )
        lexical = await self.store.lexical_candidates(
            scope.tenant_id,
            scope.space_id,
            query,
            statuses,
            RECORD_SEARCH_CANDIDATES,
        )
        allowed = set(RecordStatus) if include_history else set(CURRENT_STATUSES)
        matches: list[TypedRecord] = []
        for stored in fuse_record_rankings(dense, lexical):
            if stored.tenant_id != scope.tenant_id:
                continue
            record = record_as_of(stored.record, as_of)
            if record is None or record.space_id != scope.space_id:
                continue
            if record.status not in allowed:
                continue
            matches.append(record)
            if len(matches) == limit:
                break
        return await self._decorate(scope, matches, as_of=as_of)

    async def context_section(
        self,
        scope: MemoryScope,
        query: str,
        *,
        limit: int,
        include_history: bool = False,
        as_of: datetime | None = None,
    ) -> MemoryContextSection | None:
        """The ``records`` context section, or ``None`` when nothing matched."""
        records = await self.search(
            scope,
            query,
            limit=limit,
            include_history=include_history,
            as_of=as_of,
        )
        if not records:
            return None
        return MemoryContextSection(
            source="records",
            content="\n".join(render_record_line(record) for record in records),
            facts=[_record_fact(record) for record in records],
        )

    async def export(self, request: RecordExportRequest) -> RecordExportResponse:
        as_of = _bound(request.as_of)
        rows = await self.store.list_records(
            request.scope.tenant_id,
            request.scope.space_id,
            subject_key=normalize_key(request.subject),
        )
        confirmed = [
            record
            for stored in rows
            if (record := record_as_of(stored.record, as_of)) is not None
            and record.status is RecordStatus.CONFIRMED
        ]
        confirmed.sort(key=lambda record: (record.created_at, record.record_id))
        contradictions = [
            stored.contradiction
            for stored in await self.store.list_contradictions(
                request.scope.tenant_id,
                request.scope.space_id,
                subject_key=normalize_key(request.subject),
            )
            if contradiction_open_at(stored.contradiction, as_of)
        ]
        subject = redact_identifier_text(request.subject)
        markdown = records_markdown(
            subject=subject,
            space_id=request.scope.space_id,
            records=[_redacted_record(record) for record in confirmed],
            contradictions=[_redacted_contradiction(item) for item in contradictions],
            exported_at=self._now(),
            as_of=request.as_of,
        )
        return RecordExportResponse(
            subject=subject,
            filename=export_filename(subject),
            markdown=markdown,
            records=len(confirmed),
        )

    # --- internals ------------------------------------------------------------

    def _now(self) -> str:
        return self.clock().astimezone(UTC).isoformat()

    async def _require(self, scope: MemoryScope, record_id: str) -> TypedRecord:
        stored = await self.store.get_record(
            scope.tenant_id,
            scope.space_id,
            record_id,
        )
        if (
            stored is None
            or stored.tenant_id != scope.tenant_id
            or stored.record.space_id != scope.space_id
        ):
            raise RecordNotFoundError
        return stored.record

    async def _transition(
        self,
        scope: MemoryScope,
        record: TypedRecord,
        change: RecordStatusChange,
        *,
        corrected_by: str | None = None,
    ) -> TypedRecord:
        history = [*record.status_history, change]
        applied = await self.store.update_status(
            scope.tenant_id,
            scope.space_id,
            record.record_id,
            expected=record.status,
            status=change.status,
            history=history,
            corrected_by=corrected_by,
        )
        if not applied:
            detail = "record status changed concurrently; read it again"
            raise RecordConflictError(detail)
        update: dict[str, object] = {"status": change.status, "status_history": history}
        if corrected_by is not None:
            update["corrected_by"] = corrected_by
        if change.status not in CURRENT_STATUSES:
            await self._close_stale(scope, record.record_id, change)
        return record.model_copy(update=update)

    async def _close_stale(
        self,
        scope: MemoryScope,
        record_id: str,
        change: RecordStatusChange,
    ) -> None:
        """Close the open contradictions of a record that is no longer current.

        A contradiction compares two current records; once one is rejected or
        corrected the dispute no longer applies (a correction is checked on
        its own). Each is resolved ``no_longer_applies`` by the ``rule``, with
        the status change as the recorded reason.
        """
        rows = await self.store.list_contradictions(
            scope.tenant_id,
            scope.space_id,
            states=[ContradictionState.OPEN],
            record_ids=[record_id],
        )
        if not rows:
            return
        why = f"record {record_id} became {change.status.value}"
        if change.reason:
            why = f"{why}: {change.reason}"
        if change.related_id and change.status is RecordStatus.CORRECTED:
            why = f"{why} (corrected by record {change.related_id})"
        for stored in rows:
            closed = await self.store.resolve_contradiction(
                scope.tenant_id,
                scope.space_id,
                stored.contradiction.contradiction_id,
                ContradictionResolution(
                    outcome=ContradictionOutcome.NO_LONGER_APPLIES,
                    resolution_source=ResolutionSource.RULE,
                    # The status reason is already redacted; the ids are not
                    # secrets.
                    resolution_reason=redact_identifier_text(why),
                    resolution_evidence=change.source,
                    resolved_by=scope.user_id,
                    resolved_at=change.changed_at,
                    correction_record_id=None,
                ),
            )
            if closed:
                _LOGGER.info(
                    "record contradiction closed as no longer applying",
                    extra={
                        "tenant_id": scope.tenant_id,
                        "space_id": scope.space_id,
                        "contradiction_id": stored.contradiction.contradiction_id,
                        "record_id": record_id,
                        "status": change.status.value,
                    },
                )

    async def _write_correction(
        self,
        scope: MemoryScope,
        original: TypedRecord,
        request: RecordCorrectRequest,
        *,
        related_id: str | None,
        record_id: str | None = None,
    ) -> tuple[TypedRecord, TypedRecord]:
        if not allowed_transition(original.status, RecordStatus.CORRECTED):
            detail = f"record is {original.status.value}; it cannot be corrected"
            raise RecordConflictError(detail)
        valid_from = request.valid_from or original.valid_from
        valid_to = request.valid_to or original.valid_to
        try:
            _require_ordered(valid_from, valid_to)
        except ValueError as error:
            raise RecordRequestError(str(error)) from error
        now = self._now()
        correction_id = record_id or str(uuid4())
        source = _redacted_source(request.source)
        reason = redacted_text(request.reason)
        correction = TypedRecord(
            record_id=correction_id,
            space_id=scope.space_id,
            kind=original.kind,
            subject=original.subject,
            attribute=_redacted_identifier(request.attribute) or original.attribute,
            statement=(
                redacted_text(request.statement)
                if request.statement is not None
                else original.statement
            ),
            value=(
                _redacted_value(request.value)
                if request.value is not None
                else original.value
            ),
            source=source,
            valid_from=valid_from,
            valid_to=valid_to,
            status=RecordStatus(request.status),
            corrects=original.record_id,
            status_history=[
                _change(
                    scope,
                    status=RecordStatus(request.status),
                    previous=None,
                    at=now,
                    reason=reason,
                    related_id=related_id,
                ),
            ],
            created_at=now,
            created_by=scope.user_id,
            agent_id=scope.agent_id,
            metadata=original.metadata,
        )
        original_history = [
            *original.status_history,
            _change(
                scope,
                status=RecordStatus.CORRECTED,
                previous=original.status,
                at=now,
                reason=reason,
                source=source,
                related_id=correction_id,
            ),
        ]
        applied = await self.store.create_correction(
            StoredRecord(
                tenant_id=scope.tenant_id,
                record=correction,
                embedding=await self._embedding(correction),
            ),
            original_id=original.record_id,
            expected_status=original.status,
            original_history=original_history,
        )
        if not applied:
            detail = "record status changed concurrently; read it again"
            raise RecordConflictError(detail)
        await self._close_stale(scope, original.record_id, original_history[-1])
        _LOGGER.info(
            "record corrected",
            extra={
                "tenant_id": scope.tenant_id,
                "space_id": scope.space_id,
                "record_id": original.record_id,
                "correction_id": correction_id,
                "user_id": scope.user_id,
            },
        )
        corrected = original.model_copy(
            update={
                "status": RecordStatus.CORRECTED,
                "corrected_by": correction_id,
                "status_history": original_history,
            },
        )
        return corrected, correction

    async def _apply_outcome(  # noqa: PLR0913 - one argument per resolution input.
        self,
        request: ContradictionResolveRequest,
        contradiction_id: str,
        *,
        existing: TypedRecord,
        new: TypedRecord,
        correction_id: str | None,
        evidence: RecordSource | None,
    ) -> tuple[TypedRecord, TypedRecord, TypedRecord | None]:
        scope = request.scope
        reason = redacted_text(request.reason)
        now = self._now()
        match request.outcome:
            case ContradictionOutcome.KEEP_EXISTING:
                if new.status in CURRENT_STATUSES:
                    new = await self._transition(
                        scope,
                        new,
                        _change(
                            scope,
                            status=RecordStatus.REJECTED,
                            previous=new.status,
                            at=now,
                            reason=reason,
                            source=evidence,
                            related_id=contradiction_id,
                        ),
                    )
                return existing, new, None
            case ContradictionOutcome.KEEP_NEW:
                if existing.status in CURRENT_STATUSES:
                    existing = await self._transition(
                        scope,
                        existing,
                        _change(
                            scope,
                            status=RecordStatus.CORRECTED,
                            previous=existing.status,
                            at=now,
                            reason=reason,
                            source=evidence or new.source,
                            related_id=new.record_id,
                        ),
                        corrected_by=new.record_id,
                    )
                if new.status is RecordStatus.PROPOSED:
                    new = await self._transition(
                        scope,
                        new,
                        _change(
                            scope,
                            status=RecordStatus.CONFIRMED,
                            previous=new.status,
                            at=now,
                            reason=reason,
                            source=evidence,
                            related_id=contradiction_id,
                        ),
                    )
                return existing, new, None
            case (
                ContradictionOutcome.KEEP_BOTH | ContradictionOutcome.NO_LONGER_APPLIES
            ):
                return existing, new, None
            case ContradictionOutcome.CLOSE_EXISTING:
                corrected, correction = await self._write_correction(
                    scope,
                    existing,
                    RecordCorrectRequest(
                        scope=scope,
                        source=evidence or new.source,
                        reason=request.reason,
                        valid_to=new.valid_from,
                        status=_correction_status(existing.status),
                    ),
                    related_id=contradiction_id,
                    record_id=correction_id,
                )
                return corrected, new, correction

    async def _detect(
        self,
        scope: MemoryScope,
        record: TypedRecord,
    ) -> list[RecordContradiction]:
        """Open a contradiction for each confirmed record this one disagrees with."""
        if record.status not in CURRENT_STATUSES:
            return []
        rows = await self.store.list_records(
            scope.tenant_id,
            scope.space_id,
            subject_key=normalize_key(record.subject),
            kind=record.kind,
        )
        others = [
            stored.record
            for stored in rows
            if stored.record.record_id != record.record_id
            and stored.record.status is RecordStatus.CONFIRMED
        ]
        if not others:
            return []
        already = {
            frozenset(
                (
                    item.contradiction.existing_record_id,
                    item.contradiction.new_record_id,
                ),
            )
            for item in await self.store.list_contradictions(
                scope.tenant_id,
                scope.space_id,
                states=[ContradictionState.OPEN],
                record_ids=[record.record_id],
            )
        }
        opened: list[RecordContradiction] = []
        undecided: list[TypedRecord] = []
        for other in others:
            if frozenset((other.record_id, record.record_id)) in already:
                continue
            reason = rule_contradiction(record, other)
            if reason is not None:
                item = await self._open(
                    scope,
                    new=record,
                    existing=other,
                    kind=default_contradiction_kind(record.kind, record.value),
                    detector=ContradictionDetector.RULE,
                    reason=reason,
                )
                if item is not None:
                    opened.append(item)
            elif not rule_decidable(record, other) and validity_overlaps(record, other):
                undecided.append(other)
        opened.extend(await self._model_check(scope, record, undecided))
        return opened

    async def _model_check(
        self,
        scope: MemoryScope,
        record: TypedRecord,
        candidates: Sequence[TypedRecord],
    ) -> list[RecordContradiction]:
        if (
            not candidates
            or not self.model_check_enabled
            or self.judge is None
            or scope.space_id in self.llm_free_spaces
        ):
            return []
        bounded = list(candidates[:MODEL_CHECK_MAX_CANDIDATES])
        try:
            verdicts = await self.judge.judge(record, bounded)
        except Exception as error:  # noqa: BLE001 - a model failure never blocks a write.
            _LOGGER.warning(
                "record model check failed; keeping the rule's result",
                extra={"error_type": type(error).__name__},
            )
            return []
        by_id = {candidate.record_id: candidate for candidate in bounded}
        opened: list[RecordContradiction] = []
        seen: set[str] = set()
        for verdict in verdicts:
            other = by_id.get(verdict.record_id)
            if other is None or verdict.record_id in seen:
                continue
            seen.add(verdict.record_id)
            item = await self._open(
                scope,
                new=record,
                existing=other,
                kind=verdict.kind,
                detector=ContradictionDetector.MODEL,
                reason=redacted_text(verdict.reason),
            )
            if item is not None:
                opened.append(item)
        return opened

    async def _open(  # noqa: PLR0913 - one argument per contradiction field.
        self,
        scope: MemoryScope,
        *,
        new: TypedRecord,
        existing: TypedRecord,
        kind: ContradictionKind,
        detector: ContradictionDetector,
        reason: str,
    ) -> RecordContradiction | None:
        """Open one contradiction; ``None`` when it was not newly opened.

        Race safety (see docs/records.md, "Concurrent writes"): the store
        keeps at most one open contradiction per record pair (Neo4j: a unique
        constraint on ``open_pair_key``, taken by ``MERGE``), so two writers
        that both see the pair open it once. After opening, both records are
        read again: if either left the current statuses meanwhile, the
        contradiction is closed at once, so a concurrent reject or correct
        can never leave a stale one behind.
        """
        contradiction = RecordContradiction(
            contradiction_id=str(uuid4()),
            space_id=scope.space_id,
            kind=kind,
            state=ContradictionState.OPEN,
            subject=existing.subject,
            record_kind=existing.kind,
            attribute=existing.attribute or new.attribute,
            existing_record_id=existing.record_id,
            new_record_id=new.record_id,
            detected_by=detector,
            reason=reason,
            created_at=self._now(),
        )
        holder = await self.store.create_contradiction(
            StoredContradiction(tenant_id=scope.tenant_id, contradiction=contradiction),
        )
        if holder.contradiction_id != contradiction.contradiction_id:
            return None
        for record_id in (existing.record_id, new.record_id):
            stored = await self.store.get_record(
                scope.tenant_id, scope.space_id, record_id
            )
            if stored is None or stored.record.status not in CURRENT_STATUSES:
                last = stored.record.status_history[-1] if stored else None
                await self._close_stale(
                    scope,
                    record_id,
                    last
                    or _change(
                        scope,
                        status=RecordStatus.REJECTED,
                        previous=None,
                        at=self._now(),
                        reason="the record is gone",
                    ),
                )
                return None
        _LOGGER.info(
            "record contradiction opened",
            extra={
                "tenant_id": scope.tenant_id,
                "space_id": scope.space_id,
                "contradiction_id": contradiction.contradiction_id,
                "existing_record_id": existing.record_id,
                "new_record_id": new.record_id,
                "detected_by": detector.value,
                "kind": kind.value,
            },
        )
        return contradiction

    async def _chain(
        self, scope: MemoryScope, record: TypedRecord
    ) -> list[TypedRecord]:
        """The correction chain through ``record`` (itself excluded), oldest first."""
        earlier: list[TypedRecord] = []
        later: list[TypedRecord] = []
        seen = {record.record_id}
        cursor = record
        for _step in range(_CHAIN_MAX_STEPS):
            previous_id = cursor.corrects
            if previous_id is None or previous_id in seen:
                break
            stored = await self.store.get_record(
                scope.tenant_id,
                scope.space_id,
                previous_id,
            )
            if stored is None:
                break
            seen.add(previous_id)
            earlier.append(stored.record)
            cursor = stored.record
        cursor = record
        for _step in range(_CHAIN_MAX_STEPS):
            next_id = cursor.corrected_by
            if next_id is None or next_id in seen:
                break
            stored = await self.store.get_record(
                scope.tenant_id, scope.space_id, next_id
            )
            if stored is None:
                break
            seen.add(next_id)
            later.append(stored.record)
            cursor = stored.record
        return [*reversed(earlier), *later]

    async def _decorate(
        self,
        scope: MemoryScope,
        records: Sequence[TypedRecord],
        *,
        as_of: datetime | None = None,
    ) -> list[TypedRecord]:
        """Attach each record's open contradiction ids and redact it outbound."""
        if not records:
            return []
        ids = [record.record_id for record in records]
        open_by_record: dict[str, list[str]] = {record_id: [] for record_id in ids}
        rows = await self.store.list_contradictions(
            scope.tenant_id,
            scope.space_id,
            states=None if as_of is not None else [ContradictionState.OPEN],
            record_ids=ids,
        )
        for stored in rows:
            item = stored.contradiction
            if not contradiction_open_at(item, as_of):
                continue
            for record_id in (item.existing_record_id, item.new_record_id):
                if record_id in open_by_record:
                    open_by_record[record_id].append(item.contradiction_id)
        return [
            _redacted_record(
                record.model_copy(
                    update={"open_contradictions": open_by_record[record.record_id]},
                ),
            )
            for record in records
        ]

    async def _embedding(self, record: TypedRecord) -> list[float] | None:
        return await self._query_embedding(embedding_text(record))

    async def _query_embedding(self, text: str) -> list[float] | None:
        try:
            return await self.embed(text)
        except Exception as error:  # noqa: BLE001 - embeddings are an enhancement.
            _LOGGER.warning(
                "record embedding failed; continuing without the dense leg",
                extra={"error_type": type(error).__name__},
            )
            return None


def embedding_text(record: TypedRecord) -> str:
    parts = [record.subject]
    if record.attribute:
        parts.append(record.attribute)
    parts.append(record.statement)
    return " ".join(parts)


def fuse_record_rankings(
    *rankings: Iterable[StoredRecord],
    k: int = _RRF_K,
) -> list[StoredRecord]:
    """Reciprocal rank fusion over record rankings (first arrival wins ties)."""
    scores: dict[str, float] = {}
    representatives: dict[str, StoredRecord] = {}
    for ranking in rankings:
        rank = 0
        seen: set[str] = set()
        for stored in ranking:
            record_id = stored.record.record_id
            if record_id in seen:
                continue
            seen.add(record_id)
            rank += 1
            scores[record_id] = scores.get(record_id, 0.0) + 1.0 / (k + rank)
            _ = representatives.setdefault(record_id, stored)
    arrival = {record_id: position for position, record_id in enumerate(scores)}
    ordered = sorted(
        scores, key=lambda record_id: (-scores[record_id], arrival[record_id])
    )
    return [representatives[record_id] for record_id in ordered]


def _requested_statuses(
    statuses: Sequence[RecordStatus],
    include_history: bool,
) -> frozenset[RecordStatus]:
    if statuses:
        return frozenset(statuses)
    if include_history:
        return frozenset(RecordStatus)
    return frozenset(CURRENT_STATUSES)


def _require_resolvable(
    outcome: ContradictionOutcome,
    *,
    existing: TypedRecord,
    new: TypedRecord,
) -> None:
    """Refuse an outcome whose effect the records' states no longer allow."""
    match outcome:
        case ContradictionOutcome.KEEP_NEW:
            if new.status not in CURRENT_STATUSES:
                detail = f"the new record is {new.status.value}; it cannot be kept"
                raise RecordConflictError(detail)
        case ContradictionOutcome.CLOSE_EXISTING:
            if existing.status not in CURRENT_STATUSES:
                detail = (
                    f"the existing record is {existing.status.value}; "
                    "it cannot be closed"
                )
                raise RecordConflictError(detail)
            if new.valid_from is None:
                detail = "close_existing needs the new record's valid_from"
                raise RecordRequestError(detail)
            try:
                _require_ordered(existing.valid_from, new.valid_from)
            except ValueError as error:
                detail = (
                    "close_existing needs the new record to start after the "
                    "existing one"
                )
                raise RecordRequestError(detail) from error
        case (
            ContradictionOutcome.KEEP_EXISTING
            | ContradictionOutcome.KEEP_BOTH
            | ContradictionOutcome.NO_LONGER_APPLIES
        ):
            return


def _require_ordered(valid_from: str | None, valid_to: str | None) -> None:
    start = _bound(valid_from)
    end = _bound(valid_to)
    if start is not None and end is not None and end <= start:
        detail = "valid_to must be after valid_from"
        raise ValueError(detail)


def _correction_status(
    status: RecordStatus,
) -> Literal[RecordStatus.PROPOSED, RecordStatus.CONFIRMED]:
    if status is RecordStatus.CONFIRMED:
        return RecordStatus.CONFIRMED
    return RecordStatus.PROPOSED


def _change(  # noqa: PLR0913 - one argument per history field.
    scope: MemoryScope,
    *,
    status: RecordStatus,
    previous: RecordStatus | None,
    at: str,
    reason: str | None,
    source: RecordSource | None = None,
    related_id: str | None = None,
) -> RecordStatusChange:
    return RecordStatusChange(
        status=status,
        previous=previous,
        changed_at=at,
        changed_by=scope.user_id,
        agent_id=scope.agent_id,
        reason=None if reason is None else redacted_text(reason),
        source=source,
        related_id=related_id,
    )


def _with_open(
    record: TypedRecord,
    contradictions: Sequence[RecordContradiction],
) -> TypedRecord:
    if not contradictions:
        return _redacted_record(record)
    return _redacted_record(
        record.model_copy(
            update={
                "open_contradictions": [
                    item.contradiction_id for item in contradictions
                ],
            },
        ),
    )


def _record_fact(record: TypedRecord) -> JsonObject:
    payload = JSON_OBJECT_ADAPTER.validate_python(
        record.model_dump(
            mode="json",
            exclude={"metadata", "status_history"},
            exclude_none=True,
        ),
    )
    return {key: value for key, value in payload.items() if value != []}


def _redacted_identifier(value: str | None) -> str | None:
    return None if value is None else redact_identifier_text(value)


def _redacted_source(source: RecordSource) -> RecordSource:
    return RecordSource(
        uri=redact_identifier_text(source.uri),
        quote=redacted_text(source.quote),
        span=_redacted_identifier(source.span),
        author=_redacted_identifier(source.author),
        captured_at=source.captured_at,
    )


def _redacted_optional_source(source: RecordSource | None) -> RecordSource | None:
    return None if source is None else _redacted_source(source)


def _redacted_value(value: RecordValue | None) -> RecordValue | None:
    if value is None or not isinstance(value.value, str):
        return value
    return value.model_copy(update={"value": redacted_text(value.value)})


def _redacted_record(record: TypedRecord) -> TypedRecord:
    """Redact a record outbound (stored text is redacted already; idempotent)."""
    return record.model_copy(
        update={
            "subject": redact_identifier_text(record.subject),
            "attribute": _redacted_identifier(record.attribute),
            "statement": redacted_text(record.statement),
            "value": _redacted_value(record.value),
            "source": _redacted_source(record.source),
            "metadata": redacted_object(record.metadata),
            "status_history": [
                change.model_copy(
                    update={
                        "reason": None
                        if change.reason is None
                        else redacted_text(change.reason),
                        "source": _redacted_optional_source(change.source),
                    },
                )
                for change in record.status_history
            ],
        },
    )


def _redacted_contradiction(item: RecordContradiction) -> RecordContradiction:
    """Redact a contradiction outbound.

    Its reasons are built from record text that was redacted before storage
    (or, for a caller's resolution reason, redacted when it was written), and
    they name record ids, which the opaque-value heuristic would erase; so the
    outbound pass removes only explicit credential shapes.
    """
    return item.model_copy(
        update={
            "subject": redact_identifier_text(item.subject),
            "attribute": _redacted_identifier(item.attribute),
            "reason": redact_identifier_text(item.reason),
            "resolution_reason": None
            if item.resolution_reason is None
            else redact_identifier_text(item.resolution_reason),
            "resolution_evidence": _redacted_optional_source(item.resolution_evidence),
        },
    )
