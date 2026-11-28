import json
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
from pydantic import ValidationError  # noqa: E402

from echomancer.backend import (  # noqa: E402
    MemoryClientContext,
    Neo4jAgentMemoryBackend,
)
from echomancer.entity_related import (  # noqa: E402
    ANCHORED_SHARED_NAMES_CYPHER,
    ENTITY_USERS_CYPHER,
    IGNORED_ENTITY_NAMES,
    MAX_USERS_PER_ENTITY,
    TENANT_SHARED_NAMES_CYPHER,
    related_entities,
)
from echomancer.main import create_app  # noqa: E402
from echomancer.models import (  # noqa: E402
    BackendReadiness,
    ClientEvent,
    EntityRelatedRequest,
    EntityRelatedResponse,
    EventIngestResult,
    EventIngestStatus,
    GraphContextRequest,
    GraphContextResponse,
    JsonObject,
    JsonValue,
)
from echomancer.settings import Settings  # noqa: E402

_TENANT = "acme-sales"
_PATH = "/v1/entities/related"


@dataclass(slots=True)
class FakeQuery:
    rows: dict[str, list[JsonObject]] = field(default_factory=dict)
    calls: list[tuple[str, dict[str, JsonValue] | None]] = field(default_factory=list)

    async def cypher(
        self,
        query: str,
        params: dict[str, JsonValue] | None = None,
    ) -> list[JsonObject]:
        assert is_read_only_query(query), query
        self.calls.append((query, params))
        return list(self.rows.get(query, []))


@dataclass(slots=True)
class FakeClient:
    query: FakeQuery = field(default_factory=FakeQuery)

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


def _settings(*, enabled: bool) -> Settings:
    return Settings(
        echomancer_tenant_id=_TENANT, echomancer_entity_related_enabled=enabled
    )


def _app_client(client: FakeClient, *, enabled: bool) -> TestClient:
    backend = Neo4jAgentMemoryBackend(
        _settings(enabled=enabled),
        memory_client_factory=FakeClientFactory(client),
        graph_store=FakeGraphStore(),
    )
    return TestClient(
        create_app(
            settings_factory=lambda: _settings(enabled=enabled), backend=backend
        ),
    )


def _read_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {environ['ECHOMANCER_READ_OPERATOR_TOKEN']}"}


def _metadata(user_id: str, **extra: JsonValue) -> str:
    return json.dumps(
        {
            "tenant_id": _TENANT,
            "space_id": "acct:a",
            "agent_id": "sales-console",
            "session_id": "research:1",
            "user_id": user_id,
            "visibility": "private_user",
            **extra,
        },
    )


def _user_rows() -> list[JsonObject]:
    return [
        {
            "normalized": "jane doe",
            "user_id": "acct:a",
            "name": "Jane Doe",
            "facts": 2,
            "sources": [
                {
                    "id": "fact-1",
                    "text": "Jane Doe edits for Acme.",
                    "metadata": _metadata("acct:a", pg_ref="sales_facts:1"),
                    "created_at": "2026-10-01T00:00:00Z",
                },
            ],
            "relations": [
                {"relation": "editor for", "other": "Acme", "outgoing": True},
                {"relation": "", "other": "Blank", "outgoing": True},
            ],
        },
        {
            "normalized": "jane doe",
            "user_id": "acct:b",
            "name": "jane doe",
            "facts": 5,
            "sources": [
                {
                    "id": "fact-9",
                    "text": "Jane Doe worked at Globex.",
                    "metadata": "{not json",
                    "created_at": None,
                },
            ],
            "relations": [
                {"relation": "worked at", "other": "Globex", "outgoing": True},
            ],
        },
        {
            "normalized": "jane doe",
            "user_id": "contact:x",
            "name": "Jane",
            "facts": 9,
            "sources": [],
            "relations": [],
        },
        # A name the first read never asked for is ignored.
        {"normalized": "stray", "user_id": "acct:z", "name": "Stray", "facts": 1},
    ]


# --- request validation ---------------------------------------------------


def test_request_defaults_and_bounds() -> None:
    request = EntityRelatedRequest(tenant_id=_TENANT)
    assert request.user_ids is None
    assert (request.limit, request.sources_per_user, request.relations_per_user) == (
        50,
        2,
        5,
    )
    with pytest.raises(ValidationError):
        _ = EntityRelatedRequest(tenant_id=_TENANT, limit=0)
    with pytest.raises(ValidationError):
        _ = EntityRelatedRequest(tenant_id=_TENANT, limit=201)
    with pytest.raises(ValidationError):
        _ = EntityRelatedRequest(tenant_id=_TENANT, user_ids=[])
    with pytest.raises(ValidationError):
        _ = EntityRelatedRequest(tenant_id=_TENANT, user_ids=[" "])
    with pytest.raises(ValidationError):
        _ = EntityRelatedRequest(
            tenant_id=_TENANT,
            user_ids=[f"contact:{n}" for n in range(101)],
        )


def test_request_dedupes_user_ids() -> None:
    request = EntityRelatedRequest(
        tenant_id=_TENANT,
        user_ids=["acct:a", " acct:a ", "contact:1"],
    )
    assert request.user_ids == ["acct:a", "contact:1"]


@pytest.mark.parametrize(
    "query",
    [ANCHORED_SHARED_NAMES_CYPHER, TENANT_SHARED_NAMES_CYPHER, ENTITY_USERS_CYPHER],
)
def test_reads_pass_the_sdk_read_only_guard(query: str) -> None:
    assert is_read_only_query(query)


@pytest.mark.parametrize(
    "query",
    [ANCHORED_SHARED_NAMES_CYPHER, TENANT_SHARED_NAMES_CYPHER, ENTITY_USERS_CYPHER],
)
def test_every_node_is_pinned_to_the_tenant_parameter(query: str) -> None:
    assert "tenant_id = $tenant_id" in query
    assert _TENANT not in query


def test_detail_read_pins_facts_and_relation_ends_to_the_entity_scope() -> None:
    assert "f.tenant_id = $tenant_id AND f.user_id = e.user_id" in ENTITY_USERS_CYPHER
    assert "x.tenant_id = $tenant_id AND x.user_id = e.user_id" in ENTITY_USERS_CYPHER
    # The per-name user cap is applied before the fact/relation expansion.
    assert ENTITY_USERS_CYPHER.index("[0..$max_users]") < ENTITY_USERS_CYPHER.index(
        "OPTIONAL MATCH"
    )


@pytest.mark.parametrize(
    "query",
    [ANCHORED_SHARED_NAMES_CYPHER, TENANT_SHARED_NAMES_CYPHER, ENTITY_USERS_CYPHER],
)
def test_only_entities_a_live_fact_mentions_count(query: str) -> None:
    assert "EXISTS { (" in query
    assert "<-[:MENTIONS]-(:Fact) }" in query


def test_speaker_placeholders_are_never_joined() -> None:
    assert {"user", "assistant"} <= set(IGNORED_ENTITY_NAMES)
    assert "NOT anchor.normalized IN $ignored" in ANCHORED_SHARED_NAMES_CYPHER
    assert "NOT e.normalized IN $ignored" in TENANT_SHARED_NAMES_CYPHER


# --- the reads --------------------------------------------------------------


@pytest.mark.anyio
async def test_anchored_read_joins_on_normalized_and_shapes_users() -> None:
    query = FakeQuery(
        rows={
            ANCHORED_SHARED_NAMES_CYPHER: [
                {"normalized": "jane doe", "other_users": 2},
                {"normalized": "jane doe", "other_users": 7},
                {"normalized": "", "other_users": 1},
            ],
            ENTITY_USERS_CYPHER: _user_rows(),
        },
    )
    response = await related_entities(
        query,
        EntityRelatedRequest(tenant_id=_TENANT, user_ids=["acct:a", "contact:x"]),
    )

    first_query, first_params = query.calls[0]
    assert first_query == ANCHORED_SHARED_NAMES_CYPHER
    assert first_params == {
        "tenant_id": _TENANT,
        "user_ids": ["acct:a", "contact:x"],
        "ignored": list(IGNORED_ENTITY_NAMES),
        "limit": 50,
    }
    second_query, second_params = query.calls[1]
    assert second_query == ENTITY_USERS_CYPHER
    assert second_params == {
        "tenant_id": _TENANT,
        "names": ["jane doe"],
        "user_ids": ["acct:a", "contact:x"],
        "max_users": MAX_USERS_PER_ENTITY,
        "sources": 2,
        "relations": 5,
    }

    assert [entity.normalized for entity in response.entities] == ["jane doe"]
    entity = response.entities[0]
    assert entity.other_users == 2
    # Anchors first (most-mentioning first), then the other users.
    assert [user.user_id for user in entity.users] == ["contact:x", "acct:a", "acct:b"]
    acme = entity.users[1]
    assert acme.name == "Jane Doe"
    assert [(r.relation, r.other, r.direction) for r in acme.relations] == [
        ("editor for", "Acme", "out"),
    ]
    assert acme.sources[0].metadata["pg_ref"] == "sales_facts:1"
    globex = entity.users[2]
    # Unparseable metadata never fails the read.
    assert globex.sources[0].metadata == {}
    assert globex.sources[0].created_at is None


@pytest.mark.anyio
async def test_tenant_wide_read_needs_no_anchors() -> None:
    query = FakeQuery(rows={TENANT_SHARED_NAMES_CYPHER: []})
    response = await related_entities(
        query, EntityRelatedRequest(tenant_id=_TENANT, limit=7)
    )
    assert query.calls == [
        (
            TENANT_SHARED_NAMES_CYPHER,
            {"tenant_id": _TENANT, "ignored": list(IGNORED_ENTITY_NAMES), "limit": 7},
        ),
    ]
    assert response.entities == []
    assert response.user_ids is None


@pytest.mark.anyio
async def test_users_per_entity_are_capped() -> None:
    rows: list[JsonObject] = [
        {"normalized": "acme", "user_id": f"acct:{n:03d}", "name": "Acme", "facts": 1}
        for n in range(MAX_USERS_PER_ENTITY + 5)
    ]
    query = FakeQuery(
        rows={
            TENANT_SHARED_NAMES_CYPHER: [{"normalized": "acme", "other_users": 25}],
            ENTITY_USERS_CYPHER: rows,
        },
    )
    response = await related_entities(query, EntityRelatedRequest(tenant_id=_TENANT))
    assert len(response.entities[0].users) == MAX_USERS_PER_ENTITY
    assert response.entities[0].other_users == 25


@pytest.mark.anyio
async def test_secrets_in_fact_text_are_redacted() -> None:
    rows: list[JsonObject] = [
        {
            "normalized": "acme",
            "user_id": "acct:a",
            "name": "Acme",
            "facts": 1,
            "sources": [
                {
                    "id": "f",
                    "text": "key sk-abcdefghijklmnopqrstuvwxyz0123456789 leaked",
                    "metadata": _metadata("acct:a"),
                },
            ],
        },
    ]
    query = FakeQuery(
        rows={
            TENANT_SHARED_NAMES_CYPHER: [{"normalized": "acme", "other_users": 2}],
            ENTITY_USERS_CYPHER: rows,
        },
    )
    response = await related_entities(query, EntityRelatedRequest(tenant_id=_TENANT))
    text = response.entities[0].users[0].sources[0].text
    assert "sk-abcdefghijklmnopqrstuvwxyz0123456789" not in text


@pytest.mark.anyio
async def test_credential_like_entity_names_are_redacted() -> None:
    secret = "sk-abcdefghijklmnopqrstuvwxyz0123456789"
    query = FakeQuery(
        rows={
            TENANT_SHARED_NAMES_CYPHER: [{"normalized": secret, "other_users": 2}],
            ENTITY_USERS_CYPHER: [
                {"normalized": secret, "user_id": "acct:a", "name": secret, "facts": 1},
            ],
        },
    )
    response = await related_entities(query, EntityRelatedRequest(tenant_id=_TENANT))
    entity = response.entities[0]
    assert secret not in entity.normalized
    assert secret not in entity.users[0].name


# --- the route ----------------------------------------------------------------


def test_route_is_absent_when_disabled() -> None:
    client = _app_client(FakeClient(), enabled=False)
    response = client.post(_PATH, json={"tenant_id": _TENANT}, headers=_read_headers())
    assert response.status_code == 404
    assert _PATH not in client.get("/openapi.json").json()["paths"]


def test_disabled_openapi_is_identical_to_a_default_build() -> None:
    disabled = cast(
        "JsonObject",
        _app_client(FakeClient(), enabled=False).get("/openapi.json").json(),
    )
    default = cast(
        "JsonObject",
        TestClient(
            create_app(
                settings_factory=lambda: Settings(echomancer_tenant_id=_TENANT),
                backend=Neo4jAgentMemoryBackend(
                    Settings(echomancer_tenant_id=_TENANT),
                    memory_client_factory=FakeClientFactory(FakeClient()),
                    graph_store=FakeGraphStore(),
                ),
            ),
        )
        .get("/openapi.json")
        .json(),
    )
    assert disabled == default


def test_route_requires_the_read_operator_token() -> None:
    client = _app_client(FakeClient(), enabled=True)
    assert client.post(_PATH, json={"tenant_id": _TENANT}).status_code == 401
    for token in ("memory-access", environ["ECHOMANCER_ADMIN_OPERATOR_TOKEN"]):
        response = client.post(
            _PATH,
            json={"tenant_id": _TENANT},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 403


def test_route_rejects_another_tenant() -> None:
    client = _app_client(FakeClient(), enabled=True)
    response = client.post(_PATH, json={"tenant_id": "other"}, headers=_read_headers())
    assert response.status_code == 403


def test_route_rejects_unknown_fields() -> None:
    client = _app_client(FakeClient(), enabled=True)
    response = client.post(
        _PATH,
        json={"tenant_id": _TENANT, "cypher": "MATCH (n) RETURN n"},
        headers=_read_headers(),
    )
    assert response.status_code == 422


def test_route_returns_shared_entities() -> None:
    fake = FakeClient(
        query=FakeQuery(
            rows={
                ANCHORED_SHARED_NAMES_CYPHER: [
                    {"normalized": "jane doe", "other_users": 1}
                ],
                ENTITY_USERS_CYPHER: _user_rows(),
            },
        ),
    )
    client = _app_client(fake, enabled=True)
    response = client.post(
        _PATH,
        json={"tenant_id": _TENANT, "user_ids": ["acct:a"], "sources_per_user": 1},
        headers=_read_headers(),
    )
    assert response.status_code == 200
    body = EntityRelatedResponse.model_validate(response.json())
    assert body.tenant_id == _TENANT
    assert body.user_ids == ["acct:a"]
    users = body.entities[0].users
    assert users[0].user_id == "acct:a"
    assert users[0].sources[0].metadata["pg_ref"] == "sales_facts:1"
    assert fake.query.calls[1][1] == {
        "tenant_id": _TENANT,
        "names": ["jane doe"],
        "user_ids": ["acct:a"],
        "max_users": MAX_USERS_PER_ENTITY,
        "sources": 1,
        "relations": 5,
    }
