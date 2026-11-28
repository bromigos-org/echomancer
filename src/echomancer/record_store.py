"""Record storage: an in-memory store and the Neo4j store.

The Neo4j store keeps ``(:Record)`` and ``(:RecordContradiction)`` nodes that
ECHOMANCER owns outright (the memory SDK never reads or writes them), with
gateway-owned, parameterized Cypher. Every statement pins ``tenant_id`` and
``space_id`` in its node pattern, so a record never crosses a tenant or a
space even on a Neo4j shared by several deployments. Structured fields
(value, source, status history, metadata) are JSON strings, the convention
the rest of the graph uses for metadata.

Edges: ``(correction)-[:CORRECTS]->(original)`` and
``(new)-[:CONTRADICTS {contradiction_id}]->(existing)``.

Reads go through the SDK client's read query surface and writes through its
graph write handle, like the other gateway-owned Cypher (memory edit, scope
purge). The search legs (exact cosine within the space, BM25 over a
gateway-owned full-text index) degrade to empty on any store error, so a read
never fails because of records.
"""

import json
import logging
import math
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Final

from neo4j.exceptions import Neo4jError
from pydantic import TypeAdapter, ValidationError

from echomancer.backend_protocols import BackendCapabilityUnavailable
from echomancer.memory_provider import sanitize_lucene_query
from echomancer.models import (
    ContradictionState,
    JsonObject,
    JsonValue,
    RecordContradiction,
    RecordKind,
    RecordSource,
    RecordStatus,
    RecordStatusChange,
    RecordValue,
    TypedRecord,
)
from echomancer.records import (
    RECORD_SCAN_LIMIT,
    ContradictionResolution,
    StoredContradiction,
    StoredRecord,
    value_key,
)
from echomancer.sdk_client import MemoryClientContext, graph_write_query

_LOGGER: Final[logging.Logger] = logging.getLogger(__name__)

RECORD_TEXT_FULLTEXT_INDEX: Final[str] = "record_text_fulltext"

# Idempotent schema, run once per store instance before its first statement.
RECORD_SCHEMA_CYPHER: Final[tuple[str, ...]] = (
    (
        "CREATE CONSTRAINT record_id_unique IF NOT EXISTS "
        "FOR (r:Record) REQUIRE r.id IS UNIQUE"
    ),
    (
        "CREATE CONSTRAINT record_contradiction_id_unique IF NOT EXISTS "
        "FOR (c:RecordContradiction) REQUIRE c.id IS UNIQUE"
    ),
    (
        "CREATE CONSTRAINT record_contradiction_open_pair IF NOT EXISTS "
        "FOR (c:RecordContradiction) REQUIRE c.open_pair_key IS UNIQUE"
    ),
    (
        "CREATE INDEX record_scope_subject IF NOT EXISTS "
        "FOR (r:Record) ON (r.tenant_id, r.space_id, r.subject_key)"
    ),
    (
        "CREATE INDEX record_contradiction_scope IF NOT EXISTS "
        "FOR (c:RecordContradiction) ON (c.tenant_id, c.space_id, c.state)"
    ),
    (
        f"CREATE FULLTEXT INDEX {RECORD_TEXT_FULLTEXT_INDEX} IF NOT EXISTS "
        "FOR (r:Record) ON EACH [r.statement, r.subject, r.attribute]"
    ),
)

# Every property but the embedding, which never leaves the store.
_RECORD_PROJECTION: Final[str] = """r {
    .id, .tenant_id, .space_id, .kind, .subject, .attribute, .statement,
    .value, .source, .valid_from, .valid_to, .status, .corrects,
    .corrected_by, .status_history, .created_at, .created_by, .agent_id,
    .metadata
}"""

CREATE_RECORD_CYPHER: Final[str] = """
CREATE (r:Record)
SET r = $props
"""

# One transaction: the original moves to corrected only if it still has the
# expected status, and the correction is written only if it did.
CREATE_CORRECTION_CYPHER: Final[str] = """
MATCH (old:Record {id: $original_id, tenant_id: $tenant_id, space_id: $space_id})
WHERE old.status = $expected_status
SET old.status = 'corrected',
    old.corrected_by = $record_id,
    old.status_history = $original_history
CREATE (r:Record)
SET r = $props
CREATE (r)-[:CORRECTS]->(old)
RETURN r.id AS id
"""

GET_RECORD_CYPHER: Final[str] = f"""
MATCH (r:Record {{id: $record_id, tenant_id: $tenant_id, space_id: $space_id}})
RETURN {_RECORD_PROJECTION} AS record
"""

LIST_RECORDS_CYPHER: Final[str] = f"""
MATCH (r:Record {{tenant_id: $tenant_id, space_id: $space_id}})
WHERE ($subject_key IS NULL OR r.subject_key = $subject_key)
  AND ($kind IS NULL OR r.kind = $kind)
  AND ($attribute_key IS NULL OR r.attribute_key = $attribute_key)
  AND ($record_ids IS NULL OR r.id IN $record_ids)
RETURN {_RECORD_PROJECTION} AS record
ORDER BY r.created_at DESC, r.id ASC
LIMIT $limit
"""

# Compare-and-set on the current status. A correction resolved through a
# contradiction (keep_new) also links the two records with CORRECTS.
UPDATE_RECORD_STATUS_CYPHER: Final[str] = """
MATCH (r:Record {id: $record_id, tenant_id: $tenant_id, space_id: $space_id})
WHERE r.status = $expected
SET r.status = $status,
    r.status_history = $history,
    r.corrected_by = coalesce($corrected_by, r.corrected_by)
WITH r
OPTIONAL MATCH (c:Record {id: $corrected_by, tenant_id: $tenant_id,
                          space_id: $space_id})
FOREACH (_ IN CASE WHEN c IS NULL THEN [] ELSE [1] END |
    MERGE (c)-[:CORRECTS]->(r))
RETURN r.id AS id
"""

# Exact cosine over the space's records: no global vector index top-k, so
# other tenants' or spaces' records can never crowd a space out.
DENSE_RECORDS_CYPHER: Final[str] = f"""
MATCH (r:Record {{tenant_id: $tenant_id, space_id: $space_id}})
WHERE r.embedding IS NOT NULL
  AND ($statuses IS NULL OR r.status IN $statuses)
WITH r, vector.similarity.cosine(r.embedding, $embedding) AS score
ORDER BY score DESC
LIMIT $limit
RETURN {_RECORD_PROJECTION} AS record, score
"""

LEXICAL_RECORDS_CYPHER: Final[str] = f"""
CALL db.index.fulltext.queryNodes('{RECORD_TEXT_FULLTEXT_INDEX}', $query)
YIELD node AS r, score
WHERE r.tenant_id = $tenant_id AND r.space_id = $space_id
  AND ($statuses IS NULL OR r.status IN $statuses)
RETURN {_RECORD_PROJECTION} AS record, score
ORDER BY score DESC
LIMIT $limit
"""

_CONTRADICTION_PROJECTION: Final[str] = """c {
    .id, .tenant_id, .space_id, .kind, .state, .subject, .record_kind,
    .attribute, .existing_record_id, .new_record_id, .detected_by, .reason,
    .created_at, .outcome, .resolution_source, .resolution_reason,
    .resolution_evidence, .resolved_by, .resolved_at, .correction_record_id
}"""

# At most one open contradiction per record pair: open_pair_key is unique
# (constraint record_contradiction_open_pair), set while the contradiction is
# open and removed when it is resolved, and MERGE on a uniquely constrained
# property takes a lock, so two writers that both see the pair get one node.
# The edge uses the stored roles, so a writer that found the pair the other
# way round adds nothing.
CREATE_CONTRADICTION_CYPHER: Final[str] = f"""
MERGE (c:RecordContradiction {{open_pair_key: $open_pair_key}})
ON CREATE SET c += $props
WITH c
OPTIONAL MATCH (existing:Record {{id: c.existing_record_id, tenant_id: $tenant_id,
                                 space_id: $space_id}})
OPTIONAL MATCH (new:Record {{id: c.new_record_id, tenant_id: $tenant_id,
                            space_id: $space_id}})
FOREACH (_ IN CASE WHEN existing IS NULL OR new IS NULL THEN [] ELSE [1] END |
    MERGE (new)-[:CONTRADICTS {{contradiction_id: c.id}}]->(existing))
RETURN {_CONTRADICTION_PROJECTION} AS contradiction
"""

GET_CONTRADICTION_CYPHER: Final[str] = f"""
MATCH (c:RecordContradiction {{id: $contradiction_id, tenant_id: $tenant_id,
                               space_id: $space_id}})
RETURN {_CONTRADICTION_PROJECTION} AS contradiction
"""

LIST_CONTRADICTIONS_CYPHER: Final[str] = f"""
MATCH (c:RecordContradiction {{tenant_id: $tenant_id, space_id: $space_id}})
WHERE ($states IS NULL OR c.state IN $states)
  AND ($subject_key IS NULL OR c.subject_key = $subject_key)
  AND ($record_ids IS NULL OR c.existing_record_id IN $record_ids
       OR c.new_record_id IN $record_ids)
RETURN {_CONTRADICTION_PROJECTION} AS contradiction
ORDER BY c.created_at DESC, c.id ASC
LIMIT $limit
"""

RESOLVE_CONTRADICTION_CYPHER: Final[str] = """
MATCH (c:RecordContradiction {id: $contradiction_id, tenant_id: $tenant_id,
                              space_id: $space_id})
WHERE c.state = 'open'
SET c += $resolution
RETURN c.id AS id
"""

_HISTORY_ADAPTER: Final[TypeAdapter[list[RecordStatusChange]]] = TypeAdapter(
    list[RecordStatusChange],
)
_JSON_OBJECT_ADAPTER: Final[TypeAdapter[JsonObject]] = TypeAdapter(JsonObject)
_TOKEN_PATTERN: Final[re.Pattern[str]] = re.compile(r"\w+")
# Row members copied onto the contradiction model as they are; the id and
# the evidence are mapped explicitly, and storage-only keys are ignored.
_CONTRADICTION_FIELDS: Final[frozenset[str]] = frozenset(
    RecordContradiction.model_fields,
) - {"contradiction_id", "resolution_evidence"}


def record_properties(stored: StoredRecord) -> dict[str, JsonValue]:
    """The node properties of a record (structured fields as JSON strings)."""
    record = stored.record
    embedding: list[JsonValue] | None = (
        None if stored.embedding is None else list(stored.embedding)
    )
    return {
        "id": record.record_id,
        "tenant_id": stored.tenant_id,
        "space_id": record.space_id,
        "kind": record.kind.value,
        "subject": record.subject,
        "subject_key": stored.subject_key,
        "attribute": record.attribute,
        "attribute_key": stored.attribute_key,
        "statement": record.statement,
        "value": None if record.value is None else record.value.model_dump_json(),
        "value_key": value_key(record.value),
        "source": record.source.model_dump_json(exclude_none=True),
        "source_uri": record.source.uri,
        "valid_from": record.valid_from,
        "valid_to": record.valid_to,
        "status": record.status.value,
        "corrects": record.corrects,
        "corrected_by": record.corrected_by,
        "status_history": _history_json(record.status_history),
        "created_at": record.created_at,
        "created_by": record.created_by,
        "agent_id": record.agent_id,
        "metadata": json.dumps(record.metadata),
        "embedding": embedding,
    }


def contradiction_properties(stored: StoredContradiction) -> dict[str, JsonValue]:
    item = stored.contradiction
    return {
        "id": item.contradiction_id,
        "tenant_id": stored.tenant_id,
        "space_id": item.space_id,
        "kind": item.kind.value,
        "state": item.state.value,
        "subject": item.subject,
        "subject_key": stored.subject_key,
        "record_kind": item.record_kind.value,
        "attribute": item.attribute,
        "existing_record_id": item.existing_record_id,
        "new_record_id": item.new_record_id,
        "detected_by": item.detected_by.value,
        "reason": item.reason,
        "created_at": item.created_at,
        "open_pair_key": stored.open_pair_key,
    }


def resolution_properties(resolution: ContradictionResolution) -> dict[str, JsonValue]:
    evidence = resolution.resolution_evidence
    return {
        "state": ContradictionState.RESOLVED.value,
        # Frees the pair: a later disagreement may open a new contradiction.
        "open_pair_key": None,
        "outcome": resolution.outcome.value,
        "resolution_source": resolution.resolution_source.value,
        "resolution_reason": resolution.resolution_reason,
        "resolution_evidence": (
            None if evidence is None else evidence.model_dump_json(exclude_none=True)
        ),
        "resolved_by": resolution.resolved_by,
        "resolved_at": resolution.resolved_at,
        "correction_record_id": resolution.correction_record_id,
    }


def stored_record_from_row(row: JsonObject) -> StoredRecord | None:
    """Parse a projected ``record`` row; ``None`` (and a warning) when malformed."""
    payload = row.get("record")
    if not isinstance(payload, dict):
        return None
    tenant_id = payload.get("tenant_id")
    if not isinstance(tenant_id, str):
        return None
    try:
        record = TypedRecord(
            record_id=_text(payload, "id"),
            space_id=_text(payload, "space_id"),
            kind=RecordKind(_text(payload, "kind")),
            subject=_text(payload, "subject"),
            attribute=_optional_text(payload, "attribute"),
            statement=_text(payload, "statement"),
            value=_optional_json_model(payload, "value", RecordValue),
            source=RecordSource.model_validate_json(_text(payload, "source")),
            valid_from=_optional_text(payload, "valid_from"),
            valid_to=_optional_text(payload, "valid_to"),
            status=RecordStatus(_text(payload, "status")),
            corrects=_optional_text(payload, "corrects"),
            corrected_by=_optional_text(payload, "corrected_by"),
            status_history=_HISTORY_ADAPTER.validate_json(
                _text(payload, "status_history"),
            ),
            created_at=_text(payload, "created_at"),
            created_by=_text(payload, "created_by"),
            agent_id=_text(payload, "agent_id"),
            metadata=_JSON_OBJECT_ADAPTER.validate_json(
                _optional_text(payload, "metadata") or "{}",
            ),
        )
    except (TypeError, ValueError, ValidationError) as error:
        _LOGGER.warning(
            "malformed record row skipped",
            extra={"error_type": type(error).__name__},
        )
        return None
    return StoredRecord(tenant_id=tenant_id, record=record)


def stored_contradiction_from_row(row: JsonObject) -> StoredContradiction | None:
    payload = row.get("contradiction")
    if not isinstance(payload, dict):
        return None
    tenant_id = payload.get("tenant_id")
    if not isinstance(tenant_id, str):
        return None
    try:
        values: dict[str, JsonValue] = {
            key: value
            for key, value in payload.items()
            if key in _CONTRADICTION_FIELDS and value is not None
        }
        item = RecordContradiction.model_validate(
            {
                **values,
                "contradiction_id": _text(payload, "id"),
                "resolution_evidence": (
                    None
                    if (evidence := _optional_text(payload, "resolution_evidence"))
                    is None
                    else RecordSource.model_validate_json(evidence)
                ),
            },
        )
    except (TypeError, ValueError, ValidationError) as error:
        _LOGGER.warning(
            "malformed record contradiction row skipped",
            extra={"error_type": type(error).__name__},
        )
        return None
    return StoredContradiction(tenant_id=tenant_id, contradiction=item)


def _history_json(history: Sequence[RecordStatusChange]) -> str:
    return _HISTORY_ADAPTER.dump_json(list(history), exclude_none=True).decode()


def _text(payload: dict[str, JsonValue], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str):
        detail = f"record row field {key} is not a string"
        raise TypeError(detail)
    return value


def _optional_text(payload: dict[str, JsonValue], key: str) -> str | None:
    value = payload.get(key)
    return value if isinstance(value, str) else None


def _optional_json_model(
    payload: dict[str, JsonValue],
    key: str,
    model: type[RecordValue],
) -> RecordValue | None:
    text = _optional_text(payload, key)
    return None if text is None else model.model_validate_json(text)


@dataclass(slots=True)
class Neo4jRecordStore:
    """Records in the memory graph, through the SDK client's query surfaces."""

    client: Callable[[], MemoryClientContext]
    _schema_ready: bool = field(default=False, init=False)

    async def create_record(self, record: StoredRecord) -> None:
        _ = await self._write(
            CREATE_RECORD_CYPHER, {"props": record_properties(record)}
        )

    async def create_correction(
        self,
        record: StoredRecord,
        *,
        original_id: str,
        expected_status: RecordStatus,
        original_history: Sequence[RecordStatusChange],
    ) -> bool:
        rows = await self._write(
            CREATE_CORRECTION_CYPHER,
            {
                "props": record_properties(record),
                "record_id": record.record.record_id,
                "original_id": original_id,
                "tenant_id": record.tenant_id,
                "space_id": record.record.space_id,
                "expected_status": expected_status.value,
                "original_history": _history_json(original_history),
            },
        )
        return bool(rows)

    async def get_record(
        self,
        tenant_id: str,
        space_id: str,
        record_id: str,
    ) -> StoredRecord | None:
        rows = await self._read(
            GET_RECORD_CYPHER,
            {"record_id": record_id, "tenant_id": tenant_id, "space_id": space_id},
        )
        return next(
            (
                stored
                for row in rows
                if (stored := stored_record_from_row(row)) is not None
                and _in_scope(stored, tenant_id, space_id)
            ),
            None,
        )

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
    ) -> list[StoredRecord]:
        rows = await self._read(
            LIST_RECORDS_CYPHER,
            {
                "tenant_id": tenant_id,
                "space_id": space_id,
                "subject_key": subject_key,
                "kind": None if kind is None else kind.value,
                "attribute_key": attribute_key,
                "record_ids": None if record_ids is None else list(record_ids),
                "limit": limit,
            },
        )
        return _scoped_records(rows, tenant_id, space_id)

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
    ) -> bool:
        rows = await self._write(
            UPDATE_RECORD_STATUS_CYPHER,
            {
                "record_id": record_id,
                "tenant_id": tenant_id,
                "space_id": space_id,
                "expected": expected.value,
                "status": status.value,
                "history": _history_json(history),
                "corrected_by": corrected_by,
            },
        )
        return bool(rows)

    async def dense_candidates(
        self,
        tenant_id: str,
        space_id: str,
        embedding: Sequence[float],
        statuses: Sequence[RecordStatus] | None,
        limit: int,
    ) -> list[StoredRecord]:
        parameters: dict[str, JsonValue] = {
            "tenant_id": tenant_id,
            "space_id": space_id,
            "embedding": list(embedding),
            "statuses": _status_values(statuses),
            "limit": limit,
        }
        try:
            rows = await self._read(DENSE_RECORDS_CYPHER, parameters)
        except (
            Neo4jError,
            OSError,
            RuntimeError,
            BackendCapabilityUnavailable,
        ) as error:
            _LOGGER.warning(
                "record dense search failed; continuing without it",
                extra={"error_type": type(error).__name__},
            )
            return []
        return _scoped_records(rows, tenant_id, space_id)

    async def lexical_candidates(
        self,
        tenant_id: str,
        space_id: str,
        text: str,
        statuses: Sequence[RecordStatus] | None,
        limit: int,
    ) -> list[StoredRecord]:
        query = sanitize_lucene_query(text)
        if not query:
            return []
        parameters: dict[str, JsonValue] = {
            "query": query,
            "tenant_id": tenant_id,
            "space_id": space_id,
            "statuses": _status_values(statuses),
            "limit": limit,
        }
        try:
            rows = await self._read(LEXICAL_RECORDS_CYPHER, parameters)
        except (
            Neo4jError,
            OSError,
            RuntimeError,
            BackendCapabilityUnavailable,
        ) as error:
            _LOGGER.warning(
                "record lexical search failed; continuing without it",
                extra={"error_type": type(error).__name__},
            )
            return []
        return _scoped_records(rows, tenant_id, space_id)

    async def create_contradiction(
        self, contradiction: StoredContradiction
    ) -> RecordContradiction:
        item = contradiction.contradiction
        rows = await self._write(
            CREATE_CONTRADICTION_CYPHER,
            {
                "open_pair_key": contradiction.open_pair_key,
                "props": contradiction_properties(contradiction),
                "tenant_id": contradiction.tenant_id,
                "space_id": item.space_id,
            },
        )
        for row in rows:
            stored = stored_contradiction_from_row(row)
            if stored is not None and stored.tenant_id == contradiction.tenant_id:
                return stored.contradiction
        detail = "record contradiction write returned no row"
        raise RuntimeError(detail)

    async def get_contradiction(
        self,
        tenant_id: str,
        space_id: str,
        contradiction_id: str,
    ) -> StoredContradiction | None:
        rows = await self._read(
            GET_CONTRADICTION_CYPHER,
            {
                "contradiction_id": contradiction_id,
                "tenant_id": tenant_id,
                "space_id": space_id,
            },
        )
        return next(
            (
                stored
                for row in rows
                if (stored := stored_contradiction_from_row(row)) is not None
                and stored.tenant_id == tenant_id
                and stored.contradiction.space_id == space_id
            ),
            None,
        )

    async def list_contradictions(  # noqa: PLR0913 - one argument per filter.
        self,
        tenant_id: str,
        space_id: str,
        *,
        states: Sequence[ContradictionState] | None = None,
        subject_key: str | None = None,
        record_ids: Sequence[str] | None = None,
        limit: int = RECORD_SCAN_LIMIT,
    ) -> list[StoredContradiction]:
        rows = await self._read(
            LIST_CONTRADICTIONS_CYPHER,
            {
                "tenant_id": tenant_id,
                "space_id": space_id,
                "states": None if states is None else [state.value for state in states],
                "subject_key": subject_key,
                "record_ids": None if record_ids is None else list(record_ids),
                "limit": limit,
            },
        )
        return [
            stored
            for row in rows
            if (stored := stored_contradiction_from_row(row)) is not None
            and stored.tenant_id == tenant_id
            and stored.contradiction.space_id == space_id
        ]

    async def resolve_contradiction(
        self,
        tenant_id: str,
        space_id: str,
        contradiction_id: str,
        resolution: ContradictionResolution,
    ) -> bool:
        rows = await self._write(
            RESOLVE_CONTRADICTION_CYPHER,
            {
                "contradiction_id": contradiction_id,
                "tenant_id": tenant_id,
                "space_id": space_id,
                "resolution": resolution_properties(resolution),
            },
        )
        return bool(rows)

    async def _read(
        self,
        statement: str,
        parameters: dict[str, JsonValue],
    ) -> list[JsonObject]:
        async with self.client() as client:
            await self._ensure_schema(client)
            return await client.query.cypher(statement, parameters)

    async def _write(
        self,
        statement: str,
        parameters: dict[str, JsonValue],
    ) -> list[JsonObject]:
        async with self.client() as client:
            await self._ensure_schema(client)
            return await graph_write_query(client).execute_write(statement, parameters)

    async def _ensure_schema(self, client: MemoryClientContext) -> None:
        """Create the record constraints and indexes once per store instance.

        A failed attempt is retried on the next statement.
        """
        if self._schema_ready:
            return
        writer = graph_write_query(client)
        for statement in RECORD_SCHEMA_CYPHER:
            _ = await writer.execute_write(statement, {})
        self._schema_ready = True


def _status_values(statuses: Sequence[RecordStatus] | None) -> list[JsonValue] | None:
    return None if statuses is None else [status.value for status in statuses]


def _in_scope(stored: StoredRecord, tenant_id: str, space_id: str) -> bool:
    return stored.tenant_id == tenant_id and stored.record.space_id == space_id


def _scoped_records(
    rows: Sequence[JsonObject],
    tenant_id: str,
    space_id: str,
) -> list[StoredRecord]:
    """Parse rows and re-check the scope in the gateway (defence in depth)."""
    return [
        stored
        for row in rows
        if (stored := stored_record_from_row(row)) is not None
        and _in_scope(stored, tenant_id, space_id)
    ]


@dataclass(slots=True)
class InMemoryRecordStore:
    """A process-local store with the Neo4j store's semantics.

    For tests and for trying the API without a graph. Ranking stands in for
    Neo4j's: cosine over stored embeddings, and token overlap for BM25.
    """

    records: dict[str, StoredRecord] = field(default_factory=dict)
    contradictions: dict[str, StoredContradiction] = field(default_factory=dict)

    async def create_record(self, record: StoredRecord) -> None:
        self.records[record.record.record_id] = record

    async def create_correction(
        self,
        record: StoredRecord,
        *,
        original_id: str,
        expected_status: RecordStatus,
        original_history: Sequence[RecordStatusChange],
    ) -> bool:
        original = self._scoped(record.tenant_id, record.record.space_id, original_id)
        if original is None or original.record.status is not expected_status:
            return False
        self.records[original_id] = StoredRecord(
            tenant_id=original.tenant_id,
            record=original.record.model_copy(
                update={
                    "status": RecordStatus.CORRECTED,
                    "corrected_by": record.record.record_id,
                    "status_history": list(original_history),
                },
            ),
            embedding=original.embedding,
        )
        self.records[record.record.record_id] = record
        return True

    async def get_record(
        self,
        tenant_id: str,
        space_id: str,
        record_id: str,
    ) -> StoredRecord | None:
        return self._scoped(tenant_id, space_id, record_id)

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
    ) -> list[StoredRecord]:
        rows = [
            stored
            for stored in self.records.values()
            if _in_scope(stored, tenant_id, space_id)
            and (subject_key is None or stored.subject_key == subject_key)
            and (kind is None or stored.record.kind is kind)
            and (attribute_key is None or stored.attribute_key == attribute_key)
            and (record_ids is None or stored.record.record_id in record_ids)
        ]
        rows.sort(key=lambda stored: stored.record.record_id)
        rows.sort(key=lambda stored: stored.record.created_at, reverse=True)
        return rows[:limit]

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
    ) -> bool:
        stored = self._scoped(tenant_id, space_id, record_id)
        if stored is None or stored.record.status is not expected:
            return False
        update: dict[str, object] = {"status": status, "status_history": list(history)}
        if corrected_by is not None:
            update["corrected_by"] = corrected_by
        self.records[record_id] = StoredRecord(
            tenant_id=stored.tenant_id,
            record=stored.record.model_copy(update=update),
            embedding=stored.embedding,
        )
        return True

    async def dense_candidates(
        self,
        tenant_id: str,
        space_id: str,
        embedding: Sequence[float],
        statuses: Sequence[RecordStatus] | None,
        limit: int,
    ) -> list[StoredRecord]:
        scored = [
            (_cosine(embedding, stored.embedding), stored)
            for stored in self._candidates(tenant_id, space_id, statuses)
            if stored.embedding is not None
        ]
        scored.sort(key=lambda item: item[0], reverse=True)
        return [stored for _score, stored in scored[:limit]]

    async def lexical_candidates(
        self,
        tenant_id: str,
        space_id: str,
        text: str,
        statuses: Sequence[RecordStatus] | None,
        limit: int,
    ) -> list[StoredRecord]:
        terms = set(_TOKEN_PATTERN.findall(text.casefold()))
        if not terms:
            return []
        scored: list[tuple[int, StoredRecord]] = []
        for stored in self._candidates(tenant_id, space_id, statuses):
            record = stored.record
            words = set(
                _TOKEN_PATTERN.findall(
                    " ".join(
                        [record.statement, record.subject, record.attribute or ""],
                    ).casefold(),
                ),
            )
            overlap = len(terms & words)
            if overlap:
                scored.append((overlap, stored))
        scored.sort(key=lambda item: item[0], reverse=True)
        return [stored for _score, stored in scored[:limit]]

    async def create_contradiction(
        self, contradiction: StoredContradiction
    ) -> RecordContradiction:
        key = contradiction.open_pair_key
        for stored in self.contradictions.values():
            if (
                stored.contradiction.state is ContradictionState.OPEN
                and stored.open_pair_key == key
            ):
                return stored.contradiction
        self.contradictions[contradiction.contradiction.contradiction_id] = (
            contradiction
        )
        return contradiction.contradiction

    async def get_contradiction(
        self,
        tenant_id: str,
        space_id: str,
        contradiction_id: str,
    ) -> StoredContradiction | None:
        stored = self.contradictions.get(contradiction_id)
        if (
            stored is None
            or stored.tenant_id != tenant_id
            or stored.contradiction.space_id != space_id
        ):
            return None
        return stored

    async def list_contradictions(  # noqa: PLR0913 - one argument per filter.
        self,
        tenant_id: str,
        space_id: str,
        *,
        states: Sequence[ContradictionState] | None = None,
        subject_key: str | None = None,
        record_ids: Sequence[str] | None = None,
        limit: int = RECORD_SCAN_LIMIT,
    ) -> list[StoredContradiction]:
        rows = [
            stored
            for stored in self.contradictions.values()
            if stored.tenant_id == tenant_id
            and stored.contradiction.space_id == space_id
            and (states is None or stored.contradiction.state in states)
            and (subject_key is None or stored.subject_key == subject_key)
            and (
                record_ids is None
                or stored.contradiction.existing_record_id in record_ids
                or stored.contradiction.new_record_id in record_ids
            )
        ]
        rows.sort(key=lambda stored: stored.contradiction.contradiction_id)
        rows.sort(key=lambda stored: stored.contradiction.created_at, reverse=True)
        return rows[:limit]

    async def resolve_contradiction(
        self,
        tenant_id: str,
        space_id: str,
        contradiction_id: str,
        resolution: ContradictionResolution,
    ) -> bool:
        stored = await self.get_contradiction(tenant_id, space_id, contradiction_id)
        if stored is None or stored.contradiction.state is not ContradictionState.OPEN:
            return False
        self.contradictions[contradiction_id] = StoredContradiction(
            tenant_id=stored.tenant_id,
            contradiction=stored.contradiction.model_copy(
                update={
                    "state": ContradictionState.RESOLVED,
                    "outcome": resolution.outcome,
                    "resolution_source": resolution.resolution_source,
                    "resolution_reason": resolution.resolution_reason,
                    "resolution_evidence": resolution.resolution_evidence,
                    "resolved_by": resolution.resolved_by,
                    "resolved_at": resolution.resolved_at,
                    "correction_record_id": resolution.correction_record_id,
                },
            ),
        )
        return True

    def _scoped(
        self,
        tenant_id: str,
        space_id: str,
        record_id: str,
    ) -> StoredRecord | None:
        stored = self.records.get(record_id)
        if stored is None or not _in_scope(stored, tenant_id, space_id):
            return None
        return stored

    def _candidates(
        self,
        tenant_id: str,
        space_id: str,
        statuses: Sequence[RecordStatus] | None,
    ) -> list[StoredRecord]:
        return [
            stored
            for stored in self.records.values()
            if _in_scope(stored, tenant_id, space_id)
            and (statuses is None or stored.record.status in statuses)
        ]


def _cosine(first: Sequence[float], second: Sequence[float] | None) -> float:
    if second is None or len(first) != len(second):
        return 0.0
    dot = sum(a * b for a, b in zip(first, second, strict=True))
    norm = math.sqrt(sum(a * a for a in first)) * math.sqrt(sum(b * b for b in second))
    return dot / norm if norm else 0.0
