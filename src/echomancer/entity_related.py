"""Shared entities across user ids: the "who knows whom" read.

The entity graph (``ECHOMANCER_ENTITY_GRAPH_ENABLED``) MERGEs ``(:Entity)`` nodes on
``(tenant_id, user_id, normalized)``, so the same person, company, project or
tool mentioned under two user ids is two nodes with one ``normalized`` name.
This module answers which names are shared, a fixed parameterized join on
``Entity.normalized`` behind ``ECHOMANCER_ENTITY_RELATED_ENABLED`` (read operator
token). It never plans Cypher with an LLM and never writes.

Two reads:

1. **Names.** With anchor ``user_ids``: the anchors' entity names that also
   appear under at least one user id outside the anchors, ranked by how many
   other user ids have them. Without anchors: names under two or more user ids
   in the tenant.
2. **Per-user detail** for those names: each user's node (display name), how
   many facts mention it, a few ``RELATES`` edges with the other endpoint's
   display name, and the newest mentioning facts as provenance (text plus the
   writer's metadata, which is where a caller keeps its own source reference).

Every value is a query parameter; the tenant pins every node. Rows are shaped
and redacted here, so the route returns only contract models.
"""

from collections.abc import Mapping, Sequence
from typing import Final

from pydantic import ValidationError

from echomancer.json_redaction import JSON_OBJECT_ADAPTER
from echomancer.models import (
    EntityRelatedRequest,
    EntityRelatedResponse,
    JsonObject,
    JsonValue,
    RelatedEntity,
    RelatedEntityRelation,
    RelatedEntitySource,
    RelatedEntityUser,
)
from echomancer.redaction import redact_secrets
from echomancer.sdk_client import CypherQuery

# Users listed per shared entity (anchors first, then by user id). The cap is
# applied in Cypher before any fact or relation expansion; ``other_users``
# stays exact.
MAX_USERS_PER_ENTITY: Final[int] = 20

# Names the extractor emits for the conversation's speakers rather than for a
# real-world entity (its exemplars use "user" and "assistant"): every user id
# has them, so joining on them would link unrelated subjects.
IGNORED_ENTITY_NAMES: Final[tuple[str, ...]] = (
    "user",
    "the user",
    "assistant",
    "the assistant",
    "speaker",
    "i",
    "me",
    "we",
    "us",
    "you",
)

# Only entities that a surviving fact still mentions count: deleting a memory
# can leave its Entity nodes behind, and those must not keep a link alive.
ANCHORED_SHARED_NAMES_CYPHER: Final[str] = """
MATCH (anchor:Entity)
WHERE anchor.tenant_id = $tenant_id
  AND anchor.user_id IN $user_ids
  AND NOT anchor.normalized IN $ignored
  AND EXISTS { (anchor)<-[:MENTIONS]-(:Fact) }
WITH DISTINCT anchor.normalized AS normalized
MATCH (other:Entity)
WHERE other.tenant_id = $tenant_id
  AND other.normalized = normalized
  AND NOT other.user_id IN $user_ids
  AND EXISTS { (other)<-[:MENTIONS]-(:Fact) }
WITH normalized, count(DISTINCT other.user_id) AS other_users
RETURN normalized, other_users
ORDER BY other_users DESC, normalized
LIMIT $limit
"""

TENANT_SHARED_NAMES_CYPHER: Final[str] = """
MATCH (e:Entity)
WHERE e.tenant_id = $tenant_id
  AND NOT e.normalized IN $ignored
  AND EXISTS { (e)<-[:MENTIONS]-(:Fact) }
WITH e.normalized AS normalized, count(DISTINCT e.user_id) AS other_users
WHERE other_users >= 2
RETURN normalized, other_users
ORDER BY other_users DESC, normalized
LIMIT $limit
"""

# Facts and relation endpoints are pinned to the entity's own tenant and user
# (extracted facts carry top-level tenant_id/user_id), so a stray edge to
# another scope can never surface its text or names.
ENTITY_USERS_CYPHER: Final[str] = """
UNWIND $names AS wanted
MATCH (e:Entity)
WHERE e.tenant_id = $tenant_id AND e.normalized = wanted
  AND EXISTS { (e)<-[:MENTIONS]-(:Fact) }
WITH wanted, e
ORDER BY e.user_id IN $user_ids DESC, e.user_id
WITH wanted, collect(e)[0..$max_users] AS chosen
UNWIND chosen AS e
OPTIONAL MATCH (f:Fact)-[:MENTIONS]->(e)
WHERE f.tenant_id = $tenant_id AND f.user_id = e.user_id
WITH wanted, e, f
ORDER BY f.created_at DESC
WITH wanted, e, count(f) AS facts, collect(f)[0..$sources] AS sample
OPTIONAL MATCH (e)-[r:RELATES]-(x:Entity)
WHERE x.tenant_id = $tenant_id AND x.user_id = e.user_id
WITH wanted, e, facts, sample, collect(DISTINCT CASE WHEN r IS NULL THEN NULL ELSE {
    relation: r.relation,
    other: x.name,
    outgoing: startNode(r) = e
} END)[0..$relations] AS relations
RETURN wanted AS normalized,
       e.user_id AS user_id,
       e.name AS name,
       facts,
       [s IN sample | {
           id: s.id,
           text: s.object,
           metadata: s.metadata,
           created_at: toString(s.created_at)
       }] AS sources,
       relations
ORDER BY normalized, facts DESC, user_id
"""


async def related_entities(
    query: CypherQuery,
    request: EntityRelatedRequest,
) -> EntityRelatedResponse:
    """Run the two reads and shape the answer (see module docstring)."""
    ignored: list[JsonValue] = list(IGNORED_ENTITY_NAMES)
    anchors: list[JsonValue] = list(request.user_ids or ())
    if request.user_ids is None:
        name_rows = await query.cypher(
            TENANT_SHARED_NAMES_CYPHER,
            {
                "tenant_id": request.tenant_id,
                "ignored": ignored,
                "limit": request.limit,
            },
        )
    else:
        name_rows = await query.cypher(
            ANCHORED_SHARED_NAMES_CYPHER,
            {
                "tenant_id": request.tenant_id,
                "user_ids": anchors,
                "ignored": ignored,
                "limit": request.limit,
            },
        )
    names: list[str] = []
    other_users: dict[str, int] = {}
    for row in name_rows:
        name = row.get("normalized")
        count = row.get("other_users")
        if isinstance(name, str) and name and name not in other_users:
            names.append(name)
            other_users[name] = count if isinstance(count, int) else 0
    if not names:
        return EntityRelatedResponse(
            tenant_id=request.tenant_id,
            user_ids=request.user_ids,
        )
    wanted: list[JsonValue] = list(names)
    user_rows = await query.cypher(
        ENTITY_USERS_CYPHER,
        {
            "tenant_id": request.tenant_id,
            "names": wanted,
            "user_ids": anchors,
            "max_users": MAX_USERS_PER_ENTITY,
            "sources": request.sources_per_user,
            "relations": request.relations_per_user,
        },
    )
    anchors_set = frozenset(request.user_ids or ())
    by_name: dict[str, list[RelatedEntityUser]] = {name: [] for name in names}
    for row in user_rows:
        name = row.get("normalized")
        user = _user(row)
        if isinstance(name, str) and name in by_name and user is not None:
            by_name[name].append(user)
    entities = [
        RelatedEntity(
            normalized=_redacted_text(name),
            other_users=other_users[name],
            users=_ranked_users(by_name[name], anchors_set),
        )
        for name in names
    ]
    return EntityRelatedResponse(
        tenant_id=request.tenant_id,
        user_ids=request.user_ids,
        entities=entities,
    )


def _ranked_users(
    users: Sequence[RelatedEntityUser],
    anchors: frozenset[str],
) -> list[RelatedEntityUser]:
    ranked = sorted(
        users,
        key=lambda user: (user.user_id not in anchors, -user.facts, user.user_id),
    )
    return ranked[:MAX_USERS_PER_ENTITY]


def _user(row: Mapping[str, JsonValue]) -> RelatedEntityUser | None:
    user_id = row.get("user_id")
    name = row.get("name")
    facts = row.get("facts")
    if not isinstance(user_id, str) or not user_id:
        return None
    return RelatedEntityUser(
        user_id=user_id,
        name=_redacted_text(name) if isinstance(name, str) and name else user_id,
        facts=facts if isinstance(facts, int) and facts >= 0 else 0,
        relations=_relations(row.get("relations")),
        sources=_sources(row.get("sources")),
    )


def _relations(value: JsonValue) -> list[RelatedEntityRelation]:
    if not isinstance(value, list):
        return []
    out: list[RelatedEntityRelation] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        relation = item.get("relation")
        other = item.get("other")
        if not isinstance(relation, str) or not isinstance(other, str):
            continue
        if not relation.strip() or not other.strip():
            continue
        out.append(
            RelatedEntityRelation(
                relation=_redacted_text(relation),
                other=_redacted_text(other),
                direction="out" if item.get("outgoing") is True else "in",
            ),
        )
    return out


def _sources(value: JsonValue) -> list[RelatedEntitySource]:
    if not isinstance(value, list):
        return []
    out: list[RelatedEntitySource] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        text = item.get("text")
        if not isinstance(text, str) or not text:
            continue
        fact_id = item.get("id")
        created_at = item.get("created_at")
        out.append(
            RelatedEntitySource(
                fact_id=fact_id if isinstance(fact_id, str) and fact_id else None,
                text=_redacted_text(text),
                metadata=_metadata(item.get("metadata")),
                created_at=created_at if isinstance(created_at, str) else None,
            ),
        )
    return out


def _metadata(value: JsonValue) -> JsonObject:
    parsed: JsonValue = value
    if isinstance(value, str):
        try:
            parsed = JSON_OBJECT_ADAPTER.validate_json(value)
        except ValidationError:
            return {}
    if not isinstance(parsed, dict):
        return {}
    redacted = redact_secrets(parsed)
    return redacted if isinstance(redacted, dict) else {}


def _redacted_text(value: str) -> str:
    redacted = redact_secrets(value)
    return redacted if isinstance(redacted, str) else ""
