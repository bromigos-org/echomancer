"""Typed records over HTTP, and in search and context results.

The routes run through ``create_app`` with the production backend, an
in-memory record store and fake SDK clients. Two deployments with different
tenants share one store, like two ECHOMANCER instances on one Neo4j, to prove
that records never cross tenants.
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

import httpx2 as httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from neo4j_agent_memory import MemorySettings  # noqa: E402
from pydantic import BaseModel  # noqa: E402

from echomancer.backend import (  # noqa: E402
    MemoryClientContext,
    Neo4jAgentMemoryBackend,
)
from echomancer.json_redaction import JSON_OBJECT_ADAPTER  # noqa: E402
from echomancer.models import (  # noqa: E402
    BackendReadiness,
    ClientEvent,
    ContradictionKind,
    ContradictionListResponse,
    ContradictionResolveResponse,
    ContradictionState,
    EventIngestResult,
    EventIngestStatus,
    GraphContextRequest,
    GraphContextResponse,
    JsonObject,
    JsonValue,
    MemoryContextRequest,
    MemoryScope,
    MemorySearchRequest,
    MemorySearchResponse,
    MemoryVisibility,
    RecordCorrectResponse,
    RecordExportResponse,
    RecordGetResponse,
    RecordListResponse,
    RecordStatus,
    RecordWriteResponse,
)
from echomancer.record_store import InMemoryRecordStore  # noqa: E402
from echomancer.settings import PeerConfig, Settings  # noqa: E402

_TENANT = "example-co"
_OTHER_TENANT = "other-co"
_TOKEN = environ["ECHOMANCER_TOKEN"]
_FEDERATION_TOKEN = "federation-token"
_PEER_BASE_URL = "http://peer.invalid"
_RECORD_ROUTES = (
    "/v1/records",
    "/v1/records/get",
    "/v1/records/list",
    "/v1/records/export",
    "/v1/records/contradictions/list",
    "/v1/records/contradictions/c-1/resolve",
    "/v1/records/r-1/status",
    "/v1/records/r-1/correct",
)


# --- fakes ------------------------------------------------------------------


@dataclass(slots=True)
class FakeEmbedder:
    async def embed(self, text: str) -> list[float]:
        return [1.0, float(len(text) % 7), 0.5]


@dataclass(slots=True)
class FakeLongTermMemory:
    embedder: FakeEmbedder = field(default_factory=FakeEmbedder)

    async def search_facts(
        self,
        query: str,
        *,
        limit: int = 10,
        threshold: float = 0.7,
    ) -> list[object]:
        _ = (query, limit, threshold)
        return []

    async def get_context(self, query: str, *, max_items: int) -> str:
        _ = (query, max_items)
        return ""


@dataclass(slots=True)
class FakeCypherQuery:
    async def cypher(
        self,
        query: str,
        params: dict[str, JsonValue] | None = None,
    ) -> list[JsonObject]:
        _ = (query, params)
        return []


@dataclass(slots=True)
class FakeMemoryClient:
    long_term: FakeLongTermMemory = field(default_factory=FakeLongTermMemory)
    query: FakeCypherQuery = field(default_factory=FakeCypherQuery)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: object,
        exc_val: object,
        exc_tb: object,
    ) -> None:
        _ = (exc_type, exc_val, exc_tb)


@dataclass(frozen=True, slots=True)
class FakeMemoryClientFactory:
    client: FakeMemoryClient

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


# --- helpers ------------------------------------------------------------------


def _settings(
    *,
    tenant_id: str = _TENANT,
    enabled: bool = True,
    peers: list[PeerConfig] | None = None,
) -> Settings:
    return Settings(
        echomancer_tenant_id=tenant_id,
        echomancer_records_enabled=enabled,
        echomancer_federation_token=_FEDERATION_TOKEN,
        echomancer_peers=peers or [],
    )


def _backend(settings: Settings, store: InMemoryRecordStore) -> Neo4jAgentMemoryBackend:
    return Neo4jAgentMemoryBackend(
        settings,
        memory_client_factory=FakeMemoryClientFactory(FakeMemoryClient()),
        graph_store=FakeGraphStore(),
        record_store=store,
    )


def _client(
    store: InMemoryRecordStore | None = None,
    *,
    tenant_id: str = _TENANT,
    enabled: bool = True,
    peers: list[PeerConfig] | None = None,
    transport: httpx.MockTransport | None = None,
) -> TestClient:
    settings = _settings(tenant_id=tenant_id, enabled=enabled, peers=peers)
    from echomancer.main import create_app  # noqa: PLC0415 - after the env setup.

    return TestClient(
        create_app(
            settings_factory=lambda: settings,
            backend=_backend(settings, store or InMemoryRecordStore()),
            federation_transport=transport,
        ),
    )


def _headers(token: str = _TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _scope(tenant_id: str = _TENANT, space_id: str = "records") -> dict[str, JsonValue]:
    return {
        "tenant_id": tenant_id,
        "space_id": space_id,
        "agent_id": "lead",
        "session_id": "session-1",
        "user_id": "owner",
        "visibility": "tenant",
    }


def _record_body(
    *,
    tenant_id: str = _TENANT,
    value: int = 30,
    status: str = "proposed",
    **extra: JsonValue,
) -> dict[str, JsonValue]:
    body: dict[str, JsonValue] = {
        "scope": _scope(tenant_id),
        "kind": "policy",
        "subject": "example-co",
        "attribute": "refund_window",
        "statement": f"Refunds are accepted within {value} days.",
        "value": {"value": value, "unit": "days"},
        "source": {
            "uri": "meeting://example-co/2026-10-30",
            "quote": f"The refund window is {value} days.",
            "author": "founder",
        },
        "status": status,
    }
    body.update(extra)
    return body


def _create(client: TestClient, **fields: JsonValue) -> RecordWriteResponse:
    value = fields.pop("value", 30)
    status = fields.pop("status", "proposed")
    body = _record_body(
        value=value if isinstance(value, int) else 30,
        status=status if isinstance(status, str) else "proposed",
    )
    body.update(fields)
    response = client.post("/v1/records", headers=_headers(), json=body)
    return _parse(response, RecordWriteResponse)


def _record_id(payload: RecordWriteResponse) -> str:
    return payload.record.record_id


def _parse[M: BaseModel](response: httpx.Response, model: type[M]) -> M:
    assert response.status_code == 200, response.text
    return model.model_validate_json(response.content)


def _paths(client: TestClient) -> JsonObject:
    schema = JSON_OBJECT_ADAPTER.validate_json(client.get("/openapi.json").content)
    paths = schema["paths"]
    assert isinstance(paths, dict)
    return paths


# --- the flag -------------------------------------------------------------------


def test_routes_do_not_exist_when_records_are_off() -> None:
    client = _client(enabled=False)
    for route in _RECORD_ROUTES:
        assert client.post(route, headers=_headers(), json={}).status_code == 404
    assert not any(path.startswith("/v1/records") for path in _paths(client))


def test_routes_are_in_the_schema_when_records_are_on() -> None:
    paths = _paths(_client())
    for route in _RECORD_ROUTES:
        templated = route.replace("c-1", "{contradiction_id}").replace(
            "r-1", "{record_id}"
        )
        assert templated in paths, templated


# --- auth and scope -------------------------------------------------------------


def test_every_route_requires_the_service_token() -> None:
    client = _client()
    for route in _RECORD_ROUTES:
        assert client.post(route, json={}).status_code == 401, route
        assert (
            client.post(route, headers=_headers(_FEDERATION_TOKEN), json={}).status_code
            == 403
        ), route
        assert (
            client.post(
                route, headers=_headers("read-operator-token"), json={}
            ).status_code
            == 401
        ), route


def test_another_tenants_scope_is_refused_before_the_backend_runs() -> None:
    store = InMemoryRecordStore()
    client = _client(store)
    response = client.post(
        "/v1/records",
        headers=_headers(),
        json=_record_body(tenant_id=_OTHER_TENANT),
    )
    assert response.status_code == 403
    assert store.records == {}
    other_scope = {"scope": _scope(_OTHER_TENANT)}
    assert (
        client.post(
            "/v1/records/list", headers=_headers(), json=other_scope
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/v1/records/contradictions/list", headers=_headers(), json=other_scope
        ).status_code
        == 403
    )


def test_records_never_cross_tenants_on_a_shared_store() -> None:
    # Given: two deployments (two tenants) on one store, and a record in one.
    store = InMemoryRecordStore()
    mine = _client(store)
    theirs = _client(store, tenant_id=_OTHER_TENANT)
    record_id = _record_id(_create(mine, status="confirmed"))

    # Then: the other deployment cannot read, list, search, change or export it.
    scope = _scope(_OTHER_TENANT)
    got = theirs.post(
        "/v1/records/get",
        headers=_headers(),
        json={"scope": scope, "record_id": record_id},
    )
    assert got.status_code == 404
    assert got.json() == {"detail": "record not found in scope"}
    listed = theirs.post("/v1/records/list", headers=_headers(), json={"scope": scope})
    assert listed.json()["total"] == 0
    status = theirs.post(
        f"/v1/records/{record_id}/status",
        headers=_headers(),
        json={"scope": scope, "status": "rejected", "reason": "x"},
    )
    assert status.status_code == 404
    search = theirs.post(
        "/v1/memories/search",
        headers=_headers(),
        json={"scope": scope, "query": "refund window"},
    )
    assert "records" not in search.json()
    exported = theirs.post(
        "/v1/records/export",
        headers=_headers(),
        json={"scope": scope, "subject": "example-co"},
    )
    assert record_id not in exported.json()["markdown"]
    # And: the same slot with another value there opens no contradiction.
    other = theirs.post(
        "/v1/records",
        headers=_headers(),
        json=_record_body(tenant_id=_OTHER_TENANT, value=7, status="confirmed"),
    )
    assert _parse(other, RecordWriteResponse).contradictions == []
    assert store.records[record_id].tenant_id == _TENANT


def test_a_record_in_another_space_is_not_found() -> None:
    client = _client()
    record_id = _record_id(_create(client))
    response = client.post(
        "/v1/records/get",
        headers=_headers(),
        json={"scope": _scope(space_id="elsewhere"), "record_id": record_id},
    )
    assert response.status_code == 404


# --- the contract over HTTP -------------------------------------------------------


def test_create_without_a_source_quote_is_a_422() -> None:
    client = _client()
    body = _record_body()
    source = body["source"]
    assert isinstance(source, dict)
    for quote in ("", "   "):
        response = client.post(
            "/v1/records",
            headers=_headers(),
            json=body | {"source": source | {"quote": quote}},
        )
        assert response.status_code == 422, quote
    no_source = {key: value for key, value in body.items() if key != "source"}
    assert (
        client.post("/v1/records", headers=_headers(), json=no_source).status_code
        == 422
    )


def test_the_full_record_lifecycle_over_http() -> None:
    client = _client()
    # A confirmed policy, then a conflicting proposal.
    existing = _record_id(_create(client, status="confirmed"))
    proposal = _create(client, value=14, valid_from="2026-11-01")
    assert len(proposal.contradictions) == 1
    contradiction = proposal.contradictions[0]
    assert contradiction.existing_record_id == existing
    assert contradiction.kind is ContradictionKind.TIME_VARYING
    resolve_path = (
        f"/v1/records/contradictions/{contradiction.contradiction_id}/resolve"
    )

    # The queue lists it.
    queue = _parse(
        client.post(
            "/v1/records/contradictions/list",
            headers=_headers(),
            json={"scope": _scope()},
        ),
        ContradictionListResponse,
    )
    assert queue.total == 1

    # The owner resolves it by bounding the old policy.
    resolved = _parse(
        client.post(
            resolve_path,
            headers=_headers(),
            json={
                "scope": _scope(),
                "outcome": "close_existing",
                "reason": "the policy changed in November",
                "resolution_source": "owner",
            },
        ),
        ContradictionResolveResponse,
    )
    assert resolved.contradiction.state is ContradictionState.RESOLVED
    assert resolved.existing_record.status is RecordStatus.CORRECTED
    assert resolved.correction is not None
    assert resolved.correction.valid_to == "2026-11-01"
    again = client.post(
        resolve_path,
        headers=_headers(),
        json={"scope": _scope(), "outcome": "keep_both", "reason": "x"},
    )
    assert again.status_code == 409

    # Confirm the proposal; "corrected" is not a status a caller sets.
    new_id = _record_id(proposal)
    confirmed = _parse(
        client.post(
            f"/v1/records/{new_id}/status",
            headers=_headers(),
            json={"scope": _scope(), "status": "confirmed", "reason": "owner said so"},
        ),
        RecordWriteResponse,
    )
    assert confirmed.record.status is RecordStatus.CONFIRMED
    corrected_status = client.post(
        f"/v1/records/{new_id}/status",
        headers=_headers(),
        json={"scope": _scope(), "status": "corrected", "reason": "x"},
    )
    assert corrected_status.status_code == 422

    # Correct it; the original stays and the chain reads back.
    correction = _parse(
        client.post(
            f"/v1/records/{new_id}/correct",
            headers=_headers(),
            json={
                "scope": _scope(),
                "reason": "typo in the meeting notes",
                "value": {"value": 15, "unit": "days"},
                "statement": "Refunds are accepted within 15 days.",
                "source": {"uri": "doc://example-co/policy", "quote": "15 days."},
            },
        ),
        RecordCorrectResponse,
    )
    assert correction.corrected.status is RecordStatus.CORRECTED
    got = _parse(
        client.post(
            "/v1/records/get",
            headers=_headers(),
            json={"scope": _scope(), "record_id": new_id},
        ),
        RecordGetResponse,
    )
    assert [item.record_id for item in got.chain] == [correction.record.record_id]
    assert got.record.statement == "Refunds are accepted within 14 days."
    twice = client.post(
        f"/v1/records/{new_id}/correct",
        headers=_headers(),
        json={"scope": _scope(), "reason": "x", "source": {"uri": "u", "quote": "q"}},
    )
    assert twice.status_code == 409

    # The default list shows only current records; history on request.
    current = _parse(
        client.post("/v1/records/list", headers=_headers(), json={"scope": _scope()}),
        RecordListResponse,
    )
    history = _parse(
        client.post(
            "/v1/records/list",
            headers=_headers(),
            json={"scope": _scope(), "include_history": True},
        ),
        RecordListResponse,
    )
    assert {item.status for item in current.results} == {RecordStatus.CONFIRMED}
    assert history.total > current.total

    # The export is one Markdown file of the subject's confirmed records.
    exported = _parse(
        client.post(
            "/v1/records/export",
            headers=_headers(),
            json={"scope": _scope(), "subject": "example-co"},
        ),
        RecordExportResponse,
    )
    assert exported.filename == "example-co.md"
    assert "Refunds are accepted within 15 days." in exported.markdown
    assert "Refunds are accepted within 14 days." not in exported.markdown


def test_bad_requests_map_to_http_errors() -> None:
    client = _client()
    missing = client.post(
        "/v1/records/nope/status",
        headers=_headers(),
        json={"scope": _scope(), "status": "confirmed", "reason": "x"},
    )
    assert missing.status_code == 404
    unknown = client.post(
        "/v1/records/contradictions/nope/resolve",
        headers=_headers(),
        json={"scope": _scope(), "outcome": "keep_both", "reason": "x"},
    )
    assert unknown.status_code == 404
    record_id = _record_id(_create(client, valid_from="2026-06-01"))
    inverted = client.post(
        f"/v1/records/{record_id}/correct",
        headers=_headers(),
        json={
            "scope": _scope(),
            "reason": "x",
            "valid_to": "2026-01-01",
            "source": {"uri": "u", "quote": "q"},
        },
    )
    assert inverted.status_code == 400
    naive = client.post(
        "/v1/records/list",
        headers=_headers(),
        json={"scope": _scope(), "as_of": "2026-01-01T00:00:00"},
    )
    assert naive.status_code == 422


# --- search and context ----------------------------------------------------------


def _scope_model(space_id: str = "records") -> MemoryScope:
    return MemoryScope(
        tenant_id=_TENANT,
        space_id=space_id,
        agent_id="lead",
        session_id="session-1",
        user_id="someone-else",
        visibility=MemoryVisibility.TENANT,
    )


@pytest.mark.anyio
async def test_search_and_context_carry_current_records_with_status_and_source() -> (
    None
):
    store = InMemoryRecordStore()
    settings = _settings()
    backend = _backend(settings, store)
    client = _client(store)
    kept = _record_id(_create(client, status="confirmed"))
    rejected = _record_id(
        _create(client, attribute="shipping", statement="Shipping is free.", value=1)
    )
    _ = client.post(
        f"/v1/records/{rejected}/status",
        headers=_headers(),
        json={"scope": _scope(), "status": "rejected", "reason": "never said"},
    )

    # Search: a different user in the same space sees the space's records.
    search = await backend.search_memories(
        MemorySearchRequest(scope=_scope_model(), query="refund shipping window"),
    )
    assert [r.record_id for r in search.records] == [kept]
    assert search.records[0].status.value == "confirmed"
    assert search.records[0].source.quote == "The refund window is 30 days."
    history = await backend.search_memories(
        MemorySearchRequest(
            scope=_scope_model(),
            query="refund shipping window",
            include_record_history=True,
        ),
    )
    assert {r.record_id for r in history.records} == {kept, rejected}
    off = await backend.search_memories(
        MemorySearchRequest(
            scope=_scope_model(), query="refund window", include_records=False
        ),
    )
    assert off.records == []

    # Context: a records section with status and source on each line.
    context = await backend.get_memory_context(
        MemoryContextRequest(
            scope=_scope_model(),
            query="what is the refund window?",
            include_short_term=False,
            include_reasoning=False,
            include_graph=False,
        ),
    )
    sections = [s for s in context.sections if s.source == "records"]
    assert len(sections) == 1
    assert "[confirmed] policy | example-co | refund_window" in sections[0].content
    assert "The refund window is 30 days." in sections[0].content
    assert rejected not in sections[0].content

    # Another space sees none of it.
    elsewhere = await backend.search_memories(
        MemorySearchRequest(scope=_scope_model("elsewhere"), query="refund window"),
    )
    assert elsewhere.records == []


@pytest.mark.anyio
async def test_search_and_context_are_byte_identical_with_records_off() -> None:
    store = InMemoryRecordStore()
    on_client = _client(store)
    _ = _create(on_client, status="confirmed")
    backend = _backend(_settings(enabled=False), store)
    search = await backend.search_memories(
        MemorySearchRequest(scope=_scope_model(), query="refund window"),
    )
    assert search.model_dump_json() == MemorySearchResponse().model_dump_json()
    context = await backend.get_memory_context(
        MemoryContextRequest(
            scope=_scope_model(),
            query="refund window",
            include_short_term=False,
            include_reasoning=False,
            include_graph=False,
        ),
    )
    assert all(s.source != "records" for s in context.sections)
    # The new request fields are omitted at their defaults.
    dumped = MemorySearchRequest(scope=_scope_model(), query="q").model_dump(
        mode="json"
    )
    assert "include_records" not in dumped
    assert "include_record_history" not in dumped


def test_federated_callers_never_receive_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = InMemoryRecordStore()
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"results": []})

    monkeypatch.setenv("ECHOMANCER_PEER_PARTNER_TOKEN", "peer-token")
    peer = PeerConfig(
        name="partner",
        base_url=_PEER_BASE_URL,
        direction="both",
        remote_tenant_id="partner-co",
    )
    client = _client(store, peers=[peer], transport=httpx.MockTransport(handler))
    _ = _create(client, status="confirmed")

    # A federated caller gets no records, even when it asks for them.
    federated = client.post(
        "/v1/memories/search",
        headers=_headers(_FEDERATION_TOKEN),
        json={"scope": _scope(), "query": "refund window"},
    )
    assert federated.status_code == 200
    assert "records" not in federated.json()

    # A local caller fanning out keeps its local records, and the record
    # fields never reach the peer.
    local = client.post(
        "/v1/memories/search",
        headers=_headers(),
        json={
            "scope": _scope(),
            "query": "refund window",
            "peers": ["partner"],
            "include_record_history": True,
        },
    )
    assert len(_parse(local, MemorySearchResponse).records) == 1
    remote = JSON_OBJECT_ADAPTER.validate_json(calls[0].content)
    assert "include_records" not in remote
    assert "include_record_history" not in remote
