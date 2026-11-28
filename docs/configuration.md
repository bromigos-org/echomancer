# Configuration reference

Every setting is an environment variable (`ECHOMANCER_FOO` ↔ field `echomancer_foo`) or a
key in a YAML config file. Precedence, highest first: **env vars → `.env` → the
YAML config file → code defaults**.

- ECHOMANCER **auto-loads `configs/default.yaml`** (the preferred config) when
  `ECHOMANCER_CONFIG_FILE` is unset. Set `ECHOMANCER_CONFIG_FILE` to another path, or to
  `""` to opt out to code defaults. Named presets for every measured run live in
  [`configs/runs/`](../configs/README.md).
- Feature flags default **off** in code (write-time deduplication and trace
  embeddings are the two that default on). `configs/default.yaml` turns on the
  [preferred config](#the-preferred-config): fact extraction, the entity graph,
  adaptive routing and Chain-of-Note, which call the configured chat model.

## Required

ECHOMANCER refuses to start until each of these is set to a non-empty value.

| Setting | Purpose |
|---|---|
| `ECHOMANCER_TOKEN` | service bearer token (normal callers) |
| `ECHOMANCER_TENANT_ID` | the deployment's tenant; every request's `scope.tenant_id` must match it |
| `ECHOMANCER_LLM` | chat model for extraction, routing and graph-QA, as your endpoint names it (for example `openai/gpt-4o-mini`). Extraction needs a capable model |
| `ECHOMANCER_EMBEDDING` / `ECHOMANCER_EMBEDDING_DIMENSIONS` | embedding model and its dimension (for example `openai/text-embedding-3-small` and `1536`) |
| `ECHOMANCER_READ_OPERATOR_TOKEN` / `WRITE` / `EXPORT` / `ADMIN` `_OPERATOR_TOKEN` | operator token classes (see [security.md](security.md)) |
| `NEO4J_URI` / `NEO4J_PASSWORD` | graph store |
| `LITELLM_BASE_URL` / `LITELLM_API_KEY` | OpenAI-compatible LLM + embedding endpoint |

## Identity and connection

| Setting | Default | Purpose |
|---|---|---|
| `NEO4J_USERNAME` | `neo4j` | graph store user |

## Models & backends

| Setting | Default | Purpose |
|---|---|---|
| `ECHOMANCER_LITELLM_NO_LOG` | `false` | send `{"no-log": true}` in the body of every LiteLLM request (chat, structured output, embeddings) so the proxy logs neither prompt nor response |
| `NEO4J_MAX_CONNECTION_POOL_SIZE` | `50` | connection pool size of each long-lived Neo4j driver. Each worker process holds two (the memory SDK client's and the structured graph store's), so Neo4j sees at most workers × 2 × this many Bolt connections |
| `ECHOMANCER_CONFIG_FILE` | *(unset → `configs/default.yaml`)* | YAML config path; `""` opts out |

## Write behavior

| Setting | Default | Purpose |
|---|---|---|
| `ECHOMANCER_WRITE_MODE` | `sync` | `sync` or `buffered` writes |
| `ECHOMANCER_MAX_PENDING` | `200` | buffered-write queue bound |
| `ECHOMANCER_FACT_DEDUPLICATION_ENABLED` | `true` | non-destructive dedup on add |
| `ECHOMANCER_TRACE_EMBEDDING_ENABLED` | `true` | embed reasoning traces |
| `ECHOMANCER_CONVERSATION_TTL_DAYS` | *(none)* | optional message TTL |
| `ECHOMANCER_AUDIT_READ` | `false` | passed to the memory SDK as its `audit_read` setting and reported in `/v1/diagnostics`. ECHOMANCER's read paths do not call the SDK's read-audit recorder, so no `MemoryReadAudit` node is written today |
| `ECHOMANCER_MEMORY_EDIT_ENABLED` | `false` | allow `PATCH`/`DELETE /v1/memories/{id}` |
| `ECHOMANCER_SCOPE_PURGE_ENABLED` | `false` | allow the privacy erasure routes `POST /v1/scope/purge` and `/v1/scope/erase` (hard deletes; see [security.md](security.md#privacy-erasure)) |
| `ECHOMANCER_RECORDS_ENABLED` | `false` | typed company records under `/v1/records` (decisions, commitments, policies, metrics, experiment results, facts) with required sources, status, corrections and a contradiction queue; on, search and context also return the space's matching records. Off = the routes do not exist (see [records.md](records.md)) |
| `ECHOMANCER_RECORDS_MODEL_CHECK_ENABLED` | `false` | one structured-output call per record write that judges the pairs the deterministic contradiction rule cannot decide; it can only open contradictions, and failures are ignored |
| `ECHOMANCER_RECORDS_MODEL` | *(empty = `ECHOMANCER_LLM`)* | model for the record contradiction check |
| `ECHOMANCER_ENTITY_RELATED_ENABLED` | `false` | register `POST /v1/entities/related` (read operator token): entity names shared across user ids in the tenant; off = the route does not exist (see [security.md](security.md#shared-entity-read)) |
| `ECHOMANCER_LLM_FREE_SPACES` | `[]` | JSON list of `space_id`s that never call an LLM: reads run as `use_llm=false` whatever the request says, extraction-mode writes (`infer=true`, `/v1/messages`) are refused (see [provider-surface.md](provider-surface.md), "Point-in-time and LLM-free reads") |

## Fact extraction (write path)

| Setting | Default | Purpose |
|---|---|---|
| `ECHOMANCER_FACT_EXTRACTION_ENABLED` | `false` | **extract atomic dated fact units at ingest** (the largest lever) |
| `ECHOMANCER_FACT_EXTRACTION_MODE` | `sync` | `sync` or `background` (bounded async queue, drop-not-block) |
| `ECHOMANCER_FACT_EXTRACTION_MODEL` | *(→ `ECHOMANCER_LLM`)* | override extraction model |
| `ECHOMANCER_FACT_EXTRACTION_DISABLE_THINKING` | `false` | send `chat_template_kwargs: {"enable_thinking": false}` on the extraction call only; hybrid-reasoning models on vLLM (Qwen3.x, Nemotron) otherwise spend the completion budget thinking and never return the structured output |
| `ECHOMANCER_FACT_EXTRACTION_CONTEXT_TURNS` | `10` | prior-turn window for extraction |
| `ECHOMANCER_FACT_EXTRACTION_MAX_CONCURRENCY` | `2` | background worker concurrency |
| `ECHOMANCER_FACT_EXTRACTION_MAX_PENDING` | `200` | background queue bound |
| `ECHOMANCER_ENTITY_GRAPH_ENABLED` | `false` | **materialize the `Entity`/`MENTIONS`/`RELATES` graph** from triples |
| `ECHOMANCER_EXTRACT_ENTITIES_ENABLED` / `ECHOMANCER_EXTRACT_RELATIONS_ENABLED` / `ECHOMANCER_EXTRACTION_PREVIEW_ENABLED` | `false` | document-extraction toggles; the last one turns on `/v1/memory/extraction/preview` |
| `ECHOMANCER_EXTRACTION_BATCH_SIZE` / `_MAX_CONCURRENCY` / `_CHUNK_SIZE` / `_CHUNK_OVERLAP` | 25 / 1 / 4000 / 200 | document-extraction tuning |

## Read-path features

All default `false` / `1`. See [CAPABILITIES.md](CAPABILITIES.md) for each
technique. With `ECHOMANCER_ADAPTIVE_ROUTING_ENABLED` on, several of these are
applied per-route rather than globally.

| Setting | Default | Technique |
|---|---|---|
| `ECHOMANCER_ADAPTIVE_ROUTING_ENABLED` | `false` | **adaptive per-query routing** (composition core) |
| `ECHOMANCER_ROUTING_MODEL` | *(→ `ECHOMANCER_LLM`)* | router model |
| `ECHOMANCER_CHAIN_OF_NOTE_ENABLED` | `false` | **route-aware hardened Chain-of-Note** |
| `ECHOMANCER_CON_SPECULATIVE_INFERENCE_ENABLED` | `false` | CoN speculative-inference widening (tunable) |
| `ECHOMANCER_CON_ENUMERATION_ENABLED` | `false` | CoN exhaustive-enumeration clause |
| `ECHOMANCER_CON_RECENCY_PREFERENCE_ENABLED` | `false` | CoN clause: prefer the more recently dated of two conflicting memories |
| `ECHOMANCER_CON_ABSTENTION_ENABLED` | `false` | CoN clause: an absent memory means "unknown", not zero |
| `ECHOMANCER_CON_RECOMMENDATION_ENABLED` | `false` | CoN clause: answer recommendation questions with concrete suggestions |
| `ECHOMANCER_HYBRID_RETRIEVAL_ENABLED` | `false` | BM25 + dense RRF fusion |
| `ECHOMANCER_RRF_LEXICAL_WEIGHT` | `1.0` | weight of the BM25 leg in RRF (0–10; dense is always 1.0). 2.0 was tried in L-39 and rejected |
| `ECHOMANCER_SCOPED_DENSE_RETRIEVAL_ENABLED` | `false` | scope-narrowed dense (multi-user stores) |
| `ECHOMANCER_DENSE_SCOPE_POOL` | `4000` | scoped-dense over-fetch pool |
| `ECHOMANCER_READ_SUPERSESSION_ENABLED` | `false` | deterministic read-time newest-wins |
| `ECHOMANCER_RERANK_ENABLED` | `false` | listwise LLM reranker |
| `ECHOMANCER_RERANK_MODEL` / `_CANDIDATE_CAP` | *(→ `ECHOMANCER_LLM`)* / `50` | reranker model / how many to reorder |
| `ECHOMANCER_RECALL_FILTER_ENABLED` / `_CANDIDATES` | `false` / `30` | LLM recall filter (rejected on LOCOMO) |
| `ECHOMANCER_COMMUNITY_GRAPH_ENABLED` | `false` | community graph / subgraph summaries for open-domain aggregation (tried L-27, rejected: -0.2pp overall, SSA -5.3pp) |
| `ECHOMANCER_COMMUNITY_MIN_ENTITIES` / `_CONTEXT_LIMIT` | `3` / `5` | smallest cluster that gets a summary / most summaries added to a read |
| `ECHOMANCER_QUERY_REWRITE_ENABLED` | `false` | multi-query reformulation at retrieval time (tried L-7, rejected globally: MS -11.1pp; may be re-enabled per-route) |
| `ECHOMANCER_QUERY_REWRITE_MODEL` | *(→ `ECHOMANCER_LLM`)* | query-rewrite model |
| `ECHOMANCER_SUFFICIENCY_CHECK_ENABLED` / `_MODEL` | `false` | sufficiency autorater signal |
| `ECHOMANCER_ABSTENTION_PROMPT_ENABLED` | `false` | abstention grounding instruction |
| `ECHOMANCER_FACT_VERBATIM_EXPANSION_ENABLED` / `_MAX` | `false` / `5` | render source turns under top facts |
| `ECHOMANCER_GRAPHQA_ENABLED` | `false` | LLM-planned Cypher for `/v1/graph/context`, `include_graph`, and fusion; off = fixed parameterised queries only (see [Security](security.md#graph-qa-safety)) |
| `ECHOMANCER_GRAPHQA_FUSION_ENABLED` / `_TIMEOUT_SECONDS` | `false` / `20` | dual-route graph-QA fusion (no-op unless `ECHOMANCER_GRAPHQA_ENABLED`) |
| `ECHOMANCER_GRAPH_TRAVERSAL_ENABLED` / `ECHOMANCER_BRIDGE_TRAVERSAL_ENABLED` | `false` | entity / bridge traversal |
| `ECHOMANCER_COVERAGE_BUDGET_MULTIPLIER` | `1` | item-budget multiplier on enumeration routes (1–5) |

## Prompt enrichment, maintenance, media

| Setting | Default | Purpose |
|---|---|---|
| `ECHOMANCER_PROMPT_ENTITIES_ENABLED` / `_PREFERENCES_ENABLED` / `_REASONING_ENABLED` | `false` | add entity / preference / reasoning sections to context |
| `ECHOMANCER_CONSOLIDATION_SCHEDULE_ENABLED` | `false` | reserved: reported in `/v1/diagnostics`, but ECHOMANCER has no scheduler and nothing else reads it |
| `ECHOMANCER_OCR_ENABLED` / `_MODEL` / `_MAX_IMAGE_BYTES` | `false` | allow image references in `/v1/memory/extraction/preview`, up to the size limit. No OCR runs: the preview returns a placeholder, and `/v1/messages` refuses image references |
| `ECHOMANCER_RUSTFS_ENABLED` / `_BUCKET` / `_PREFIX` / `_ENDPOINT` / `_RETENTION_DAYS` | `false` | allow object references in requests, limited to the bucket and key prefix. ECHOMANCER never fetches or stores the objects; `_ENDPOINT` and `_RETENTION_DAYS` are only reported in `/v1/diagnostics` |

## MCP & federation

| Setting | Default | Purpose |
|---|---|---|
| `ECHOMANCER_MCP_ENABLED` / `ECHOMANCER_MCP_AGENT_ID` | `false` / `mcp-client` | mount the MCP server at `/mcp` |
| `ECHOMANCER_FEDERATION_TOKEN` | *(empty = inbound federation off)* | inbound federated-caller token class |
| `ECHOMANCER_PEERS` | `[]` | JSON list of remote peers (`name`, `base_url`, `direction`, `remote_tenant_id`) |
| `ECHOMANCER_PEER_<NAME>_TOKEN` | — | outbound token per peer (= that peer's `ECHOMANCER_FEDERATION_TOKEN`) |

See [security.md](security.md) for token classes and [CAPABILITIES.md](CAPABILITIES.md#federation) for the federation model.

## The preferred config

`configs/default.yaml` (Run 18) enables exactly four flags — everything else
stays at its safe default:

```yaml
echomancer_fact_extraction_enabled: true    # write: extract dated fact units
echomancer_entity_graph_enabled: true       # write: materialize the entity graph
echomancer_adaptive_routing_enabled: true   # read: per-query routing
echomancer_chain_of_note_enabled: true      # read: route-aware Chain-of-Note
```

It requires a capable `ECHOMANCER_LLM`. Full per-run flag sets and scores:
[BENCHMARKS.md](BENCHMARKS.md) and [`configs/`](../configs/README.md).
