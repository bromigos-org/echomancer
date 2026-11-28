import json
import logging
from dataclasses import dataclass, field
from os import environ
from typing import Self, cast

import pytest

_ = environ.setdefault("ECHOMANCER_TOKEN", "memory-access")
_ = environ.setdefault("ECHOMANCER_READ_OPERATOR_TOKEN", "read-operator-token")
_ = environ.setdefault("ECHOMANCER_EXPORT_OPERATOR_TOKEN", "export-operator-token")
_ = environ.setdefault("ECHOMANCER_WRITE_OPERATOR_TOKEN", "write-operator-token")
_ = environ.setdefault("ECHOMANCER_ADMIN_OPERATOR_TOKEN", "admin-operator-token")
_ = environ.setdefault("NEO4J_URI", "bolt://neo4j.local:7687")
_ = environ.setdefault("NEO4J_PASSWORD", "inert-password")
_ = environ.setdefault("LITELLM_BASE_URL", "http://litellm.local/v1")
_ = environ.setdefault("LITELLM_API_KEY", "inert-litellm-key")

from fastapi.testclient import TestClient  # noqa: E402
from neo4j_agent_memory import MemorySettings  # noqa: E402
from neo4j_agent_memory.core.query import is_read_only_query  # noqa: E402
from pydantic import TypeAdapter, ValidationError  # noqa: E402

from echomancer.backend import (  # noqa: E402
    BackendCapabilityUnavailable,
    MemoryClientContext,
    Neo4jAgentMemoryBackend,
)
from echomancer.main import create_app  # noqa: E402
from echomancer.models import (  # noqa: E402
    BackendReadiness,
    ClientEvent,
    EventIngestResult,
    EventIngestStatus,
    GraphContextRequest,
    GraphContextResponse,
    JsonObject,
    JsonValue,
    ScopeEraseRequest,
    ScopePurgeRequest,
)
from echomancer.scope_purge import (  # noqa: E402
    AFFECTED_CONVERSATIONS_CYPHER,
    COMMUNITIES_CYPHER,
    CONTENT_CANDIDATES_CYPHER,
    CONTENT_ENTITIES_CYPHER,
    CONTENT_RECORDS_CYPHER,
    CONTENT_TOOL_CALLS_CYPHER,
    COUNT_RELATIONS_CYPHER,
    DELETE_BATCH_SIZE,
    DELETE_RELATIONS_CYPHER,
    DERIVED_FACTS_CYPHER,
    ENTITY_LINKED_RECORDS_CYPHER,
    LINKED_ENTITIES_CYPHER,
    ORPHAN_ENTITIES_CYPHER,
    ORPHAN_IDENTITIES_CYPHER,
    RECORD_CONTRADICTIONS_CYPHER,
    RESTORABLE_FACTS_CYPHER,
    SCOPE_ENTITIES_CYPHER,
    SCOPED_CANDIDATES_CYPHER,
    SCOPED_RECORDS_CYPHER,
    STEP_TOOL_CALLS_CYPHER,
    TRACE_STEPS_CYPHER,
    ContentSelector,
    PurgePlan,
    ScopeSelector,
    apply_plan,
    delete_nodes_cypher,
    plan_content_erase,
    plan_scope_purge,
    term_needles,
    term_pattern,
)
from echomancer.settings import Settings  # noqa: E402

_TENANT = "acme-sales"
_JSON_OBJECT: TypeAdapter[JsonObject] = TypeAdapter(JsonObject)


def _metadata(
    *,
    tenant_id: str = _TENANT,
    space_id: str = "acct:1",
    user_id: str = "contact:1",
    **extra: JsonValue,
) -> str:
    return json.dumps(
        {
            "tenant_id": tenant_id,
            "space_id": space_id,
            "agent_id": "sales-console",
            "session_id": "notes",
            "user_id": user_id,
            "visibility": "private_user",
            **extra,
        },
    )


@dataclass(slots=True)
class FakeQuery:
    """Read handle answering each known Cypher constant with canned rows."""

    rows: dict[str, list[JsonObject]] = field(default_factory=dict)
    calls: list[tuple[str, dict[str, JsonValue] | None]] = field(default_factory=list)

    async def cypher(
        self,
        query: str,
        params: dict[str, JsonValue] | None = None,
    ) -> list[JsonObject]:
        # The SDK's read handle refuses anything its write-keyword heuristic
        # flags, so every planner read must pass it.
        assert is_read_only_query(query), query
        self.calls.append((query, params))
        return list(self.rows.get(query, []))


@dataclass(slots=True)
class FakeWriter:
    writes: list[tuple[str, dict[str, JsonValue] | None]] = field(default_factory=list)

    async def execute_write(
        self,
        query: str,
        parameters: dict[str, JsonValue] | None = None,
    ) -> list[JsonObject]:
        self.writes.append((query, parameters))
        ids = (parameters or {}).get("ids")
        if isinstance(ids, list):
            return [{"count": len(ids)}]
        return [{"count": 1}]


@dataclass(slots=True)
class FakeClient:
    query: FakeQuery = field(default_factory=FakeQuery)
    graph: FakeWriter | None = field(default_factory=FakeWriter)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self, exc_type: object, exc_val: object, exc_tb: object
    ) -> None:
        _ = (exc_type, exc_val, exc_tb)


@dataclass(frozen=True, slots=True)
class FakeClientFactory:
    client: FakeClient

    def __call__(self, settings: MemorySettings) -> MemoryClientContext:
        _ = settings
        return cast("MemoryClientContext", cast("object", self.client))


@dataclass(slots=True)
class FakeGraphStore:
    async def require_available(self) -> None:
        return None

    async def readiness(self) -> BackendReadiness:
        return BackendReadiness(graph="ready", schema="ready")

    async def ingest_event(self, event: ClientEvent) -> EventIngestResult:
        return EventIngestResult(
            event_id=event.event_id,
            status=EventIngestStatus.ACCEPTED,
        )

    async def get_context(self, request: GraphContextRequest) -> GraphContextResponse:
        _ = request
        return GraphContextResponse(context="")


def _backend(client: FakeClient, *, enabled: bool = True) -> Neo4jAgentMemoryBackend:
    return Neo4jAgentMemoryBackend(
        Settings(echomancer_scope_purge_enabled=enabled),
        memory_client_factory=FakeClientFactory(client),
        graph_store=FakeGraphStore(),
    )


def _app_client(client: FakeClient, *, enabled: bool = True) -> TestClient:
    return TestClient(
        create_app(
            settings_factory=lambda: Settings(
                echomancer_tenant_id=_TENANT,
                echomancer_scope_purge_enabled=enabled,
            ),
            backend=_backend(client, enabled=enabled),
        ),
    )


def _admin_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {environ['ECHOMANCER_ADMIN_OPERATOR_TOKEN']}"}


def _fact_rows() -> list[JsonObject]:
    return [
        {"element_id": "4:f:1", "id": "fact-1", "metadata": _metadata()},
        # Matches the user fragment only through a nested caller key: the
        # top-level re-check must keep it out of the delete.
        {
            "element_id": "4:f:2",
            "id": "fact-2",
            "metadata": _metadata(
                space_id="acct:9",
                user_id="contact:9",
                caller={"user_id": "contact:1"},
            ),
        },
    ]


_PLANNER_READS = [
    *SCOPED_CANDIDATES_CYPHER.values(),
    *CONTENT_CANDIDATES_CYPHER.values(),
    CONTENT_TOOL_CALLS_CYPHER,
    CONTENT_ENTITIES_CYPHER,
    ENTITY_LINKED_RECORDS_CYPHER,
    DERIVED_FACTS_CYPHER,
    SCOPE_ENTITIES_CYPHER,
    LINKED_ENTITIES_CYPHER,
    COMMUNITIES_CYPHER,
    TRACE_STEPS_CYPHER,
    STEP_TOOL_CALLS_CYPHER,
    COUNT_RELATIONS_CYPHER,
    ORPHAN_ENTITIES_CYPHER,
    AFFECTED_CONVERSATIONS_CYPHER,
    ORPHAN_IDENTITIES_CYPHER,
    RESTORABLE_FACTS_CYPHER,
    SCOPED_RECORDS_CYPHER,
    CONTENT_RECORDS_CYPHER,
    RECORD_CONTRADICTIONS_CYPHER,
]


@pytest.mark.parametrize("query", _PLANNER_READS)
def test_planner_reads_pass_the_sdk_read_only_guard(query: str) -> None:
    assert is_read_only_query(query)


# --- request validation ---------------------------------------------------


def test_scope_purge_request_requires_space_or_user() -> None:
    with pytest.raises(ValidationError):
        _ = ScopePurgeRequest(tenant_id=_TENANT)


def test_scope_purge_request_defaults_to_dry_run() -> None:
    request = ScopePurgeRequest(tenant_id=_TENANT, user_id="contact:1")
    assert request.dry_run is True


@pytest.mark.parametrize("term", ["Al", "a.b", "  x  ", "@@@"])
def test_erase_request_rejects_terms_without_three_word_chars(term: str) -> None:
    with pytest.raises(ValidationError):
        _ = ScopeEraseRequest(tenant_id=_TENANT, terms=[term])


def test_erase_request_collapses_whitespace_and_dedupes_terms() -> None:
    request = ScopeEraseRequest(
        tenant_id=_TENANT,
        terms=["  Jane   Doe ", "jane doe", "jane@acme.com"],
    )
    assert request.terms == ["Jane Doe", "jane@acme.com"]


# --- term matching --------------------------------------------------------


def test_term_pattern_is_word_bounded_and_case_insensitive() -> None:
    pattern = term_pattern("Ann")
    assert pattern.search("Met ann. today") is not None
    assert pattern.search("Annual review") is None
    assert pattern.search("Joanne") is None


def test_term_pattern_matches_any_whitespace_inside_a_name() -> None:
    assert term_pattern("Jane Doe").search("call JANE\n  DOE now") is not None


def test_term_pattern_does_not_extend_an_email_domain() -> None:
    pattern = term_pattern("jane@acme.com")
    assert pattern.search("mail jane@acme.com.") is not None
    assert pattern.search("mail jane@acme.company") is None


def test_term_needles_use_longest_token_and_json_escapes() -> None:
    needles = term_needles(["Jo José-María"])
    assert needles[0] == "josé-maría"
    assert "jos\\u00e9-mar\\u00eda" in needles
    assert "jos\\u00c9-mar\\u00cda" in needles


@pytest.mark.anyio
async def test_erase_finds_non_ascii_names_in_escaped_metadata() -> None:
    # The SDK stores metadata with ensure_ascii, so "José" is only present as
    # a JSON escape in the raw property; the re-check matches the decoded form.
    metadata = _metadata(contact="José")
    assert "José" not in metadata
    reader = FakeQuery(
        rows={
            CONTENT_CANDIDATES_CYPHER["Fact"]: [
                {
                    "element_id": "4:f:1",
                    "id": "fact-1",
                    "metadata": metadata,
                    "texts": ["call notes", "s", metadata],
                },
            ],
        },
    )
    selector = ContentSelector.build(tenant_id=_TENANT, space_id=None, terms=["José"])

    plan = await plan_content_erase(reader, selector)

    assert plan.facts == {"4:f:1": "fact-1"}


# --- scope purge plan -----------------------------------------------------


def test_scope_selector_matches_top_level_scope_only() -> None:
    selector = ScopeSelector(tenant_id=_TENANT, space_id=None, user_id="contact:1")
    assert selector.matches(_JSON_OBJECT.validate_json(_metadata()))
    nested = _JSON_OBJECT.validate_json(
        _metadata(user_id="contact:9", caller={"user_id": "contact:1"}),
    )
    assert not selector.matches(nested)


@pytest.mark.anyio
async def test_plan_scope_purge_rechecks_scope_and_parameterizes_values() -> None:
    reader = FakeQuery(rows={SCOPED_CANDIDATES_CYPHER["Fact"]: _fact_rows()})
    selector = ScopeSelector(tenant_id=_TENANT, space_id=None, user_id="contact:1")

    plan = await plan_scope_purge(reader, selector)

    assert plan.facts == {"4:f:1": "fact-1"}
    assert plan.user_ids == {"contact:1"}
    for query, params in reader.calls:
        assert "contact:1" not in query
        assert _TENANT not in query
        assert params is not None
    fact_call = next(
        params
        for query, params in reader.calls
        if query == SCOPED_CANDIDATES_CYPHER["Fact"]
    )
    assert fact_call == {
        "fragments": ['"tenant_id": "acme-sales"', '"user_id": "contact:1"'],
    }


@pytest.mark.anyio
async def test_plan_scope_purge_sweeps_user_entities_through_orphan_rule() -> None:
    reader = FakeQuery(
        rows={
            SCOPED_CANDIDATES_CYPHER["Fact"]: _fact_rows(),
            SCOPE_ENTITIES_CYPHER: [{"element_id": "4:e:1"}, {"element_id": "4:e:2"}],
            ORPHAN_ENTITIES_CYPHER: [{"element_id": "4:e:1"}],
            COMMUNITIES_CYPHER: [
                {"element_id": "4:c:1", "user_id": "contact:1", "summary": "x"},
                {"element_id": "4:c:2", "user_id": "contact:2", "summary": "x"},
            ],
        },
    )
    selector = ScopeSelector(tenant_id=_TENANT, space_id=None, user_id="contact:1")

    plan = await plan_scope_purge(reader, selector)

    assert plan.entity_candidates == {"4:e:1", "4:e:2"}
    assert plan.orphan_entities == {"4:e:1"}
    assert plan.communities == {"4:c:1"}
    counts = plan.counts()
    assert counts.facts == 1
    assert counts.entities == 1
    assert counts.communities == 1


@pytest.mark.anyio
async def test_space_only_purge_does_not_sweep_user_entities() -> None:
    reader = FakeQuery(rows={SCOPED_CANDIDATES_CYPHER["Fact"]: _fact_rows()})
    selector = ScopeSelector(tenant_id=_TENANT, space_id="acct:1", user_id=None)

    _ = await plan_scope_purge(reader, selector)

    assert all(query != SCOPE_ENTITIES_CYPHER for query, _ in reader.calls)


# --- erase plan -----------------------------------------------------------


@pytest.mark.anyio
async def test_plan_content_erase_requires_a_word_bounded_match() -> None:
    reader = FakeQuery(
        rows={
            CONTENT_CANDIDATES_CYPHER["Fact"]: [
                {
                    "element_id": "4:f:1",
                    "id": "fact-1",
                    "metadata": _metadata(),
                    "texts": ["Annual review with Ann", "s", _metadata()],
                },
                {
                    "element_id": "4:f:2",
                    "id": "fact-2",
                    "metadata": _metadata(),
                    "texts": ["Annual review only", "s", _metadata()],
                },
                {
                    "element_id": "4:f:3",
                    "id": "fact-3",
                    "metadata": _metadata(tenant_id="someone-else"),
                    "texts": ["Ann again", "s", _metadata(tenant_id="someone-else")],
                },
            ],
        },
    )
    selector = ContentSelector.build(tenant_id=_TENANT, space_id=None, terms=["Ann"])

    plan = await plan_content_erase(reader, selector)

    assert plan.facts == {"4:f:1": "fact-1"}
    assert plan.space_ids == {"acct:1"}


@pytest.mark.anyio
async def test_plan_content_erase_follows_entities_and_derived_facts() -> None:
    reader = FakeQuery(
        rows={
            CONTENT_ENTITIES_CYPHER: [
                {
                    "element_id": "4:e:jane",
                    "tenant_id": _TENANT,
                    "texts": ["Jane Doe", "jane doe", ""],
                },
                {"element_id": "4:e:sdk", "tenant_id": None, "texts": ["Jane Doe"]},
            ],
            ENTITY_LINKED_RECORDS_CYPHER: [
                {
                    "element_id": "4:f:linked",
                    "id": "fact-linked",
                    "metadata": _metadata(user_id="acct:1"),
                    "is_fact": True,
                },
            ],
            DERIVED_FACTS_CYPHER: [
                {
                    "element_id": "4:f:derived",
                    "id": "fact-derived",
                    "metadata": _metadata(source_memory_ids=["fact-linked"]),
                },
                {
                    "element_id": "4:f:unrelated",
                    "id": "fact-unrelated",
                    "metadata": _metadata(source_memory_ids=["fact-linked-2"]),
                },
            ],
        },
    )
    selector = ContentSelector.build(
        tenant_id=_TENANT,
        space_id=None,
        terms=["Jane Doe"],
    )

    plan = await plan_content_erase(reader, selector)

    assert set(plan.facts) == {"4:f:linked", "4:f:derived"}
    assert plan.entities == {"4:e:jane"}
    assert "4:e:sdk" in plan.entity_candidates
    derived_call = next(
        params for query, params in reader.calls if query == DERIVED_FACTS_CYPHER
    )
    assert derived_call is not None
    assert derived_call["memory_ids"] == ['"fact-linked"']


@pytest.mark.anyio
async def test_space_confined_erase_never_deletes_entities_outright() -> None:
    reader = FakeQuery(
        rows={
            CONTENT_ENTITIES_CYPHER: [
                {"element_id": "4:e:jane", "tenant_id": _TENANT, "texts": ["Jane Doe"]},
            ],
        },
    )
    selector = ContentSelector.build(
        tenant_id=_TENANT,
        space_id="acct:1",
        terms=["Jane Doe"],
    )

    plan = await plan_content_erase(reader, selector)

    assert plan.entities == set()
    assert plan.entity_candidates == {"4:e:jane"}


# --- typed records ----------------------------------------------------------


def _history(*actors: str) -> str:
    return json.dumps(
        [
            {
                "status": "confirmed",
                "changed_at": "2026-11-01T00:00:00+00:00",
                "changed_by": actor,
                "agent_id": "lead",
            }
            for actor in actors
        ],
    )


def _record_row(  # noqa: PLR0913 - one argument per row column.
    element_id: str,
    record_id: str,
    *,
    tenant_id: str = _TENANT,
    space_id: str = "acct:1",
    created_by: str = "contact:1",
    history: str | None = None,
) -> JsonObject:
    return {
        "element_id": element_id,
        "id": record_id,
        "tenant_id": tenant_id,
        "space_id": space_id,
        "created_by": created_by,
        "status_history": history or _history(created_by),
    }


def _contradiction_row(  # noqa: PLR0913 - one argument per row column.
    element_id: str,
    *,
    existing: str = "rec-x",
    new: str = "rec-y",
    space_id: str = "acct:1",
    resolved_by: str | None = None,
    texts: list[JsonValue] | None = None,
) -> JsonObject:
    return {
        "element_id": element_id,
        "tenant_id": _TENANT,
        "space_id": space_id,
        "existing_record_id": existing,
        "new_record_id": new,
        "resolved_by": resolved_by,
        "texts": texts or ["", "", "", "", "", ""],
    }


@pytest.mark.anyio
async def test_space_purge_deletes_the_spaces_records_and_contradictions() -> None:
    reader = FakeQuery(
        rows={
            SCOPED_RECORDS_CYPHER: [
                _record_row("4:r:1", "rec-1"),
                # Another tenant's row the query should never have returned.
                _record_row("4:r:2", "rec-2", tenant_id="other-co"),
                _record_row("4:r:3", "rec-3", space_id="acct:9"),
            ],
            RECORD_CONTRADICTIONS_CYPHER: [
                _contradiction_row("4:c:1"),
                _contradiction_row("4:c:2", space_id="acct:9"),
            ],
        },
    )
    plan = await plan_scope_purge(
        reader, ScopeSelector(tenant_id=_TENANT, space_id="acct:1", user_id=None)
    )
    assert plan.typed_records == {"4:r:1": "rec-1"}
    assert plan.record_contradictions == {"4:c:1"}
    counts = plan.counts()
    assert counts.records == 1
    assert counts.record_contradictions == 1
    record_reads = [p for q, p in reader.calls if q == SCOPED_RECORDS_CYPHER]
    assert record_reads == [
        {
            "tenant_id": _TENANT,
            "space_id": "acct:1",
            "user_id": None,
            "user_needle": "",
        },
    ]


@pytest.mark.anyio
async def test_user_purge_deletes_records_the_user_wrote_or_changed() -> None:
    reader = FakeQuery(
        rows={
            SCOPED_RECORDS_CYPHER: [
                _record_row("4:r:1", "rec-1"),
                _record_row(
                    "4:r:2",
                    "rec-2",
                    created_by="lead",
                    history=_history("lead", "contact:1"),
                ),
                # The needle matched a reason, not an actor: kept.
                _record_row(
                    "4:r:3",
                    "rec-3",
                    created_by="lead",
                    history=json.dumps(
                        [{"changed_by": "lead", "reason": 'asked "contact:1"'}],
                    ),
                ),
            ],
            RECORD_CONTRADICTIONS_CYPHER: [
                _contradiction_row("4:c:1", existing="rec-1"),
                _contradiction_row("4:c:2", resolved_by="contact:1"),
                _contradiction_row("4:c:3", existing="rec-3", new="rec-9"),
            ],
        },
    )
    plan = await plan_scope_purge(
        reader, ScopeSelector(tenant_id=_TENANT, space_id=None, user_id="contact:1")
    )
    assert plan.typed_records == {"4:r:1": "rec-1", "4:r:2": "rec-2"}
    assert plan.record_contradictions == {"4:c:1", "4:c:2"}
    params = next(p for q, p in reader.calls if q == SCOPED_RECORDS_CYPHER)
    assert params is not None
    assert params["user_needle"] == '"contact:1"'


@pytest.mark.anyio
async def test_erase_deletes_records_and_contradictions_that_name_a_term() -> None:
    reader = FakeQuery(
        rows={
            CONTENT_RECORDS_CYPHER: [
                {
                    "element_id": "4:r:1",
                    "id": "rec-1",
                    "tenant_id": _TENANT,
                    "space_id": "acct:1",
                    "texts": ["Jane Doe owns the launch.", "", "", "", "", "", "", ""],
                },
                {
                    "element_id": "4:r:2",
                    "id": "rec-2",
                    "tenant_id": _TENANT,
                    "space_id": "acct:2",
                    "texts": ["The Janet account renewed.", "", "", "", "", "", "", ""],
                },
            ],
            RECORD_CONTRADICTIONS_CYPHER: [
                _contradiction_row("4:c:1", existing="rec-1"),
                _contradiction_row(
                    "4:c:2", texts=["", "", "", "jane doe said so", "", ""]
                ),
                _contradiction_row("4:c:3"),
            ],
        },
    )
    plan = await plan_content_erase(
        reader,
        ContentSelector.build(tenant_id=_TENANT, space_id=None, terms=["Jane Doe"]),
    )
    assert plan.typed_records == {"4:r:1": "rec-1"}
    assert plan.record_contradictions == {"4:c:1", "4:c:2"}
    assert "acct:1" in plan.space_ids


@pytest.mark.anyio
async def test_apply_deletes_contradictions_then_records() -> None:
    plan = PurgePlan(
        typed_records={"4:r:1": "rec-1", "4:r:2": "rec-2"},
        record_contradictions={"4:c:1"},
    )
    writer = FakeWriter()
    counts = await apply_plan(writer, plan)
    queries = [query for query, _ in writer.writes]
    assert queries == [
        delete_nodes_cypher("RecordContradiction"),
        delete_nodes_cypher("Record"),
    ]
    assert counts.records == 2
    assert counts.record_contradictions == 1


# --- apply ----------------------------------------------------------------


@pytest.mark.anyio
async def test_apply_plan_deletes_relations_before_facts_and_batches() -> None:
    plan = PurgePlan(
        facts={
            f"4:f:{index}": f"fact-{index}" for index in range(DELETE_BATCH_SIZE + 1)
        },
        messages={"4:m:1"},
    )
    writer = FakeWriter()

    counts = await apply_plan(writer, plan)

    queries = [query for query, _ in writer.writes]
    assert queries[0] == DELETE_RELATIONS_CYPHER
    fact_deletes = [query for query in queries if query == delete_nodes_cypher("Fact")]
    assert len(fact_deletes) == 2
    assert queries.index(DELETE_RELATIONS_CYPHER) < queries.index(
        delete_nodes_cypher("Fact"),
    )
    assert counts.facts == DELETE_BATCH_SIZE + 1
    assert counts.messages == 1


@pytest.mark.anyio
async def test_apply_empty_plan_writes_nothing() -> None:
    writer = FakeWriter()

    counts = await apply_plan(writer, PurgePlan())

    assert writer.writes == []
    assert counts.model_dump() == dict.fromkeys(counts.model_dump(), 0)


# --- backend --------------------------------------------------------------


@pytest.mark.anyio
async def test_backend_dry_run_never_writes() -> None:
    client = FakeClient()
    client.query.rows[SCOPED_CANDIDATES_CYPHER["Fact"]] = _fact_rows()

    response = await _backend(client).purge_scope(
        ScopePurgeRequest(tenant_id=_TENANT, user_id="contact:1"),
    )

    assert response.dry_run is True
    assert response.counts.facts == 1
    assert client.graph is not None
    assert client.graph.writes == []


@pytest.mark.anyio
async def test_backend_apply_writes_and_audits(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = FakeClient()
    client.query.rows[SCOPED_CANDIDATES_CYPHER["Fact"]] = _fact_rows()
    caplog.set_level(logging.INFO, logger="echomancer.backend")

    response = await _backend(client).purge_scope(
        ScopePurgeRequest(
            tenant_id=_TENANT,
            user_id="contact:1",
            dry_run=False,
            request_id="privacy-42",
        ),
    )

    assert response.counts.facts == 1
    assert client.graph is not None
    assert any(query == delete_nodes_cypher("Fact") for query, _ in client.graph.writes)
    record = next(r for r in caplog.records if r.message == "scope purge applied")
    assert record.__dict__["request_id"] == "privacy-42"
    assert record.__dict__["facts"] == 1


@pytest.mark.anyio
async def test_backend_apply_without_write_handle_fails_before_reading() -> None:
    client = FakeClient(graph=None)

    with pytest.raises(BackendCapabilityUnavailable):
        _ = await _backend(client).purge_scope(
            ScopePurgeRequest(tenant_id=_TENANT, user_id="contact:1", dry_run=False),
        )
    assert client.query.calls == []


@pytest.mark.anyio
async def test_backend_erase_never_logs_terms(caplog: pytest.LogCaptureFixture) -> None:
    client = FakeClient()
    caplog.set_level(logging.INFO, logger="echomancer.backend")

    response = await _backend(client).erase_content(
        ScopeEraseRequest(
            tenant_id=_TENANT,
            terms=["jane@acme.com", "Jane Doe"],
            dry_run=False,
        ),
    )

    assert response.terms == 2
    record = next(r for r in caplog.records if r.message == "content erase applied")
    rendered = json.dumps(record.__dict__, default=str)
    assert "jane" not in rendered.lower()


# --- routes ---------------------------------------------------------------


def test_purge_route_is_disabled_by_default() -> None:
    response = _app_client(FakeClient(), enabled=False).post(
        "/v1/scope/purge",
        json={"tenant_id": _TENANT, "user_id": "contact:1"},
        headers=_admin_headers(),
    )

    assert response.status_code == 403
    assert response.json() == {"detail": "Scope purge is disabled by service policy."}


def test_erase_route_is_disabled_by_default() -> None:
    response = _app_client(FakeClient(), enabled=False).post(
        "/v1/scope/erase",
        json={"tenant_id": _TENANT, "terms": ["jane@acme.com"]},
        headers=_admin_headers(),
    )

    assert response.status_code == 403


def test_purge_route_requires_the_admin_operator_token() -> None:
    response = _app_client(FakeClient()).post(
        "/v1/scope/purge",
        json={"tenant_id": _TENANT, "user_id": "contact:1"},
        headers={"Authorization": f"Bearer {environ['ECHOMANCER_TOKEN']}"},
    )

    assert response.status_code == 403
    assert response.json() == {"detail": "operator token class is not authorized"}


def test_purge_route_rejects_another_tenant() -> None:
    response = _app_client(FakeClient()).post(
        "/v1/scope/purge",
        json={"tenant_id": "other-tenant", "user_id": "contact:1"},
        headers=_admin_headers(),
    )

    assert response.status_code == 403
    assert response.json() == {"detail": "scope is not authorized for this token"}


def test_purge_route_refuses_a_whole_tenant_purge() -> None:
    response = _app_client(FakeClient()).post(
        "/v1/scope/purge",
        json={"tenant_id": _TENANT},
        headers=_admin_headers(),
    )

    assert response.status_code == 422


def test_purge_route_dry_runs_by_default() -> None:
    client = FakeClient()
    client.query.rows[SCOPED_CANDIDATES_CYPHER["Fact"]] = _fact_rows()

    response = _app_client(client).post(
        "/v1/scope/purge",
        json={"tenant_id": _TENANT, "user_id": "contact:1"},
        headers=_admin_headers(),
    )

    assert response.status_code == 200
    body = cast("JsonObject", response.json())
    assert body["dry_run"] is True
    counts = body["counts"]
    assert isinstance(counts, dict)
    assert counts["facts"] == 1
    assert client.graph is not None
    assert client.graph.writes == []


def test_erase_route_reports_counts_and_spaces_without_terms() -> None:
    client = FakeClient()
    client.query.rows[CONTENT_CANDIDATES_CYPHER["Message"]] = [
        {
            "element_id": "4:m:1",
            "id": "message-1",
            "metadata": _metadata(space_id="acct:7"),
            "texts": ["Spoke with jane@acme.com", _metadata(space_id="acct:7")],
        },
    ]

    response = _app_client(client).post(
        "/v1/scope/erase",
        json={"tenant_id": _TENANT, "terms": ["jane@acme.com"], "dry_run": False},
        headers=_admin_headers(),
    )

    assert response.status_code == 200
    body = cast("JsonObject", response.json())
    assert body["spaces"] == ["acct:7"]
    assert body["terms"] == 1
    assert "jane" not in response.text
