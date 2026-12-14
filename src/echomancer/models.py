import re
from collections.abc import Sized
from datetime import UTC, date, datetime
from enum import StrEnum
from typing import ClassVar, Final, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationInfo,
    field_validator,
    model_validator,
)

type JsonValue = (
    str | int | float | bool | list["JsonValue"] | dict[str, "JsonValue"] | None
)
type JsonObject = dict[str, JsonValue]


def _is_none(value: bool | None) -> bool:
    return value is None


def _is_false(value: bool) -> bool:
    return value is False


def _is_true(value: bool) -> bool:
    return value is True


def _is_empty(value: Sized) -> bool:
    return len(value) == 0


class ContractModel(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(
        extra="forbid",
        frozen=True,
        populate_by_name=True,
    )


class MemoryVisibility(StrEnum):
    PRIVATE_USER = "private_user"
    AGENT_PRIVATE = "agent_private"
    AGENT_SHARED = "agent_shared"
    CHANNEL = "channel"
    GUILD = "guild"
    TENANT = "tenant"
    GLOBAL = "global"


class SourceClient(StrEnum):
    DISCORD = "discord"


class ClientEventType(StrEnum):
    MESSAGE_CREATED = "message_created"
    MESSAGE_UPDATED = "message_updated"
    MESSAGE_DELETED = "message_deleted"
    REACTION_ADDED = "reaction_added"
    REACTION_REMOVED = "reaction_removed"
    CHANNEL_CREATED = "channel_created"
    CHANNEL_UPDATED = "channel_updated"
    CHANNEL_DELETED = "channel_deleted"
    THREAD_CREATED = "thread_created"
    THREAD_UPDATED = "thread_updated"
    THREAD_DELETED = "thread_deleted"
    ROLE_CREATED = "role_created"
    ROLE_UPDATED = "role_updated"
    ROLE_DELETED = "role_deleted"
    MEMBER_UPDATED = "member_updated"
    USER_DISCOVERED = "user_discovered"
    MEMBER_ROLE_ASSIGNED = "member_role_assigned"
    MEMBER_ROLE_UNASSIGNED = "member_role_unassigned"
    ATTACHMENT_DISCOVERED = "attachment_discovered"
    LINK_DISCOVERED = "link_discovered"
    TOPIC_UPDATED = "topic_updated"
    SKILL_PROPOSED = "skill_proposed"
    SKILL_APPROVED = "skill_approved"
    SKILL_USED = "skill_used"


class EventIngestStatus(StrEnum):
    ACCEPTED = "accepted"
    DUPLICATE = "duplicate"
    REJECTED = "rejected"
    FAILED = "failed"


class SkillStatus(StrEnum):
    PROPOSED = "proposed"
    APPROVED = "approved"
    REJECTED = "rejected"
    DISABLED = "disabled"


class MessageRole(StrEnum):
    USER = "user"
    ASSISTANT = "assistant"
    SYSTEM = "system"


class MemoryScope(ContractModel):
    tenant_id: str = Field(min_length=1)
    space_id: str = Field(min_length=1)
    agent_id: str = Field(min_length=1)
    session_id: str = Field(min_length=1)
    user_id: str = Field(min_length=1)
    visibility: MemoryVisibility
    guild_id: str | None = Field(default=None, min_length=1)
    channel_id: str | None = Field(default=None, min_length=1)


class MessageWriteRequest(ContractModel):
    scope: MemoryScope
    role: MessageRole
    content: str = Field(min_length=1)
    extract_entities: bool | None = Field(default=None, exclude_if=_is_none)
    extract_relations: bool | None = Field(default=None, exclude_if=_is_none)
    preview_extraction: bool = Field(default=False, exclude_if=_is_false)
    raw_text_documents: list["RawTextDocument"] = Field(
        default_factory=list,
        exclude_if=_is_empty,
    )
    ocr_image_references: list["OcrImageReference"] = Field(
        default_factory=list,
        exclude_if=_is_empty,
    )
    rustfs_source_references: list["RustFSSourceReference"] = Field(
        default_factory=list,
        exclude_if=_is_empty,
    )


class MessageWriteResponse(ContractModel):
    accepted: bool


class RawTextDocument(ContractModel):
    source_id: str = Field(min_length=1)
    text: str = Field(min_length=1)
    content_type: str = "text/plain"
    checksum_sha256: str | None = Field(default=None, min_length=1)


class OcrImageReference(ContractModel):
    source_id: str = Field(min_length=1)
    media_type: str = Field(min_length=1)
    size_bytes: int = Field(ge=1)
    checksum_sha256: str = Field(min_length=1)
    rustfs: "RustFSSourceReference | None" = None


class RustFSSourceReference(ContractModel):
    bucket: str = Field(min_length=1)
    object_key: str = Field(min_length=1)
    content_type: str = Field(min_length=1)
    size_bytes: int = Field(ge=1)
    checksum_sha256: str = Field(min_length=1)


class ExtractionPreviewRequest(ContractModel):
    scope: MemoryScope
    content: str | None = Field(default=None, min_length=1)
    raw_text_documents: list[RawTextDocument] = Field(default_factory=list)
    ocr_image_references: list[OcrImageReference] = Field(default_factory=list)
    rustfs_source_references: list[RustFSSourceReference] = Field(default_factory=list)
    extract_entities: bool | None = None
    extract_relations: bool | None = None


class ExtractionCandidate(ContractModel):
    kind: str = Field(min_length=1)
    text: str = Field(min_length=1)
    source_id: str = Field(min_length=1)
    confidence: float = Field(ge=0, le=1)


class ExtractionPreviewMetrics(ContractModel):
    documents: int = Field(ge=0)
    chunks: int = Field(ge=0)
    ocr_images: int = Field(ge=0)
    rustfs_objects: int = Field(ge=0)
    batch_size: int = Field(ge=1)
    max_concurrency: int = Field(ge=1)


class ExtractionPreviewProvenance(ContractModel):
    source_ids: list[str] = Field(default_factory=list)
    rustfs_objects: list[RustFSSourceReference] = Field(default_factory=list)


class ExtractionPreviewResponse(ContractModel):
    candidates: list[ExtractionCandidate] = Field(default_factory=list)
    metrics: ExtractionPreviewMetrics
    provenance: ExtractionPreviewProvenance
    extract_entities: bool
    extract_relations: bool


class ContextRequest(ContractModel):
    scope: MemoryScope
    query: str = Field(min_length=1)
    limit: int = Field(default=8, ge=1, le=30)


class ContextResponse(ContractModel):
    context: str


class MemoryContextSection(ContractModel):
    source: str = Field(min_length=1)
    memory_type: str | None = Field(default=None, min_length=1, exclude_if=_is_none)
    content: str = Field(min_length=1)
    facts: list[JsonObject] = Field(default_factory=list)


class MemoryContextRequest(ContractModel):
    scope: MemoryScope
    query: str = Field(min_length=1)
    include_short_term: bool = True
    include_long_term: bool = True
    include_reasoning: bool = True
    include_graph: bool = True
    max_items: int = Field(default=8, ge=1, le=100)
    graph_limit: int = Field(default=8, ge=1, le=100)
    # Point-in-time read: only memories observed at or before this ISO-8601
    # instant (with an offset) are visible (echomancer/point_in_time.py).
    as_of: str | None = Field(default=None, min_length=1, exclude_if=_is_none)
    # False: no LLM call runs for this request (router, recall filter,
    # rerank, sufficiency, graph-QA planner, bridge namer, query rewrite).
    use_llm: bool = Field(default=True, exclude_if=_is_true)
    # Typed records (ECHOMANCER_RECORDS_ENABLED): a ``records`` section with
    # the space's matching records, their status and source. Corrected and
    # rejected records are left out unless include_record_history is true.
    include_records: bool = Field(default=True, exclude_if=_is_true)
    include_record_history: bool = Field(default=False, exclude_if=_is_false)


class SufficiencyAssessment(ContractModel):
    assessed: bool
    sufficient: bool = False
    reason: str | None = Field(default=None, min_length=1, exclude_if=_is_none)


class MemoryContextResponse(ContractModel):
    sections: list[MemoryContextSection] = Field(default_factory=list)
    sufficiency: SufficiencyAssessment | None = Field(
        default=None,
        exclude_if=_is_none,
    )


class MemoryProvenance(ContractModel):
    source: str = Field(min_length=1)
    source_id: str | None = Field(default=None, min_length=1)


class MemorySearchUnavailable(ContractModel):
    capability: str = Field(min_length=1)
    reason: str = Field(default="unsupported_by_installed_sdk", min_length=1)


class EntitySearchRequest(ContractModel):
    scope: MemoryScope
    query: str = Field(min_length=1)
    limit: int = Field(default=10, ge=1, le=100)
    metadata: JsonObject = Field(default_factory=dict)


class FactSearchRequest(ContractModel):
    scope: MemoryScope
    query: str = Field(min_length=1)
    limit: int = Field(default=10, ge=1, le=100)
    metadata: JsonObject = Field(default_factory=dict)


class PreferenceSearchRequest(ContractModel):
    scope: MemoryScope
    query: str = Field(min_length=1)
    limit: int = Field(default=10, ge=1, le=100)
    category: str | None = Field(default=None, min_length=1)
    metadata: JsonObject = Field(default_factory=dict)


class EntityRecord(ContractModel):
    id: str | None = Field(default=None, min_length=1)
    name: str = Field(min_length=1)
    type: str = Field(min_length=1)
    subtype: str | None = Field(default=None, min_length=1)
    description: str | None = Field(default=None, min_length=1)
    confidence: float = Field(default=1.0, ge=0, le=1)
    aliases: list[str] = Field(default_factory=list)
    attributes: JsonObject = Field(default_factory=dict)
    metadata: JsonObject = Field(default_factory=dict)
    provenance: MemoryProvenance | None = None


class FactRecord(ContractModel):
    id: str | None = Field(default=None, min_length=1)
    subject: str = Field(min_length=1)
    predicate: str = Field(min_length=1)
    object: str = Field(min_length=1)
    confidence: float = Field(default=1.0, ge=0, le=1)
    metadata: JsonObject = Field(default_factory=dict)
    provenance: MemoryProvenance | None = None


class PreferenceRecord(ContractModel):
    id: str | None = Field(default=None, min_length=1)
    category: str = Field(min_length=1)
    preference: str = Field(min_length=1)
    context: str | None = Field(default=None, min_length=1)
    confidence: float = Field(default=1.0, ge=0, le=1)
    user_identifier: str | None = Field(default=None, min_length=1)
    metadata: JsonObject = Field(default_factory=dict)
    provenance: MemoryProvenance | None = None


class EntitySearchResponse(ContractModel):
    entities: list[EntityRecord] = Field(default_factory=list)
    unavailable: list[MemorySearchUnavailable] = Field(default_factory=list)


class FactSearchResponse(ContractModel):
    facts: list[FactRecord] = Field(default_factory=list)
    unavailable: list[MemorySearchUnavailable] = Field(default_factory=list)


class PreferenceSearchResponse(ContractModel):
    preferences: list[PreferenceRecord] = Field(default_factory=list)
    unavailable: list[MemorySearchUnavailable] = Field(default_factory=list)


class EntityWriteRequest(ContractModel):
    scope: MemoryScope
    name: str = Field(min_length=1)
    type: str = Field(min_length=1)
    subtype: str | None = Field(default=None, min_length=1)
    description: str | None = Field(default=None, min_length=1)
    aliases: list[str] = Field(default_factory=list)
    attributes: JsonObject = Field(default_factory=dict)
    confidence: float = Field(default=1.0, ge=0, le=1)
    provenance: MemoryProvenance | None = None
    metadata: JsonObject = Field(default_factory=dict)
    resolve: bool = True
    generate_embedding: bool = True
    deduplicate: bool = True


class FactWriteRequest(ContractModel):
    scope: MemoryScope
    subject: str = Field(min_length=1)
    predicate: str = Field(min_length=1)
    object: str = Field(min_length=1)
    confidence: float = Field(default=1.0, ge=0, le=1)
    provenance: MemoryProvenance | None = None
    metadata: JsonObject = Field(default_factory=dict)
    generate_embedding: bool = True


class PreferenceWriteRequest(ContractModel):
    scope: MemoryScope
    category: str = Field(min_length=1)
    preference: str = Field(min_length=1)
    context: str | None = Field(default=None, min_length=1)
    confidence: float = Field(default=1.0, ge=0, le=1)
    user_identifier: str | None = Field(default=None, min_length=1)
    provenance: MemoryProvenance | None = None
    metadata: JsonObject = Field(default_factory=dict)
    generate_embedding: bool = True


class EntityMessageLinkRequest(ContractModel):
    scope: MemoryScope
    entity_id: str = Field(min_length=1)
    message_id: str = Field(min_length=1)
    confidence: float = Field(default=1.0, ge=0, le=1)
    context: str | None = Field(default=None, min_length=1)


class TouchedEntityRef(ContractModel):
    id: str | None = Field(default=None, min_length=1)
    name: str = Field(min_length=1)
    type: str | None = Field(default=None, min_length=1)


class ReasoningTraceStartRequest(ContractModel):
    scope: MemoryScope
    session_id: str = Field(min_length=1)
    task: str = Field(min_length=1)
    metadata: JsonObject = Field(default_factory=dict)
    triggered_by_message_id: str | None = Field(default=None, min_length=1)
    user_identifier: str | None = Field(default=None, min_length=1)


class ReasoningTraceStartResponse(ContractModel):
    trace_id: str = Field(min_length=1)
    session_id: str = Field(min_length=1)
    task: str = Field(min_length=1)


class ReasoningStepRequest(ContractModel):
    scope: MemoryScope
    trace_id: str = Field(min_length=1)
    action: str | None = Field(default=None, min_length=1)
    observation: str | None = Field(default=None, min_length=1)
    step_number: int | None = Field(default=None, ge=1)
    metadata: JsonObject = Field(default_factory=dict)


class ReasoningStepResponse(ContractModel):
    step_id: str = Field(min_length=1)
    trace_id: str = Field(min_length=1)
    step_number: int = Field(ge=1)


class ReasoningToolCallRequest(ContractModel):
    scope: MemoryScope
    trace_id: str = Field(min_length=1)
    step_id: str = Field(min_length=1)
    tool_name: str = Field(min_length=1)
    arguments: JsonObject = Field(default_factory=dict)
    result: JsonValue | None = None
    status: str = Field(min_length=1)
    duration_ms: int | None = Field(default=None, ge=0)
    error: str | None = Field(default=None, min_length=1)
    message_id: str | None = Field(default=None, min_length=1)
    touched_entities: list[TouchedEntityRef] = Field(default_factory=list)


class ReasoningToolCallResponse(ContractModel):
    tool_call_id: str = Field(min_length=1)
    trace_id: str = Field(min_length=1)
    step_id: str = Field(min_length=1)


class ReasoningTraceCompleteRequest(ContractModel):
    scope: MemoryScope
    trace_id: str = Field(min_length=1)
    outcome: str | None = Field(default=None, min_length=1)
    success: bool | None = None
    metadata: JsonObject = Field(default_factory=dict)


class ReasoningTraceCompleteResponse(ContractModel):
    trace_id: str = Field(min_length=1)
    success: bool | None = None
    outcome: str | None = Field(default=None, min_length=1)
    completed_at: str | None = Field(default=None, min_length=1)


class ReasoningContextRequest(ContractModel):
    scope: MemoryScope
    query: str = Field(min_length=1)
    include_traces: bool = True
    include_steps: bool = True
    include_tool_calls: bool = True
    max_items: int = Field(default=8, ge=1, le=100)


class ReasoningContextResponse(ContractModel):
    context: str = Field(min_length=1)
    traces: list[JsonObject] = Field(default_factory=list)


class ReasoningTraceSummary(ContractModel):
    trace_id: str = Field(min_length=1)
    session_id: str = Field(min_length=1)
    task: str = Field(min_length=1)
    outcome: str | None = Field(default=None, min_length=1)
    success: bool | None = None
    started_at: str | None = Field(default=None, min_length=1)
    completed_at: str | None = Field(default=None, min_length=1)
    metadata: JsonObject = Field(default_factory=dict)


class ReasoningStepRecord(ContractModel):
    step_id: str = Field(min_length=1)
    trace_id: str = Field(min_length=1)
    step_number: int = Field(ge=1)
    action: str | None = Field(default=None, min_length=1)
    observation: str | None = Field(default=None, min_length=1)
    tool_calls: list[JsonObject] = Field(default_factory=list)
    metadata: JsonObject = Field(default_factory=dict)


class ReasoningToolStatsRecord(ContractModel):
    name: str = Field(min_length=1)
    description: str | None = Field(default=None, min_length=1)
    total_calls: int = Field(ge=0)
    successful_calls: int = Field(ge=0)
    failed_calls: int = Field(ge=0)
    success_rate: float = Field(ge=0, le=1)
    avg_duration_ms: float | None = Field(default=None, ge=0)
    last_used_at: str | None = Field(default=None, min_length=1)


class ReasoningTraceListRequest(ContractModel):
    scope: MemoryScope
    session_id: str | None = Field(default=None, min_length=1)
    success_only: bool | None = None
    limit: int = Field(default=100, ge=1, le=100)
    offset: int = Field(default=0, ge=0)


class ReasoningTraceListResponse(ContractModel):
    scope: MemoryScope
    traces: list[ReasoningTraceSummary] = Field(default_factory=list)


class ReasoningTraceDetailRequest(ContractModel):
    scope: MemoryScope
    trace_id: str = Field(min_length=1)
    include_steps: bool = True


class ReasoningTraceDetailResponse(ContractModel):
    scope: MemoryScope
    trace: ReasoningTraceSummary | None = None
    steps: list[ReasoningStepRecord] = Field(default_factory=list)


class ReasoningSimilarTracesRequest(ContractModel):
    scope: MemoryScope
    task: str = Field(min_length=1)
    limit: int = Field(default=5, ge=1, le=25)
    success_only: bool = True
    threshold: float = Field(default=0.7, ge=0, le=1)


class ReasoningSimilarTracesResponse(ContractModel):
    scope: MemoryScope
    traces: list[ReasoningTraceSummary] = Field(default_factory=list)


class ReasoningStepSearchRequest(ContractModel):
    scope: MemoryScope
    query: str = Field(min_length=1)
    limit: int = Field(default=10, ge=1, le=50)
    success_only: bool = True
    threshold: float = Field(default=0.7, ge=0, le=1)


class ReasoningStepSearchResponse(ContractModel):
    scope: MemoryScope
    steps: list[ReasoningStepRecord] = Field(default_factory=list)


class ReasoningToolStatsRequest(ContractModel):
    scope: MemoryScope
    tool_name: str | None = Field(default=None, min_length=1)


class ReasoningToolStatsResponse(ContractModel):
    scope: MemoryScope
    tools: list[ReasoningToolStatsRecord] = Field(default_factory=list)


class SkillListRequest(ContractModel):
    tenant_id: str = Field(min_length=1)
    agent_id: str = Field(min_length=1)


class SkillListResponse(ContractModel):
    skills: list["SkillRecord"] = Field(default_factory=list)


class ClientEventActor(ContractModel):
    id: str = Field(min_length=1)
    display_name: str | None = Field(default=None, min_length=1)
    is_bot: bool = False


class ClientEventSubject(ContractModel):
    id: str = Field(min_length=1)
    type: str = Field(min_length=1)
    parent_id: str | None = Field(default=None, min_length=1)


class DiscordEventContext(ContractModel):
    guild_id: str | None = Field(default=None, min_length=1)
    channel_id: str | None = Field(default=None, min_length=1)
    thread_id: str | None = Field(default=None, min_length=1)
    message_id: str | None = Field(default=None, min_length=1)


class ClientEvent(ContractModel):
    tenant_id: str = Field(min_length=1)
    source_client: SourceClient
    agent_id: str = Field(min_length=1)
    event_id: str = Field(min_length=1)
    event_type: ClientEventType
    occurred_at: str = Field(min_length=1)
    observed_at: str = Field(min_length=1)
    idempotency_key: str = Field(min_length=1)
    scope: MemoryScope
    actor: ClientEventActor
    subject: ClientEventSubject
    payload: JsonObject = Field(default_factory=dict)
    discord: DiscordEventContext | None = None


class ClientEventBatchRequest(ContractModel):
    events: list[ClientEvent] = Field(min_length=1, max_length=100)


class EventIngestResult(ContractModel):
    event_id: str = Field(min_length=1)
    status: EventIngestStatus
    reason: str | None = Field(default=None, min_length=1)


class ClientEventBatchResponse(ContractModel):
    results: list[EventIngestResult]


type MemoryAddEvent = Literal["ADD", "UPDATE", "NONE"]
type MemoryMessageRole = Literal["user", "assistant"]


class MemoryMessage(ContractModel):
    role: MemoryMessageRole
    content: str = Field(min_length=1)


class MemoryAddRequest(ContractModel):
    scope: MemoryScope
    messages: list[MemoryMessage] = Field(default_factory=list, max_length=20)
    content: str | None = Field(default=None, min_length=1)
    infer: bool = True
    metadata: JsonObject = Field(default_factory=dict)
    # Verbatim adds only: write a new record even when a near-duplicate
    # exists (no write-time dedup merge), for distinct dated events.
    append_only: bool = Field(default=False, exclude_if=_is_false)


class MemoryAddResult(ContractModel):
    memory_id: str = Field(min_length=1)
    content: str = Field(min_length=1)
    event: MemoryAddEvent
    metadata: JsonObject = Field(default_factory=dict)


class MemoryAddResponse(ContractModel):
    results: list[MemoryAddResult] = Field(default_factory=list)


class MemorySearchRequest(ContractModel):
    scope: MemoryScope
    query: str = Field(min_length=1)
    filters: JsonObject | None = None
    limit: int = Field(default=8, ge=1, le=100)
    min_score: float | None = Field(default=None, ge=0, le=1)
    peers: list[str] = Field(default_factory=list, exclude_if=_is_empty)
    as_of: str | None = Field(default=None, min_length=1, exclude_if=_is_none)
    use_llm: bool = Field(default=True, exclude_if=_is_true)
    # Typed records (ECHOMANCER_RECORDS_ENABLED): matching records of the
    # scope's space ride along in ``records``. Corrected and rejected records
    # are left out unless include_record_history is true.
    include_records: bool = Field(default=True, exclude_if=_is_true)
    include_record_history: bool = Field(default=False, exclude_if=_is_false)


class MemoryRecord(ContractModel):
    memory_id: str = Field(min_length=1)
    content: str = Field(min_length=1)
    score: float | None = Field(default=None, ge=0, le=1, exclude_if=_is_none)
    metadata: JsonObject = Field(default_factory=dict)
    created_at: str | None = Field(default=None, min_length=1)
    updated_at: str | None = Field(default=None, min_length=1)
    origin: str | None = Field(default=None, min_length=1, exclude_if=_is_none)


class MemoryPeerError(ContractModel):
    peer: str = Field(min_length=1)
    error: str = Field(min_length=1)


class MemorySearchResponse(ContractModel):
    results: list[MemoryRecord] = Field(default_factory=list)
    peer_errors: list[MemoryPeerError] = Field(
        default_factory=list,
        exclude_if=_is_empty,
    )
    records: list["TypedRecord"] = Field(default_factory=list, exclude_if=_is_empty)


class MemoryListRequest(ContractModel):
    scope: MemoryScope
    filters: JsonObject | None = None
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=50, ge=1, le=200)
    as_of: str | None = Field(default=None, min_length=1, exclude_if=_is_none)


class MemoryListResponse(ContractModel):
    results: list[MemoryRecord] = Field(default_factory=list)
    total: int = Field(ge=0)
    page: int = Field(ge=1)
    page_size: int = Field(ge=1)


class MemoryUpdateRequest(ContractModel):
    scope: MemoryScope
    content: str | None = Field(default=None, min_length=1)
    metadata: JsonObject | None = None


class MemoryUpdateResponse(ContractModel):
    memory_id: str = Field(min_length=1)
    content: str = Field(min_length=1)
    event: Literal["UPDATE"] = "UPDATE"


class MemoryDeleteRequest(ContractModel):
    scope: MemoryScope


class MemoryDeleteResponse(ContractModel):
    memory_id: str = Field(min_length=1)
    event: Literal["DELETE"] = "DELETE"


class MemoryPromoteRequest(ContractModel):
    peer: str = Field(min_length=1)
    scope: MemoryScope
    filters: JsonObject | None = None
    limit: int = Field(default=50, ge=1, le=200)
    dry_run: bool = True


class MemoryPromoteCandidate(ContractModel):
    memory_id: str = Field(min_length=1)
    content: str = Field(min_length=1)
    metadata: JsonObject = Field(default_factory=dict)


class MemoryPromotedRecord(ContractModel):
    source_memory_id: str = Field(min_length=1)
    peer_memory_id: str = Field(min_length=1)
    event: MemoryAddEvent


class MemoryPromoteFailure(ContractModel):
    source_memory_id: str = Field(min_length=1)
    error: str = Field(min_length=1)


class MemoryPromoteResponse(ContractModel):
    peer: str = Field(min_length=1)
    count: int = Field(ge=0)
    dry_run: bool
    candidates: list[MemoryPromoteCandidate] = Field(default_factory=list)
    promoted: list[MemoryPromotedRecord] = Field(default_factory=list)
    failed: list[MemoryPromoteFailure] = Field(default_factory=list)


type MemoryPortableFormat = Literal["echomancer-jsonl", "markdown", "mcp-memory"]


class MemoryExportRequest(ContractModel):
    """Take a scope's memories out, in a format another tool reads."""

    scope: MemoryScope
    format: MemoryPortableFormat = "echomancer-jsonl"
    filters: JsonObject | None = None
    limit: int = Field(default=1000, ge=1, le=5000)


class MemoryExportResponse(ContractModel):
    format: MemoryPortableFormat
    media_type: str = Field(min_length=1)
    count: int = Field(ge=0)
    total: int = Field(ge=0)
    truncated: bool
    content: str


class MemoryImportRequest(ContractModel):
    """Bring memories in from another tool's export, one verbatim memory each."""

    scope: MemoryScope
    format: MemoryPortableFormat = "markdown"
    content: str = Field(min_length=1, max_length=1_048_576)
    source: str = Field(default="import", min_length=1, max_length=64)
    dry_run: bool = True


class MemoryImportItem(ContractModel):
    content: str = Field(min_length=1)
    metadata: JsonObject = Field(default_factory=dict)
    memory_id: str | None = Field(default=None, min_length=1, exclude_if=_is_none)
    event: MemoryAddEvent | None = Field(default=None, exclude_if=_is_none)


class MemoryImportResponse(ContractModel):
    format: MemoryPortableFormat
    dry_run: bool
    count: int = Field(ge=0)
    skipped: int = Field(ge=0)
    items: list[MemoryImportItem] = Field(default_factory=list)
    failed: list[str] = Field(default_factory=list)


class GraphContextRequest(ContractModel):
    scope: MemoryScope
    query: str = Field(min_length=1)
    limit: int = Field(default=8, ge=1, le=30)
    include_topology: bool = True
    include_skills: bool = True


class GraphContextResponse(ContractModel):
    context: str
    facts: list[JsonObject] = Field(default_factory=list)


type GraphMemoryType = Literal["short_term", "long_term", "reasoning"]
type DedupOperationName = Literal["reject", "merge"]
type ConsolidationOperationName = Literal[
    "archive_expired_conversations",
    "dedupe_entities",
    "detect_superseded_preferences",
    "summarize_long_traces",
]


class SdkStatsRequest(ContractModel):
    scope: MemoryScope


class SdkStatsResponse(ContractModel):
    scope: MemoryScope
    stats: JsonObject


class DedupStatsRequest(ContractModel):
    scope: MemoryScope


class DedupStatsResponse(ContractModel):
    scope: MemoryScope
    stats: JsonObject


class DedupCandidateRequest(ContractModel):
    scope: MemoryScope
    limit: int = Field(default=100, ge=1, le=500)


class DedupEntitySnapshot(ContractModel):
    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    type: str = Field(min_length=1)
    subtype: str | None = Field(default=None, min_length=1)
    description: str | None = Field(default=None, min_length=1)
    confidence: float = Field(default=1.0, ge=0, le=1)
    aliases: list[str] = Field(default_factory=list)
    attributes: JsonObject = Field(default_factory=dict)
    metadata: JsonObject = Field(default_factory=dict)


class DedupCandidate(ContractModel):
    candidate_id: str = Field(min_length=1)
    version: int = Field(ge=1)
    source: DedupEntitySnapshot
    target: DedupEntitySnapshot
    similarity: float = Field(ge=0, le=1)
    reject_dry_run_token: str = Field(min_length=1)
    merge_dry_run_token: str = Field(min_length=1)


class DedupCandidateResponse(ContractModel):
    scope: MemoryScope
    candidates: list[DedupCandidate] = Field(default_factory=list)
    graph_snapshot_hash: str = Field(min_length=1)
    expires_at: str = Field(min_length=1)


class DedupOperatorAudit(ContractModel):
    operator_id: str = Field(min_length=1)
    reason: str = Field(min_length=1)
    ticket: str | None = Field(default=None, min_length=1)


class DedupApplyRequest(ContractModel):
    scope: MemoryScope
    apply: bool
    operation: DedupOperationName
    candidate_id: str = Field(min_length=1)
    candidate_version: int = Field(ge=1)
    graph_snapshot_hash: str = Field(min_length=1)
    dry_run_token: str = Field(min_length=1)
    idempotency_key: str = Field(min_length=1)
    audit: DedupOperatorAudit


class DedupApplyResponse(ContractModel):
    scope: MemoryScope
    operation: DedupOperationName
    candidate_id: str = Field(min_length=1)
    candidate_version: int = Field(ge=1)
    applied: bool
    result: JsonObject = Field(default_factory=dict)
    audit: DedupOperatorAudit


class ConsolidationDryRunRequest(ContractModel):
    scope: MemoryScope
    operation: ConsolidationOperationName
    ttl_days: int | None = Field(default=None, ge=1)
    similarity_threshold: float | None = Field(default=None, ge=0, le=1)
    max_pairs: int | None = Field(default=None, ge=1, le=10000)
    user_identifier: str | None = Field(default=None, min_length=1)
    min_steps: int | None = Field(default=None, ge=1)
    max_traces: int | None = Field(default=None, ge=1, le=10000)


class ConsolidationDryRunResponse(ContractModel):
    scope: MemoryScope
    operation: ConsolidationOperationName
    dry_run: bool
    report: JsonObject = Field(default_factory=dict)
    graph_snapshot_hash: str = Field(min_length=1)
    dry_run_token: str = Field(min_length=1)
    expires_at: str = Field(min_length=1)


class ConsolidationApplyRequest(ContractModel):
    scope: MemoryScope
    apply: bool
    operation: ConsolidationOperationName
    graph_snapshot_hash: str = Field(min_length=1)
    dry_run_token: str = Field(min_length=1)
    idempotency_key: str = Field(min_length=1)
    audit: DedupOperatorAudit
    ttl_days: int | None = Field(default=None, ge=1)
    similarity_threshold: float | None = Field(default=None, ge=0, le=1)
    max_pairs: int | None = Field(default=None, ge=1, le=10000)
    user_identifier: str | None = Field(default=None, min_length=1)
    min_steps: int | None = Field(default=None, ge=1)
    max_traces: int | None = Field(default=None, ge=1, le=10000)


class ConsolidationApplyResponse(ContractModel):
    scope: MemoryScope
    operation: ConsolidationOperationName
    applied: bool
    result: JsonObject = Field(default_factory=dict)
    audit: DedupOperatorAudit


class GraphExportRequest(ContractModel):
    scope: MemoryScope
    memory_types: list[GraphMemoryType] = Field(
        default_factory=lambda: ["short_term", "long_term", "reasoning"],
        min_length=1,
        max_length=3,
    )
    limit: int = Field(default=100, ge=1, le=1000)


class GraphExportNode(ContractModel):
    id: str = Field(min_length=1)
    labels: list[str] = Field(min_length=1)
    properties: JsonObject = Field(default_factory=dict)


class GraphExportRelationship(ContractModel):
    id: str = Field(min_length=1)
    type: str = Field(min_length=1)
    from_node: str = Field(min_length=1)
    to_node: str = Field(min_length=1)
    properties: JsonObject = Field(default_factory=dict)


class GraphExportResponse(ContractModel):
    scope: MemoryScope
    nodes: list[GraphExportNode] = Field(default_factory=list)
    relationships: list[GraphExportRelationship] = Field(default_factory=list)
    metadata: JsonObject = Field(default_factory=dict)


class BackendReadiness(ContractModel):
    graph: str
    schema_status: str = Field(alias="schema")
    buffer_status: str = Field(default="ready", alias="buffer")


class BufferStatus(ContractModel):
    write_mode: Literal["sync", "buffered"]
    max_pending: int
    pending_writes: int | None = None
    write_errors: int
    status: Literal["ready", "degraded", "unavailable"]


class BufferFlushResponse(ContractModel):
    flushed: bool
    status: BufferStatus


class ReadinessResponse(ContractModel):
    status: str


class DiagnosticsConfig(ContractModel):
    neo4j_uri: str
    neo4j_username: str
    litellm_base_url: str
    echomancer_llm: str
    echomancer_embedding: str
    echomancer_embedding_dimensions: int
    echomancer_audit_read: bool
    echomancer_conversation_ttl_days: int | None
    echomancer_write_mode: str
    echomancer_max_pending: int
    echomancer_fact_deduplication_enabled: bool
    echomancer_trace_embedding_enabled: bool
    echomancer_extract_entities_enabled: bool
    echomancer_extract_relations_enabled: bool
    echomancer_extraction_preview_enabled: bool
    echomancer_extraction_batch_size: int
    echomancer_extraction_max_concurrency: int
    echomancer_extraction_chunk_size: int
    echomancer_extraction_chunk_overlap: int
    echomancer_fact_extraction_enabled: bool
    echomancer_fact_extraction_model: str
    echomancer_fact_extraction_context_turns: int
    echomancer_fact_extraction_mode: Literal["sync", "background"]
    echomancer_fact_extraction_max_concurrency: int
    echomancer_fact_extraction_max_pending: int
    echomancer_ocr_enabled: bool
    echomancer_ocr_model: str
    echomancer_ocr_max_image_bytes: int
    echomancer_rustfs_enabled: bool
    echomancer_rustfs_bucket: str
    echomancer_rustfs_prefix: str
    echomancer_rustfs_endpoint: str
    echomancer_rustfs_retention_days: int | None
    echomancer_prompt_entities_enabled: bool
    echomancer_prompt_preferences_enabled: bool
    echomancer_prompt_reasoning_enabled: bool
    echomancer_consolidation_schedule_enabled: bool


class ExtractionQueueStatus(ContractModel):
    mode: Literal["sync", "background"]
    max_concurrency: int
    max_pending: int
    pending: int
    processed: int
    failed: int
    dropped: int


class DiagnosticsResponse(ContractModel):
    tenant_id: str
    config: DiagnosticsConfig
    backend: BackendReadiness
    extraction_queue: ExtractionQueueStatus | None = None


class SkillRecord(ContractModel):
    skill_id: str = Field(min_length=1)
    tenant_id: str = Field(min_length=1)
    agent_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    description: str = Field(min_length=1)
    status: SkillStatus
    scope: MemoryVisibility = MemoryVisibility.AGENT_SHARED
    metadata: JsonObject = Field(default_factory=dict)


class SkillProposal(ContractModel):
    proposal_id: str = Field(min_length=1)
    tenant_id: str = Field(min_length=1)
    agent_id: str = Field(min_length=1)
    proposed_by: str = Field(min_length=1)
    name: str = Field(min_length=1)
    description: str = Field(min_length=1)
    scope: MemoryVisibility = MemoryVisibility.AGENT_SHARED
    metadata: JsonObject = Field(default_factory=dict)


class SkillUsage(ContractModel):
    skill_id: str = Field(min_length=1)
    tenant_id: str = Field(min_length=1)
    agent_id: str = Field(min_length=1)
    used_by: str = Field(min_length=1)
    used_at: str = Field(min_length=1)
    scope: MemoryVisibility = MemoryVisibility.AGENT_SHARED
    metadata: JsonObject = Field(default_factory=dict)


def default_event_visibility(event: ClientEvent) -> MemoryVisibility:
    match event.event_type:
        case (
            ClientEventType.CHANNEL_CREATED
            | ClientEventType.CHANNEL_UPDATED
            | ClientEventType.CHANNEL_DELETED
            | ClientEventType.THREAD_CREATED
            | ClientEventType.THREAD_UPDATED
            | ClientEventType.THREAD_DELETED
            | ClientEventType.ROLE_CREATED
            | ClientEventType.ROLE_UPDATED
            | ClientEventType.ROLE_DELETED
            | ClientEventType.MEMBER_UPDATED
            | ClientEventType.USER_DISCOVERED
            | ClientEventType.MEMBER_ROLE_ASSIGNED
            | ClientEventType.MEMBER_ROLE_UNASSIGNED
        ):
            return MemoryVisibility.GUILD
        case (
            ClientEventType.MESSAGE_CREATED
            | ClientEventType.MESSAGE_UPDATED
            | ClientEventType.MESSAGE_DELETED
            | ClientEventType.REACTION_ADDED
            | ClientEventType.REACTION_REMOVED
            | ClientEventType.ATTACHMENT_DISCOVERED
            | ClientEventType.LINK_DISCOVERED
            | ClientEventType.TOPIC_UPDATED
        ):
            if event.scope.guild_id is None:
                return MemoryVisibility.PRIVATE_USER
            return MemoryVisibility.CHANNEL
        case (
            ClientEventType.SKILL_PROPOSED
            | ClientEventType.SKILL_APPROVED
            | ClientEventType.SKILL_USED
        ):
            return MemoryVisibility.AGENT_SHARED


def default_skill_visibility(scope: MemoryVisibility | None = None) -> MemoryVisibility:
    match scope:
        case None:
            return MemoryVisibility.AGENT_SHARED
        case MemoryVisibility.GLOBAL:
            return MemoryVisibility.GLOBAL
        case (
            MemoryVisibility.PRIVATE_USER
            | MemoryVisibility.AGENT_PRIVATE
            | MemoryVisibility.AGENT_SHARED
            | MemoryVisibility.CHANNEL
            | MemoryVisibility.GUILD
            | MemoryVisibility.TENANT
        ):
            return MemoryVisibility.AGENT_SHARED


class HealthResponse(ContractModel):
    status: str


class CommunityRebuildRequest(ContractModel):
    scope: MemoryScope


class CommunityRebuildResponse(ContractModel):
    tenant_id: str
    user_id: str
    communities_built: int
    entities_processed: int


# An erasure term must carry at least this many letters or digits: a shorter
# term ("Al", "a.b") matches far more records than the person it names.
_ERASURE_TERM_MIN_WORD_CHARS: Final[int] = 3
_ERASURE_TERM_MAX_LENGTH: Final[int] = 256
_ERASURE_MAX_TERMS: Final[int] = 20
_WORD_CHAR_PATTERN: Final[re.Pattern[str]] = re.compile(r"[^\W_]")


class ScopePurgeRequest(ContractModel):
    """Delete every memory in one scope (``POST /v1/scope/purge``).

    ``space_id`` and/or ``user_id`` must narrow the tenant: a whole-tenant
    purge is a storage wipe, not a privacy request, and is refused.
    """

    tenant_id: str = Field(min_length=1)
    space_id: str | None = Field(default=None, min_length=1)
    user_id: str | None = Field(default=None, min_length=1)
    dry_run: bool = True
    request_id: str | None = Field(default=None, min_length=1, max_length=128)

    @model_validator(mode="after")
    def _require_narrowing(self) -> Self:
        if self.space_id is None and self.user_id is None:
            detail = "scope purge requires space_id and/or user_id"
            raise ValueError(detail)
        return self


class ScopeEraseRequest(ContractModel):
    """Erase every memory that names a person (``POST /v1/scope/erase``).

    ``terms`` are the person's identifiers (email, full name, an opaque
    reference the writer stamped into metadata). ``space_id`` optionally
    confines the erasure to one space; by default it spans the tenant. The
    terms are never logged or echoed back; ``request_id`` (for example the
    privacy-request id) is what correlates the call with its audit log line.
    """

    tenant_id: str = Field(min_length=1)
    terms: list[str] = Field(min_length=1, max_length=_ERASURE_MAX_TERMS)
    space_id: str | None = Field(default=None, min_length=1)
    dry_run: bool = True
    request_id: str | None = Field(default=None, min_length=1, max_length=128)

    @field_validator("terms")
    @classmethod
    def _normalize_terms(cls, terms: list[str]) -> list[str]:
        normalized: list[str] = []
        for term in terms:
            collapsed = " ".join(term.split())
            if len(collapsed) > _ERASURE_TERM_MAX_LENGTH:
                detail = f"erasure terms are at most {_ERASURE_TERM_MAX_LENGTH} chars"
                raise ValueError(detail)
            if len(_WORD_CHAR_PATTERN.findall(collapsed)) < (
                _ERASURE_TERM_MIN_WORD_CHARS
            ):
                detail = (
                    "each erasure term needs at least "
                    f"{_ERASURE_TERM_MIN_WORD_CHARS} letters or digits"
                )
                raise ValueError(detail)
            if collapsed.casefold() not in {item.casefold() for item in normalized}:
                normalized.append(collapsed)
        return normalized


class PurgeCounts(ContractModel):
    """Nodes and edges a purge or erasure deletes (or would, on a dry run)."""

    facts: int = 0
    messages: int = 0
    conversations: int = 0
    preferences: int = 0
    reasoning_traces: int = 0
    reasoning_steps: int = 0
    tool_calls: int = 0
    entities: int = 0
    relations: int = 0
    communities: int = 0
    identities: int = 0
    facts_restored: int = 0
    # Typed records (the record nodes, their status history with them) and
    # record contradictions.
    records: int = 0
    record_contradictions: int = 0


class ScopePurgeResponse(ContractModel):
    dry_run: bool
    tenant_id: str
    space_id: str | None = None
    user_id: str | None = None
    counts: PurgeCounts


class ScopeEraseResponse(ContractModel):
    dry_run: bool
    tenant_id: str
    space_id: str | None = None
    terms: int
    spaces: list[str]
    counts: PurgeCounts


# Shared-entity read (``POST /v1/entities/related``): bounds keep one call to a
# page of entities with a few provenance samples each.
_RELATED_MAX_USER_IDS: Final[int] = 100


class EntityRelatedRequest(ContractModel):
    """Entities shared across user ids in one tenant (``POST /v1/entities/related``).

    With ``user_ids`` (an account and its contacts, say), the answer is the
    entities those users have that at least one OTHER user id in the tenant
    also has. Without it, the entities that appear under two or more user ids
    anywhere in the tenant. Entities are matched on ``Entity.normalized``
    (case-folded, whitespace-collapsed name); the graph itself never merges
    entities across users, so this is a read-time join only.
    """

    tenant_id: str = Field(min_length=1)
    user_ids: list[str] | None = Field(
        default=None,
        min_length=1,
        max_length=_RELATED_MAX_USER_IDS,
    )
    limit: int = Field(default=50, ge=1, le=200)
    sources_per_user: int = Field(default=2, ge=0, le=5)
    relations_per_user: int = Field(default=5, ge=0, le=10)

    @field_validator("user_ids")
    @classmethod
    def _require_non_blank_user_ids(
        cls, user_ids: list[str] | None
    ) -> list[str] | None:
        if user_ids is None:
            return None
        cleaned: list[str] = []
        for user_id in user_ids:
            value = user_id.strip()
            if not value:
                detail = "user_ids must not contain blank ids"
                raise ValueError(detail)
            if value not in cleaned:
                cleaned.append(value)
        return cleaned


class RelatedEntityRelation(ContractModel):
    relation: str
    other: str
    direction: Literal["out", "in"]


class RelatedEntitySource(ContractModel):
    fact_id: str | None = None
    text: str
    metadata: JsonObject = Field(default_factory=dict)
    created_at: str | None = None


class RelatedEntityUser(ContractModel):
    user_id: str
    name: str
    facts: int = Field(ge=0)
    relations: list[RelatedEntityRelation] = Field(default_factory=list)
    sources: list[RelatedEntitySource] = Field(default_factory=list)


class RelatedEntity(ContractModel):
    normalized: str
    # Distinct user ids outside ``user_ids`` that have this entity (tenant-wide
    # mode: every user id that has it).
    other_users: int = Field(ge=0)
    users: list[RelatedEntityUser] = Field(default_factory=list)


class EntityRelatedResponse(ContractModel):
    tenant_id: str
    user_ids: list[str] | None = None
    entities: list[RelatedEntity] = Field(default_factory=list)


# --- Typed records (ECHOMANCER_RECORDS_ENABLED) ----------------------------
#
# A record is one sourced statement about a subject (a company, project,
# product, person, ...) that an agent must be able to cite: a decision, a
# commitment, a policy, a metric, an experiment result or a plain fact. See
# docs/records.md for the guide and echomancer/records.py for the rules.

_RECORD_TEXT_MAX: Final[int] = 4000
_RECORD_NAME_MAX: Final[int] = 256
_RECORD_URI_MAX: Final[int] = 2048
_RECORD_DATE_PATTERN: Final[re.Pattern[str]] = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class RecordKind(StrEnum):
    DECISION = "decision"
    COMMITMENT = "commitment"
    POLICY = "policy"
    METRIC = "metric"
    EXPERIMENT_RESULT = "experiment_result"
    FACT = "fact"


class RecordStatus(StrEnum):
    PROPOSED = "proposed"
    CONFIRMED = "confirmed"
    CORRECTED = "corrected"
    REJECTED = "rejected"


class ContradictionKind(StrEnum):
    # The world can change the answer: a later source may correctly state a
    # different value, so the usual fix is to bound the older record's
    # validity (outcome close_existing).
    TIME_VARYING = "time_varying"
    # Only one value was ever true: a difference means one source is wrong.
    FIXED = "fixed"


class ContradictionState(StrEnum):
    OPEN = "open"
    RESOLVED = "resolved"


class ContradictionOutcome(StrEnum):
    KEEP_EXISTING = "keep_existing"
    KEEP_NEW = "keep_new"
    KEEP_BOTH = "keep_both"
    CLOSE_EXISTING = "close_existing"
    # Set by the service, not a caller: one of the two records was rejected
    # or corrected, so the dispute no longer applies.
    NO_LONGER_APPLIES = "no_longer_applies"


class ResolutionSource(StrEnum):
    REVIEW = "review"
    OWNER = "owner"
    # The service closed it (a record left the current statuses).
    RULE = "rule"


class ContradictionDetector(StrEnum):
    RULE = "rule"
    MODEL = "model"


def record_instant(value: str) -> datetime | None:
    """Parse a record time: an ISO-8601 instant with an offset, or a date.

    A bare date (``2026-11-01``) is midnight UTC that day; a datetime without
    an offset is ambiguous and returns ``None`` (the caller refuses it).
    """
    text = value.strip()
    if _RECORD_DATE_PATTERN.fullmatch(text):
        try:
            day = date.fromisoformat(text)
        except ValueError:
            return None
        return datetime(day.year, day.month, day.day, tzinfo=UTC)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed


def _checked_record_time(value: str | None, field_name: str) -> str | None:
    if value is None:
        return None
    if record_instant(value) is None:
        detail = (
            f"{field_name} must be a date (YYYY-MM-DD) or an ISO-8601 "
            "timestamp with an offset"
        )
        raise ValueError(detail)
    return value.strip()


def _non_blank(value: str, field_name: str) -> str:
    stripped = value.strip()
    if not stripped:
        detail = f"{field_name} must not be blank"
        raise ValueError(detail)
    return stripped


def _optional_non_blank(value: str | None, field_name: str) -> str | None:
    if value is None:
        return None
    return _non_blank(value, field_name)


class RecordSource(ContractModel):
    """Where a record came from. Every record carries one; no quote, no record."""

    # A meeting transcript, an issue, a commit, a document, an analytics query.
    uri: str = Field(min_length=1, max_length=_RECORD_URI_MAX)
    # The exact words in the source that state the record.
    quote: str = Field(min_length=1, max_length=_RECORD_TEXT_MAX)
    # Where in the source: a time range, a line range, a section.
    span: str | None = Field(default=None, min_length=1, max_length=_RECORD_NAME_MAX)
    # Who said or wrote it; unknown stays unknown (omit it, never guess).
    author: str | None = Field(default=None, min_length=1, max_length=_RECORD_NAME_MAX)
    # When the source was captured (ISO-8601 with an offset, or a date).
    captured_at: str | None = Field(default=None, min_length=1)

    @field_validator("uri", "quote")
    @classmethod
    def _require_text(cls, value: str, info: ValidationInfo) -> str:
        return _non_blank(value, f"source.{info.field_name}")

    @field_validator("span", "author")
    @classmethod
    def _optional_text(cls, value: str | None, info: ValidationInfo) -> str | None:
        return _optional_non_blank(value, f"source.{info.field_name}")

    @field_validator("captured_at")
    @classmethod
    def _captured_at(cls, value: str | None) -> str | None:
        return _checked_record_time(value, "source.captured_at")


type RecordScalar = bool | int | float | str


class RecordValue(ContractModel):
    """A structured value: a metric's number, unit and period, a policy's limit."""

    value: RecordScalar
    unit: str | None = Field(default=None, min_length=1, max_length=64)
    # The period the value describes ("2026-10", "2026-Q3"). Two values for
    # different periods never contradict each other.
    period: str | None = Field(default=None, min_length=1, max_length=64)

    @field_validator("value")
    @classmethod
    def _non_blank_value(cls, value: RecordScalar) -> RecordScalar:
        if isinstance(value, str):
            return _non_blank(value, "value.value")
        return value


class RecordStatusChange(ContractModel):
    """One entry of a record's status history: who changed it, and why."""

    status: RecordStatus
    previous: RecordStatus | None = None
    changed_at: str
    changed_by: str
    agent_id: str
    reason: str | None = None
    source: RecordSource | None = None
    # For ``corrected``: the record that corrects this one. For a change
    # made by resolving a contradiction: that contradiction's id.
    related_id: str | None = None


class TypedRecord(ContractModel):
    record_id: str
    space_id: str
    kind: RecordKind
    subject: str
    attribute: str | None = None
    statement: str
    value: RecordValue | None = None
    source: RecordSource
    valid_from: str | None = None
    valid_to: str | None = None
    status: RecordStatus
    # The record this one corrects (set when it was written as a correction).
    corrects: str | None = None
    # The record that corrected this one (set when status became corrected).
    corrected_by: str | None = None
    status_history: list[RecordStatusChange] = Field(default_factory=list)
    created_at: str
    created_by: str
    agent_id: str
    metadata: JsonObject = Field(default_factory=dict)
    # Ids of open contradictions this record is part of.
    open_contradictions: list[str] = Field(default_factory=list)


class _RecordFields(ContractModel):
    kind: RecordKind
    subject: str = Field(min_length=1, max_length=_RECORD_NAME_MAX)
    # The property the record states ("monthly_revenue", "refund_window").
    # Records only contradict by rule when they name the same attribute.
    attribute: str | None = Field(
        default=None, min_length=1, max_length=_RECORD_NAME_MAX
    )
    statement: str = Field(min_length=1, max_length=_RECORD_TEXT_MAX)
    value: RecordValue | None = None
    source: RecordSource
    valid_from: str | None = Field(default=None, min_length=1)
    valid_to: str | None = Field(default=None, min_length=1)

    @field_validator("subject", "statement")
    @classmethod
    def _require_text(cls, value: str, info: ValidationInfo) -> str:
        return _non_blank(value, info.field_name or "field")

    @field_validator("attribute")
    @classmethod
    def _optional_text(cls, value: str | None) -> str | None:
        return _optional_non_blank(value, "attribute")

    @field_validator("valid_from", "valid_to")
    @classmethod
    def _validity(cls, value: str | None, info: ValidationInfo) -> str | None:
        return _checked_record_time(value, info.field_name or "validity")

    @model_validator(mode="after")
    def _ordered_validity(self) -> Self:
        _require_ordered_validity(self.valid_from, self.valid_to)
        return self


def _require_ordered_validity(valid_from: str | None, valid_to: str | None) -> None:
    if valid_from is None or valid_to is None:
        return
    start = record_instant(valid_from)
    end = record_instant(valid_to)
    if start is not None and end is not None and end <= start:
        detail = "valid_to must be after valid_from"
        raise ValueError(detail)


class RecordCreateRequest(_RecordFields):
    scope: MemoryScope
    # A record starts proposed unless its writer stands behind it. An
    # inferred record should stay proposed until a person or a source
    # confirms it.
    status: Literal[RecordStatus.PROPOSED, RecordStatus.CONFIRMED] = (
        RecordStatus.PROPOSED
    )
    reason: str | None = Field(default=None, min_length=1, max_length=1000)
    metadata: JsonObject = Field(default_factory=dict)


class RecordContradiction(ContractModel):
    contradiction_id: str
    space_id: str
    kind: ContradictionKind
    state: ContradictionState
    subject: str
    record_kind: RecordKind
    attribute: str | None = None
    # The confirmed record that was there first, and the one that disagrees.
    existing_record_id: str
    new_record_id: str
    detected_by: ContradictionDetector
    reason: str
    created_at: str
    outcome: ContradictionOutcome | None = None
    resolution_source: ResolutionSource | None = None
    resolution_reason: str | None = None
    resolution_evidence: RecordSource | None = None
    resolved_by: str | None = None
    resolved_at: str | None = None
    # The correction record written by a close_existing resolution.
    correction_record_id: str | None = None


class RecordWriteResponse(ContractModel):
    record: TypedRecord
    # Contradictions this write opened (empty when none).
    contradictions: list[RecordContradiction] = Field(default_factory=list)


class RecordGetRequest(ContractModel):
    scope: MemoryScope
    record_id: str = Field(min_length=1)


class RecordGetResponse(ContractModel):
    record: TypedRecord
    # The correction chain through this record, oldest first: what it
    # corrected, and what corrected it.
    chain: list[TypedRecord] = Field(default_factory=list)
    contradictions: list[RecordContradiction] = Field(default_factory=list)


class RecordListRequest(ContractModel):
    scope: MemoryScope
    subject: str | None = Field(default=None, min_length=1)
    kind: RecordKind | None = None
    attribute: str | None = Field(default=None, min_length=1)
    # Explicit statuses; empty means proposed and confirmed (the current
    # records), or every status when include_history is true.
    status: list[RecordStatus] = Field(default_factory=list)
    include_history: bool = False
    # Only records whose validity covers this instant.
    valid_at: str | None = Field(default=None, min_length=1)
    # Point-in-time: only records written by then, with the status they
    # had then.
    as_of: str | None = Field(default=None, min_length=1)
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=50, ge=1, le=200)

    @field_validator("valid_at", "as_of")
    @classmethod
    def _instant(cls, value: str | None, info: ValidationInfo) -> str | None:
        return _checked_record_time(value, info.field_name or "time")


class RecordListResponse(ContractModel):
    results: list[TypedRecord] = Field(default_factory=list)
    total: int = Field(ge=0)
    page: int = Field(ge=1)
    page_size: int = Field(ge=1)


class RecordStatusRequest(ContractModel):
    scope: MemoryScope
    # Corrections go through POST /v1/records/{id}/correct, which writes
    # the corrected record; this route confirms or rejects.
    status: Literal[RecordStatus.CONFIRMED, RecordStatus.REJECTED]
    reason: str = Field(min_length=1, max_length=1000)
    source: RecordSource | None = None

    @field_validator("reason")
    @classmethod
    def _reason(cls, value: str) -> str:
        return _non_blank(value, "reason")


class RecordCorrectRequest(ContractModel):
    """A correction: a new record that replaces the fields given here.

    Fields left out are copied from the corrected record. ``source`` is the
    evidence for the correction and is required like every record's.
    """

    scope: MemoryScope
    source: RecordSource
    reason: str = Field(min_length=1, max_length=1000)
    statement: str | None = Field(
        default=None, min_length=1, max_length=_RECORD_TEXT_MAX
    )
    attribute: str | None = Field(
        default=None, min_length=1, max_length=_RECORD_NAME_MAX
    )
    value: RecordValue | None = None
    valid_from: str | None = Field(default=None, min_length=1)
    valid_to: str | None = Field(default=None, min_length=1)
    status: Literal[RecordStatus.PROPOSED, RecordStatus.CONFIRMED] = (
        RecordStatus.CONFIRMED
    )

    @field_validator("reason")
    @classmethod
    def _reason(cls, value: str) -> str:
        return _non_blank(value, "reason")

    @field_validator("statement", "attribute")
    @classmethod
    def _optional_text(cls, value: str | None, info: ValidationInfo) -> str | None:
        return _optional_non_blank(value, info.field_name or "field")

    @field_validator("valid_from", "valid_to")
    @classmethod
    def _validity(cls, value: str | None, info: ValidationInfo) -> str | None:
        return _checked_record_time(value, info.field_name or "validity")


class RecordCorrectResponse(ContractModel):
    corrected: TypedRecord
    record: TypedRecord
    contradictions: list[RecordContradiction] = Field(default_factory=list)


class ContradictionListRequest(ContractModel):
    scope: MemoryScope
    # Empty: open contradictions only.
    state: list[ContradictionState] = Field(default_factory=list)
    subject: str | None = Field(default=None, min_length=1)
    record_id: str | None = Field(default=None, min_length=1)
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=50, ge=1, le=200)


class ContradictionListResponse(ContractModel):
    results: list[RecordContradiction] = Field(default_factory=list)
    total: int = Field(ge=0)
    page: int = Field(ge=1)
    page_size: int = Field(ge=1)


class ContradictionResolveRequest(ContractModel):
    scope: MemoryScope
    outcome: ContradictionOutcome
    reason: str = Field(min_length=1, max_length=1000)
    resolution_source: ResolutionSource = ResolutionSource.REVIEW
    # The evidence for the resolution. close_existing writes a correction
    # of the existing record and cites this (or, when absent, the new
    # record's source).
    evidence: RecordSource | None = None

    @field_validator("reason")
    @classmethod
    def _reason(cls, value: str) -> str:
        return _non_blank(value, "reason")

    @model_validator(mode="after")
    def _caller_outcomes_only(self) -> Self:
        if self.outcome is ContradictionOutcome.NO_LONGER_APPLIES:
            detail = "no_longer_applies is set by the service, not a caller"
            raise ValueError(detail)
        if self.resolution_source is ResolutionSource.RULE:
            detail = "resolution_source rule is set by the service, not a caller"
            raise ValueError(detail)
        return self


class ContradictionResolveResponse(ContractModel):
    contradiction: RecordContradiction
    existing_record: TypedRecord
    new_record: TypedRecord
    # The correction record a close_existing resolution wrote.
    correction: TypedRecord | None = None


class RecordExportRequest(ContractModel):
    scope: MemoryScope
    subject: str = Field(min_length=1, max_length=_RECORD_NAME_MAX)
    as_of: str | None = Field(default=None, min_length=1)

    @field_validator("as_of")
    @classmethod
    def _instant(cls, value: str | None) -> str | None:
        return _checked_record_time(value, "as_of")


class RecordExportResponse(ContractModel):
    subject: str
    filename: str
    markdown: str
    records: int = Field(ge=0)
