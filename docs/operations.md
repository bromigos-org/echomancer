# Operations

Deploying and running ECHOMANCER. For every tunable, see
[configuration.md](configuration.md); for the auth model, [security.md](security.md).

## Requirements

- **Neo4j** (5.26+). ECHOMANCER holds the only graph credentials.
- **An OpenAI-compatible LLM + embedding endpoint** (LiteLLM, or ollama's `/v1`
  for local). Extraction and routing need a *capable* chat model. `ECHOMANCER_LLM`,
  `ECHOMANCER_EMBEDDING` and `ECHOMANCER_EMBEDDING_DIMENSIONS` have no default.

## Run

The image runs `uvicorn echomancer.main:app` on `:8080` and **ships `configs/`**,
so it auto-loads the preferred config (`configs/default.yaml`) unless
`ECHOMANCER_CONFIG_FILE` says otherwise. Build it from the [`Dockerfile`](../Dockerfile).
CI also publishes `ghcr.io/bromigos-org/echomancer`, tagged `sha-<commit>` and `latest`.
Pin a deployment by digest.

The minimum environment, shown here for a source checkout:

```bash
ECHOMANCER_TOKEN=... ECHOMANCER_READ_OPERATOR_TOKEN=... ECHOMANCER_WRITE_OPERATOR_TOKEN=... \
ECHOMANCER_EXPORT_OPERATOR_TOKEN=... ECHOMANCER_ADMIN_OPERATOR_TOKEN=... \
ECHOMANCER_TENANT_ID=acme \
NEO4J_URI=bolt://neo4j:7687 NEO4J_USERNAME=neo4j NEO4J_PASSWORD=... \
LITELLM_BASE_URL=http://litellm:4000/v1 LITELLM_API_KEY=... \
ECHOMANCER_LLM=openai/<capable-model> \
ECHOMANCER_EMBEDDING=<embedding-model> ECHOMANCER_EMBEDDING_DIMENSIONS=<dim> \
  uv run uvicorn echomancer.main:app --host 0.0.0.0 --port 8080
```

This repo's [`compose.yaml`](../compose.yaml) runs Neo4j and ECHOMANCER locally. The
[`echomancer-bench`](https://github.com/bromigos-org/echomancer-bench) harness has a
build-from-source variant in `stack/compose.yaml`.

## Configuration

Precedence: env vars → `.env` → the YAML config file → code defaults. Select a
config by pointing `ECHOMANCER_CONFIG_FILE` at `configs/default.yaml` (the default),
another `configs/runs/runN.yaml`, or your own file; set it to `""` for the
minimal safe defaults. Full reference: [configuration.md](configuration.md).

## Health & readiness

- `GET /health` — liveness.
- `GET /ready` — readiness. It answers `{"status":"ready"}` once the Neo4j
  graph, its schema and the write buffer are ready, and `503` before that. It
  does not check the LLM endpoint. Use it as the readiness probe so traffic only
  arrives once Neo4j is up.

## Connections and startup

Each worker process opens its Neo4j connections once, at startup: the memory
SDK client (its driver, schema setup and vector-index check) and the structured
graph store's driver (its schema bootstrap). Every request borrows those; none
opens a driver or re-runs a schema check. The LiteLLM HTTP clients are likewise
one per endpoint per process. All of them close when the worker shuts down.
If Neo4j is unreachable at startup the worker still starts, `/ready` reports it,
and the first request that needs the graph connects. Size the pools with
`NEO4J_MAX_CONNECTION_POOL_SIZE` ([configuration.md](configuration.md)). Schema
changes made out of band (a dropped index) are re-applied on the next restart.

## Write path & the extraction worker

- `ECHOMANCER_WRITE_MODE=sync` returns after the write; `buffered` acks fast and
  flushes a bounded queue (`ECHOMANCER_MAX_PENDING`).
- Extraction with `ECHOMANCER_FACT_EXTRACTION_MODE=background` runs on a bounded async
  queue (`ECHOMANCER_FACT_EXTRACTION_MAX_CONCURRENCY` /`_MAX_PENDING`, drop-not-block)
  so the write path never blocks on the LLM; extracted facts appear shortly after
  the verbatim write. Malformed extractor JSON is re-sampled, not dropped.
- Enabling the entity graph or the read-path features that read it is a
  **write-path** change — the payoff appears on newly-ingested data, not
  retroactively.

## Operator workflows

Operator endpoints (in `routes/operator.py`) require the matching operator token
class ([security.md](security.md)). Maintenance is review-first:

- **Dedup / consolidation** return a candidate manifest under a read-operator
  token (`dry_run` default); applying requires the admin-operator token. The
  dry run is remembered in the worker process that served it, so the apply
  must reach the same process: run these with one worker and one replica, and
  apply before a restart. Otherwise the apply is refused as stale.
- **Export** requires the export-operator token; output is redacted.
- Stats and entity/fact/preference/reasoning inspection are read-operator.

## Backup & durability

State lives in Neo4j (append-only). Back up the Neo4j volume; ECHOMANCER itself
is stateless (config + code) and safe to redeploy. ECHOMANCER never reads or writes
an object store: `ECHOMANCER_RUSTFS_*` only decides which object references a
request may name. `ECHOMANCER_CONVERSATION_TTL_DAYS`
can bound episodic message retention.

## Observability

- Structured logs for every optional read step that degrades (routing, rerank,
  filter, graph-QA, sufficiency) — a `WARNING` with the failure type, never a
  failed read.
- `ECHOMANCER_AUDIT_READ=true` only sets the memory SDK's `audit_read` setting.
  ECHOMANCER's read paths do not record read audits, so no `MemoryReadAudit`
  node is written today.

## Notes on scale

- ECHOMANCER is horizontally stateless for memory reads and writes; scale replicas
  behind the gateway and point them at one Neo4j. The exception is the operator
  dedup and consolidation dry-run state (see [Operator workflows](#operator-workflows)).
- The read-path LLM features (routing, rerank, sufficiency, graph-QA) each add an
  LLM call per read — trade latency/cost for quality per your route table.
- For multi-user single-store deployments, enable
  `ECHOMANCER_SCOPED_DENSE_RETRIEVAL_ENABLED` (a correctness requirement, not just an
  optimization — see [CAPABILITIES.md](CAPABILITIES.md)).
