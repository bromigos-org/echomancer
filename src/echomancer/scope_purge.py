"""Privacy erasure over the memory graph: scope purge and erase-by-content.

Storage is append-only everywhere else in ECHOMANCER; these two operator flows are
the exception, built for privacy requests ("forget this account", "forget this
person"). ``POST /v1/scope/purge`` deletes everything written under one scope
(tenant + space and/or user). ``POST /v1/scope/erase`` deletes every record in a
tenant that names a person (email, name, or an opaque reference the writer
stamped into metadata), across spaces and users.

Both run in two phases:

* **Plan** (read-only). Candidates are narrowed in Cypher by parameterized
  metadata fragments or lowercase substring needles, then re-checked in the
  gateway on the deserialized record: exact top-level scope equality, and a
  word-bounded match for erasure terms. The re-check is mandatory here, not
  defense in depth: a JSON-fragment ``CONTAINS`` also matches a nested caller
  key and a substring also matches a longer word, which a read can tolerate
  (it re-checks before rendering) but a delete cannot. The plan then predicts
  what the delete leaves orphaned - entities nothing mentions any more, emptied
  conversations, SDK identity nodes - and which surviving facts lose every
  ``SUPERSEDES`` edge pointing at them.
* **Apply**. Deletes exactly the planned element ids in batches, re-checking
  orphan status at delete time so a concurrent write that re-links an entity
  keeps it. A dry run returns the plan's counts and writes nothing.

Every value reaches Cypher as a parameter; labels come from a closed set of
module constants. The flows are idempotent: a partially applied purge (one
statement failed) is finished by running it again.
"""

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Final

from pydantic import TypeAdapter, ValidationError

from echomancer.json_redaction import JSON_OBJECT_ADAPTER
from echomancer.models import JsonObject, JsonValue, PurgeCounts
from echomancer.sdk_client import CypherQuery, GraphWriteQuery

_JSON_LIST_ADAPTER: Final[TypeAdapter[list[JsonValue]]] = TypeAdapter(list[JsonValue])

DELETE_BATCH_SIZE: Final[int] = 500

# Labels whose nodes carry the scope spine inside their ``metadata`` JSON string
# (ECHOMANCER stamps it on every write; see scope_policy.scope_metadata).
_FACT: Final[str] = "Fact"
_MESSAGE: Final[str] = "Message"
_PREFERENCE: Final[str] = "Preference"
_TRACE: Final[str] = "ReasoningTrace"
_STEP: Final[str] = "ReasoningStep"
_ENTITY: Final[str] = "Entity"
_TOOL_CALL: Final[str] = "ToolCall"
_COMMUNITY: Final[str] = "Community"
# Typed records (echomancer/records.py) keep their scope as top-level
# properties, not in a metadata JSON string.
_RECORD: Final[str] = "Record"
_RECORD_CONTRADICTION: Final[str] = "RecordContradiction"

# Text properties an erasure term is matched against, per label. ``metadata``
# is included so caller tags (a contact email, an opaque contact reference)
# and the scope ids themselves match.
_ERASE_TEXT_FIELDS: Final[Mapping[str, tuple[str, ...]]] = {
    _FACT: ("object", "subject", "metadata"),
    _MESSAGE: ("content", "metadata"),
    _PREFERENCE: ("preference", "context", "category", "metadata"),
    _TRACE: ("task", "outcome", "metadata"),
    _STEP: ("thought", "action", "observation", "metadata"),
}


def _texts_expression(alias: str, fields: Sequence[str]) -> str:
    # toStringOrNull keeps a non-string property from failing the whole
    # statement; coalesce turns a missing one into an empty string.
    return ", ".join(f"coalesce(toStringOrNull({alias}.{name}), '')" for name in fields)


def _scoped_candidates_cypher(label: str) -> str:
    return f"""
MATCH (n:{label})
WHERE n.metadata IS NOT NULL
  AND all(fragment IN $fragments WHERE n.metadata CONTAINS fragment)
RETURN elementId(n) AS element_id, n.id AS id, n.metadata AS metadata
"""


def _content_candidates_cypher(label: str, fields: Sequence[str]) -> str:
    texts = _texts_expression("n", fields)
    return f"""
MATCH (n:{label})
WHERE n.metadata IS NOT NULL
  AND all(fragment IN $fragments WHERE n.metadata CONTAINS fragment)
  AND any(needle IN $needles WHERE
      any(text IN [{texts}] WHERE toLower(text) CONTAINS needle))
RETURN elementId(n) AS element_id, n.id AS id, n.metadata AS metadata,
       [{texts}] AS texts
"""


SCOPED_CANDIDATES_CYPHER: Final[Mapping[str, str]] = {
    label: _scoped_candidates_cypher(label)
    for label in (_FACT, _MESSAGE, _PREFERENCE, _TRACE, _STEP, _ENTITY)
}

CONTENT_CANDIDATES_CYPHER: Final[Mapping[str, str]] = {
    label: _content_candidates_cypher(label, fields)
    for label, fields in _ERASE_TEXT_FIELDS.items()
}

_TOOL_CALL_TEXTS: Final[str] = _texts_expression("tc", ("arguments", "result", "error"))

# Tool calls carry no scope of their own; the parent step's metadata does.
CONTENT_TOOL_CALLS_CYPHER: Final[str] = f"""
MATCH (rs:ReasoningStep)-[:USES_TOOL]->(tc:ToolCall)
WHERE rs.metadata IS NOT NULL
  AND all(fragment IN $fragments WHERE rs.metadata CONTAINS fragment)
  AND any(needle IN $needles WHERE
      any(text IN [{_TOOL_CALL_TEXTS}] WHERE toLower(text) CONTAINS needle))
RETURN elementId(tc) AS element_id, rs.metadata AS metadata,
       [{_TOOL_CALL_TEXTS}] AS texts
"""

_ENTITY_TEXTS: Final[str] = _texts_expression(
    "e", ("name", "normalized", "canonical_name")
)

# Entity-graph entities carry tenant_id; SDK-extracted entities carry none and
# may be shared across tenants, so they are matched here but only ever deleted
# through the orphan rule.
CONTENT_ENTITIES_CYPHER: Final[str] = f"""
MATCH (e:Entity)
WHERE (e.tenant_id = $tenant_id OR e.tenant_id IS NULL)
  AND any(needle IN $needles WHERE
      any(text IN [{_ENTITY_TEXTS}] WHERE toLower(text) CONTAINS needle))
RETURN elementId(e) AS element_id, e.tenant_id AS tenant_id,
       [{_ENTITY_TEXTS}] AS texts
"""

# Facts and messages that name a matched entity through the graph rather than
# (or as well as) in their text: an extracted "she prefers email" fact is
# linked to the person's entity by MENTIONS even though it never spells the
# name out.
ENTITY_LINKED_RECORDS_CYPHER: Final[str] = """
MATCH (n)-[:MENTIONS|EXTRACTED_FROM]-(e:Entity)
WHERE elementId(e) IN $entity_ids
  AND (n:Fact OR n:Message)
  AND n.metadata IS NOT NULL
  AND all(fragment IN $fragments WHERE n.metadata CONTAINS fragment)
RETURN DISTINCT elementId(n) AS element_id, n.id AS id, n.metadata AS metadata,
       n:Fact AS is_fact
"""

# Extracted facts derived from an erased verbatim memory (their
# metadata.source_memory_ids names it) are erased with it.
DERIVED_FACTS_CYPHER: Final[str] = """
MATCH (f:Fact)
WHERE f.metadata IS NOT NULL
  AND all(fragment IN $fragments WHERE f.metadata CONTAINS fragment)
  AND f.metadata CONTAINS '"source_memory_ids"'
  AND any(memory_id IN $memory_ids WHERE f.metadata CONTAINS memory_id)
RETURN elementId(f) AS element_id, f.id AS id, f.metadata AS metadata
"""

SCOPE_ENTITIES_CYPHER: Final[str] = """
MATCH (e:Entity {tenant_id: $tenant_id})
WHERE e.user_id IN $user_ids
RETURN elementId(e) AS element_id
"""

LINKED_ENTITIES_CYPHER: Final[str] = """
MATCH (n)--(e:Entity)
WHERE elementId(n) IN $record_ids
RETURN DISTINCT elementId(e) AS element_id
"""

COMMUNITIES_CYPHER: Final[str] = """
MATCH (c:Community {tenant_id: $tenant_id})
WHERE c.user_id IN $user_ids
   OR any(needle IN $needles WHERE
       toLower(coalesce(toStringOrNull(c.summary), '')) CONTAINS needle)
RETURN elementId(c) AS element_id, c.user_id AS user_id,
       coalesce(toStringOrNull(c.summary), '') AS summary
"""

TRACE_STEPS_CYPHER: Final[str] = """
MATCH (rt:ReasoningTrace)-[:HAS_STEP]->(rs:ReasoningStep)
WHERE elementId(rt) IN $trace_ids
RETURN DISTINCT elementId(rs) AS element_id
"""

STEP_TOOL_CALLS_CYPHER: Final[str] = """
MATCH (rs:ReasoningStep)-[:USES_TOOL]->(tc:ToolCall)
WHERE elementId(rs) IN $step_ids
RETURN DISTINCT elementId(tc) AS element_id
"""

# RELATES edges hang between entities, not off the fact, so deleting the fact
# leaves them behind; they are found through the fact's MENTIONS (a fact's
# relation endpoints are always among the entities it mentions).
COUNT_RELATIONS_CYPHER: Final[str] = """
MATCH (f:Fact)-[:MENTIONS]->(:Entity)-[r:RELATES]->(:Entity)
WHERE elementId(f) IN $fact_ids AND r.fact_id = f.id
RETURN count(DISTINCT r) AS count
"""

DELETE_RELATIONS_CYPHER: Final[str] = """
MATCH (f:Fact)-[:MENTIONS]->(:Entity)-[r:RELATES]->(:Entity)
WHERE elementId(f) IN $fact_ids AND r.fact_id = f.id
WITH DISTINCT r
DELETE r
RETURN count(*) AS count
"""

# An entity is orphaned when every edge it has (other than EXTRACTED_BY to an
# extractor) leads to a node being deleted, to another candidate, or is a
# RELATES edge contributed by a deleted fact.
ORPHAN_ENTITIES_CYPHER: Final[str] = """
MATCH (e:Entity)
WHERE elementId(e) IN $candidate_ids
  AND NOT EXISTS {
    MATCH (e)-[r]-(other)
    WHERE type(r) <> 'EXTRACTED_BY'
      AND NOT elementId(other) IN $deleted_ids
      AND NOT elementId(other) IN $candidate_ids
      AND NOT (type(r) = 'RELATES' AND r.fact_id IN $fact_ids)
  }
RETURN elementId(e) AS element_id
"""

DELETE_ORPHAN_ENTITIES_CYPHER: Final[str] = """
MATCH (e:Entity)
WHERE elementId(e) IN $ids
  AND NOT EXISTS {
    MATCH (e)-[r]-(other)
    WHERE type(r) <> 'EXTRACTED_BY'
      AND NOT elementId(other) IN $candidate_ids
  }
DETACH DELETE e
RETURN count(*) AS count
"""

AFFECTED_CONVERSATIONS_CYPHER: Final[str] = """
MATCH (c:Conversation)-[:HAS_MESSAGE]->(m:Message)
WHERE elementId(m) IN $message_ids
WITH DISTINCT c
RETURN elementId(c) AS element_id,
       NOT EXISTS {
         MATCH (c)-[:HAS_MESSAGE]->(other:Message)
         WHERE NOT elementId(other) IN $message_ids
       } AS emptied
"""

DELETE_EMPTY_CONVERSATIONS_CYPHER: Final[str] = """
MATCH (c:Conversation)
WHERE elementId(c) IN $ids
  AND NOT EXISTS { MATCH (c)-[:HAS_MESSAGE]->(:Message) }
DETACH DELETE c
RETURN count(*) AS count
"""

# A conversation that keeps messages from another scope (two scopes sharing a
# session id) loses links through the deleted turns; rebuild its
# FIRST_MESSAGE/NEXT_MESSAGE chain in timestamp order, the order the SDK
# appended them in.
UNLINK_CONVERSATIONS_CYPHER: Final[str] = """
MATCH (c:Conversation)
WHERE elementId(c) IN $ids
OPTIONAL MATCH (c)-[first:FIRST_MESSAGE]->(:Message)
DELETE first
WITH DISTINCT c
MATCH (c)-[:HAS_MESSAGE]->(m:Message)
OPTIONAL MATCH (m)-[next:NEXT_MESSAGE]->(:Message)
DELETE next
RETURN count(DISTINCT c) AS count
"""

RELINK_CONVERSATIONS_CYPHER: Final[str] = """
MATCH (c:Conversation)-[:HAS_MESSAGE]->(m:Message)
WHERE elementId(c) IN $ids
WITH c, m
ORDER BY m.timestamp ASC, m.id ASC
WITH c, collect(m) AS messages
WITH c, messages, head(messages) AS first_message
MERGE (c)-[:FIRST_MESSAGE]->(first_message)
WITH messages
UNWIND range(0, size(messages) - 2) AS i
WITH messages[i] AS previous, messages[i + 1] AS following
MERGE (previous)-[:NEXT_MESSAGE]->(following)
RETURN count(*) AS count
"""

# SDK identity nodes ((:User {identifier})) left with no relationships.
ORPHAN_IDENTITIES_CYPHER: Final[str] = """
MATCH (u:User)--(n)
WHERE elementId(n) IN $deleted_ids AND u.identifier IS NOT NULL
WITH DISTINCT u
WHERE NOT EXISTS {
  MATCH (u)--(other)
  WHERE NOT elementId(other) IN $deleted_ids
}
RETURN elementId(u) AS element_id
"""

DELETE_ORPHAN_IDENTITIES_CYPHER: Final[str] = """
MATCH (u:User)
WHERE elementId(u) IN $ids
  AND NOT EXISTS { MATCH (u)--() }
DELETE u
RETURN count(*) AS count
"""

# Write-time supersession sets valid_to together with the SUPERSEDES edge, so
# a surviving fact whose every superseder is deleted becomes current again.
RESTORABLE_FACTS_CYPHER: Final[str] = """
MATCH (f:Fact)-[:SUPERSEDES]->(old:Fact)
WHERE elementId(f) IN $fact_ids AND NOT elementId(old) IN $fact_ids
WITH DISTINCT old
WHERE old.valid_to IS NOT NULL
  AND NOT EXISTS {
    MATCH (s:Fact)-[:SUPERSEDES]->(old)
    WHERE NOT elementId(s) IN $fact_ids
  }
RETURN elementId(old) AS element_id
"""

RESTORE_FACTS_CYPHER: Final[str] = """
MATCH (old:Fact)
WHERE elementId(old) IN $ids
  AND NOT EXISTS { MATCH (:Fact)-[:SUPERSEDES]->(old) }
SET old.valid_to = NULL
RETURN count(*) AS count
"""


# Typed records written under a scope: by the user (``created_by``), or whose
# status history names the user as having changed them; the history needle
# only narrows, the gateway re-checks the parsed history. ``$user_needle`` is
# the user id as a JSON string, or "" when the purge names no user.
SCOPED_RECORDS_CYPHER: Final[str] = """
MATCH (r:Record)
WHERE r.tenant_id = $tenant_id
  AND ($space_id IS NULL OR r.space_id = $space_id)
  AND ($user_id IS NULL OR r.created_by = $user_id
       OR coalesce(r.status_history, '') CONTAINS $user_needle)
RETURN elementId(r) AS element_id, r.id AS id, r.tenant_id AS tenant_id,
       r.space_id AS space_id, r.created_by AS created_by,
       r.status_history AS status_history
"""

_RECORD_TEXTS: Final[str] = _texts_expression(
    "r",
    (
        "statement",
        "subject",
        "attribute",
        "value",
        "source",
        "status_history",
        "metadata",
        "created_by",
    ),
)

CONTENT_RECORDS_CYPHER: Final[str] = f"""
MATCH (r:Record)
WHERE r.tenant_id = $tenant_id
  AND ($space_id IS NULL OR r.space_id = $space_id)
  AND any(needle IN $needles WHERE
      any(text IN [{_RECORD_TEXTS}] WHERE toLower(text) CONTAINS needle))
RETURN elementId(r) AS element_id, r.id AS id, r.tenant_id AS tenant_id,
       r.space_id AS space_id, [{_RECORD_TEXTS}] AS texts
"""

_CONTRADICTION_TEXTS: Final[str] = _texts_expression(
    "c",
    (
        "subject",
        "attribute",
        "reason",
        "resolution_reason",
        "resolution_evidence",
        "resolved_by",
    ),
)

# Contradictions of one tenant (and space): the gateway keeps those that name
# a deleted record, every one of a whole-space purge, those a purged user
# resolved, and for an erasure those whose text names a term.
RECORD_CONTRADICTIONS_CYPHER: Final[str] = f"""
MATCH (c:RecordContradiction)
WHERE c.tenant_id = $tenant_id
  AND ($space_id IS NULL OR c.space_id = $space_id)
RETURN elementId(c) AS element_id, c.tenant_id AS tenant_id,
       c.space_id AS space_id, c.existing_record_id AS existing_record_id,
       c.new_record_id AS new_record_id, c.resolved_by AS resolved_by,
       [{_CONTRADICTION_TEXTS}] AS texts
"""


def delete_nodes_cypher(label: str) -> str:
    """Batched ``DETACH DELETE`` of planned nodes of one label."""
    return f"""
MATCH (n:{label})
WHERE elementId(n) IN $ids
DETACH DELETE n
RETURN count(*) AS count
"""


@dataclass(frozen=True, slots=True)
class ScopeSelector:
    """The scope a purge deletes: a tenant narrowed by space and/or user."""

    tenant_id: str
    space_id: str | None
    user_id: str | None

    def fragments(self) -> list[JsonValue]:
        return _fragments(
            tenant_id=self.tenant_id,
            space_id=self.space_id,
            user_id=self.user_id,
        )

    def matches(self, metadata: JsonObject) -> bool:
        return (
            metadata.get("tenant_id") == self.tenant_id
            and (self.space_id is None or metadata.get("space_id") == self.space_id)
            and (self.user_id is None or metadata.get("user_id") == self.user_id)
        )


@dataclass(frozen=True, slots=True)
class ContentSelector:
    """The records an erasure deletes: those in a tenant that name a term."""

    tenant_id: str
    space_id: str | None
    patterns: tuple[re.Pattern[str], ...]
    needles: tuple[str, ...]

    @classmethod
    def build(
        cls,
        *,
        tenant_id: str,
        space_id: str | None,
        terms: Sequence[str],
    ) -> "ContentSelector":
        return cls(
            tenant_id=tenant_id,
            space_id=space_id,
            patterns=tuple(term_pattern(term) for term in terms),
            needles=term_needles(terms),
        )

    def fragments(self) -> list[JsonValue]:
        return _fragments(
            tenant_id=self.tenant_id,
            space_id=self.space_id,
            user_id=None,
        )

    def in_scope(self, metadata: JsonObject) -> bool:
        return metadata.get("tenant_id") == self.tenant_id and (
            self.space_id is None or metadata.get("space_id") == self.space_id
        )

    def names_term(self, texts: Iterable[str]) -> bool:
        return any(
            pattern.search(text) is not None
            for text in texts
            for pattern in self.patterns
        )


def term_pattern(term: str) -> re.Pattern[str]:
    """Case-insensitive, word-bounded literal match for one erasure term.

    Whitespace inside the term matches any whitespace run, and the term must
    not continue into a longer word on either side ("Ann" does not match
    "Annual"; "jane@acme.com" does not match "jane@acme.company").
    """
    body = r"\s+".join(re.escape(token) for token in term.split())
    return re.compile(rf"(?<!\w){body}(?!\w)", re.IGNORECASE)


def term_needles(terms: Iterable[str]) -> tuple[str, ...]:
    """Lowercase substrings that prefilter erasure candidates in Cypher.

    Each term contributes its longest token (so a differently spaced name
    still reaches the word-bounded re-check), plus that token's JSON-escaped
    spellings, because the SDK stores metadata with ``ensure_ascii`` and a
    non-ASCII name appears there only as JSON unicode escapes.
    """
    needles: list[str] = []
    for term in terms:
        token = max(term.split(), key=len)
        for variant in (
            token.lower(),
            _json_escaped(token.lower()).lower(),
            _json_escaped(token.upper()).lower(),
        ):
            if variant not in needles:
                needles.append(variant)
    return tuple(needles)


@dataclass(slots=True)
class PurgePlan:
    """Element ids a purge or erasure deletes, grouped by kind."""

    facts: dict[str, str] = field(default_factory=dict)
    messages: set[str] = field(default_factory=set)
    preferences: set[str] = field(default_factory=set)
    traces: set[str] = field(default_factory=set)
    steps: set[str] = field(default_factory=set)
    tool_calls: set[str] = field(default_factory=set)
    communities: set[str] = field(default_factory=set)
    entities: set[str] = field(default_factory=set)
    entity_candidates: set[str] = field(default_factory=set)
    user_ids: set[str] = field(default_factory=set)
    space_ids: set[str] = field(default_factory=set)
    relations: int = 0
    orphan_entities: set[str] = field(default_factory=set)
    emptied_conversations: set[str] = field(default_factory=set)
    relinked_conversations: set[str] = field(default_factory=set)
    orphan_identities: set[str] = field(default_factory=set)
    restorable_facts: set[str] = field(default_factory=set)
    # Typed records: element id -> record id, and their contradictions.
    typed_records: dict[str, str] = field(default_factory=dict)
    record_contradictions: set[str] = field(default_factory=set)

    def record_ids(self) -> list[JsonValue]:
        return _ids(
            *self.facts,
            *self.messages,
            *self.preferences,
            *self.traces,
            *self.steps,
            *self.tool_calls,
        )

    def deleted_ids(self) -> list[JsonValue]:
        return _ids(
            *self.facts,
            *self.messages,
            *self.preferences,
            *self.traces,
            *self.steps,
            *self.tool_calls,
            *self.communities,
            *self.entities,
        )

    def counts(self) -> PurgeCounts:
        return PurgeCounts(
            facts=len(self.facts),
            messages=len(self.messages),
            conversations=len(self.emptied_conversations),
            preferences=len(self.preferences),
            reasoning_traces=len(self.traces),
            reasoning_steps=len(self.steps),
            tool_calls=len(self.tool_calls),
            entities=len(self.entities) + len(self.orphan_entities),
            relations=self.relations,
            communities=len(self.communities),
            identities=len(self.orphan_identities),
            facts_restored=len(self.restorable_facts),
            records=len(self.typed_records),
            record_contradictions=len(self.record_contradictions),
        )


async def plan_scope_purge(reader: CypherQuery, selector: ScopeSelector) -> PurgePlan:
    """Read-only plan of everything a scope purge deletes."""
    plan = PurgePlan()
    fragments = selector.fragments()
    for label in (_FACT, _MESSAGE, _PREFERENCE, _TRACE, _STEP):
        rows = await reader.cypher(
            SCOPED_CANDIDATES_CYPHER[label],
            {"fragments": fragments},
        )
        for row in rows:
            metadata = _row_metadata(row)
            element_id = _row_text(row, "element_id")
            if element_id is None or not selector.matches(metadata):
                continue
            _add_record(plan, label, element_id, row, metadata)
    entity_rows = await reader.cypher(
        SCOPED_CANDIDATES_CYPHER[_ENTITY],
        {"fragments": fragments},
    )
    plan.entity_candidates.update(
        element_id
        for row in entity_rows
        if (element_id := _row_text(row, "element_id")) is not None
        and selector.matches(_row_metadata(row))
    )
    if selector.user_id is not None:
        # A user purge also sweeps the user's own entity-graph nodes (keyed by
        # tenant + user), including ones earlier single-memory deletes left
        # behind; the orphan rule still keeps any another record references.
        plan.user_ids.add(selector.user_id)
        rows = await reader.cypher(
            SCOPE_ENTITIES_CYPHER,
            {"tenant_id": selector.tenant_id, "user_ids": [selector.user_id]},
        )
        plan.entity_candidates.update(_element_ids(rows))
    await _expand_reasoning(reader, plan)
    await _plan_communities(reader, plan, selector.tenant_id, needles=())
    await _plan_derived(reader, plan)
    await _plan_scoped_records(reader, plan, selector)
    return plan


async def plan_content_erase(
    reader: CypherQuery,
    selector: ContentSelector,
) -> PurgePlan:
    """Read-only plan of everything an erasure-by-content deletes."""
    plan = PurgePlan()
    fragments = selector.fragments()
    needles: list[JsonValue] = list(selector.needles)
    for label in _ERASE_TEXT_FIELDS:
        rows = await reader.cypher(
            CONTENT_CANDIDATES_CYPHER[label],
            {"fragments": fragments, "needles": needles},
        )
        for row in rows:
            metadata = _row_metadata(row)
            element_id = _row_text(row, "element_id")
            if (
                element_id is None
                or not selector.in_scope(metadata)
                or not selector.names_term(_row_texts(row))
            ):
                continue
            _add_record(plan, label, element_id, row, metadata)
    tool_rows = await reader.cypher(
        CONTENT_TOOL_CALLS_CYPHER,
        {"fragments": fragments, "needles": needles},
    )
    plan.tool_calls.update(
        element_id
        for row in tool_rows
        if (element_id := _row_text(row, "element_id")) is not None
        and selector.in_scope(_row_metadata(row))
        and selector.names_term(_row_texts(row))
    )
    await _plan_matched_entities(reader, plan, selector, fragments, needles)
    await _plan_source_derived_facts(reader, plan, selector, fragments)
    await _expand_reasoning(reader, plan)
    await _plan_communities(
        reader,
        plan,
        selector.tenant_id,
        needles=selector.needles,
        selector=selector,
    )
    await _plan_derived(reader, plan)
    await _plan_content_records(reader, plan, selector, needles)
    return plan


async def apply_plan(writer: GraphWriteQuery, plan: PurgePlan) -> PurgeCounts:
    """Delete a plan's nodes; returns the counts actually written."""
    fact_ids = _ids(*plan.facts)
    relations = 0
    for batch in _batches(fact_ids):
        relations += await _write_count(
            writer,
            DELETE_RELATIONS_CYPHER,
            {"fact_ids": batch},
        )
    communities = await _delete_nodes(writer, _COMMUNITY, plan.communities)
    tool_calls = await _delete_nodes(writer, _TOOL_CALL, plan.tool_calls)
    steps = await _delete_nodes(writer, _STEP, plan.steps)
    traces = await _delete_nodes(writer, _TRACE, plan.traces)
    facts = await _delete_nodes(writer, _FACT, set(plan.facts))
    messages = await _delete_nodes(writer, _MESSAGE, plan.messages)
    preferences = await _delete_nodes(writer, _PREFERENCE, plan.preferences)
    entities = await _delete_nodes(writer, _ENTITY, plan.entities)
    conversations = 0
    if plan.emptied_conversations:
        conversations = await _write_count(
            writer,
            DELETE_EMPTY_CONVERSATIONS_CYPHER,
            {"ids": _ids(*plan.emptied_conversations)},
        )
    if plan.relinked_conversations:
        relinked = _ids(*plan.relinked_conversations)
        _ = await writer.execute_write(UNLINK_CONVERSATIONS_CYPHER, {"ids": relinked})
        _ = await writer.execute_write(RELINK_CONVERSATIONS_CYPHER, {"ids": relinked})
    if plan.orphan_entities:
        entities += await _write_count(
            writer,
            DELETE_ORPHAN_ENTITIES_CYPHER,
            {
                "ids": _ids(*plan.orphan_entities),
                "candidate_ids": _ids(*plan.entity_candidates),
            },
        )
    record_contradictions = await _delete_nodes(
        writer, _RECORD_CONTRADICTION, plan.record_contradictions
    )
    records = await _delete_nodes(writer, _RECORD, set(plan.typed_records))
    identities = 0
    if plan.orphan_identities:
        identities = await _write_count(
            writer,
            DELETE_ORPHAN_IDENTITIES_CYPHER,
            {"ids": _ids(*plan.orphan_identities)},
        )
    restored = 0
    if plan.restorable_facts:
        restored = await _write_count(
            writer,
            RESTORE_FACTS_CYPHER,
            {"ids": _ids(*plan.restorable_facts)},
        )
    return PurgeCounts(
        facts=facts,
        messages=messages,
        conversations=conversations,
        preferences=preferences,
        reasoning_traces=traces,
        reasoning_steps=steps,
        tool_calls=tool_calls,
        entities=entities,
        relations=relations,
        communities=communities,
        identities=identities,
        facts_restored=restored,
        records=records,
        record_contradictions=record_contradictions,
    )


def _add_record(
    plan: PurgePlan,
    label: str,
    element_id: str,
    row: JsonObject,
    metadata: JsonObject,
) -> None:
    if label == _FACT:
        plan.facts[element_id] = _row_text(row, "id") or ""
    elif label == _MESSAGE:
        plan.messages.add(element_id)
    elif label == _PREFERENCE:
        plan.preferences.add(element_id)
    elif label == _TRACE:
        plan.traces.add(element_id)
    elif label == _STEP:
        plan.steps.add(element_id)
    user_id = metadata.get("user_id")
    if isinstance(user_id, str) and user_id:
        plan.user_ids.add(user_id)
    space_id = metadata.get("space_id")
    if isinstance(space_id, str) and space_id:
        plan.space_ids.add(space_id)


async def _plan_matched_entities(
    reader: CypherQuery,
    plan: PurgePlan,
    selector: ContentSelector,
    fragments: list[JsonValue],
    needles: list[JsonValue],
) -> None:
    rows = await reader.cypher(
        CONTENT_ENTITIES_CYPHER,
        {"tenant_id": selector.tenant_id, "needles": needles},
    )
    matched: list[JsonValue] = []
    for row in rows:
        element_id = _row_text(row, "element_id")
        if element_id is None or not selector.names_term(_row_texts(row)):
            continue
        matched.append(element_id)
        # A tenant-wide erasure deletes the tenant's own matched entities
        # outright; a space-confined one, or an SDK entity that may be shared
        # across tenants, goes only once nothing else references it.
        if row.get("tenant_id") == selector.tenant_id and selector.space_id is None:
            plan.entities.add(element_id)
        else:
            plan.entity_candidates.add(element_id)
    if not matched:
        return
    linked = await reader.cypher(
        ENTITY_LINKED_RECORDS_CYPHER,
        {"entity_ids": matched, "fragments": fragments},
    )
    for row in linked:
        element_id = _row_text(row, "element_id")
        metadata = _row_metadata(row)
        if element_id is None or not selector.in_scope(metadata):
            continue
        label = _FACT if row.get("is_fact") is True else _MESSAGE
        _add_record(plan, label, element_id, row, metadata)


async def _plan_source_derived_facts(
    reader: CypherQuery,
    plan: PurgePlan,
    selector: ContentSelector,
    fragments: list[JsonValue],
) -> None:
    source_ids = {memory_id for memory_id in plan.facts.values() if memory_id}
    if not source_ids:
        return
    rows = await reader.cypher(
        DERIVED_FACTS_CYPHER,
        {
            "fragments": fragments,
            "memory_ids": [json.dumps(memory_id) for memory_id in sorted(source_ids)],
        },
    )
    for row in rows:
        element_id = _row_text(row, "element_id")
        metadata = _row_metadata(row)
        if element_id is None or not selector.in_scope(metadata):
            continue
        sources = metadata.get("source_memory_ids")
        if isinstance(sources, list) and any(
            isinstance(source, str) and source in source_ids for source in sources
        ):
            _add_record(plan, _FACT, element_id, row, metadata)


async def _expand_reasoning(reader: CypherQuery, plan: PurgePlan) -> None:
    if plan.traces:
        rows = await reader.cypher(
            TRACE_STEPS_CYPHER, {"trace_ids": _ids(*plan.traces)}
        )
        plan.steps.update(_element_ids(rows))
    if plan.steps:
        rows = await reader.cypher(
            STEP_TOOL_CALLS_CYPHER,
            {"step_ids": _ids(*plan.steps)},
        )
        plan.tool_calls.update(_element_ids(rows))


async def _plan_communities(
    reader: CypherQuery,
    plan: PurgePlan,
    tenant_id: str,
    *,
    needles: Sequence[str],
    selector: ContentSelector | None = None,
) -> None:
    # Community summaries are LLM digests of a user's entity graph, so every
    # community of a user the delete touches may restate deleted facts; they
    # are derived and rebuildable (POST /v1/communities/rebuild).
    if not plan.user_ids and not needles:
        return
    rows = await reader.cypher(
        COMMUNITIES_CYPHER,
        {
            "tenant_id": tenant_id,
            "user_ids": _ids(*plan.user_ids),
            "needles": list(needles),
        },
    )
    for row in rows:
        element_id = _row_text(row, "element_id")
        if element_id is None:
            continue
        summary = _row_text(row, "summary") or ""
        if row.get("user_id") in plan.user_ids or (
            selector is not None and selector.names_term((summary,))
        ):
            plan.communities.add(element_id)


async def _plan_derived(reader: CypherQuery, plan: PurgePlan) -> None:
    """Predict relations, orphans, emptied conversations, and restorations."""
    fact_ids = _ids(*plan.facts)
    fact_memory_ids = _ids(
        *(memory_id for memory_id in plan.facts.values() if memory_id)
    )
    record_ids = plan.record_ids()
    if record_ids:
        rows = await reader.cypher(LINKED_ENTITIES_CYPHER, {"record_ids": record_ids})
        plan.entity_candidates.update(_element_ids(rows))
    plan.entity_candidates.difference_update(plan.entities)
    if fact_ids:
        rows = await reader.cypher(COUNT_RELATIONS_CYPHER, {"fact_ids": fact_ids})
        plan.relations = _row_count(rows)
    if plan.entity_candidates:
        rows = await reader.cypher(
            ORPHAN_ENTITIES_CYPHER,
            {
                "candidate_ids": _ids(*plan.entity_candidates),
                "deleted_ids": plan.deleted_ids(),
                "fact_ids": fact_memory_ids,
            },
        )
        plan.orphan_entities.update(_element_ids(rows))
    if plan.messages:
        rows = await reader.cypher(
            AFFECTED_CONVERSATIONS_CYPHER,
            {"message_ids": _ids(*plan.messages)},
        )
        for row in rows:
            element_id = _row_text(row, "element_id")
            if element_id is None:
                continue
            if row.get("emptied") is True:
                plan.emptied_conversations.add(element_id)
            else:
                plan.relinked_conversations.add(element_id)
    deleted_ids = [
        *plan.deleted_ids(),
        *_ids(*plan.orphan_entities),
        *_ids(*plan.emptied_conversations),
    ]
    if deleted_ids:
        rows = await reader.cypher(
            ORPHAN_IDENTITIES_CYPHER,
            {"deleted_ids": deleted_ids},
        )
        plan.orphan_identities.update(_element_ids(rows))
    if fact_ids:
        rows = await reader.cypher(RESTORABLE_FACTS_CYPHER, {"fact_ids": fact_ids})
        plan.restorable_facts.update(_element_ids(rows))


async def _plan_scoped_records(
    reader: CypherQuery,
    plan: PurgePlan,
    selector: ScopeSelector,
) -> None:
    """Typed records a scope purge deletes, with their contradictions.

    A space purge takes every record of the space. A user purge takes the
    records the user wrote and the ones whose status history names the user
    as having changed them: records are deleted whole, never rewritten, so a
    record that carries the user's id goes with it.
    """
    rows = await reader.cypher(
        SCOPED_RECORDS_CYPHER,
        {
            "tenant_id": selector.tenant_id,
            "space_id": selector.space_id,
            "user_id": selector.user_id,
            "user_needle": ""
            if selector.user_id is None
            else json.dumps(selector.user_id),
        },
    )
    for row in rows:
        element_id = _row_text(row, "element_id")
        if element_id is None or not _record_in_scope(row, selector):
            continue
        if selector.user_id is not None and not (
            row.get("created_by") == selector.user_id
            or selector.user_id in _history_actors(row)
        ):
            continue
        plan.typed_records[element_id] = _row_text(row, "id") or ""
        _add_record_space(plan, row)
    record_ids = set(plan.typed_records.values())
    whole_space = selector.user_id is None
    for row in await reader.cypher(
        RECORD_CONTRADICTIONS_CYPHER,
        {"tenant_id": selector.tenant_id, "space_id": selector.space_id},
    ):
        element_id = _row_text(row, "element_id")
        if element_id is None or not _record_in_scope(row, selector):
            continue
        if (
            whole_space
            or _names_record(row, record_ids)
            or row.get("resolved_by") == selector.user_id
        ):
            plan.record_contradictions.add(element_id)


async def _plan_content_records(
    reader: CypherQuery,
    plan: PurgePlan,
    selector: ContentSelector,
    needles: list[JsonValue],
) -> None:
    """Typed records and contradictions that name an erasure term."""
    rows = await reader.cypher(
        CONTENT_RECORDS_CYPHER,
        {
            "tenant_id": selector.tenant_id,
            "space_id": selector.space_id,
            "needles": needles,
        },
    )
    for row in rows:
        element_id = _row_text(row, "element_id")
        if (
            element_id is None
            or not _record_in_content_scope(row, selector)
            or not selector.names_term(_row_texts(row))
        ):
            continue
        plan.typed_records[element_id] = _row_text(row, "id") or ""
        _add_record_space(plan, row)
    record_ids = set(plan.typed_records.values())
    for row in await reader.cypher(
        RECORD_CONTRADICTIONS_CYPHER,
        {"tenant_id": selector.tenant_id, "space_id": selector.space_id},
    ):
        element_id = _row_text(row, "element_id")
        if element_id is None or not _record_in_content_scope(row, selector):
            continue
        if _names_record(row, record_ids) or selector.names_term(_row_texts(row)):
            plan.record_contradictions.add(element_id)


def _record_in_scope(row: JsonObject, selector: ScopeSelector) -> bool:
    return row.get("tenant_id") == selector.tenant_id and (
        selector.space_id is None or row.get("space_id") == selector.space_id
    )


def _record_in_content_scope(row: JsonObject, selector: ContentSelector) -> bool:
    return row.get("tenant_id") == selector.tenant_id and (
        selector.space_id is None or row.get("space_id") == selector.space_id
    )


def _names_record(row: JsonObject, record_ids: set[str]) -> bool:
    return (
        row.get("existing_record_id") in record_ids
        or row.get("new_record_id") in record_ids
    )


def _history_actors(row: JsonObject) -> set[str]:
    text = _row_text(row, "status_history")
    if text is None:
        return set()
    try:
        history = _JSON_LIST_ADAPTER.validate_json(text)
    except ValidationError:
        return set()
    return {
        actor
        for entry in history
        if isinstance(entry, dict) and isinstance(actor := entry.get("changed_by"), str)
    }


def _add_record_space(plan: PurgePlan, row: JsonObject) -> None:
    space_id = _row_text(row, "space_id")
    if space_id is not None:
        plan.space_ids.add(space_id)


async def _delete_nodes(
    writer: GraphWriteQuery,
    label: str,
    element_ids: set[str],
) -> int:
    deleted = 0
    for batch in _batches(_ids(*element_ids)):
        deleted += await _write_count(
            writer, delete_nodes_cypher(label), {"ids": batch}
        )
    return deleted


async def _write_count(
    writer: GraphWriteQuery,
    query: str,
    parameters: dict[str, JsonValue],
) -> int:
    return _row_count(await writer.execute_write(query, parameters))


def _fragments(
    *,
    tenant_id: str,
    space_id: str | None,
    user_id: str | None,
) -> list[JsonValue]:
    fragments: list[JsonValue] = [_metadata_fragment("tenant_id", tenant_id)]
    if space_id is not None:
        fragments.append(_metadata_fragment("space_id", space_id))
    if user_id is not None:
        fragments.append(_metadata_fragment("user_id", user_id))
    return fragments


def _metadata_fragment(key: str, value: str) -> str:
    return f"{json.dumps(key)}: {json.dumps(value)}"


def _json_escaped(text: str) -> str:
    return json.dumps(text)[1:-1]


def _ids(*element_ids: str) -> list[JsonValue]:
    ids: list[JsonValue] = []
    ids.extend(sorted(set(element_ids)))
    return ids


def _batches(ids: list[JsonValue]) -> list[list[JsonValue]]:
    return [
        ids[start : start + DELETE_BATCH_SIZE]
        for start in range(0, len(ids), DELETE_BATCH_SIZE)
    ]


def _row_text(row: JsonObject, key: str) -> str | None:
    value = row.get(key)
    if isinstance(value, str) and value:
        return value
    return None


def _row_texts(row: JsonObject) -> list[str]:
    texts = row.get("texts")
    if not isinstance(texts, list):
        return []
    decoded: list[str] = []
    for text in texts:
        if isinstance(text, str):
            decoded.append(text)
            decoded.extend(_decoded_json_text(text))
    return decoded


def _decoded_json_text(text: str) -> list[str]:
    # Metadata is a JSON string that escapes non-ASCII characters; match the
    # decoded form too so a non-ASCII name is found in it.
    if not text.startswith("{"):
        return []
    try:
        parsed = JSON_OBJECT_ADAPTER.validate_json(text)
    except ValidationError:
        return []
    return [json.dumps(parsed, ensure_ascii=False)]


def _row_metadata(row: JsonObject) -> JsonObject:
    value = row.get("metadata")
    if isinstance(value, dict):
        return value
    if not isinstance(value, str):
        return {}
    try:
        return JSON_OBJECT_ADAPTER.validate_json(value)
    except ValidationError:
        return {}


def _element_ids(rows: Sequence[JsonObject]) -> list[str]:
    return [
        element_id
        for row in rows
        if (element_id := _row_text(row, "element_id")) is not None
    ]


def _row_count(rows: Sequence[JsonObject]) -> int:
    for row in rows:
        count = row.get("count")
        if isinstance(count, int) and not isinstance(count, bool):
            return count
    return 0
