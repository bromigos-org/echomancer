# Memory provider surface

This document records the agreed contract for the `/v1/memories` provider surface and the `/mcp` server, plus the implementation decisions and deviations that fell out of the installed `neo4j-agent-memory` SDK. They were first made against 0.5.0 and rechecked when the pin moved to `neo4j-agent-memory==0.8.0`.

## Auth and scope

- All routes use the existing bearer service token (`ECHOMANCER_TOKEN`).
- Requests carry the existing `MemoryScope` (`tenant_id`, `space_id`, `agent_id`, `session_id`, `user_id`, `visibility`, optional `guild_id`, `channel_id`). Tenant enforcement matches the existing routes: a scope for another tenant is rejected with `403` before the backend runs.
- Scoping semantics: `scope.user_id` and `scope.space_id` (with the tenant) are the filter for search, list, update and delete: a record stamped with another `space_id` is invisible (and `404` for update/delete by id); records with no `space_id` stay visible to their tenant + user. `agent_id` and caller `metadata` are write-side tags stored on records.
- **Federation token class.** `POST /v1/memories`, `POST /v1/memories/search`, and `POST /v1/memories/list` additionally accept `ECHOMANCER_FEDERATION_TOKEN` (constant-time compared like every token class; the empty default disables it). Federated callers get the mandatory `metadata.shareable == true` filter conjunct injected on reads, must carry `metadata.promoted_from` on adds (`403` otherwise), cannot name `peers` in a search (`403`, prevents federation loops), and receive `403` on every other route - including `PATCH`/`DELETE /v1/memories/{memory_id}` and `POST /v1/memories/promote`.

## Endpoints

### `POST /v1/memories` - add

Body: `{scope, messages?: [{role: "user"|"assistant", content}], content?, infer: bool = true, metadata?}`

- `messages` + `infer=true`: extraction-mode add (turn sync). Each message flows through the SDK conversation path (`short_term.add_message`) and the long-term fact add path, producing one durable memory per message.
- `content` + `infer=false`: verbatim add as a durable long-term memory.
- Any other combination (both, neither, `messages` with `infer=false`, `content` with `infer=true`) is a `400`.

Returns `{results: [{memory_id, content, event: "ADD"|"UPDATE"|"NONE", metadata?}]}`.

Memory ids are the SDK `Fact.id` UUIDs persisted as the `id` property on the `Fact` node, so they are stable across reads, updates, and deletes. When the SDK deduplicates an add into an existing fact, the surviving record's id is returned with `event: "UPDATE"`. If an SDK result ever lacks an id, the gateway falls back to a parameterized lookup query keyed on the written triple and scope fragments; if that also fails the request errors rather than returning an id-less result.

**Ingest-time fact extraction** (`ECHOMANCER_FACT_EXTRACTION_ENABLED`, code default `false`; the shipped `configs/default.yaml` turns it on). With the flag on, each extraction-mode add additionally makes one structured-output LLM call (`ECHOMANCER_FACT_EXTRACTION_MODEL`, default empty meaning `ECHOMANCER_LLM`) that decomposes the new turns into EMem-style memory units: short, self-contained, entity-normalized statements with never-invented `event_date`s, prompt version `edu-v2.0`. The last `ECHOMANCER_FACT_EXTRACTION_CONTEXT_TURNS` (default 10) turns of the scope's session ride along as reference-resolution context and are never re-extracted; relative dates resolve against the caller's `metadata.session_date` when present, else the ingest date. Each valid unit is written as an ordinary `Fact` with predicate `fact`, the scope subject, its own embedding, and metadata `{extracted: true, extraction_version, extraction_model, event_date?, entities, source_memory_ids, source_turn_ids}` merged over the caller metadata and scope tags (`event_date` is omitted when the model could not resolve one). The verbatim `said_*` facts are still written, and extracted-fact writes bypass the SDK's write-time dedup with a direct parameterized `CREATE` - append-only, because a silently swallowed distinct dated event is a lost answer. The response is contract-additive: extracted units are appended to `results` after the verbatim results, each with its own `memory_id` and `event: "ADD"`. Extraction is strictly additive - any LLM, schema, or write failure logs a structured warning and the add succeeds with the verbatim facts exactly as with the flag off; invalid units are dropped individually, never the batch. The same extraction step runs on `POST /v1/messages` writes (which keep their `{accepted}` response shape), and `infer=false` verbatim adds are never extracted. By default (`ECHOMANCER_FACT_EXTRACTION_MODE=sync`) the extraction call runs inside the write request; with `ECHOMANCER_FACT_EXTRACTION_MODE=background` the request returns immediately after the verbatim writes - the response then carries only the verbatim results, exactly as with extraction disabled - and the extraction call plus the extracted-fact writes run on an in-process asyncio queue bounded by `ECHOMANCER_FACT_EXTRACTION_MAX_CONCURRENCY` (default 2) concurrent tasks and `ECHOMANCER_FACT_EXTRACTION_MAX_PENDING` (default 200) pending jobs. The background job re-reads the session context window at processing time, excluding the just-written verbatim facts by id so a turn pair is never its own context; an in-process pending-source guard skips a duplicate enqueue for the same `source_memory_ids` (source ids are freshly minted UUIDs per add, so duplicates cannot recur across restarts and no graph existence check is spent on the hot path). On queue overflow the extraction is dropped with a structured warning - never backpressure for ingestion - and on app shutdown pending jobs get a bounded 10s drain window before remaining tasks are cancelled. All these settings surface in `/v1/diagnostics`, whose response also gains an `extraction_queue` block with the mode, bounds, current queue depth, and processed/failed/dropped counters.

### `POST /v1/memories/search`

Body: `{scope, query, filters?: FilterDSL, limit: int = 8, min_score?: float, peers?: [str] = []}`

Returns `{results: [{memory_id, content, score, metadata, created_at, updated_at}]}`, relevance-ranked by the SDK's vector similarity over long-term memories, scope-filtered, filter-evaluated, and redacted like other outbound payloads.

With `ECHOMANCER_HYBRID_RETRIEVAL_ENABLED` on (default `false`), a BM25 full-text search (`db.index.fulltext.queryNodes` over the gateway-owned `fact_object_fulltext` index on `Fact.object`, created idempotently on first use) runs beside the vector search, narrowed by the same parameterized tenant/user metadata fragments as the other provider reads; the two candidate rankings are fused with Reciprocal Rank Fusion (k=60, dedupe by `memory_id` keeping the dense record), and everything downstream - scope re-check, FilterDSL, `min_score` against the vector score only, recall filter, `limit` cap - is unchanged. The response contract keeps `score` as the vector similarity when the dense ranking saw the record; a hit that fused in through the lexical leg alone returns `score: 0.0` (RRF rank, not similarity, admitted it - which also means `min_score` filters it out when set). User query text is Lucene-sanitized (special characters escaped, boolean operator words defused) so it can never inject full-text query syntax, and any full-text index or query failure logs a structured warning and degrades to dense-only retrieval - the read never fails because of the lexical leg. The same hybrid fusion runs inside `/v1/memory/context` long-term fact assembly. The flag is the global toggle: with adaptive routing on, as in `configs/default.yaml`, a routed request applies this feature on the routes listed under adaptive routing below, whatever this flag says.

With `ECHOMANCER_RECALL_FILTER_ENABLED` on (default `false`), one `ECHOMANCER_LLM` call screens the top `ECHOMANCER_RECALL_FILTER_CANDIDATES` (default 30) scope/filter/score-passing candidates against the query and keeps only those that could help answer it, preserving rank order and the `limit` cap. The filter can only remove or keep candidates - it never adds any, so scope enforcement is untouched - and a failed call or an empty selection degrades to the unfiltered ranking with a structured warning (`candidates_in`/`kept` counts are logged on success). The same filter runs inside `/v1/memory/context` long-term fact assembly. For a federated search (`peers` named), the backend skips its local pass and the route applies the filter once over the merged local+remote result set (remote results are already shareable-only), keeping the budget at one LLM call per request.

With `ECHOMANCER_READ_SUPERSESSION_ENABLED` on (default `false`), a deterministic newest-wins pass runs after ranking (and after the recall filter) but before the `limit`/`max_items` cut, in both `/v1/memories/search` and `/v1/memory/context` long-term fact assembly. Two facts occupy the same slot when they share a normalized `subject` and either the same normalized `predicate` (typed facts, the freshness-paper `subject+predicate` slot) or the same normalized first entity (`metadata.entities[0]`) for extracted `fact`-predicate memories - which all share the scope subject and `fact` predicate, so the first entity is the cheapest defensible discriminator. Within a slot the newest fact wins, ordered by `event_date` metadata when both carry it, else `created_at` (compared as ISO-8601 strings); older same-slot facts are dropped from the returned set and a structured count is logged. The rule is conservative: verbatim `memory` and turn `said_*` facts never carry a slot (raw conversation, not knowledge), an extracted fact with no entity is never superseded, and ties or incomparable timestamps keep both - it never drops a fact that might be independent information. Nothing is mutated or deleted: storage stays append-only and supersession is a read-time projection only (freshness paper arXiv 2606.01435, deterministic newest-wins beats LLM/bi-temporal invalidation on FactConsolidation).

`/v1/memory/context` gains two additive, evidence-grounded abstention aids (both default off, ECHOMANCER is the memory service not the answering model). With `ECHOMANCER_ABSTENTION_PROMPT_ENABLED` on, assembly prepends a leading section `{source: "instructions", content: "Answer only from the memories below; if they do not contain the answer, say you don't know."}` - additive to `sections`, existing sections and their order are unchanged, so section parsing stays intact (AbstentionBench arXiv 2506.09038). With `ECHOMANCER_SUFFICIENCY_CHECK_ENABLED` on and a query present, one `ECHOMANCER_SUFFICIENCY_MODEL` (default empty meaning `ECHOMANCER_LLM`) structured-output call judges whether the assembled context can answer the query and the response gains a `sufficiency` block `{assessed: bool, sufficient: bool, reason?: str}` (Sufficient Context arXiv 2411.06037). The block is absent when the flag is off or the query is empty; any LLM, transport, or parse failure degrades to `{assessed: false, sufficient: false}` and never blocks or fails the context response.

With `ECHOMANCER_FACT_VERBATIM_EXPANSION_ENABLED` on (default `false`), `/v1/memory/context` long-term fact assembly performs facts-to-verbatim multi-granularity expansion: after the ranked facts are recall-filtered, superseded, and cut to `max_items`, the highest-ranked extracted `fact`-predicate memories (rank order, at most `ECHOMANCER_FACT_VERBATIM_EXPANSION_MAX`, default 5) have the verbatim turns named by their `metadata.source_memory_ids` fetched in one batched, parameterized Cypher lookup (`LOOKUP_MEMORIES_BY_IDS_CYPHER`, scope narrowed in-query by the same metadata fragments the ranked read uses) and rendered as an indented `  quote: <turn text>` line beneath the compact fact line - matching on the precise atomic fact (high precision) while assembling the raw text's nuance the atomization drops (EverMemOS facts->episodes). The addition is scope-safe: every fetched row is re-checked against the request scope (`_fact_matches_scope`, the same predicate the ranked read applies) and a cross-scope turn is dropped, never rendered. Dedupe is two-sided: a source id that is already independently a ranked fact in the result set is not looked up or double-rendered, and a verbatim turn shared by two expanded facts renders once. It is strictly additive - `sections` shape and order are unchanged, the compact fact line is untouched - and degrades to the compact fact alone when a fact has no `source_memory_ids`, the lookup returns nothing, or the lookup fails (structured warning); a structured info log records the expanded-fact count. With the flag off the output is byte-identical and no lookup runs. The flag is the global toggle: with adaptive routing on, as in `configs/default.yaml`, a routed request applies this feature on the routes listed under adaptive routing below, whatever this flag says.

With `ECHOMANCER_GRAPHQA_FUSION_ENABLED` on (default `false`) and a query present, `/v1/memory/context` long-term fact assembly runs a parallel graph-QA fusion route: the existing LLM-planned, validation-gated (`SafeGraphQueryValidator`), scope-safe, read-only graph-QA path (the same `graph_store.get_context` planning+validation+execution used by `/v1/graph/context`) runs concurrently (`asyncio.gather`) with dense long-term retrieval, and its derived nodes are unioned into the fact candidate set before the recall filter, supersession, and the `max_items` cut. This is the Mnemis dual-route technique (arXiv 2602.15313): a graph *traversal* route (entity→relationship→answer) fused with the vector route to recover the chain of intermediate facts multi-hop questions need, which lexical/dense matching displaces. It is distinct from the per-request `include_graph` flag, which renders a separate `graph` section rather than fusing into the ranked facts. Each graph node becomes a verbatim-predicate candidate rendered as a uniform dated line, so read-time supersession never claims a slot for it; a node already present in the dense results (same memory id or same rendered line) is deduped, never double-added. The route is bounded by `ECHOMANCER_GRAPHQA_FUSION_TIMEOUT_SECONDS` (default `20.0`) via `asyncio.wait_for`, and any planner/execution failure (`OpenAIError`, `Neo4jError`, `OSError`, `RuntimeError`, `ValidationError`), validation rejection, or timeout logs a structured warning and degrades to dense-only - the context request never fails on the graph leg. With the flag off no graph route runs and the output is dense-only. The planner requires `ECHOMANCER_LLM` set to a model capable of generating valid scoped Cypher plans. The entity/relationship edges this route traverses for multi-hop questions exist only when memories were ingested with `ECHOMANCER_ENTITY_GRAPH_ENABLED` on (see Storage model below); without it the graph holds only conversation structure and the traversal returns nothing.

The federation extension is contract-additive; existing clients are unaffected:

- `peers` names federation peers to fan the same query out to (each must exist in `ECHOMANCER_PEERS` - `400` otherwise - and allow `pull` - `403` otherwise). The remote query maps `scope.tenant_id` to the peer's `remote_tenant_id`, keeps `user_id`, and never forwards `peers`, so fan-out is not transitive. Per-peer timeout is ~10s.
- When `peers` is non-empty, local and remote results merge by score descending (missing scores sort as 0), capped at `limit`, and every result gains `origin: "local" | "<peer name>"`. `origin` is omitted for plain non-federated searches.
- A failed, timed-out, or token-less peer never causes a 5xx; it is reported in `peer_errors: [{peer, error}]` (omitted when empty).

### `POST /v1/memories/list`

Body: `{scope, filters?: FilterDSL, page: int = 1, page_size: int = 50}`

Returns `{results: [...], total, page, page_size}` with deterministic ordering: `created_at` descending, then `id` ascending as a tiebreaker.

### `POST /v1/memories/promote`

Body: `{peer, scope, filters?: FilterDSL, limit: int = 50 (max 200), dry_run: bool = true}`

Pushes the caller's shareable memories to a federation peer. The peer must exist (`400`) and allow `push` (`403`). Candidates come from the same list internals as `/v1/memories/list`, using the caller's scope plus the mandatory `metadata.shareable == true` conjunct - unshared memories can never be promoted, regardless of caller filters.

- `dry_run=true` (the default - review-first, matching the dedup/consolidation posture) returns `{peer, count, dry_run, candidates: [{memory_id, content, metadata}]}` with no side effects.
- `dry_run=false` posts each candidate to the peer's `/v1/memories` as a verbatim add (`content` + `infer=false`) with `Authorization: Bearer <ECHOMANCER_PEER_<NAME>_TOKEN>`, scope `{tenant_id: <peer remote_tenant_id>, space_id: "federation", agent_id: "echomancer:<local tenant>", session_id: "promote", user_id: <same>, visibility: "private_user"}`, redaction applied to outbound content and metadata, and provenance metadata `{promoted_from: <local tenant>, source_memory_id, promoted_at}` merged in (`shareable` is stripped so sharing is never transitive). Returns a manifest `{peer, count, dry_run, promoted: [{source_memory_id, peer_memory_id, event}], failed: [{source_memory_id, error}]}`; partial failure is tolerated and reported per memory. Pushes use bounded concurrency (4) with a ~15s per-call timeout. A missing outbound peer token is a `503`.

Auth decision: the route requires the normal service token (`ECHOMANCER_TOKEN`), because callers promote their own scope; operator token classes and the federation token are not accepted (`403`).

### `PATCH /v1/memories/{memory_id}`

Body: `{scope, content?, metadata?}` -> `{memory_id, content, event: "UPDATE"}`. At least one of `content`/`metadata` is required (`400` otherwise). Metadata merges over the stored metadata; scope tags on the record cannot be overwritten by the caller.

### `DELETE /v1/memories/{memory_id}`

Body: `{scope}` -> `{memory_id, event: "DELETE"}`.

Both edit routes verify that the memory belongs to the request scope (tenant, `user_id` and `space_id`) before touching it and answer `404 memory not found in scope` otherwise - the same answer for "missing" and "owned by someone else", so cross-scope existence never leaks. Both are gated behind `ECHOMANCER_MEMORY_EDIT_ENABLED` (default `false`); while disabled they return `403` with `Memory editing is disabled by service policy.`. Every applied edit emits a structured audit log entry (`memory update applied` / `memory delete applied`) with tenant, agent, user, and memory id.

## Point-in-time and LLM-free reads

Three additive request fields, each absent from a serialized request at its
default, so existing clients are byte-identical:

- **`as_of`** (ISO-8601 with an offset) on `POST /v1/memories/search`,
  `/v1/memories/list` and `/v1/memory/context`. The read sees a memory only if
  it was observed at or before `as_of`: its `metadata.observed_at` when the
  writer supplied one (a back-loading client writes years after the fact),
  else its `created_at`. A memory with no readable time is invisible (fail
  closed); a naive timestamp is a `400`. Every candidate leg (dense, BM25, the
  SDK fallback, the recency fallback, facts-to-verbatim expansion, a federated
  merge) is filtered in the gateway before the recall filter, supersession
  and the budget, so read-time newest-wins only compares memories visible
  then. The dense leg always takes the scope-narrowed vector query in an
  as-of variant (`observed_at_epoch`, else `created_at`, `<= $as_of_epoch`),
  so an old moment still fills its budget. Legs that walk structure built
  from memories that may postdate `as_of` do not run: graph-QA fusion,
  entity and bridge traversal, knowledge-update recency injection, the
  write-time `valid_to` filter (stamped when a later fact is written) and
  community summaries. `/v1/memory/context` with `as_of` requires
  `include_short_term`, `include_reasoning` and `include_graph` false
  (`400` otherwise): those sections are not point-in-time.
  (`echomancer/point_in_time.py`.)
- **`use_llm: false`** on search and context: no model call runs for the
  request - no router classification (the global flags apply), recall
  filter, rerank, sufficiency check, graph-QA planner, bridge namer or query
  rewrite. Context with `include_graph` true is a `400` (the graph section
  plans its Cypher with a model). Embeddings still run (the configured
  `ECHOMANCER_EMBEDDING`). `ECHOMANCER_LLM_FREE_SPACES` forces this for every read in
  the listed spaces and refuses their extraction-mode writes.
- **`append_only: true`** on a verbatim add (`content`, `infer: false`): a
  direct parameterized `CREATE` instead of the SDK's `add_fact`, whose
  write-time dedup merges a new fact into a same-subject, same-predicate fact
  at cosine >= 0.95 and returns the old record - which silently drops a
  distinct dated event that reads like an earlier one. The node also carries
  `observed_at_epoch` from `metadata.observed_at` for the as-of queries.

## Filter DSL

mem0-v2-style JSON:

- Logical: `{"AND": [...]}`, `{"OR": [...]}`, `{"NOT": {...}}`. A leaf object with several fields is an implicit `AND`; a field with several operators is an implicit `AND` of those operators.
- Leaf: `{"field": value}` (implicit `eq`) or `{"field": {"op": value}}`.
- Operators: `eq`, `ne`, `gt`, `gte`, `lt`, `lte`, `in`, `contains`, `icontains`.
- Fields: `user_id`, `agent_id`, `created_at`, `metadata.<key>`.
- Unknown fields or operators are rejected with `400`. `created_at` values must be ISO-8601 timestamps and do not accept `contains`/`icontains`; `gt`/`gte`/`lt`/`lte` on metadata fields expect numbers.

The parser (`echomancer/memory_filters.py`) validates the DSL into a typed tree and enforces it in two phases, following the `graph_query_validation.py` philosophy that the validator, not the query author, is the enforcement boundary:

1. **Parameterized Cypher narrowing.** The tree is translated into a `WHERE` fragment; every value is bound as a query parameter - values are never string-interpolated into Cypher. Because record metadata is stored by the SDK as a JSON string property, metadata conditions narrow via `CONTAINS` on parameterized JSON fragments. The translation is polarity-aware: a fragment is only emitted where it is provably a superset of the true matches (or exact, for `created_at` property comparisons, which is why they may appear under `NOT`). Anything not provably safe degrades to `true` rather than risking a wrong exclusion.
2. **Exact in-gateway evaluation.** Every row that survives narrowing is re-checked against the full DSL semantics on the deserialized record before it can leave the service. This phase is authoritative.

## Typed records

Behind `ECHOMANCER_RECORDS_ENABLED` (default `false`). Off, none of these routes
is registered (`404`, absent from `/openapi.json`) and search and context
responses are byte-identical. The [company records guide](records.md) explains
the model; [data-model.md](data-model.md#typed-records) the storage.

**Auth and scope.** Every route takes the normal service token
(`ECHOMANCER_TOKEN`); the federation token and the operator tokens are refused.
Every body carries the usual `scope`. A scope for another tenant is a `403`
before the backend runs. Records are keyed by the scope's `tenant_id` and
`space_id`: an id from another tenant or space answers `404 record not found
in scope`, the same as a missing one. `user_id` and `agent_id` are recorded as
who wrote or changed a record and never narrow a read.

**Errors.** `422` for a body the contract refuses (no `source`, a blank
`source.quote` or `source.uri`, a timestamp without an offset, `valid_to` not
after `valid_from`, `status: "corrected"` on the status route); `400` for a
request the rules refuse (a correction whose merged validity is inverted;
`close_existing` without a later `valid_from` on the new record); `404` for an
id outside the scope; `409` when the record's or contradiction's state no
longer allows the change (a final status, an already corrected record, an
already resolved contradiction, or a concurrent change).

Times (`valid_from`, `valid_to`, `valid_at`, `as_of`, `source.captured_at`) are
a date (`2026-11-01`, midnight UTC) or an ISO-8601 timestamp with an offset.

### `POST /v1/records` - create

Body: `{scope, kind, subject, attribute?, statement, value?: {value, unit?, period?}, source: {uri, quote, span?, author?, captured_at?}, valid_from?, valid_to?, status: "proposed"|"confirmed" = "proposed", reason?, metadata?}`

Returns `{record, contradictions: [...]}`. `record` is the stored record:
`{record_id, space_id, kind, subject, attribute, statement, value, source,
valid_from, valid_to, status, corrects, corrected_by, status_history: [{status,
previous, changed_at, changed_by, agent_id, reason, source, related_id}],
created_at, created_by, agent_id, metadata, open_contradictions: [ids]}`.
`contradictions` lists those this write opened. The statement, the quote, the
reasons and the metadata are redacted before storage; the URI, span, author,
subject and attribute lose only explicit credential shapes (a commit hash in a
URI survives).

### `POST /v1/records/get`

Body: `{scope, record_id}` -> `{record, chain, contradictions}`. `chain` is the
correction chain through the record, oldest first, without the record itself;
`contradictions` are all of its contradictions, open and resolved.

### `POST /v1/records/list`

Body: `{scope, subject?, kind?, attribute?, status?: [..], include_history = false, valid_at?, as_of?, page = 1, page_size = 50 (max 200)}`

Returns `{results, total, page, page_size}`, newest first. With no `status`,
the current records (`proposed` and `confirmed`), or every status with
`include_history`. `subject` and `attribute` match case- and
space-insensitively. `valid_at` keeps records whose validity covers that
moment. `as_of` keeps records written by then and reports the status each had
then, read from its history. Like `/v1/memories/list`, a request scans at most
2000 records of the space; `total` is exact within that window.

### `POST /v1/records/{record_id}/status`

Body: `{scope, status: "confirmed"|"rejected", reason, source?}` -> `{record, contradictions}`.
Allowed: `proposed -> confirmed | rejected`, `confirmed -> rejected`. The
change is appended to `status_history` with the caller's `user_id` and
`agent_id`, the reason and the optional source. The write is a compare-and-set
on the status read, so two concurrent changes cannot both apply. Confirming
runs the contradiction check against the space's confirmed records.

### `POST /v1/records/{record_id}/correct`

Body: `{scope, source, reason, statement?, attribute?, value?, valid_from?, valid_to?, status: "proposed"|"confirmed" = "confirmed"}` -> `{corrected, record, contradictions}`.

Writes a new record with `corrects` set to the original and the fields given,
the rest copied from the original. In the same transaction the original moves
to `corrected` (with `corrected_by` and a history entry citing the
correction's source) only if its status is still the one read; otherwise
nothing is written and the answer is `409`. The original's text, value and
source are never changed. The new record is checked for contradictions.

### `POST /v1/records/contradictions/list`

Body: `{scope, state?: ["open"|"resolved"], subject?, record_id?, page, page_size}` -> `{results, total, page, page_size}`.
With no `state`, open contradictions. Each item is `{contradiction_id,
space_id, kind: "time_varying"|"fixed", state, subject, record_kind,
attribute, existing_record_id, new_record_id, detected_by: "rule"|"model",
reason, created_at, outcome, resolution_source, resolution_reason,
resolution_evidence, resolved_by, resolved_at, correction_record_id}`.

**Detection.** On create, on confirm and on correct, the record is compared
with the confirmed records of the same space, subject and kind. The rule
opens a contradiction when both name the same `attribute` and value `period`,
their validity overlaps (half-open intervals, a missing bound is open), and
their values differ (numbers numerically, text case- and space-insensitively,
the unit included). A pair gets at most one open contradiction, enforced by a
unique `open_pair_key` and a `MERGE`, and every write commits before its check
reads, so concurrent conflicting writes are never both missed (see
[records.md](records.md#concurrent-writes)). With
`ECHOMANCER_RECORDS_MODEL_CHECK_ENABLED`, pairs the rule cannot decide (either
record lacks an attribute, or a value under a shared attribute) and whose
validity overlaps are judged by one structured-output call
(`ECHOMANCER_RECORDS_MODEL`, at most 10 pairs per write); the call can only open
contradictions (`detected_by: "model"`), is skipped in
`ECHOMANCER_LLM_FREE_SPACES`, and any failure leaves the rule's result. `kind`
defaults by record kind: decisions, commitments, policies and metrics without
a period are `time_varying`; experiment results, metrics for a period and
facts are `fixed`. The model check may set it.

### `POST /v1/records/contradictions/{contradiction_id}/resolve`

Body: `{scope, outcome: "keep_existing"|"keep_new"|"keep_both"|"close_existing", reason, resolution_source: "review"|"owner" = "review", evidence?}`
-> `{contradiction, existing_record, new_record, correction?}`.

- `keep_existing`: a current new record becomes `rejected`.
- `keep_new`: a current existing record becomes `corrected` with
  `corrected_by` = the new record (and a `CORRECTS` edge); a proposed new
  record becomes `confirmed`. `409` if the new record is no longer current.
- `close_existing`: writes a correction of the existing record whose
  `valid_to` is the new record's `valid_from`, citing `evidence` or else the
  new record's source; returned as `correction`. `400` unless the new record
  has a `valid_from` after the existing one's; `409` if the existing record
  is no longer current.
- `keep_both`: no record changes.

`no_longer_applies` and `resolution_source: "rule"` are refused here (`422`):
the service sets them when it closes a contradiction because one of its records
was rejected or corrected (by any route, including another resolution), with
the change as the `resolution_reason` and its author as `resolved_by`.

A contradiction resolves once (`409` after). Status changes made by a
resolution carry the contradiction id in `related_id`.

### `POST /v1/records/export`

Body: `{scope, subject, as_of?}` -> `{subject, filename, markdown, records}`.
One Markdown file of the subject's confirmed records (as of `as_of` when
given), grouped by kind, each with its value, validity, quoted source and
record id, followed by the subject's open contradictions. `filename` is a
slug of the subject plus `.md`.

### Records in search and context

With records on, two additive request fields, omitted from a serialized
request at their defaults:

- `include_records` (default `true`) on `POST /v1/memories/search` and
  `POST /v1/memory/context`.
- `include_record_history` (default `false`): also return corrected and
  rejected records.

Search answers gain `records: [record, ...]` (omitted when empty): the scope
space's records matching the query, at most `limit`, ranked by reciprocal rank
fusion of exact cosine similarity over the space's record embeddings and
BM25 over `record_text_fulltext` (Lucene-sanitized like the memory lexical
leg). Context gains a `records` section, at most `max_items` lines, each
`[status] kind | subject | attribute: statement (value: ...) [valid from to
to] -- source: "quote" (uri, span, by author) [record id]`, with `, disputed`
after the status when the record has an open contradiction; its `facts` carry
the structured records. `as_of` applies: a record written later is invisible
and each record shows the status it had then. `use_llm: false` makes no model
call here either (the query embedding still runs). Each search leg, and the
records step as a whole, degrades to nothing on a store error, so a read never
fails because of records.

A federated caller never gets records, and a fan-out search sends neither
field to a peer; local records stay in the merged answer.

## Storage model and SDK notes

Provider memories are SDK long-term `Fact` nodes:

- Verbatim adds use the predicate `memory`; turn-sync adds use `said_user` / `said_assistant`, matching the existing `/v1/messages` write path.
- Scope fields are write-side tags inside the fact's metadata JSON, alongside caller metadata (redacted before storage).
- `created_at` is a real node property set by the SDK; list ordering and `created_at` filters use it directly.

### Entity-relationship graph (`ECHOMANCER_ENTITY_GRAPH_ENABLED`)

With the flag on, each extracted `fact` unit additionally materializes a traversable knowledge graph next to its `Fact` node (HippoRAG-2 / Graphiti):

- `(:Entity {id, tenant_id, user_id, normalized, name})` - one node per named entity, MERGEd on `(tenant_id, user_id, normalized)` where `normalized` is the case-folded, whitespace-collapsed name; a portable composite range index (`entity_scope_key`) backs the dedup MERGE. Entities are never merged across tenants or users - scope isolation is in the MERGE key and the deterministic id `tenant:<tenant_id>:user:<user_id>:entity:<normalized>`.
- `(:Fact)-[:MENTIONS]->(:Entity)` - links each extracted fact to the entities it names (the union of the unit's `entities` and any relation endpoints, so no edge dangles).
- `(:Entity)-[:RELATES {relation, fact_id, event_date}]->(:Entity)` - one directed edge per extracted `(head, relation, tail)` triple; `fact_id` in the MERGE key keeps one edge per relation per fact for provenance, and `event_date` carries the fact's date. Self-loops, blank triples, and triples whose endpoints are not among the fact's entities are dropped.
- Extracted `Fact` nodes also carry top-level `tenant_id` / `user_id` properties (the SDK ignores them and all fact reads still narrow by metadata), so the graph-QA validator can scope `Fact` aliases by parameter the same way it scopes `Entity`.
- The graph-QA planner's schema guide and `SafeGraphQueryValidator` allow `Entity` / `Fact` labels and `MENTIONS` / `RELATES` relationships (read-only, and every `Entity`/`Fact` alias must be scoped by both `tenant_id = $tenant_id` and `user_id = $user_id`), so `ECHOMANCER_GRAPHQA_FUSION_ENABLED` traversal contributes multi-hop bridge answers.

## Deviations from an "ideal" provider backend

These are consequences of the installed SDK and are the closest safe equivalents:

1. **No SDK update/delete for single memories.** `neo4j-agent-memory` (0.5.0 through the pinned 0.8.0) exposes no per-fact update or delete API. Update and delete are implemented as gateway-owned, parameterized Cypher (`SET .../coalesce` and `MATCH ... DETACH DELETE`) executed through the SDK client's graph write handle after the scope-ownership check. Ids are preserved across updates. If the SDK client exposes no graph write surface, the routes answer `501 capability_unavailable`. Note that `client.graph` (0.5.0, still in 0.8.0) is a deprecation proxy that exposes `execute_write` only through dynamic `__getattr__` delegation, which the runtime-protocol `isinstance` check cannot see on Python 3.12+ (it resolves members with `inspect.getattr_static`); the write-handle acquisition therefore falls back to a duck-typed `execute_write` check so update/delete ride the same driver/session the read routes use instead of returning a spurious `501`.
2. **Embedding refresh on content update.** Content updates re-embed through the SDK client's embedder when available so semantic search stays correct; if no embedder is reachable the previous embedding is left in place (the memory stays findable, possibly with slightly stale ranking) rather than being dropped from the vector index.
3. **Extraction-mode adds are the turn-sync path.** The SDK has entity/relation extraction but no separate fact-extraction batch API; `messages` + `infer=true` therefore rides the same short-term + long-term path as `/v1/messages`, with entity/relation extraction governed by the existing `ECHOMANCER_EXTRACT_*` flags (off by default). `event: "NONE"` is reserved in the response schema but not currently emitted.
4. **List scan cap.** Because metadata lives in a JSON string, exact filtering happens in the gateway after Cypher narrowing; list pagination therefore scans at most 2000 scoped rows per request (newest first) before paging. `total` is exact within that window.
5. **Search candidate pool.** Search fetches up to 100 vector candidates from the SDK before scope/filter/score pruning, so heavily filtered queries can return fewer than `limit` results even when older matches exist.
6. **Scores.** `score` is the SDK vector similarity surfaced by `search_facts`, clamped to `[0, 1]`. `min_score` is applied after scope and filter checks.
7. **SDK entity resolution is off on purpose.** From 0.7 the SDK resolves extracted entity mentions against stored entities on ingest by default (merging nodes, keeping alias lists, opening pending `SAME_AS` edges), and its `connect()` runs one-time backfills over existing `RELATED_TO` edges and `:Entity` lookup keys and creates new resolution and ontology indexes. ECHOMANCER keeps the pre-0.7 write behaviour until a separate, tested change turns resolution on: `build_memory_settings` sets `ResolutionConfig(resolve_on_ingest=False)` and `SchemaConfig(backfill_relation_types=False)` explicitly, and `PinnedSchemaManager` skips the schema objects the SDK added after 0.5.0 (`SDK_SCHEMA_ADDED_AFTER_0_5` in `sdk_client.py`), so connecting leaves the graph on the 0.5.0 schema. `tests/test_sdk_write_behaviour.py` and the Neo4j test `tests/test_sdk_schema_neo4j.py` pin all three.

## MCP server

The server is off by default. What it needs before it is switched on (MCP 2026-07-28: OAuth instead of the static bearer, a Server Card, tool annotations, DNS-rebinding protection) is in [mcp-2026-07-28.md](mcp-2026-07-28.md).

- Official `mcp` Python SDK, streamable-HTTP transport, mounted in the FastAPI app at `/mcp`.
- Feature-flagged by `ECHOMANCER_MCP_ENABLED` (default `false`); requires the same bearer token, enforced by an ASGI wrapper in front of the MCP transport. DNS-rebinding protection in the MCP transport is disabled because ECHOMANCER terminates auth itself and is meant to be served under the deployment's own hostname behind a reverse proxy.
- Exactly eight tools:
  - `add_memory(content, user_id, metadata?, infer=false)` - `infer=true` routes the content through the extraction-mode add as a user message.
  - `search_memory(query, user_id, limit=8)`
  - `get_context(query, user_id, max_items=8)` - wraps the existing combined memory-context assembly.
  - `list_memories(user_id, page=1)`
  - `delete_memory(memory_id, user_id)` - honors `ECHOMANCER_MEMORY_EDIT_ENABLED`.
  - `get_status()` - service readiness plus redacted backend diagnostics.
  - `memory_export(user_id, format="echomancer-jsonl", limit=1000)` - the user's memories as one JSON Lines string in `content` ([portability.md](portability.md#over-mcp)).
  - `memory_import(content, user_id, format="echomancer-jsonl", source="mcp", dry_run=true)` - a JSON Lines string back into the user's scope; a dry run unless `dry_run=false`.
- No records tools: [typed records](#typed-records) are HTTP only. With `ECHOMANCER_RECORDS_ENABLED` on, `search_memory` and `get_context` carry the `mcp` space's matching records like any search or context call.
- Tools construct the scope server-side: tenant from settings, `space_id="mcp"`, `agent_id` from `ECHOMANCER_MCP_AGENT_ID` (default `mcp-client`), `session_id="mcp:<user_id>"`, visibility `private_user`. The module stays thin; all logic lives in the backend layer shared with the HTTP routes.

## Settings added by this surface

This section explains how each setting behaves on this surface. Defaults and the full list live in [configuration.md](configuration.md). Each `default` below is the code default. The shipped default configuration (`configs/default.yaml`, loaded automatically when `ECHOMANCER_CONFIG_FILE` is unset) turns on `ECHOMANCER_FACT_EXTRACTION_ENABLED`, `ECHOMANCER_ENTITY_GRAPH_ENABLED`, `ECHOMANCER_ADAPTIVE_ROUTING_ENABLED` and `ECHOMANCER_CHAIN_OF_NOTE_ENABLED`.


- `ECHOMANCER_RECALL_FILTER_ENABLED` (default `false`) - post-retrieval LLM recall filter over long-term candidates in `/v1/memories/search` and `/v1/memory/context`.
- `ECHOMANCER_RECALL_FILTER_CANDIDATES` (default `30`) - how many top-ranked candidates go to the filter call.
- `ECHOMANCER_HYBRID_RETRIEVAL_ENABLED` (default `false`) - BM25 full-text search fused with the vector ranking via RRF (k=60) in `/v1/memories/search` and `/v1/memory/context`. With adaptive routing on, the route decides instead of this flag.
- `ECHOMANCER_SCOPED_DENSE_RETRIEVAL_ENABLED` (default `false`) - dense candidates come from a scope-narrowed vector query (over-fetch `fact_embedding_idx` by `ECHOMANCER_DENSE_SCOPE_POOL` nearest neighbours, filter to tenant/user in-query, keep the top 100) instead of the SDK's global ranking, so other scopes' near-duplicate facts cannot crowd the requesting scope out of the candidate pool in multi-user stores; embedder or vector-query failures degrade to the SDK ranking with a structured warning.
- `ECHOMANCER_DENSE_SCOPE_POOL` (default `4000`) - how many nearest neighbours the scoped dense query over-fetches before scope narrowing.
- `ECHOMANCER_READ_SUPERSESSION_ENABLED` (default `false`) - deterministic read-time newest-wins over same-slot facts in `/v1/memories/search` and `/v1/memory/context`; append-only storage is never mutated.
- `ECHOMANCER_SUFFICIENCY_CHECK_ENABLED` (default `false`) - adds an additive `sufficiency` block to the `/v1/memory/context` response via one autorater call; failures degrade to `assessed: false`.
- `ECHOMANCER_SUFFICIENCY_MODEL` (default empty = `ECHOMANCER_LLM`) - the LiteLLM model for the sufficiency autorater call.
- `ECHOMANCER_ABSTENTION_PROMPT_ENABLED` (default `false`) - prepends a standing grounding instruction as a leading `instructions` section in `/v1/memory/context`.
- `ECHOMANCER_CHAIN_OF_NOTE_ENABLED` (code default `false`, on in `configs/default.yaml`) - prepends a Chain-of-Note read-then-reason instruction (note each memory's relevance, content, subject attribution, and contradictions; discard similar-but-irrelevant ones - especially other-person memories; answer only from relevant memories or abstain, never guessing yes/no about unmentioned things, but inferring when the question itself asks what is likely) as a leading `instructions` section in `/v1/memory/context` (arXiv 2311.09210; LongMemEval-verified reading lever). Prompt-only; takes precedence over the abstention prompt when both are on since it subsumes the grounding line. Route-aware: with adaptive routing on, applies on every route except temporal (measured: stacked globally it makes the reader parrot hybrid's relative-dated raw turns, costing temporal 8.9 J).
- `ECHOMANCER_GRAPHQA_ENABLED` (default `false`) - wires the LLM Cypher planner. Off, `/v1/graph/context` and the `include_graph` section use only the fixed parameterised context queries and graph-QA fusion is a no-op. See [Security](security.md#graph-qa-safety) before enabling it on a shared Neo4j.
- `ECHOMANCER_GRAPHQA_FUSION_ENABLED` (default `false`, requires `ECHOMANCER_GRAPHQA_ENABLED`) - runs the planned, validated, scope-safe, read-only graph-QA route in parallel with dense retrieval during `/v1/memory/context` assembly and fuses its nodes into the fact candidate set before supersession and the item budget (Mnemis dual-route, multi-hop). Distinct from the per-request `include_graph` section. Degrades to dense-only on any failure or timeout; needs a Cypher-capable `ECHOMANCER_LLM`.
- `ECHOMANCER_GRAPHQA_FUSION_TIMEOUT_SECONDS` (default `20.0`) - per-request timeout bounding the parallel graph-QA fusion route so a slow planner cannot stall the context call.
- `ECHOMANCER_ENTITY_GRAPH_ENABLED` (code default `false`, on in `configs/default.yaml`) - materializes a per-user knowledge graph at extraction time so graph-QA can traverse it for multi-hop answers (HippoRAG-2 / Graphiti). With the flag on the extractor also emits `(head, relation, tail)` triples and each extracted-fact write MERGEs scope-keyed `(:Entity {tenant_id, user_id, name})` nodes (deduped by normalized name within tenant+user scope), `(:Fact)-[:MENTIONS]->(:Entity)` edges, and directed `(:Entity)-[:RELATES {relation, fact_id, event_date}]->(:Entity)` edges. Strictly additive: any failure degrades to "no graph materialized" with a structured warning and never fails the add; byte-identical (no entity writes) with the flag off. Needs a fresh ingest to measure, since it changes the write path.
- `ECHOMANCER_GRAPH_TRAVERSAL_ENABLED` (default `false`) - entity-anchored graph traversal in `/v1/memory/context` assembly, zero extra LLM calls: normalized 1–4-word query phrases pin `(:Entity)` seed nodes by equality (same `normalize_entity_name` as the write path), one fixed parameterized Cypher expands 1–2 `RELATES` hops from the seeds and follows edge `fact_id` provenance back to the dated extracted facts, which fuse into the candidate pool as graph-derived candidates holding the reserved graph budget slots. Scope-pinned twice (seed match within `tenant_id`+`user_id`; provenance facts re-check the caller's metadata fragments in-query and again on the deserialized rows). Degrades to dense-only on any read failure. With adaptive routing on, runs only on multi-hop-classified queries; needs `ECHOMANCER_ENTITY_GRAPH_ENABLED` data in the store to return anything.
- `ECHOMANCER_BRIDGE_TRAVERSAL_ENABLED` (default `false`) - directed bridge-entity hop in `/v1/memory/context` assembly (self-ask, arXiv 2210.03350): one LLM call names up to three bridge entities from the query plus hop-1's dense facts, then a fixed parameterized Cypher fetches the dated extracted facts `MENTIONS`-linked to them, fused as graph-derived candidates in the reserved graph budget slots. Query-named entities are filtered from the bridge list; scope-pinned twice; namer/read failures degrade to dense-only. With adaptive routing on, runs only on multi-hop-classified queries; needs `ECHOMANCER_ENTITY_GRAPH_ENABLED` data in the store to return anything.
- `ECHOMANCER_COVERAGE_BUDGET_MULTIPLIER` (default `1` = off, max 5) - multiplies the `max_items` fact-budget cut for multi-hop- and aggregative-routed `/v1/memory/context` reads (coverage is the measured gap: cross-session enumerations rank in the pool but fall below the cut, and the router classifies them as aggregative or multi-hop). Requires adaptive routing to have any effect; all other routes keep the request budget.
- `ECHOMANCER_ADAPTIVE_ROUTING_ENABLED` (code default `false`, on in `configs/default.yaml`) - classifies each `/v1/memory/context` and `/v1/memories/search` query with one structured-output `ECHOMANCER_ROUTING_MODEL` call into one of six routes, `temporal` / `multi_hop` / `single_hop` / `unanswerable_risk` / `aggregative` / `knowledge_update`, and applies that route's measured-best read-path feature set for the request in place of the global toggles (temporal, aggregative, single-hop and knowledge-update → hybrid BM25; multi-hop → graph-QA fusion + facts-to-verbatim expansion, not hybrid; unanswerable-risk → abstention instruction). Adaptive-RAG (arXiv 2403.14403); built because the measured per-category peaks do not stack when globally combined. Classifier failure degrades to the global flags with a structured warning; byte-identical with the flag off.
- `ECHOMANCER_ROUTING_MODEL` (default empty = `ECHOMANCER_LLM`) - the LiteLLM model for the routing classification call.
- `ECHOMANCER_MEMORY_EDIT_ENABLED` (default `false`)
- `ECHOMANCER_MCP_ENABLED` (default `false`)
- `ECHOMANCER_MCP_AGENT_ID` (default `mcp-client`)
- `ECHOMANCER_PEERS` (default `[]`) - JSON federation peer registry: `[{"name", "base_url", "direction": "both"|"push"|"pull", "remote_tenant_id"}]`, validated at startup with unique names.
- `ECHOMANCER_PEER_<NAME>_TOKEN` - outbound bearer token per peer (peer name uppercased, `-` mapped to `_`); the value is the remote instance's `ECHOMANCER_FEDERATION_TOKEN`.
- `ECHOMANCER_FEDERATION_TOKEN` (default empty = inbound federation disabled) - the inbound federation token class described under Auth and scope.
- `ECHOMANCER_RECORDS_ENABLED` (default `false`) - registers the `/v1/records` routes and adds records to search and context (see [Typed records](#typed-records)).
- `ECHOMANCER_RECORDS_MODEL_CHECK_ENABLED` (default `false`) - one structured-output call per record write for the pairs the deterministic contradiction rule cannot decide.
- `ECHOMANCER_RECORDS_MODEL` (default empty = `ECHOMANCER_LLM`) - the model for that check.
