# Data model

ECHOMANCER stores memory in Neo4j as a hybrid **graph + vector** store: episodic
messages and extracted facts are nodes with embeddings, and an entity knowledge
graph links them. Every record is scoped, dated, and append-only. This page is
the reference for the node labels, relationships, properties, and the scope
spine. See [CAPABILITIES.md](CAPABILITIES.md) for how reads use this model and
[provider-surface.md](provider-surface.md) for the HTTP contract.

## The scope spine

Every record carries the six-field scope that the gateway enforces on every read
and write:

| Field | Role |
|---|---|
| `tenant_id` | top-level isolation boundary (one business/deployment) |
| `space_id` | a namespace within a tenant |
| `agent_id` | which agent wrote it. Not a filter for search or list; `/v1/memory/context` renders only long-term facts written under the same `agent_id` |
| `session_id` | write provenance (a conversation/session) — not a read filter |
| `user_id` | the subject the memory is about |
| `visibility` | e.g. `private_user`, `channel` |

**Search, list and the edit routes are keyed by `tenant_id`, `user_id` and
`space_id`.** Two agents in the same space find, list and edit each other's
memories about the same user, whatever `agent_id`, `session_id` or `visibility`
wrote them. A record stamped with a `space_id` is reachable only from that
space. Records with no `space_id`, such as event facts and older writes, stay
visible to every space of their tenant and user.

**`/v1/memory/context` is narrower for long-term facts.** It renders a fact only
when the fact's stored `agent_id`, `visibility` and (where set) `guild_id` /
`channel_id` also equal the request's. `session_id` never narrows a read.

`agent_id`, `session_id` and caller metadata are stored for audit and filtered
views, and are redacted out of prompt-facing content.

Different business entities run separate deployments with separate tenants.

## Bi-temporal + append-only

Facts carry two timestamps — `event_date` (when the thing happened, in metadata)
and `created_at` (when written). Storage is append-only: old facts are never
deleted. When a new singleton-slot fact supersedes an old one, a `SUPERSEDES`
edge is written and `old_fact.valid_to` is set — the old fact stays in the
graph for audit and history but is excluded from active retrieval. See
supersession in [CAPABILITIES.md](CAPABILITIES.md).

The one exception is privacy erasure (`POST /v1/scope/purge`,
`/v1/scope/erase`, off unless `ECHOMANCER_SCOPE_PURGE_ENABLED`), which hard-deletes
the records of a scope or of a named person together with what they leave
orphaned; see [security.md](security.md#privacy-erasure).

## Node labels

23 labels, grouped by role, plus the two [typed record](#typed-records)
labels when records are on.

**Memory core**
| Label | Contents |
|---|---|
| `Fact` | extracted atomic fact unit (`subject`, `predicate`, `object`, embedding, metadata incl. `event_date`, `confidence`) |
| `Message` | a verbatim conversation turn (episodic layer) |
| `Conversation` | a session container for messages |
| `Preference` | a stored user preference |
| `Entity` | a knowledge-graph entity (`name`, `normalized`, deduped within `tenant_id`+`user_id`) |

**Reasoning** (audit-only; kept out of prompt recall)
| Label | Contents |
|---|---|
| `ReasoningTrace` / `ReasoningStep` | stored reasoning for audit and reuse |
| `Tool` / `ToolCall` | tool-call records |

**Identity & scope**
`Tenant`, `Agent`, `Client`, `User` — the scope/identity nodes.

**Source modules** (populated by the writing client's domain, e.g. a Discord
bot): `Guild`, `Channel`, `Role`, `Category`, `Link`, `Attachment`,
`Event`. These are source-specific and generalize behind the scope spine.

**Operations / audit**
`ConsolidationRun` (dedup/consolidation runs), `MemoryReadAudit` (a label of the
memory SDK's schema; ECHOMANCER's read paths do not write it), `GraphNode`
(generic graph node).

## Relationships

7 relationship types, plus `CORRECTS` and `CONTRADICTS` between
[typed records](#typed-records).

| Relationship | Pattern | Meaning |
|---|---|---|
| `HAS_CONVERSATION` | scope → `Conversation` | a session belongs to a scope |
| `HAS_MESSAGE` | `Conversation` → `Message` | a turn belongs to a session |
| `FIRST_MESSAGE` | `Conversation` → `Message` | the session's first turn |
| `NEXT_MESSAGE` | `Message` → `Message` | turn ordering within a session |
| `MENTIONS` | `Fact` → `Entity` | provenance: which entities a fact names |
| `RELATES` | `Entity` → `Entity` | a directed `{relation, fact_id, event_date}` edge from an extracted `(head, relation, tail)` triple |
| `SUPERSEDES` | `Fact` → `Fact` | write-time structural invalidation: `(new_fact)-[:SUPERSEDES]->(old_fact)` written when a new singleton-slot fact replaces an existing one; `old_fact.valid_to` is set at the same time (L-31) |

`MENTIONS` and `RELATES` form the **entity knowledge graph**
(`ECHOMANCER_ENTITY_GRAPH_ENABLED`) that the graph-QA and traversal read paths walk;
they only exist when entity-graph materialization was on at ingest. `SUPERSEDES`
exists on any fact with a singleton `relation_slot` — it does not require entity
graph to be enabled.

## Key node properties

**`Fact`**: `id`, `subject`, `predicate`, `object`, `created_at`, `confidence`,
`embedding` (vector), `valid_to` (datetime, set when superseded by a newer
same-slot fact — L-31; `NULL` means the fact is still active), `metadata`
(JSON string — carries `event_date`, `entities`, `source_memory_ids`,
`session_date`, `relation_slots` (list of `"{head}:{relation_class}"` strings
for singleton relations, used for SUPERSEDES matching), plus the scope fields
for the in-query scope re-check).

**`Entity`**: `id`, `name`, `normalized` (dedup key), `tenant_id`, `user_id`,
`created_at`.

The memory SDK's own entity resolution (merging different surface forms onto
one entity, on by default since SDK 0.7) is off on purpose, and so are its
first-connect backfills and post-0.5.0 indexes. They stay off until a
separate, tested change turns resolution on; see
[provider-surface.md](provider-surface.md), deviation 7.

Metadata is stored as a JSON string on nodes (an SDK deviation); the gateway
parses, scope-re-checks, and redacts it before it reaches a prompt.

## Predicates

The `predicate` field distinguishes memory kinds and drives rendering and
supersession:

- `fact` — an extracted EDU-v1 fact unit (participates in the entity graph and
  slot-based supersession).
- `memory` — a verbatim stored memory.
- `said_user` / `said_assistant` (turn-prefixed) — verbatim turns; rendered
  without subject/predicate and never superseded.

## Typed records

Behind `ECHOMANCER_RECORDS_ENABLED` (see the [company records guide](records.md)).
ECHOMANCER owns these nodes outright: the memory SDK never reads or writes them,
and every statement that touches them is fixed, parameterized Cypher pinned to
`tenant_id` and `space_id`.

**Scope.** Records are keyed by `tenant_id` + `space_id`, not by `user_id`: a
record's `subject` is what it is about, and everyone working in the space
shares the space's records. `created_by` (the writer's `user_id`) and
`agent_id` are provenance. A record never crosses a tenant or a space.

| Label | Contents |
|---|---|
| `Record` | one sourced statement: a decision, commitment, policy, metric, experiment result or fact |
| `RecordContradiction` | an open or resolved disagreement between two records of one space |

**`Record` properties**

| Property | Meaning |
|---|---|
| `id` | record id (UUID; unique constraint `record_id_unique`) |
| `tenant_id`, `space_id` | the scope, from the writing request |
| `kind` | `decision`, `commitment`, `policy`, `metric`, `experiment_result`, `fact` |
| `subject`, `subject_key` | what the record is about; the key is case-folded and whitespace-collapsed |
| `attribute`, `attribute_key` | optional property name, and its key |
| `statement` | the record's text (redacted before storage) |
| `value`, `value_key` | optional JSON `{value, unit, period}`, and the canonical value-and-unit key the contradiction rule compares |
| `source`, `source_uri` | JSON `{uri, quote, span, author, captured_at}`; the URI also as a property |
| `valid_from`, `valid_to` | when the record holds in the world (ISO date or timestamp; `NULL` = open) |
| `status` | `proposed`, `confirmed`, `corrected`, `rejected` |
| `corrects` | the record this one corrects, when written as a correction |
| `corrected_by` | the record that corrected this one |
| `status_history` | JSON list of `{status, previous, changed_at, changed_by, agent_id, reason, source, related_id}`, append-only |
| `created_at`, `created_by`, `agent_id` | when and by whom it was written |
| `metadata` | caller metadata, JSON (redacted) |
| `embedding` | vector of `subject attribute statement` (absent when no embedder) |

**`RecordContradiction` properties**: `id`, `tenant_id`, `space_id`, `kind`
(`time_varying` or `fixed`), `state` (`open` or `resolved`), `subject`,
`subject_key`, `record_kind`, `attribute`, `existing_record_id`,
`new_record_id`, `detected_by` (`rule` or `model`), `reason`, `created_at`,
`open_pair_key` while open (see below), and once resolved `outcome`
(`keep_existing`, `keep_new`, `keep_both`, `close_existing`, or
`no_longer_applies` when the service closed it), `resolution_source`
(`review`, `owner` or `rule`), `resolution_reason`, `resolution_evidence`
(JSON source), `resolved_by`, `resolved_at`, `correction_record_id`.

| Relationship | Pattern | Meaning |
|---|---|---|
| `CORRECTS` | `Record` → `Record` | `(correction)-[:CORRECTS]->(original)`; also written when a contradiction is resolved `keep_new` |
| `CONTRADICTS` | `Record` → `Record` | `(new)-[:CONTRADICTS {contradiction_id}]->(existing)` |

**Indexes**, created idempotently on first use: the unique constraints on
`Record.id` and `RecordContradiction.id`; the unique constraint
`record_contradiction_open_pair` on `RecordContradiction.open_pair_key`, the
JSON list `[tenant_id, space_id, lower record id, higher record id]` set while
a contradiction is open and removed on resolution, which keeps one open
contradiction per record pair under concurrent writes; a range index on
`Record(tenant_id, space_id, subject_key)`, one on
`RecordContradiction(tenant_id, space_id, state)`, and the full-text index
`record_text_fulltext` over `statement`, `subject` and `attribute`. The dense
search leg computes exact cosine similarity over the space's records
(`vector.similarity.cosine`, Neo4j 5.18+), so it needs no vector index and
other tenants' records cannot crowd a space out.

Records follow the append-only rule: a correction is a new node, and the only
fields that change on an existing record are `status`, `corrected_by` and the
appended `status_history`. Turning records on adds labels and indexes; it
changes no existing node.
