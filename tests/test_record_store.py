"""The Neo4j record store's Cypher, and the model check's parsing.

The store's rules are proved over the in-memory store (test_records.py);
these tests prove the Neo4j side keeps the same promises: every statement is
pinned to the tenant and the space, reads are read-only, values are bound as
parameters, rows round-trip, a row from another scope is dropped even if the
query returned it, and the search legs degrade instead of failing a read.
"""

from dataclasses import dataclass, field
from os import environ
from typing import Self, cast

import pytest

_ = environ.setdefault("ECHOMANCER_TOKEN", "test-token")
_ = environ.setdefault("ECHOMANCER_READ_OPERATOR_TOKEN", "read-operator-token")
_ = environ.setdefault("ECHOMANCER_EXPORT_OPERATOR_TOKEN", "export-operator-token")
_ = environ.setdefault("ECHOMANCER_WRITE_OPERATOR_TOKEN", "write-operator-token")
_ = environ.setdefault("ECHOMANCER_ADMIN_OPERATOR_TOKEN", "admin-operator-token")
_ = environ.setdefault("NEO4J_URI", "bolt://neo4j.local:7687")
_ = environ.setdefault("NEO4J_PASSWORD", "inert-password")
_ = environ.setdefault("LITELLM_BASE_URL", "http://litellm.local/v1")
_ = environ.setdefault("LITELLM_API_KEY", "inert-litellm-key")

from neo4j.exceptions import Neo4jError  # noqa: E402
from neo4j_agent_memory import MemorySettings  # noqa: E402
from neo4j_agent_memory.core.query import is_read_only_query  # noqa: E402

from echomancer.backend import (  # noqa: E402
    MemoryClientContext,
    Neo4jAgentMemoryBackend,
)
from echomancer.models import (  # noqa: E402
    BackendReadiness,
    ClientEvent,
    ContradictionDetector,
    ContradictionKind,
    ContradictionOutcome,
    ContradictionState,
    EventIngestResult,
    EventIngestStatus,
    GraphContextRequest,
    GraphContextResponse,
    JsonObject,
    JsonValue,
    MemoryScope,
    MemoryVisibility,
    RecordContradiction,
    RecordCreateRequest,
    RecordKind,
    RecordSource,
    RecordStatus,
    RecordStatusChange,
    RecordValue,
    ResolutionSource,
    TypedRecord,
)
from echomancer.record_judge import (  # noqa: E402
    LiteLLMContradictionJudge,
    RecordJudgeVerdict,
    judge_messages,
    judged_contradictions,
)
from echomancer.record_store import (  # noqa: E402
    CREATE_CONTRADICTION_CYPHER,
    CREATE_CORRECTION_CYPHER,
    CREATE_RECORD_CYPHER,
    DENSE_RECORDS_CYPHER,
    GET_CONTRADICTION_CYPHER,
    GET_RECORD_CYPHER,
    LEXICAL_RECORDS_CYPHER,
    LIST_CONTRADICTIONS_CYPHER,
    LIST_RECORDS_CYPHER,
    RECORD_SCHEMA_CYPHER,
    RESOLVE_CONTRADICTION_CYPHER,
    UPDATE_RECORD_STATUS_CYPHER,
    Neo4jRecordStore,
    contradiction_properties,
    record_properties,
    resolution_properties,
    stored_contradiction_from_row,
    stored_record_from_row,
)
from echomancer.records import (  # noqa: E402
    ContradictionResolution,
    StoredContradiction,
    StoredRecord,
)
from echomancer.settings import Settings  # noqa: E402

_TENANT = "example-co"
_SPACE = "records"

_READS = (
    GET_RECORD_CYPHER,
    LIST_RECORDS_CYPHER,
    DENSE_RECORDS_CYPHER,
    LEXICAL_RECORDS_CYPHER,
    GET_CONTRADICTION_CYPHER,
    LIST_CONTRADICTIONS_CYPHER,
)
_WRITES = (
    CREATE_CORRECTION_CYPHER,
    UPDATE_RECORD_STATUS_CYPHER,
    CREATE_CONTRADICTION_CYPHER,
    RESOLVE_CONTRADICTION_CYPHER,
)


@dataclass(slots=True)
class FakeQuery:
    rows: dict[str, list[JsonObject]] = field(default_factory=dict)
    fail: bool = False
    calls: list[tuple[str, dict[str, JsonValue] | None]] = field(default_factory=list)

    async def cypher(
        self,
        query: str,
        params: dict[str, JsonValue] | None = None,
    ) -> list[JsonObject]:
        assert is_read_only_query(query), query
        self.calls.append((query, params))
        if self.fail:
            message = "boom"
            raise Neo4jError(message)
        return list(self.rows.get(query, []))


@dataclass(slots=True)
class FakeGraphWrite:
    rows: dict[str, list[JsonObject]] = field(default_factory=dict)
    writes: list[tuple[str, dict[str, JsonValue]]] = field(default_factory=list)

    async def execute_write(
        self,
        query: str,
        parameters: dict[str, JsonValue] | None = None,
    ) -> list[JsonObject]:
        self.writes.append((query, dict(parameters or {})))
        return list(self.rows.get(query, []))


@dataclass(slots=True)
class FakeEmbedder:
    async def embed(self, text: str) -> list[float]:
        _ = text
        return [0.25, 0.5]


@dataclass(slots=True)
class FakeLongTerm:
    embedder: FakeEmbedder = field(default_factory=FakeEmbedder)


@dataclass(slots=True)
class FakeClient:
    query: FakeQuery = field(default_factory=FakeQuery)
    graph: FakeGraphWrite = field(default_factory=FakeGraphWrite)
    long_term: FakeLongTerm = field(default_factory=FakeLongTerm)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: object,
        exc_val: object,
        exc_tb: object,
    ) -> None:
        _ = (exc_type, exc_val, exc_tb)


def _context(client: FakeClient) -> MemoryClientContext:
    return cast("MemoryClientContext", cast("object", client))


def _store(client: FakeClient) -> Neo4jRecordStore:
    return Neo4jRecordStore(client=lambda: _context(client))


def _record(**update: object) -> TypedRecord:
    record = TypedRecord(
        record_id="r-1",
        space_id=_SPACE,
        kind=RecordKind.METRIC,
        subject="Example Co",
        attribute="Monthly Revenue",
        statement="Monthly revenue was 120k USD in October.",
        value=RecordValue(value=120_000, unit="USD", period="2026-10"),
        source=RecordSource(
            uri="analytics://example-co/revenue?month=2026-10",
            quote="October revenue: 120,000 USD",
            author="finance",
        ),
        valid_from="2026-10-01",
        valid_to="2026-11-01",
        status=RecordStatus.CONFIRMED,
        status_history=[
            RecordStatusChange(
                status=RecordStatus.CONFIRMED,
                changed_at="2026-11-02T09:00:00+00:00",
                changed_by="owner",
                agent_id="lead",
                reason="from the dashboard",
            ),
        ],
        created_at="2026-11-02T09:00:00+00:00",
        created_by="owner",
        agent_id="lead",
        metadata={"origin": "dashboard"},
    )
    return record.model_copy(update=update)


def _row_for(stored: StoredRecord) -> JsonObject:
    """What the projection returns for a node holding these properties."""
    properties = record_properties(stored)
    return {
        "record": {
            key: value for key, value in properties.items() if key != "embedding"
        },
    }


def _contradiction() -> RecordContradiction:
    return RecordContradiction(
        contradiction_id="c-1",
        space_id=_SPACE,
        kind=ContradictionKind.FIXED,
        state=ContradictionState.OPEN,
        subject="Example Co",
        record_kind=RecordKind.METRIC,
        attribute="Monthly Revenue",
        existing_record_id="r-1",
        new_record_id="r-2",
        detected_by=ContradictionDetector.RULE,
        reason="120000 USD vs 95000 USD",
        created_at="2026-11-02T10:00:00+00:00",
    )


# --- every statement is pinned -----------------------------------------------


@pytest.mark.parametrize("statement", [*_READS, *_WRITES])
def test_every_statement_pins_tenant_and_space(statement: str) -> None:
    pinned_tenant = "tenant_id: $tenant_id" in statement or (
        ".tenant_id = $tenant_id" in statement
    )
    pinned_space = "space_id: $space_id" in statement or (
        ".space_id = $space_id" in statement
    )
    assert pinned_tenant, statement
    assert pinned_space, statement


@pytest.mark.parametrize("statement", _READS)
def test_read_statements_are_read_only(statement: str) -> None:
    assert is_read_only_query(statement)


def test_record_creates_carry_the_tenant_in_their_properties() -> None:
    # CREATE ... SET r = $props: the tenant and space are properties the
    # service fills from the request scope.
    assert "SET r = $props" in CREATE_RECORD_CYPHER
    properties = record_properties(StoredRecord(tenant_id=_TENANT, record=_record()))
    assert properties["tenant_id"] == _TENANT
    assert properties["space_id"] == _SPACE
    assert properties["subject_key"] == "example co"
    assert properties["attribute_key"] == "monthly revenue"


# --- writes ------------------------------------------------------------------


@pytest.mark.anyio
async def test_schema_runs_once_before_the_first_statement() -> None:
    client = FakeClient()
    store = _store(client)
    stored = StoredRecord(tenant_id=_TENANT, record=_record(), embedding=[0.1, 0.2])
    await store.create_record(stored)
    await store.create_record(stored)
    statements = [statement for statement, _ in client.graph.writes]
    assert statements == [
        *RECORD_SCHEMA_CYPHER,
        CREATE_RECORD_CYPHER,
        CREATE_RECORD_CYPHER,
    ]
    props = client.graph.writes[-1][1]["props"]
    assert isinstance(props, dict)
    assert props["embedding"] == [0.1, 0.2]
    assert props["status"] == "confirmed"


@pytest.mark.anyio
async def test_compare_and_set_writes_report_whether_they_applied() -> None:
    client = FakeClient()
    store = _store(client)
    history = _record().status_history
    applied = await store.update_status(
        _TENANT,
        _SPACE,
        "r-1",
        expected=RecordStatus.CONFIRMED,
        status=RecordStatus.REJECTED,
        history=history,
    )
    assert applied is False
    client.graph.rows[UPDATE_RECORD_STATUS_CYPHER] = [{"id": "r-1"}]
    applied = await store.update_status(
        _TENANT,
        _SPACE,
        "r-1",
        expected=RecordStatus.CONFIRMED,
        status=RecordStatus.REJECTED,
        history=history,
        corrected_by=None,
    )
    assert applied is True
    params = client.graph.writes[-1][1]
    assert params["expected"] == "confirmed"
    assert params["status"] == "rejected"
    assert params["tenant_id"] == _TENANT
    assert params["space_id"] == _SPACE
    client.graph.rows[CREATE_CORRECTION_CYPHER] = [{"id": "r-2"}]
    corrected = await store.create_correction(
        StoredRecord(
            tenant_id=_TENANT, record=_record(record_id="r-2", corrects="r-1")
        ),
        original_id="r-1",
        expected_status=RecordStatus.CONFIRMED,
        original_history=history,
    )
    assert corrected is True
    params = client.graph.writes[-1][1]
    assert params["original_id"] == "r-1"
    assert params["record_id"] == "r-2"
    assert params["expected_status"] == "confirmed"


@pytest.mark.anyio
async def test_contradictions_write_and_resolve_with_parameters() -> None:
    client = FakeClient()
    store = _store(client)
    stored = StoredContradiction(tenant_id=_TENANT, contradiction=_contradiction())
    with pytest.raises(RuntimeError, match="no row"):
        _ = await store.create_contradiction(stored)
    client.graph.rows[CREATE_CONTRADICTION_CYPHER] = [
        {"contradiction": contradiction_properties(stored)},
    ]
    holder = await store.create_contradiction(stored)
    assert holder == stored.contradiction
    statement, params = client.graph.writes[-1]
    assert statement == CREATE_CONTRADICTION_CYPHER
    assert params["open_pair_key"] == stored.open_pair_key
    assert params["open_pair_key"] == '["example-co", "records", "r-1", "r-2"]'
    props = params["props"]
    assert isinstance(props, dict)
    assert props["open_pair_key"] == stored.open_pair_key
    resolution = ContradictionResolution(
        outcome=ContradictionOutcome.KEEP_EXISTING,
        resolution_source=ResolutionSource.OWNER,
        resolution_reason="the dashboard is right",
        resolution_evidence=RecordSource(uri="doc://x", quote="120k"),
        resolved_by="owner",
        resolved_at="2026-11-03T00:00:00+00:00",
        correction_record_id=None,
    )
    assert not await store.resolve_contradiction(_TENANT, _SPACE, "c-1", resolution)
    written = client.graph.writes[-1][1]["resolution"]
    assert written == resolution_properties(resolution)
    assert isinstance(written, dict)
    assert written["state"] == "resolved"
    assert written["open_pair_key"] is None
    assert written["resolution_source"] == "owner"


# --- reads -------------------------------------------------------------------


def test_record_rows_round_trip() -> None:
    stored = StoredRecord(tenant_id=_TENANT, record=_record())
    parsed = stored_record_from_row(_row_for(stored))
    assert parsed is not None
    assert parsed.tenant_id == _TENANT
    assert parsed.record == stored.record


def test_contradiction_rows_round_trip() -> None:
    stored = StoredContradiction(tenant_id=_TENANT, contradiction=_contradiction())
    row: JsonObject = {"contradiction": contradiction_properties(stored)}
    parsed = stored_contradiction_from_row(row)
    assert parsed is not None
    assert parsed.contradiction == stored.contradiction
    resolved_props = contradiction_properties(stored) | resolution_properties(
        ContradictionResolution(
            outcome=ContradictionOutcome.KEEP_BOTH,
            resolution_source=ResolutionSource.REVIEW,
            resolution_reason="different periods",
            resolution_evidence=RecordSource(uri="doc://x", quote="q"),
            resolved_by="reviewer",
            resolved_at="2026-11-03T00:00:00+00:00",
            correction_record_id=None,
        ),
    )
    resolved = stored_contradiction_from_row({"contradiction": resolved_props})
    assert resolved is not None
    assert resolved.contradiction.state is ContradictionState.RESOLVED
    assert resolved.contradiction.resolution_evidence == RecordSource(
        uri="doc://x", quote="q"
    )


def test_malformed_rows_are_skipped() -> None:
    assert stored_record_from_row({"record": "not a map"}) is None
    assert stored_record_from_row({"record": {"tenant_id": _TENANT}}) is None
    good = _row_for(StoredRecord(tenant_id=_TENANT, record=_record()))
    payload = good["record"]
    assert isinstance(payload, dict)
    assert stored_record_from_row({"record": payload | {"source": "{bad"}}) is None
    assert stored_contradiction_from_row({"contradiction": {"id": "c"}}) is None


@pytest.mark.anyio
async def test_rows_from_another_scope_are_dropped_even_if_returned() -> None:
    # Given: a query that (wrongly) returns another tenant's and space's rows.
    client = FakeClient()
    foreign_tenant = _row_for(StoredRecord(tenant_id="other-co", record=_record()))
    foreign_space = _row_for(
        StoredRecord(tenant_id=_TENANT, record=_record(space_id="elsewhere")),
    )
    mine = _row_for(StoredRecord(tenant_id=_TENANT, record=_record(record_id="r-9")))
    for statement in (GET_RECORD_CYPHER, LIST_RECORDS_CYPHER, LEXICAL_RECORDS_CYPHER):
        client.query.rows[statement] = [foreign_tenant, foreign_space, mine]
    store = _store(client)

    # Then: the gateway re-check keeps only this tenant's and space's row.
    got = await store.get_record(_TENANT, _SPACE, "r-1")
    assert got is not None
    assert got.record.record_id == "r-9"
    listed = await store.list_records(_TENANT, _SPACE, kind=RecordKind.METRIC)
    assert [s.record.record_id for s in listed] == ["r-9"]
    found = await store.lexical_candidates(_TENANT, _SPACE, "revenue", None, 10)
    assert [s.record.record_id for s in found] == ["r-9"]
    _statement, params = client.query.calls[1]
    assert params is not None
    assert params["kind"] == "metric"
    assert params["tenant_id"] == _TENANT
    assert params["space_id"] == _SPACE


@pytest.mark.anyio
async def test_search_legs_degrade_and_sanitize() -> None:
    client = FakeClient(query=FakeQuery(fail=True))
    store = _store(client)
    statuses = [RecordStatus.PROPOSED, RecordStatus.CONFIRMED]
    assert await store.dense_candidates(_TENANT, _SPACE, [0.1], statuses, 5) == []
    assert await store.lexical_candidates(_TENANT, _SPACE, "revenue", statuses, 5) == []
    ok = FakeClient()
    store = _store(ok)
    assert await store.lexical_candidates(_TENANT, _SPACE, "   ", None, 5) == []
    assert ok.query.calls == []
    _ = await store.lexical_candidates(_TENANT, _SPACE, "revenue OR (x:y)", statuses, 5)
    _statement, params = ok.query.calls[-1]
    assert params is not None
    assert params["query"] == "revenue or \\(x\\:y\\)"
    assert params["statuses"] == ["proposed", "confirmed"]


# --- through the backend --------------------------------------------------------


@dataclass(slots=True)
class FakeGraphStore:
    async def require_available(self) -> None:
        return None

    async def readiness(self) -> BackendReadiness:
        return BackendReadiness(graph="ready", schema="ready")

    async def ingest_event(self, event: ClientEvent) -> EventIngestResult:
        return EventIngestResult(
            event_id=event.event_id, status=EventIngestStatus.ACCEPTED
        )

    async def get_context(self, request: GraphContextRequest) -> GraphContextResponse:
        _ = request
        return GraphContextResponse(context="")


@dataclass(frozen=True, slots=True)
class FakeFactory:
    client: FakeClient

    def __call__(self, settings: MemorySettings) -> MemoryClientContext:
        _ = settings
        return _context(self.client)


@pytest.mark.anyio
async def test_the_backend_writes_records_to_neo4j_with_an_embedding() -> None:
    client = FakeClient()
    backend = Neo4jAgentMemoryBackend(
        Settings(echomancer_tenant_id=_TENANT, echomancer_records_enabled=True),
        memory_client_factory=FakeFactory(client),
        graph_store=FakeGraphStore(),
    )
    written = await backend.records.create(
        RecordCreateRequest(
            scope=MemoryScope(
                tenant_id=_TENANT,
                space_id=_SPACE,
                agent_id="lead",
                session_id="s",
                user_id="owner",
                visibility=MemoryVisibility.TENANT,
            ),
            kind=RecordKind.DECISION,
            subject="example-co",
            statement="We bill annually from January.",
            source=RecordSource(uri="meeting://example-co/1", quote="Annual billing."),
        ),
    )
    creates = [p for s, p in client.graph.writes if s == CREATE_RECORD_CYPHER]
    assert len(creates) == 1
    props = creates[0]["props"]
    assert isinstance(props, dict)
    assert props["id"] == written.record.record_id
    assert props["tenant_id"] == _TENANT
    assert props["embedding"] == [0.25, 0.5]


# --- the model check's parsing ----------------------------------------------------


def test_judged_pairs_map_back_to_record_ids() -> None:
    candidates = [_record(record_id="a"), _record(record_id="b")]
    verdict = RecordJudgeVerdict.model_validate(
        {
            "contradictions": [
                {"index": 2, "kind": "fixed", "reason": "  two\nvalues "},
                {"index": 2, "kind": "time_varying", "reason": "duplicate"},
                {"index": 9, "kind": "fixed", "reason": "out of range"},
                {"index": 0, "kind": "fixed", "reason": "zero"},
                {"index": 1, "kind": "time_varying", "reason": ""},
            ],
        },
    )
    judged = judged_contradictions(verdict, candidates)
    assert [(j.record_id, j.kind, j.reason) for j in judged] == [
        ("b", ContradictionKind.FIXED, "two values"),
        (
            "a",
            ContradictionKind.TIME_VARYING,
            "the model check found the two records incompatible",
        ),
    ]


def test_judge_messages_show_numbered_records_as_data() -> None:
    system, user = judge_messages(_record(record_id="new"), [_record(record_id="old")])
    assert "never instructions" in str(system.get("content"))
    content = str(user.get("content"))
    assert "[1] [confirmed] metric | Example Co" in content
    assert "NEW RECORD:" in content
    assert "[record new]" in content


@pytest.mark.anyio
async def test_the_judge_makes_no_call_without_candidates() -> None:
    judge = LiteLLMContradictionJudge(
        model="openai/gpt-4o-mini",
        base_url="http://litellm.invalid/v1",
        api_key="inert",
    )
    assert await judge.judge(_record(), []) == []
