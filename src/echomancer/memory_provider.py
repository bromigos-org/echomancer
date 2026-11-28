"""Record mapping and Cypher for the /v1/memories provider surface.

Provider memories are stored as SDK long-term ``Fact`` nodes. Scope fields are
write-side tags inside the fact metadata JSON, so reads narrow with
parameterized metadata fragments and the gateway re-checks scope and filter
semantics on the deserialized records before anything leaves the service.
"""

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Final

from pydantic import BaseModel, TypeAdapter, ValidationError

from echomancer.memory_filters import MemoryFilterFields
from echomancer.models import (
    JsonObject,
    JsonValue,
    MemoryAddEvent,
    MemoryRecord,
    MemoryScope,
)
from echomancer.redaction import redact_secrets

_JSON_OBJECT_ADAPTER: Final[TypeAdapter[JsonObject]] = TypeAdapter(JsonObject)
_SCOPE_METADATA_KEYS: Final[frozenset[str]] = frozenset(
    {
        "tenant_id",
        "space_id",
        "agent_id",
        "session_id",
        "user_id",
        "visibility",
        "guild_id",
        "channel_id",
    },
)
_PRIVATE_METADATA_KEYS: Final[frozenset[str]] = _SCOPE_METADATA_KEYS | {
    "similarity",
    "deduplicated",
}

VERBATIM_MEMORY_PREDICATE: Final[str] = "memory"
TURN_MEMORY_PREDICATE_PREFIX: Final[str] = "said_"
EXTRACTED_FACT_PREDICATE: Final[str] = "fact"

# Standard Reciprocal Rank Fusion constant.
RRF_K: Final[int] = 60

# Lucene query syntax that user input must never inject: every special
# character (https://lucene.apache.org/ escaping rules) plus the bare boolean
# operator words, which are only operators when uppercase.
_LUCENE_SPECIAL_CHARS: Final[frozenset[str]] = frozenset('+-&|!(){}[]^"~*?:\\/')
_LUCENE_OPERATOR_PATTERN: Final[re.Pattern[str]] = re.compile(r"\b(?:AND|OR|NOT)\b")

FACT_OBJECT_FULLTEXT_INDEX: Final[str] = "fact_object_fulltext"

# Neo4j 5.x full-text (Lucene/BM25) index over stored fact content. The SDK
# owns the rest of the Fact schema, so this one gateway-owned index is created
# idempotently through the same graph write handle the direct Fact writes use.
CREATE_FACT_OBJECT_FULLTEXT_INDEX_CYPHER: Final[str] = f"""
CREATE FULLTEXT INDEX {FACT_OBJECT_FULLTEXT_INDEX} IF NOT EXISTS
FOR (f:Fact) ON EACH [f.object]
"""

MEMORY_RETURN_CYPHER: Final[str] = """
RETURN f.id AS id,
       f.subject AS subject,
       f.predicate AS predicate,
       f.object AS object,
       f.metadata AS metadata,
       toString(f.created_at) AS created_at,
       toString(f.updated_at) AS updated_at
"""

LOOKUP_MEMORY_CYPHER: Final[str] = f"""
MATCH (f:Fact {{id: $memory_id}})
{MEMORY_RETURN_CYPHER}
LIMIT 1
"""

# Batched scope-narrowed lookup for facts-to-verbatim expansion: fetch the
# source verbatim turns of ranked extracted facts by id in one round trip.
# The scope fragments narrow in-query and the gateway re-checks scope on the
# deserialized rows, so a source id can never surface a cross-scope turn.
LOOKUP_MEMORIES_BY_IDS_CYPHER: Final[str] = f"""
MATCH (f:Fact)
WHERE f.id IN $memory_ids
  AND f.metadata IS NOT NULL
  AND all(fragment IN $scope_fragments WHERE f.metadata CONTAINS fragment)
{MEMORY_RETURN_CYPHER}
"""

LOOKUP_LATEST_MEMORY_CYPHER: Final[str] = f"""
MATCH (f:Fact)
WHERE f.subject = $subject
  AND f.predicate = $predicate
  AND f.object = $object
  AND f.metadata IS NOT NULL
  AND all(fragment IN $scope_fragments WHERE f.metadata CONTAINS fragment)
{MEMORY_RETURN_CYPHER}
ORDER BY f.created_at DESC
LIMIT 1
"""

# Recent verbatim turn facts for one session, newest first. The extraction
# context window reads these because they are exactly the turns the add path
# writes, with the speaker role recoverable from the ``said_*`` predicate.
RECENT_TURN_MEMORIES_CYPHER: Final[str] = f"""
MATCH (f:Fact)
WHERE f.subject = $subject
  AND f.predicate STARTS WITH $predicate_prefix
  AND f.metadata IS NOT NULL
  AND all(fragment IN $scope_fragments WHERE f.metadata CONTAINS fragment)
{MEMORY_RETURN_CYPHER}
ORDER BY f.created_at DESC, f.id DESC
LIMIT $limit
"""

# Extracted-fact writes create the node directly instead of going through the
# SDK's add_fact, because add_fact's write-time dedup can silently swallow a
# near-duplicate into an existing fact - for extracted units two same-day
# duplicates are harmless, but a swallowed distinct dated event is a lost
# answer. The property shape mirrors the SDK's CREATE_FACT query, plus
# top-level tenant_id/user_id so the entity-graph traversal (graph QA) can
# scope Fact nodes by parameter the same way it scopes Entity nodes; the SDK
# ignores the extra properties and all fact reads still narrow by metadata.
CREATE_MEMORY_CYPHER: Final[str] = """
CREATE (f:Fact {
    id: $memory_id,
    subject: $subject,
    predicate: $predicate,
    object: $object,
    confidence: 1.0,
    embedding: $embedding,
    created_at: datetime(),
    tenant_id: $tenant_id,
    user_id: $user_id,
    metadata: $metadata
})
"""

UPDATE_MEMORY_CYPHER: Final[str] = """
MATCH (f:Fact {id: $memory_id})
SET f.object = coalesce($content, f.object),
    f.metadata = coalesce($metadata, f.metadata),
    f.embedding = CASE
        WHEN $embedding IS NULL THEN f.embedding ELSE $embedding END,
    f.updated_at = datetime()
RETURN f.object AS object
"""

DELETE_MEMORY_CYPHER: Final[str] = """
MATCH (f:Fact {id: $memory_id})
DETACH DELETE f
"""

SPACE_ID_KEY: Final[str] = "space_id"

# Matches records in the writer's space and records with no space_id (see
# space_matches). The key probe is the serialized key, as metadata is stored
# as a JSON string.
_SPACE_SCOPE_CONDITION: Final[str] = (
    "(NOT old_fact.metadata CONTAINS '\"space_id\": '"
    " OR old_fact.metadata CONTAINS $space_fragment)"
)

# Write-time SUPERSEDES: when a new fact occupies the same relation slot as an
# existing fact in the same scope (tenant, user and space; e.g.
# "alice:works_at"), mark the older fact
# with valid_to = now and link new→old with a SUPERSEDES edge. The slot match
# uses JSON fragment containment on metadata (same pattern as scope fragment
# reads). Only facts where valid_to IS NULL (not already superseded) are
# targeted, keeping the write idempotent. The new fact's valid_to is never
# touched here — it stays NULL until a future update supersedes it.
WRITE_TIME_SUPERSEDE_CYPHER: Final[str] = f"""
MATCH (new_fact:Fact {{id: $new_fact_id}})
MATCH (old_fact:Fact)
WHERE old_fact.metadata IS NOT NULL
  AND old_fact.id <> $new_fact_id
  AND old_fact.valid_to IS NULL
  AND all(fragment IN $scope_fragments WHERE old_fact.metadata CONTAINS fragment)
  AND {_SPACE_SCOPE_CONDITION}
  AND any(slot_frag IN $slot_fragments WHERE old_fact.metadata CONTAINS slot_frag)
MERGE (new_fact)-[:SUPERSEDES]->(old_fact)
SET old_fact.valid_to = datetime()
"""

# Lexical (BM25) candidates for hybrid retrieval. Scoped exactly like the
# other provider reads: parameterized metadata fragments narrow in-query and
# the gateway re-checks scope on the deserialized records afterwards. The
# query string must already be Lucene-sanitized (``sanitize_lucene_query``).
# When $filter_superseded is true (knowledge_update route), facts with
# valid_to set (structurally superseded at ingest) are excluded so the vector
# search returns the most-relevant VALID facts instead of stale ones.
LEXICAL_MEMORY_SEARCH_CYPHER: Final[str] = f"""
CALL db.index.fulltext.queryNodes('{FACT_OBJECT_FULLTEXT_INDEX}', $query)
YIELD node AS f, score
WHERE f.metadata IS NOT NULL
  AND all(fragment IN $scope_fragments WHERE f.metadata CONTAINS fragment)
  AND (NOT $filter_superseded OR f.valid_to IS NULL)
{MEMORY_RETURN_CYPHER}
ORDER BY score DESC
LIMIT $candidate_limit
"""

# The SDK's fact vector index (neo4j-agent-memory owns its creation).
FACT_EMBEDDING_VECTOR_INDEX: Final[str] = "fact_embedding_idx"

# Scope-narrowed dense candidates, behind ECHOMANCER_SCOPED_DENSE_RETRIEVAL_ENABLED.
# The SDK's search_facts ranks the vector index globally, so in a store with
# many users the requesting user's facts get crowded out of the global top-k
# by other users' near-identical facts. Over-fetch the index ($vector_pool
# nearest neighbours), narrow to scope in-query, keep the best
# $candidate_limit. The gateway still re-checks scope on the deserialized
# records afterwards, like every other provider read.
# When $filter_superseded is true (knowledge_update route), facts with
# valid_to set are excluded so only current (non-superseded) facts rank.
SCOPED_DENSE_MEMORY_SEARCH_CYPHER: Final[str] = f"""
CALL db.index.vector.queryNodes(
  '{FACT_EMBEDDING_VECTOR_INDEX}', $vector_pool, $embedding)
YIELD node AS f, score
WHERE f.metadata IS NOT NULL
  AND all(fragment IN $scope_fragments WHERE f.metadata CONTAINS fragment)
  AND (NOT $filter_superseded OR f.valid_to IS NULL)
WITH f, score
ORDER BY score DESC
LIMIT $candidate_limit
{MEMORY_RETURN_CYPHER},
       score AS score
"""


# Point-in-time variants (echomancer/point_in_time.py): the same candidate reads,
# narrowed in-query to records observed at or before $as_of_epoch - the
# top-level observed_at_epoch an append-only add stamps, else the write time.
# The clause only fills the pool for old moments; the gateway's visibility
# predicate on the deserialized record is the authority. Used only when a
# request sets as_of, so reads without it run the unchanged queries above.
_AS_OF_CLAUSE: Final[str] = (
    "  AND coalesce(f.observed_at_epoch, "
    "datetime(f.created_at).epochMillis / 1000.0) <= $as_of_epoch"
)

SCOPED_DENSE_MEMORY_SEARCH_AS_OF_CYPHER: Final[str] = f"""
CALL db.index.vector.queryNodes(
  '{FACT_EMBEDDING_VECTOR_INDEX}', $vector_pool, $embedding)
YIELD node AS f, score
WHERE f.metadata IS NOT NULL
  AND all(fragment IN $scope_fragments WHERE f.metadata CONTAINS fragment)
{_AS_OF_CLAUSE}
WITH f, score
ORDER BY score DESC
LIMIT $candidate_limit
{MEMORY_RETURN_CYPHER},
       score AS score
"""

LEXICAL_MEMORY_SEARCH_AS_OF_CYPHER: Final[str] = f"""
CALL db.index.fulltext.queryNodes('{FACT_OBJECT_FULLTEXT_INDEX}', $query)
YIELD node AS f, score
WHERE f.metadata IS NOT NULL
  AND all(fragment IN $scope_fragments WHERE f.metadata CONTAINS fragment)
{_AS_OF_CLAUSE}
{MEMORY_RETURN_CYPHER}
ORDER BY score DESC
LIMIT $candidate_limit
"""

# An append-only verbatim add (MemoryAddRequest.append_only): a direct
# parameterized CREATE, like extracted facts, so the SDK's write-time dedup
# can never merge a distinct dated event into a near-duplicate; plus the
# observation time as a top-level property for the as-of clause.
CREATE_APPEND_ONLY_MEMORY_CYPHER: Final[str] = """
CREATE (f:Fact {
    id: $memory_id,
    subject: $subject,
    predicate: $predicate,
    object: $object,
    confidence: 1.0,
    embedding: $embedding,
    created_at: datetime(),
    tenant_id: $tenant_id,
    user_id: $user_id,
    observed_at_epoch: $observed_at_epoch,
    metadata: $metadata
})
"""


def list_memories_cypher(narrowing_fragment: str) -> str:
    return f"""
MATCH (f:Fact)
WHERE f.metadata IS NOT NULL
  AND all(fragment IN $scope_fragments WHERE f.metadata CONTAINS fragment)
  AND {narrowing_fragment}
{MEMORY_RETURN_CYPHER}
ORDER BY f.created_at DESC, f.id ASC
LIMIT $scan_limit
"""


@dataclass(frozen=True, slots=True)
class StoredMemory:
    memory_id: str
    subject: str
    predicate: str
    content: str
    metadata: JsonObject
    created_at: str | None
    updated_at: str | None


def scope_read_fragments(scope: MemoryScope) -> list[JsonValue]:
    return [
        _metadata_json_fragment("tenant_id", scope.tenant_id),
        _metadata_json_fragment("user_id", scope.user_id),
    ]


def session_read_fragments(scope: MemoryScope) -> list[JsonValue]:
    return [
        *scope_read_fragments(scope),
        _metadata_json_fragment("session_id", scope.session_id),
    ]


def sanitize_lucene_query(query: str) -> str:
    """Neutralize Lucene query syntax in user-supplied search text.

    Every Lucene special character is backslash-escaped and the bare boolean
    operator words (AND/OR/NOT) are lowercased - the index analyzer lowercases
    terms anyway, so matching is unchanged - which means user input can never
    inject Lucene operators, field selectors, or unbalanced syntax. An empty
    result tells the caller to skip the lexical leg entirely.
    """
    escaped = "".join(
        f"\\{char}" if char in _LUCENE_SPECIAL_CHARS else char for char in query
    )
    return _LUCENE_OPERATOR_PATTERN.sub(
        lambda match: match.group(0).lower(),
        escaped,
    ).strip()


def fuse_memory_rankings(
    dense: Sequence[StoredMemory],
    lexical: Sequence[StoredMemory],
    *,
    k: int = RRF_K,
    lexical_weight: float = 1.0,
) -> list[StoredMemory]:
    """Fuse the dense and lexical candidate rankings with weighted RRF.

    Each ranking contributes ``weight / (k + rank)`` per memory (rank is
    1-based within that ranking; on a duplicate id the best rank wins) and
    the summed scores decide the fused order. Dense weight is always 1.0;
    ``lexical_weight`` > 1.0 promotes BM25 hits relative to dense hits.
    When both rankings carry the same memory the dense record is kept as
    the representative so its vector similarity survives into the response;
    ties keep dense-first arrival order.
    """
    fused_scores: dict[str, float] = {}
    representatives: dict[str, StoredMemory] = {}
    for ranking, weight in ((dense, 1.0), (lexical, lexical_weight)):
        rank = 0
        seen: set[str] = set()
        for memory in ranking:
            if memory.memory_id in seen:
                continue
            seen.add(memory.memory_id)
            rank += 1
            fused_scores[memory.memory_id] = fused_scores.get(
                memory.memory_id,
                0.0,
            ) + weight / (k + rank)
            _ = representatives.setdefault(memory.memory_id, memory)
    arrival_order = {
        memory_id: position for position, memory_id in enumerate(fused_scores)
    }
    return [
        representatives[memory_id]
        for memory_id in sorted(
            fused_scores,
            key=lambda memory_id: (-fused_scores[memory_id], arrival_order[memory_id]),
        )
    ]


def lexical_stored_memory(memory: StoredMemory) -> StoredMemory:
    """Tag a lexical candidate with a zero vector-similarity score.

    Keeps the response contract: ``score`` stays the vector similarity when
    the dense ranking saw the record (the dense representative wins fusion
    dedupe), while a purely lexical hit surfaces with score 0.0 because RRF
    rank, not similarity, admitted it.
    """
    return replace(memory, metadata={**memory.metadata, "similarity": 0.0})


def stored_memory_from_sdk(record: object) -> StoredMemory | None:
    return _stored_memory(_sdk_payload(record))


def stored_memories_from_sdk(records: object) -> list[StoredMemory]:
    if not isinstance(records, Sequence) or isinstance(records, str | bytes):
        return []
    return [
        memory
        for record in records
        if (memory := stored_memory_from_sdk(record)) is not None
    ]


def stored_memory_from_row(row: JsonObject) -> StoredMemory | None:
    return _stored_memory(row)


def scored_stored_memory_from_row(row: JsonObject) -> StoredMemory | None:
    """A dense-candidate row: the vector score becomes ``similarity``.

    Mirrors the SDK's search_facts contract, which surfaces the vector score
    in ``metadata["similarity"]``, so downstream scoring and the response
    ``score`` field behave identically on both dense paths.
    """
    memory = _stored_memory(row)
    if memory is None:
        return None
    score = row.get("score")
    if isinstance(score, bool) or not isinstance(score, int | float):
        return memory
    return replace(memory, metadata={**memory.metadata, "similarity": float(score)})


def memory_matches_scope(memory: StoredMemory, scope: MemoryScope) -> bool:
    return (
        memory.metadata.get("tenant_id") == scope.tenant_id
        and memory.metadata.get("user_id") == scope.user_id
        and space_matches(memory.metadata, scope.space_id)
    )


def space_matches(metadata: Mapping[str, object], space_id: str | None) -> bool:
    """Whether a stored record's space is visible to a request's space.

    A record stamped with a ``space_id`` belongs to that space only: reads,
    updates, deletes and supersession from any other space never reach it,
    even under the same tenant and user. Records with no ``space_id`` (event
    facts, and writes from before spaces were stamped) stay visible to every
    space of their tenant and user, as before. ``space_id`` None (no space in
    the caller's scope metadata) keeps the tenant + user check alone.
    """
    if space_id is None or SPACE_ID_KEY not in metadata:
        return True
    return metadata.get(SPACE_ID_KEY) == space_id


def space_fragment(space_id: str) -> str:
    """The metadata JSON fragment that pins a record to ``space_id``."""
    return _metadata_json_fragment(SPACE_ID_KEY, space_id)


def memory_filter_fields(memory: StoredMemory) -> MemoryFilterFields:
    return MemoryFilterFields(
        user_id=_metadata_text(memory.metadata, "user_id"),
        agent_id=_metadata_text(memory.metadata, "agent_id"),
        created_at=_parsed_timestamp(memory.created_at),
        metadata=memory.metadata,
    )


def memory_score(memory: StoredMemory) -> float | None:
    score = memory.metadata.get("similarity")
    if isinstance(score, bool) or not isinstance(score, int | float):
        return None
    return min(max(float(score), 0.0), 1.0)


def memory_add_event(memory: StoredMemory) -> MemoryAddEvent:
    if memory.metadata.get("deduplicated") is True:
        return "UPDATE"
    return "ADD"


def public_memory_metadata(memory: StoredMemory) -> JsonObject:
    metadata = {
        key: value
        for key, value in memory.metadata.items()
        if key not in _PRIVATE_METADATA_KEYS
    }
    return _redacted_object(metadata)


def memory_record(memory: StoredMemory, *, include_score: bool) -> MemoryRecord:
    return MemoryRecord(
        memory_id=memory.memory_id,
        content=_redacted_text(memory.content),
        score=memory_score(memory) if include_score else None,
        metadata=public_memory_metadata(memory),
        created_at=memory.created_at,
        updated_at=memory.updated_at,
    )


def merged_memory_metadata(memory: StoredMemory, update: JsonObject) -> str:
    merged = dict(memory.metadata) | _redacted_object(update)
    for key in _SCOPE_METADATA_KEYS:
        if key in memory.metadata:
            merged[key] = memory.metadata[key]
        else:
            _ = merged.pop(key, None)
    return json.dumps(merged)


def _stored_memory(payload: JsonObject) -> StoredMemory | None:
    memory_id = payload.get("id")
    subject = payload.get("subject")
    predicate = payload.get("predicate")
    content = payload.get("object")
    if not (
        isinstance(memory_id, str)
        and memory_id
        and isinstance(subject, str)
        and isinstance(predicate, str)
        and isinstance(content, str)
        and content
    ):
        return None
    return StoredMemory(
        memory_id=memory_id,
        subject=subject,
        predicate=predicate,
        content=content,
        metadata=_memory_metadata(payload.get("metadata")),
        created_at=_optional_timestamp_text(payload.get("created_at")),
        updated_at=_optional_timestamp_text(payload.get("updated_at")),
    )


def _sdk_payload(record: object) -> JsonObject:
    if isinstance(record, BaseModel):
        try:
            return _json_object(record.model_dump(mode="json", exclude={"embedding"}))
        except ValueError:
            return {}
    try:
        return _json_object(vars(record))
    except TypeError:
        return _json_object(record)


def _memory_metadata(value: JsonValue | None) -> JsonObject:
    if isinstance(value, dict):
        return _json_object(value)
    if isinstance(value, str):
        try:
            return _JSON_OBJECT_ADAPTER.validate_json(value)
        except ValidationError:
            return {}
    return {}


def _metadata_text(metadata: JsonObject, key: str) -> str | None:
    value = metadata.get(key)
    if isinstance(value, str) and value:
        return value
    return None


def _optional_timestamp_text(value: JsonValue | None) -> str | None:
    if isinstance(value, str) and value:
        return value
    return None


def _parsed_timestamp(value: str | None) -> datetime | None:
    if value is None:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _metadata_json_fragment(key: str, value: str) -> str:
    return f"{json.dumps(key)}: {json.dumps(value)}"


def _json_object(value: object) -> JsonObject:
    try:
        return _JSON_OBJECT_ADAPTER.validate_python(value)
    except ValidationError:
        return {}


def _redacted_text(value: str) -> str:
    redacted = redact_secrets(value)
    if isinstance(redacted, str):
        return redacted
    return value


def _redacted_object(value: JsonObject) -> JsonObject:
    redacted = redact_secrets(value)
    if isinstance(redacted, dict):
        return redacted
    return {}
