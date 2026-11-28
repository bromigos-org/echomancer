"""Typed records against a real Neo4j.

Skipped unless ``ECHOMANCER_TEST_NEO4J_URI`` names a Neo4j (5.26, the version
``compose.yaml`` deploys) that the suite may write to; CI's ``neo4j`` job
starts one as a service container. Every test writes under its own random
tenant and deletes it afterwards.

The store runs through the memory SDK's own Bolt surfaces, exactly as in
production: reads through ``BoltCypherQuery`` (which also refuses anything
that looks like a write) and writes through ``Neo4jClient.execute_write``.
"""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from os import environ
from typing import Self, cast
from uuid import uuid4

import pytest
from neo4j_agent_memory.config.settings import Neo4jConfig
from neo4j_agent_memory.core.query import BoltCypherQuery
from neo4j_agent_memory.graph.client import Neo4jClient
from pydantic import SecretStr

from echomancer.models import (
    ContradictionListRequest,
    ContradictionOutcome,
    ContradictionResolveRequest,
    ContradictionState,
    JsonObject,
    JsonValue,
    MemoryScope,
    MemoryVisibility,
    RecordCorrectRequest,
    RecordCreateRequest,
    RecordExportRequest,
    RecordGetRequest,
    RecordKind,
    RecordListRequest,
    RecordSource,
    RecordStatus,
    RecordStatusRequest,
    RecordValue,
    ResolutionSource,
)
from echomancer.record_store import Neo4jRecordStore
from echomancer.records import RecordNotFoundError, RecordService
from echomancer.scope_purge import (
    ContentSelector,
    ScopeSelector,
    apply_plan,
    plan_content_erase,
    plan_scope_purge,
)
from echomancer.sdk_client import CypherQuery, GraphWriteQuery, MemoryClientContext

_URI = environ.get("ECHOMANCER_TEST_NEO4J_URI", "")
_USER = environ.get("ECHOMANCER_TEST_NEO4J_USERNAME", "neo4j")
_PASSWORD = environ.get("ECHOMANCER_TEST_NEO4J_PASSWORD", "")

pytestmark = pytest.mark.skipif(
    not _URI,
    reason="set ECHOMANCER_TEST_NEO4J_URI to run against a real Neo4j",
)

_SPACE = "company"


@dataclass(slots=True)
class BoltContext:
    """The two SDK surfaces the record store and the purge use."""

    query: CypherQuery
    graph: GraphWriteQuery

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: object,
        exc_val: object,
        exc_tb: object,
    ) -> None:
        _ = (exc_type, exc_val, exc_tb)


@dataclass(slots=True)
class Harness:
    tenant_id: str
    context: BoltContext
    neo4j: Neo4jClient

    def store(self) -> Neo4jRecordStore:
        return Neo4jRecordStore(client=self.client)

    def service(self, embeddings: bool = True) -> RecordService:
        store = self.store()

        async def embed(text: str) -> list[float] | None:
            if not embeddings:
                return None
            # A deterministic 3-d embedding: refunds, shipping, other.
            lowered = text.lower()
            return [
                1.0 if "refund" in lowered else 0.0,
                1.0 if "shipping" in lowered else 0.0,
                0.1,
            ]

        return RecordService(store=store, embed=embed)

    def scope(
        self,
        *,
        tenant_id: str | None = None,
        space_id: str = _SPACE,
        user_id: str = "owner",
    ) -> MemoryScope:
        return MemoryScope(
            tenant_id=tenant_id or self.tenant_id,
            space_id=space_id,
            agent_id="lead",
            session_id="session-1",
            user_id=user_id,
            visibility=MemoryVisibility.TENANT,
        )

    def client(self) -> MemoryClientContext:
        return cast("MemoryClientContext", cast("object", self.context))

    async def count(self, label: str, tenant_id: str | None = None) -> int:
        rows = await self.context.query.cypher(
            f"MATCH (n:{label}) WHERE n.tenant_id = $tenant_id RETURN count(n) AS n",
            {"tenant_id": tenant_id or self.tenant_id},
        )
        value = rows[0]["n"]
        assert isinstance(value, int)
        return value


@pytest.fixture
async def harness() -> AsyncIterator[Harness]:
    client = Neo4jClient(
        Neo4jConfig(uri=_URI, username=_USER, password=SecretStr(_PASSWORD)),
    )
    await client.connect()
    context = BoltContext(
        query=cast("CypherQuery", cast("object", BoltCypherQuery(client))),
        graph=cast("GraphWriteQuery", cast("object", client)),
    )
    tenant_id = f"test-{uuid4().hex[:12]}"
    try:
        yield Harness(tenant_id=tenant_id, context=context, neo4j=client)
    finally:
        _ = await client.execute_write(
            "MATCH (n) WHERE n.tenant_id STARTS WITH $tenant_id DETACH DELETE n",
            {"tenant_id": tenant_id},
        )
        await client.close()


def _source(quote: str = "We agreed the refund window is 30 days.") -> RecordSource:
    return RecordSource(
        uri="meeting://example-co/2026-10-30",
        quote=quote,
        author="founder",
        span="00:12:31-00:12:58",
    )


def _create(  # noqa: PLR0913 - one argument per field the tests vary.
    scope: MemoryScope,
    *,
    value: int = 30,
    status: RecordStatus = RecordStatus.CONFIRMED,
    attribute: str = "refund_window",
    statement: str | None = None,
    valid_from: str | None = None,
) -> RecordCreateRequest:
    return RecordCreateRequest(
        scope=scope,
        kind=RecordKind.POLICY,
        subject="example-co",
        attribute=attribute,
        statement=statement or f"Refunds are accepted within {value} days.",
        value=RecordValue(value=value, unit="days"),
        source=_source(f"The refund window is {value} days."),
        valid_from=valid_from,
        status=RecordStatus.CONFIRMED
        if status is RecordStatus.CONFIRMED
        else RecordStatus.PROPOSED,
        metadata={"origin": "meeting"},
    )


async def _await_indexes(harness: Harness) -> None:
    # The full-text index populates asynchronously after it is created; the
    # lexical leg degrades to empty until then, which is what production
    # does on a fresh database. Tests wait so they can check its results.
    _ = await harness.neo4j.execute_write("CALL db.awaitIndexes(60)", {})


@pytest.mark.anyio
async def test_lifecycle_on_neo4j(harness: Harness) -> None:
    service = harness.service()
    scope = harness.scope()
    existing = (await service.create(_create(scope, valid_from="2026-01-01"))).record
    proposal = await service.create(
        _create(scope, value=14, status=RecordStatus.PROPOSED, valid_from="2026-11-01"),
    )
    [contradiction] = proposal.contradictions
    assert contradiction.existing_record_id == existing.record_id

    # Rows round-trip through the real driver.
    got = await service.get(RecordGetRequest(scope=scope, record_id=existing.record_id))
    assert got.record.value == RecordValue(value=30, unit="days")
    assert got.record.source == existing.source
    assert got.record.metadata == {"origin": "meeting"}
    assert got.record.open_contradictions == [contradiction.contradiction_id]
    assert [c.contradiction_id for c in got.contradictions] == [
        contradiction.contradiction_id,
    ]

    # close_existing writes a correction and the CORRECTS edge.
    resolved = await service.resolve_contradiction(
        contradiction.contradiction_id,
        ContradictionResolveRequest(
            scope=scope,
            outcome=ContradictionOutcome.CLOSE_EXISTING,
            reason="the policy changed in November",
            resolution_source=ResolutionSource.OWNER,
        ),
    )
    assert resolved.correction is not None
    assert resolved.correction.valid_to == "2026-11-01"
    assert resolved.existing_record.status is RecordStatus.CORRECTED
    edges = await harness.context.query.cypher(
        (
            "MATCH (c:Record {tenant_id: $t})-[:CORRECTS]->(o:Record {tenant_id: $t}) "
            "RETURN c.id AS correction, o.id AS original"
        ),
        {"t": harness.tenant_id},
    )
    assert edges == [
        {"correction": resolved.correction.record_id, "original": existing.record_id},
    ]
    contradicts = await harness.context.query.cypher(
        (
            "MATCH (:Record {tenant_id: $t})-[r:CONTRADICTS]->"
            "(:Record {tenant_id: $t}) "
            "RETURN r.contradiction_id AS id"
        ),
        {"t": harness.tenant_id},
    )
    assert contradicts == [{"id": contradiction.contradiction_id}]

    # The resolved contradiction released its pair key.
    rows = await harness.context.query.cypher(
        (
            "MATCH (c:RecordContradiction {tenant_id: $t}) "
            "RETURN c.state AS state, c.open_pair_key AS key"
        ),
        {"t": harness.tenant_id},
    )
    assert rows == [{"state": "resolved", "key": None}]

    # Status CAS: confirm once, a second confirm is refused by the rule.
    confirmed = await service.set_status(
        proposal.record.record_id,
        RecordStatusRequest(scope=scope, status=RecordStatus.CONFIRMED, reason="ok"),
    )
    assert confirmed.record.status is RecordStatus.CONFIRMED
    applied = await harness.store().update_status(
        harness.tenant_id,
        _SPACE,
        proposal.record.record_id,
        expected=RecordStatus.PROPOSED,
        status=RecordStatus.REJECTED,
        history=[],
    )
    assert applied is False

    # Corrections chain and CAS on Neo4j.
    corrected = await service.correct(
        proposal.record.record_id,
        RecordCorrectRequest(
            scope=scope,
            source=_source("15 days."),
            reason="typo",
            value=RecordValue(value=15, unit="days"),
        ),
    )
    chain = await service.get(
        RecordGetRequest(scope=scope, record_id=proposal.record.record_id),
    )
    assert [r.record_id for r in chain.chain] == [corrected.record.record_id]

    # Lists exclude history by default and filter by time.
    current = await service.list_records(RecordListRequest(scope=scope))
    assert {r.status for r in current.results} == {RecordStatus.CONFIRMED}
    history = await service.list_records(
        RecordListRequest(scope=scope, include_history=True),
    )
    assert history.total == 4
    in_march = await service.list_records(
        RecordListRequest(scope=scope, valid_at="2026-03-01"),
    )
    assert [r.record_id for r in in_march.results] == [resolved.correction.record_id]

    export = await service.export(
        RecordExportRequest(scope=scope, subject="example-co")
    )
    assert export.records == 2
    assert "15 days" in export.markdown


@pytest.mark.anyio
async def test_search_legs_on_neo4j(harness: Harness) -> None:
    service = harness.service()
    scope = harness.scope()
    refunds = (await service.create(_create(scope))).record
    shipping = (
        await service.create(
            _create(
                scope,
                attribute="shipping",
                statement="Shipping is free over 50 USD.",
                value=50,
            ),
        )
    ).record
    await _await_indexes(harness)

    # Dense: exact cosine within the space (vector.similarity.cosine).
    store = harness.store()
    dense = await store.dense_candidates(
        harness.tenant_id, _SPACE, [0.0, 1.0, 0.1], None, 5
    )
    assert next(s.record.record_id for s in dense) == shipping.record_id
    # Lexical: BM25 over record_text_fulltext.
    lexical = await store.lexical_candidates(
        harness.tenant_id, _SPACE, "refunds", [RecordStatus.CONFIRMED], 5
    )
    assert [s.record.record_id for s in lexical] == [refunds.record_id]

    found = await service.search(scope, "shipping cost", limit=5)
    assert found[0].record_id == shipping.record_id
    section = await service.context_section(scope, "refund window", limit=5)
    assert section is not None
    assert "[confirmed] policy | example-co | refund_window" in section.content


@pytest.mark.anyio
async def test_records_never_cross_tenants_on_neo4j(harness: Harness) -> None:
    service = harness.service()
    mine = (await service.create(_create(harness.scope()))).record
    await _await_indexes(harness)
    other_tenant = harness.scope(tenant_id=f"{harness.tenant_id}-other")
    other_space = harness.scope(space_id="elsewhere")
    for scope in (other_tenant, other_space):
        with pytest.raises(RecordNotFoundError):
            _ = await service.get(
                RecordGetRequest(scope=scope, record_id=mine.record_id)
            )
        assert (await service.list_records(RecordListRequest(scope=scope))).total == 0
        assert await service.search(scope, "refunds", limit=5) == []
        written = await service.create(_create(scope, value=7))
        assert written.contradictions == []
    assert (
        await service.list_contradictions(
            ContradictionListRequest(scope=harness.scope()),
        )
    ).total == 0


@pytest.mark.anyio
async def test_concurrent_conflicting_writes_open_one_contradiction(
    harness: Harness,
) -> None:
    service = harness.service()
    scope = harness.scope()
    # Warm the schema first, so the constraint exists before the race.
    _ = await service.list_records(RecordListRequest(scope=scope))
    for round_number in range(5):
        subject_scope = harness.scope(space_id=f"race-{round_number}")
        _ = await asyncio.gather(
            *[
                service.create(_create(subject_scope, value=days))
                for days in (30, 14, 30, 14)
            ],
        )
        listed = await service.list_contradictions(
            ContradictionListRequest(scope=subject_scope),
        )
        pairs = [
            frozenset((c.existing_record_id, c.new_record_id)) for c in listed.results
        ]
        # 30 vs 14 twice each: four disagreeing pairs, each opened once.
        assert len(pairs) == len(set(pairs)) == 4


@pytest.mark.anyio
async def test_rejecting_closes_contradictions_on_neo4j(harness: Harness) -> None:
    service = harness.service()
    scope = harness.scope()
    _ = await service.create(_create(scope))
    new = await service.create(_create(scope, value=14, status=RecordStatus.PROPOSED))
    _ = await service.set_status(
        new.record.record_id,
        RecordStatusRequest(scope=scope, status=RecordStatus.REJECTED, reason="draft"),
    )
    closed = await service.list_contradictions(
        ContradictionListRequest(scope=scope, state=[ContradictionState.RESOLVED]),
    )
    [item] = closed.results
    assert item.outcome is ContradictionOutcome.NO_LONGER_APPLIES
    assert item.resolution_source is ResolutionSource.RULE


@pytest.mark.anyio
async def test_scope_purge_deletes_records_on_neo4j(harness: Harness) -> None:
    service = harness.service()
    keep_scope = harness.scope(space_id="keep")
    gone_scope = harness.scope(space_id="gone")
    _ = await service.create(_create(gone_scope))
    _ = await service.create(
        _create(gone_scope, value=14, status=RecordStatus.PROPOSED)
    )
    kept = (await service.create(_create(keep_scope))).record
    selector = ScopeSelector(tenant_id=harness.tenant_id, space_id="gone", user_id=None)

    dry = await plan_scope_purge(harness.context.query, selector)
    assert dry.counts().records == 2
    assert dry.counts().record_contradictions == 1
    counts = await apply_plan(harness.context.graph, dry)
    assert counts.records == 2
    assert counts.record_contradictions == 1
    assert await harness.count("Record") == 1
    assert await harness.count("RecordContradiction") == 0
    still = await service.get(
        RecordGetRequest(scope=keep_scope, record_id=kept.record_id)
    )
    assert still.record.record_id == kept.record_id


@pytest.mark.anyio
async def test_user_purge_deletes_what_the_user_wrote_or_changed_on_neo4j(
    harness: Harness,
) -> None:
    service = harness.service()
    by_user = (await service.create(_create(harness.scope(user_id="contact-1")))).record
    by_lead = (
        await service.create(
            _create(
                harness.scope(user_id="lead"),
                attribute="shipping",
                status=RecordStatus.PROPOSED,
            ),
        )
    ).record
    untouched = (
        await service.create(
            _create(harness.scope(user_id="lead"), attribute="warranty"),
        )
    ).record
    _ = await service.set_status(
        by_lead.record_id,
        RecordStatusRequest(
            scope=harness.scope(user_id="contact-1"),
            status=RecordStatus.CONFIRMED,
            reason="confirmed by the contact",
        ),
    )
    plan = await plan_scope_purge(
        harness.context.query,
        ScopeSelector(tenant_id=harness.tenant_id, space_id=None, user_id="contact-1"),
    )
    assert set(plan.typed_records.values()) == {by_user.record_id, by_lead.record_id}
    _ = await apply_plan(harness.context.graph, plan)
    remaining = await harness.context.query.cypher(
        "MATCH (r:Record {tenant_id: $t}) RETURN r.id AS id",
        {"t": harness.tenant_id},
    )
    assert remaining == [{"id": untouched.record_id}]


@pytest.mark.anyio
async def test_erase_deletes_records_naming_a_person_on_neo4j(harness: Harness) -> None:
    service = harness.service()
    scope = harness.scope()
    named = (
        await service.create(
            RecordCreateRequest(
                scope=scope,
                kind=RecordKind.COMMITMENT,
                subject="beta launch",
                statement="Jane Doe owns the beta launch.",
                source=RecordSource(
                    uri="meeting://example-co/7", quote="Jane owns it."
                ),
                status=RecordStatus.CONFIRMED,
            ),
        )
    ).record
    other = (await service.create(_create(scope))).record
    plan = await plan_content_erase(
        harness.context.query,
        ContentSelector.build(
            tenant_id=harness.tenant_id, space_id=None, terms=["Jane Doe"]
        ),
    )
    assert set(plan.typed_records.values()) == {named.record_id}
    assert "company" in plan.space_ids
    _ = await apply_plan(harness.context.graph, plan)
    remaining = await harness.context.query.cypher(
        "MATCH (r:Record {tenant_id: $t}) RETURN r.id AS id",
        {"t": harness.tenant_id},
    )
    assert remaining == [{"id": other.record_id}]


@pytest.mark.anyio
async def test_every_store_read_passes_the_sdk_guard_on_neo4j(harness: Harness) -> None:
    # BoltCypherQuery raises on anything that looks like a write; reaching
    # here through every read above proves the guard passes. This test makes
    # the guard explicit for the contradiction list with a record filter.
    service = harness.service(embeddings=False)
    scope = harness.scope()
    record = (await service.create(_create(scope))).record
    rows: list[JsonObject] = await harness.context.query.cypher(
        "MATCH (r:Record {id: $id, tenant_id: $t}) RETURN r.embedding AS e",
        cast("dict[str, JsonValue]", {"id": record.record_id, "t": harness.tenant_id}),
    )
    assert rows == [{"e": None}]
    listed = await service.list_contradictions(
        ContradictionListRequest(scope=scope, record_id=record.record_id),
    )
    assert listed.total == 0
