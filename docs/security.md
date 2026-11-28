# Security model

ECHOMANCER is policy-first: it exists to put an auth model, scope enforcement, and
redaction in front of the graph store. This page documents the trust
boundary, token classes, and the safety properties of each surface.

## Trust boundary

Clients never touch Neo4j, Bolt, or the `neo4j-agent-memory` SDK. Every request
enters through the HTTP gateway, which authenticates it, enforces scope, applies
policy, and redacts the response. Clients receive prompt-safe `sections[]`, never
raw storage payloads. `echomancer` is the only service in the stack with graph
credentials.

## Token classes

Six token classes, each least-privilege and compared in **constant time**. Every
value comes from secret-backed deployment config (never git).

| Token | Env | Grants |
|---|---|---|
| Service | `ECHOMANCER_TOKEN` | normal callers: add/search/context over their own scope, and promote their own memories. With records on, also every [`/v1/records` route](#typed-records): write, confirm, reject, correct, list, export and resolve contradictions |
| Read operator | `ECHOMANCER_READ_OPERATOR_TOKEN` | operator **reads**: stats, entity/fact/preference/reasoning inspection, dedup/consolidation dry-runs |
| Write operator | `ECHOMANCER_WRITE_OPERATOR_TOKEN` | operator **writes**: entity/fact/preference adds, community rebuild |
| Export operator | `ECHOMANCER_EXPORT_OPERATOR_TOKEN` | graph **export** |
| Admin operator | `ECHOMANCER_ADMIN_OPERATOR_TOKEN` | **apply** dedup/consolidation, buffer flush, [privacy erasure](#privacy-erasure). It is also the signing key of the dry-run tokens |
| Federation | `ECHOMANCER_FEDERATION_TOKEN` | inbound federated callers only (see below); empty = inbound federation disabled |

Operator classes are separated so a read-only auditor, an apply-capable operator,
and an exporter can hold different credentials. No class includes another: the
admin token is refused on read, write and export routes, and the other way round. The exact operator endpoint set is
registered in `routes/operator.py`; the caller-facing contract is in
[provider-surface.md](provider-surface.md).

## Scope enforcement

Every record carries the six-field scope spine (`tenant_id`, `space_id`,
`agent_id`, `session_id`, `user_id`, `visibility`). The gateway:

- **Isolates by `tenant_id`** — the hard boundary between deployments/businesses.
- **Keys long-term recall by `tenant_id` + `user_id` + `space_id`.** A record
  stamped with a `space_id` is reachable only from that space: search, list,
  context, update and delete by id, and write-time supersession from another
  space never touch it, even under the same tenant and user. Records with no
  `space_id` (event facts, and writes from before spaces were stamped) stay
  visible to every space of their tenant and user. `session_id` is a
  write-side audit tag and never narrows a read. `agent_id` and `visibility`
  do not narrow `/v1/memories/search`, `/v1/memories/list` or the edit routes,
  but `/v1/memory/context` renders a long-term fact only when its stored
  `agent_id`, `visibility` and (where set) `guild_id` / `channel_id` equal the
  request's.
- **Re-checks scope on every deserialized fact** during read assembly (including
  the scope-narrowed dense path), so the item budget only ever sees in-scope
  facts and a cross-scope record can never reach a prompt.

Different business entities run separate deployments with separate tenants and
storage (memory is not merged; see [federation safety](#federation-safety) for consented
sharing).

## Redaction

Redaction runs before anything leaves the gateway:

- Prompt-facing content is redacted; provenance (source ids, internal scope tags)
  is kept **out of the prompt** and available only through audit read paths.
- Export, dedup, and consolidation responses are redacted.
- Identifiers are not secrets. Scope fields (`tenant_id`, `space_id`,
  `agent_id`, `session_id`, `user_id`, `visibility`, `guild_id`,
  `channel_id`) and metadata members named `id`, `*_id`, `*_ids` or `*_uuid`
  skip the opaque-value heuristic (24+ characters mixing letters and digits),
  which would otherwise store them as `[REDACTED]` and leave the record
  unreachable by the scope or filter that wrote it. They still lose explicit
  credential shapes (Bearer, `sk-`, Discord tokens, `KEY=value`); sensitive
  names (`token_id`, `secret_id`) are still redacted whole; `*_key` members
  are not identifiers; and content is redacted as before. Member names are
  never rewritten. Records written before this rule keep their redacted
  scope and stay unreachable.
- Reasoning traces are stored for audit and reuse, but hidden chain-of-thought is
  kept out of prompt recall and out of public/federated memory.

## Review-first operations

Destructive-looking operations are dry-run by default: dedup and consolidation
return a candidate manifest with no side effects unless explicitly applied (with an
admin-operator token). Storage is append-only by default; supersession and dedup
resolve at read time or merge, never delete silently. Two things delete records
outright: `DELETE /v1/memories/{memory_id}`, which removes one memory and is off
unless `ECHOMANCER_MEMORY_EDIT_ENABLED=true`, and the privacy erasure routes
below, which are dry-run by default too.

## Privacy erasure

Two admin-operator routes delete memory for privacy requests. Both are off
unless `ECHOMANCER_SCOPE_PURGE_ENABLED=true` (`403 Scope purge is disabled by
service policy.` otherwise), require `ECHOMANCER_ADMIN_OPERATOR_TOKEN`, reject a
`tenant_id` other than the deployment's, and default to `dry_run=true`, which
returns the exact counts the delete would produce and writes nothing.

- **`POST /v1/scope/purge`** `{tenant_id, space_id?, user_id?, dry_run, request_id?}`
  deletes everything written under one scope. `space_id` and/or `user_id` is
  required: a whole-tenant purge is refused (`422`).
- **`POST /v1/scope/erase`** `{tenant_id, terms: [..], space_id?, dry_run, request_id?}`
  deletes every record in the tenant (or one space) that names a person:
  each term (an email, a full name, an opaque reference the writer stamped
  into metadata) needs at least three letters or digits, at most 20 terms.
  The response carries counts and the `spaces` the matches lived in, never
  the terms.

Both return `{dry_run, counts: {facts, messages, conversations, preferences,
reasoning_traces, reasoning_steps, tool_calls, entities, relations,
communities, identities, facts_restored, records, record_contradictions}}`.

**What goes.** For a purge: every `Fact`, `Message`, `Preference`,
`ReasoningTrace`/`ReasoningStep` (with their `ToolCall`s) whose stored scope
matches, embeddings included since they are node properties. For an erasure:
every such record in the tenant whose text or metadata names a term, plus
facts and messages linked by `MENTIONS`/`EXTRACTED_FROM` to an entity named by
a term, plus extracted facts whose `source_memory_ids` name an erased memory.
Then, for both: the `RELATES` edges the deleted facts contributed; every
`Community` summary of a user the delete touched (derived and rebuildable
with `POST /v1/communities/rebuild`; a summary may restate deleted facts);
`Entity` nodes nothing references any more (a user purge also sweeps that
user's own entity-graph nodes); conversations left empty, and the
`FIRST_MESSAGE`/`NEXT_MESSAGE` chain of a conversation another scope still
shares is rebuilt in timestamp order; SDK `User` identity nodes left with no
relationships. A surviving fact whose every superseder was deleted gets
`valid_to` cleared, because supersession no longer applies to it. Records are
deleted whole; text is never rewritten.

**Typed records** go too, with their status history (it is a property of the
record) and their contradictions. A space purge deletes every `Record` and
`RecordContradiction` of the space. A user purge deletes the records the user
wrote (`created_by`) and those whose status history names the user as having
changed them (`changed_by`, read from the parsed history, not a substring),
the contradictions of any deleted record, and the contradictions the user
resolved. An erasure deletes the records whose statement, subject, attribute,
value, source (URI, quote, author), status history (reasons, actors, cited
sources), metadata or writer names a term, and the contradictions of those
records or whose subject, attribute, reasons, evidence or resolver names one.
A surviving record that pointed at a deleted one (`corrects`, `corrected_by`,
a history `related_id`) keeps the dangling id; reads skip a missing link.

**Matching is exact where it deletes.** Candidates are narrowed in Cypher with
parameterized metadata fragments or lowercase substrings, then re-checked in
the gateway before anything is deleted: the stored top-level
`tenant_id`/`space_id`/`user_id` must equal the selector (a nested caller key
never matches), and an erasure term must match case-insensitively on word
boundaries (`Ann` does not match `Annual`; `jane@acme.com` does not match
`jane@acme.company`; whitespace inside a name matches any whitespace run;
non-ASCII names are matched in decoded metadata too). Every value is a query
parameter. Entities that carry no tenant (SDK-extracted ones, which may be
shared) and entities in a space-confined erasure are only deleted once
nothing else references them.

**Audit.** Each call logs one structured line, `scope purge planned|applied`
or `content erase planned|applied`, with the tenant, the selector (space,
user), `request_id`, and every count. Erasure terms are never logged or
echoed back; pass the privacy-request id as `request_id` to correlate.

**Not covered.** The structured events graph (`/v1/events`: `GraphNode`,
`Event` and the Discord-shaped `Channel`/`Guild` nodes) has no `space_id` and
its own tombstone (`deleted`) semantics; the purge does not touch it.
`MemoryReadAudit` nodes are not written by ECHOMANCER (see `ECHOMANCER_AUDIT_READ`
in [configuration.md](configuration.md)). A purge is several
statements, not one transaction: if one fails, the call errors and running it
again finishes the job (planning re-reads what is left).

## Typed records

`/v1/records` (`ECHOMANCER_RECORDS_ENABLED`, default off; see [records.md](records.md))
takes the service token only: the federation token and the operator tokens
are refused. Records are keyed by `tenant_id` and `space_id`:

- the request scope's tenant must be the deployment's (`403` otherwise);
- every Cypher statement pins both the tenant and the space in its node
  pattern, and every returned row is checked again in the gateway, so a
  record in another tenant or space is never returned or changed, even on a
  Neo4j shared by several deployments. An id outside the scope answers `404`,
  the same as a missing one;
- a contradiction only ever compares records of one space;
- records are never federated: a federated search gets none, and fan-out
  searches never ask peers for them.

Within a space, records are shared by every user and agent of the space;
`user_id` and `agent_id` are stored as who wrote or changed a record. Record
text, quotes, reasons and metadata are redacted before storage and again on
the way out; source URIs, spans, authors, subjects and attributes lose only
explicit credential shapes, so a commit hash or document id in a URI stays
usable. The optional contradiction model check sends the compared records to
`ECHOMANCER_RECORDS_MODEL` and never runs in `ECHOMANCER_LLM_FREE_SPACES`.

**Who may change a record.** The service token is the only check. Any caller
that holds it can write, confirm, reject, correct and export records, and
resolve contradictions, in any space of the deployment's tenant. No operator
token is needed, and none is accepted. `user_id`, `agent_id` and a resolution's
`resolution_source` (`review` or `owner`) are stored as the caller states them;
ECHOMANCER does not verify them. If only a person should confirm records or
resolve contradictions, enforce that in the service in front of ECHOMANCER, or
keep the service token away from callers that should only propose.

## Shared-entity read

`POST /v1/entities/related` (read operator token, `ECHOMANCER_ENTITY_RELATED_ENABLED`,
default off) is the one read that crosses user ids inside a tenant. The entity
graph never merges entities across users; this route joins them at read time on
`Entity.normalized` with fixed, parameterized Cypher (two statements, no LLM
planning, no writes) and every node is pinned to the request tenant, which must
be the instance's. With `user_ids` it returns the names those users share with
any other user id; without, the names under two or more user ids. Each user row
carries its display name, a mention count, a few `RELATES` edges and the newest
mentioning facts as provenance (text and metadata, redacted like every other
outbound payload). Bounds: at most 100 anchor ids, 200 names, 20 users per name,
5 sources and 10 relations per user. Off, the route is not registered, so the
OpenAPI schema is byte-identical to a build without it.

## Model-gateway logging

Every LLM and embedding call goes to the configured LiteLLM proxy
(`LITELLM_BASE_URL`). With `ECHOMANCER_LITELLM_NO_LOG=true` each request body
carries `"no-log": true`, LiteLLM's per-request switch that keeps the prompt
and response out of its logging callbacks and spend logs. It covers ECHOMANCER's own
calls (extraction, routing, recall filter, rerank, sufficiency, graph-QA
planning, query rewrite, community summaries) and the SDK's LLM and embedding
providers. Off (the default), request bodies are unchanged. It complements, not
replaces, proxy-side settings such as `store_prompts_in_spend_logs: false`.

## Graph-QA safety

LLM-planned graph QA is **off by default** (`ECHOMANCER_GRAPHQA_ENABLED=false`). A
multi-tenant deployment typically runs one ECHOMANCER per tenant against a shared
Neo4j with one credential, so a planned query is the only boundary between a
prompt-injected question and another tenant's rows. With the flag off no planner
is wired: `/v1/graph/context` and `include_graph` run only the fixed,
parameterised context queries, and graph-QA fusion is a no-op.

When enabled, natural-language graph questions are planned by an LLM but never
trusted. Three independent layers apply:

1. **Validation** (`graph_query_validation` / `graph_query_rules`). The plan must
   be a single read statement with no comments; `OR`, `XOR`, and `NOT` are
   rejected outside string literals; write and admin clauses (`CREATE`, `MERGE`,
   `SET`, `DELETE`, `REMOVE`, `DETACH`, `FOREACH`, `LOAD CSV`, `USE`, ...),
   procedures (`CALL x.y`), the `apoc`/`db`/`dbms`/`gds` namespaces, and any
   function outside a small allow-list are rejected. **Every node pattern** -
   including re-references of an alias - must be
   `(alias:Label {tenant_id: $tenant_id, ...})` with one label and the tenant
   pinned in the property map (`Entity`/`Fact` also pin `user_id: $user_id`).
   A map predicate cannot be OR-ed, negated, or compared against `false`, which
   a `WHERE` predicate can. Every `RETURN` must project `<alias>.tenant_id AS
   tenant_id` for the node supplying `id`, and a `*tenant_id` column for any
   other node whose properties it returns.
2. **READ transaction.** The plan runs with `routing_=READ`; the server rejects
   any write with `Neo.ClientError.Statement.AccessMode`.
3. **Row tenant filter** (`graph_query_execution`). Rows missing `tenant_id`, or
   with any `*tenant_id` column different from the caller's tenant, are dropped
   before they are stamped with the caller's scope; the drop is logged as counts
   only.

Rejected or failed plans degrade to the fixed context query (or dense-only for
fusion). Clients cannot submit Cypher.

## Federation safety

Federation is off by default in both directions. When enabled:

- **Consent is a required tag.** A memory crosses a boundary only if its metadata
  carries `"shareable": true`; the gateway injects that filter server-side onto
  every federated read and promote scan, regardless of caller filters.
- **Sharing is non-transitive.** Promotion strips `shareable` from the pushed
  copy, so the receiving tenant re-decides its own consent.
- **The federation token class is narrow.** An inbound `ECHOMANCER_FEDERATION_TOKEN`
  caller can reach only search, list, and `promoted_from`-stamped writes — every
  other route returns `403` — and cannot itself name `peers`, so federation
  cannot loop between instances.
- Promotion (push) is review-first (`dry_run=true` by default) and requires the
  normal service token, not an operator class, because callers promote their own
  scope.
