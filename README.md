# ECHOMANCER

Long-term memory for AI agents, behind a scoped and redacted HTTP API.

**Status:** active.

[![CI](https://github.com/bromigos-org/echomancer/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/bromigos-org/echomancer/actions/workflows/ci.yml)
[![Secret Scan](https://github.com/bromigos-org/echomancer/actions/workflows/gitleaks.yml/badge.svg?branch=main)](https://github.com/bromigos-org/echomancer/actions/workflows/gitleaks.yml)
![Python 3.13](https://img.shields.io/badge/python-3.13-blue)
![Neo4j 5.26+](https://img.shields.io/badge/neo4j-5.26%2B-008cc1)

ECHOMANCER is a self-hosted memory service for AI agents. Agents send it what they
learn and ask it for context later. It stores memories in a Neo4j graph and
vector store. It reaches models through any OpenAI-compatible endpoint, such as
LiteLLM, OpenAI or a local ollama.

Clients talk to ECHOMANCER over HTTP, or over MCP if you turn it on. They never
connect to Neo4j themselves. Every request carries a scope, which says whose
memory it is. ECHOMANCER checks that scope on every read and write. It redacts what
it returns, and it renders results as prompt-ready sections.

```mermaid
flowchart LR
    clients["Agents and apps<br/>(HTTP, MCP)"]
    subgraph echomancer["ECHOMANCER (FastAPI)"]
        policy["Auth, scope<br/>and redaction"]
        read["Read path<br/>routing, retrieval, fusion"]
        write["Write path<br/>verbatim store"]
        worker["Extraction worker<br/>(in-process queue)"]
    end
    neo4j[("Neo4j<br/>graph + vectors")]
    llm["OpenAI-compatible<br/>LLM and embeddings"]
    peers["Federation peers<br/>(optional)"]

    clients --> policy
    policy --> read
    policy --> write
    write --> worker
    read --> neo4j
    write --> neo4j
    worker --> neo4j
    read --> llm
    write --> llm
    worker --> llm
    read -.-> peers
```

## Why it exists

An agent forgets everything between sessions. A plain vector store remembers,
but it has no access model and returns raw rows. ECHOMANCER adds the layer in
between:

- bearer-token auth with separate least-privilege token classes
- tenant, space and user isolation on every read and write
- redaction of everything that could reach a prompt
- measured retrieval features, each behind its own flag

## Quick start

You need Docker with Compose v2 and an OpenAI-compatible chat and embedding
endpoint. The tracked [`compose.yaml`](compose.yaml) starts Neo4j and ECHOMANCER. By
default it points ECHOMANCER at ollama on your host.

`compose.yaml` names the image `ghcr.io/bromigos-org/echomancer:latest`. Build it from
this checkout under the same tag first. Compose then uses your local build
instead of pulling.

```bash
git clone https://github.com/bromigos-org/echomancer.git
cd echomancer
docker build -t ghcr.io/bromigos-org/echomancer:latest .
ollama pull llama3.2:latest
ollama pull nomic-embed-text
docker compose up -d
```

To use LiteLLM, OpenAI or another endpoint instead of ollama, set
`OPENAI_BASE_URL`, `OPENAI_API_KEY`, `ECHOMANCER_LLM` and `ECHOMANCER_EMBEDDING` in
your shell or in a `.env` file next to `compose.yaml`.

Check that it is up. `/health` answers as soon as the process runs. `/ready`
answers `503` until Neo4j and the schema are ready.

```bash
curl -fsS http://localhost:8080/health
curl -fsS http://localhost:8080/ready
```

The compose file uses placeholder dev tokens such as `dev-token`. Replace them
with real secrets before you keep any data in it. To tear everything down,
including the Neo4j volume, run `docker compose down -v`.

### Write and read a memory

This writes one memory verbatim. A verbatim write makes no LLM call.

```bash
export ECHOMANCER_URL=http://localhost:8080
export ECHOMANCER_TOKEN=dev-token

curl -fsS "$ECHOMANCER_URL/v1/memories" \
  -H "Authorization: Bearer $ECHOMANCER_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{
    "scope": {"tenant_id":"acme","space_id":"demo","agent_id":"assistant",
              "session_id":"session-1","user_id":"alice","visibility":"private_user"},
    "content": "Alice moved from Seattle to Austin in March.",
    "infer": false
  }'
```

This asks for context in a later session. Keep the same tenant, space and user.

```bash
curl -fsS "$ECHOMANCER_URL/v1/memory/context" \
  -H "Authorization: Bearer $ECHOMANCER_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{
    "scope": {"tenant_id":"acme","space_id":"demo","agent_id":"assistant",
              "session_id":"session-2","user_id":"alice","visibility":"private_user"},
    "query": "Where does Alice live?",
    "max_items": 8
  }'
```

The response holds `sections[]`, the scoped and redacted context. The
`tenant_id` must match the server's `ECHOMANCER_TENANT_ID`, which `compose.yaml`
sets to `acme`. Any other tenant gets a `403`.

To have ECHOMANCER extract facts from a conversation, send a `messages` array with
`"infer": true`. Extraction calls the model in `ECHOMANCER_LLM`, so set it to a
capable chat model.

The [getting started guide](docs/getting-started.md) goes further.

## Run from source

ECHOMANCER targets Python 3.13 and uses [uv](https://docs.astral.sh/uv/). Export
the required settings first (see [Configure](#configure)), then start the
server:

```bash
uv sync --locked
uv run uvicorn echomancer.main:app --host localhost --port 8080
```

## Configure

Every setting is an environment variable or a key in a YAML config file. These
must be set, or ECHOMANCER will not start:

- `ECHOMANCER_TOKEN`, the service token for normal callers
- `ECHOMANCER_TENANT_ID`, the deployment's tenant
- `ECHOMANCER_LLM`, `ECHOMANCER_EMBEDDING` and `ECHOMANCER_EMBEDDING_DIMENSIONS`, the
  chat model, the embedding model and its dimension, as your endpoint names
  them
- `ECHOMANCER_READ_OPERATOR_TOKEN`, `ECHOMANCER_WRITE_OPERATOR_TOKEN`,
  `ECHOMANCER_EXPORT_OPERATOR_TOKEN` and `ECHOMANCER_ADMIN_OPERATOR_TOKEN`
- `NEO4J_URI` and `NEO4J_PASSWORD`
- `LITELLM_BASE_URL` and `LITELLM_API_KEY`, for the OpenAI-compatible endpoint

When `ECHOMANCER_CONFIG_FILE` is unset, ECHOMANCER loads
[`configs/default.yaml`](configs/default.yaml). That file turns on the
best-measured features: fact extraction, the entity graph, adaptive routing and
Chain-of-Note. A default install therefore calls the configured chat model
(`ECHOMANCER_LLM`) when it ingests conversation turns and when it routes a query.
Set `ECHOMANCER_CONFIG_FILE=""` to start from the code defaults instead, where
those features are off. Or point it at one of the
[run configs](configs/README.md).

Settings resolve in this order, highest first:

1. environment variables
2. a `.env` file in the working directory
3. the YAML config file
4. code defaults

The [configuration reference](docs/configuration.md) lists every setting.

## Features

Every feature below is a flag. Each flag is off in code, and the code path is
unchanged while it is off. The shipped default configuration
(`configs/default.yaml`, loaded unless you opt out) turns four of them on: fact
extraction, the entity graph, adaptive routing and Chain-of-Note.

### Write path

- **Verbatim storage.** Stores content as a dated, scoped memory with no LLM
  call.
- **Fact extraction** (`ECHOMANCER_FACT_EXTRACTION_ENABLED`). Turns conversation
  turns into short, dated, self-contained facts at ingest. This is the largest
  single gain measured, worth +11.7 J on LOCOMO.
- **Entity graph** (`ECHOMANCER_ENTITY_GRAPH_ENABLED`). Builds a Neo4j graph of the
  entities that facts name and how they relate. Graph-based multi-hop
  retrieval reads it.
- **Community graph** (`ECHOMANCER_COMMUNITY_GRAPH_ENABLED`). Clusters related
  entities and stores an LLM summary of each cluster. It was tested and
  rejected on LongMemEval_S (run L-27).
- **Buffered writes** (`ECHOMANCER_WRITE_MODE=buffered`). Acknowledges writes
  early and flushes a bounded queue.

### Read path

- **BM25 and dense fusion** (`ECHOMANCER_HYBRID_RETRIEVAL_ENABLED`). Fuses
  full-text and vector search with reciprocal rank fusion.
- **Adaptive routing** (`ECHOMANCER_ADAPTIVE_ROUTING_ENABLED`). One cheap LLM call
  classifies each query. ECHOMANCER then applies the feature set that measured best
  for that kind of query. This beat every single global setting by 2.9 J.
- **Scoped dense retrieval** (`ECHOMANCER_SCOPED_DENSE_RETRIEVAL_ENABLED`). Narrows
  vector search to the caller's scope inside the query. Turn it on when one
  store holds many users.
- **Graph-QA fusion** (`ECHOMANCER_GRAPHQA_FUSION_ENABLED`). Plans a read-only
  Cypher query over the entity graph and fuses its results with vector hits. It
  also needs `ECHOMANCER_GRAPHQA_ENABLED=true`. Read the
  [graph-QA safety notes](docs/security.md#graph-qa-safety) first.
- **LLM reranker** (`ECHOMANCER_RERANK_ENABLED`). Reorders the top candidates before
  the budget cut. On LongMemEval_S it helped single-session-user questions but
  hurt temporal ones, so it stays off.
- **Chain-of-Note** (`ECHOMANCER_CHAIN_OF_NOTE_ENABLED`). Adds a reading
  instruction that makes the answering model cite evidence and abstain when the
  context falls short. It is skipped on temporal queries, where it hurts.
- **Sufficiency check** (`ECHOMANCER_SUFFICIENCY_CHECK_ENABLED`). Judges whether
  the context answers the query and reports that to the client. It never blocks
  a response.
- **Multi-query rewrite** (`ECHOMANCER_QUERY_REWRITE_ENABLED`). When the
  sufficiency check fails, it writes two or three extra queries and fuses their
  results. It needs the sufficiency check on.
- **Read-time supersession** (`ECHOMANCER_READ_SUPERSESSION_ENABLED`). When two
  facts fill the same slot, the newest one wins.

### Company records

- **Typed records** (`ECHOMANCER_RECORDS_ENABLED`). Decisions, commitments,
  policies, metrics, experiment results and facts about a subject (a company,
  project, product or person), each with a required source quote, a validity
  period and a status (`proposed`, `confirmed`, `corrected`, `rejected`). A
  correction is a new record; the original is kept. A record that disagrees
  with a confirmed one opens a contradiction for review instead of replacing
  it. Records appear in search and context with their status and source. See
  the [company records guide](docs/records.md).

### Trust and safety

- Every operation carries a scope of `tenant_id`, `space_id`, `agent_id`,
  `session_id`, `user_id` and `visibility`. A tenant mismatch is rejected
  before the backend runs.
- Read, write, export, admin and federation access use separate tokens.
- Everything that can reach a prompt is redacted.
- Callers never send Cypher. Graph-QA plans its own and validates it.
- Dedup and consolidation run as dry runs unless you apply them.
- Federation shares a memory only when its metadata says
  `"shareable": true`.

## API surface

| Surface | Routes |
|---|---|
| Health | `GET /health`, `GET /ready`, `GET /v1/diagnostics` |
| Memory | `POST /v1/memories`, `/v1/memories/search`, `/v1/memories/list`, `/v1/memories/promote` |
| Portability | `POST /v1/memories/export`, `/v1/memories/import`: Markdown, the MCP memory server's JSON Lines, or ECHOMANCER's own ([docs/portability.md](docs/portability.md)) |
| Context | `POST /v1/memory/context`, `/v1/graph/context`, `/v1/reasoning/context` |
| Ingestion | `POST /v1/messages`, `/v1/events`, `/v1/events/batch`, `/v1/memory/extraction/preview` |
| Editing | `PATCH` and `DELETE /v1/memories/{memory_id}`, when `ECHOMANCER_MEMORY_EDIT_ENABLED=true` |
| Typed records | `POST /v1/records`, `/v1/records/get`, `/v1/records/list`, `/v1/records/{id}/status`, `/v1/records/{id}/correct`, `/v1/records/contradictions/list`, `/v1/records/contradictions/{id}/resolve`, `/v1/records/export`, when `ECHOMANCER_RECORDS_ENABLED=true` |
| Privacy erasure | `POST /v1/scope/purge`, `/v1/scope/erase`, with the admin operator token, when `ECHOMANCER_SCOPE_PURGE_ENABLED=true` |
| MCP | Streamable HTTP at `/mcp`, when `ECHOMANCER_MCP_ENABLED=true` |

Use `memory_export` with a `user_id` to retrieve that user's memories as a
JSON Lines string in `content`. Pass that string and the destination `user_id`
to `memory_import` to preview what would be restored to that user's scope.
Import defaults to a dry run. Set `dry_run=false` to write the memories.
Both tools default to `echomancer-jsonl` and also accept `mcp-memory`.
See [portability over MCP](docs/portability.md#over-mcp) for the tool arguments.

`/health` and `/ready` need no token. Every other route needs
`Authorization: Bearer <token>`. Operator routes need an operator token. The
full schema is at `/docs` and `/openapi.json` on a running server. The
[provider surface](docs/provider-surface.md) explains the contract.

## Test

CI runs four gates. Run all four before you push. They are separate checks, so
passing `ruff check` does not mean `ruff format --check` passes.

```bash
uv sync --locked
uv run ruff check
uv run ruff format --check
uv run basedpyright
uv run pytest -q
```

The test suite needs no running Neo4j or model. The
[development guide](docs/development.md) covers single-file test runs, the
optional tests against a real Neo4j, the feature-flag pattern and how to
measure a change.

## Deploy

- The [`Dockerfile`](Dockerfile) installs from the pinned `uv.lock`, copies
  `src/` and `configs/`, and starts Uvicorn on port 8080.
- [`compose.yaml`](compose.yaml) is a minimal stack for local use. It is not a
  production topology and does not manage secrets.
- [`ci.yml`](.github/workflows/ci.yml) runs the four gates on every pull request
  and every push to `main`, and a `neo4j` job runs the typed-record queries
  against a `neo4j:5.26` service container. A push to `main` also builds
  `ghcr.io/bromigos-org/echomancer:sha-<commit>`, scans it with Trivy, then moves
  `:latest` to it. A release tag `vX.Y.Z` (equal to `pyproject.toml`'s version)
  publishes `:X.Y.Z` the same way, scanned, then moves `:latest` to it. The job
  summary records the image digest.
- [`gitleaks.yml`](.github/workflows/gitleaks.yml) scans for secrets on every
  pull request and every push to `main`.

Your deployment environment owns ingress, secrets and rollout. Keep every token
in secret-backed configuration, never in git. Pin images by digest rather than
`:latest`. The [operations guide](docs/operations.md) covers probes, the
extraction worker and backup.

## Benchmarks

ECHOMANCER is measured with [ECHOMANCER bench](https://github.com/bromigos-org/echomancer-bench).
Its [RESULTS.md](https://github.com/bromigos-org/echomancer-bench/blob/main/RESULTS.md)
is the canonical record. [docs/BENCHMARKS.md](docs/BENCHMARKS.md) mirrors it.

The prompts and defaults were developed while analysing failures on these same
benchmarks, so these scores are not a held-out measurement.

**LongMemEval_S, all 500 questions.** The best overall score so far is 75.2%.
Run L-35 set it on 2026-08-10, and L-37 and L-38 tied it. These runs use gpt-4o
as both the answering model and the judge. Most of the gains from L-32 to L-37
came from the harness's answering prompt, not from ECHOMANCER itself.

**LOCOMO, all 10 conversations (Run 23).** The ECHOMANCER column uses
`configs/default.yaml` and a gpt-5.5 judge (the last row gives the range over
two judges, gpt-5.5 and gpt-5.4-mini). The other columns are the numbers
published in the mem0 paper
([arXiv:2504.19413](https://arxiv.org/abs/2504.19413)), which were judged with
gpt-4o-mini. Scores judged by different models are not directly comparable, so
the table gives context, not a ranking.

| Category | ECHOMANCER (gpt-5.5 judge) | mem0 (gpt-4o-mini judge) | mem0-graph (gpt-4o-mini judge) | Zep (gpt-4o-mini judge) |
|---|---|---|---|---|
| single-hop J | 77.0 | 67.13 | 65.71 | 61.70 |
| temporal J | 73.8 | 55.51 | 58.13 | 49.31 |
| multi-hop F1 (no judge) | 34.3 | 28.64 | 24.32 | 19.37 |
| open-domain J | 29.2 | 72.93 | 75.71 | 76.60 |
| adversarial J | 83.9 | — | — | — |
| J excluding adversarial | 66.9–68.9 | 66.88 | 68.44 | 65.99 |

Open-domain questions are ECHOMANCER's weakest LOCOMO category.

## Documentation

Start with [docs/README.md](docs/README.md), the documentation index.

- [Getting started](docs/getting-started.md): run ECHOMANCER and connect an agent
- [Configuration](docs/configuration.md): every setting and its default
- [Provider surface](docs/provider-surface.md): the HTTP and MCP contract
- [Security](docs/security.md): tokens, scope, redaction and federation
- [Operations](docs/operations.md): probes, workers, backup and scale
- [Architecture](docs/architecture.md): request flow and module map
- [Data model](docs/data-model.md): the graph schema and the scope fields
- [Company records](docs/records.md): typed, sourced records, corrections and contradictions
- [Capabilities](docs/CAPABILITIES.md): each technique and its research basis
- [Development](docs/development.md): contributing and measuring changes
- [Benchmarks](docs/BENCHMARKS.md): the run ledger

## Related projects

- [ECHOMANCER bench](https://github.com/bromigos-org/echomancer-bench) is the
  benchmark harness for LOCOMO and LongMemEval.

## Not on PyPI

ECHOMANCER is not published on PyPI. Install it from the container image, or
run it from a source checkout (`uv sync`).

## Third-party material

The fact-extraction prompt is adapted from EMem (MIT), and the rules of the
record contradiction check from Graphiti (Apache-2.0). The attributions and
the licence texts are in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). No
benchmark dataset is included in this repository.

Third-party parts keep their own licences (see the notices file).

## Licence

The code is licensed `MIT OR Apache-2.0` ([LICENSE-MIT](LICENSE-MIT), [LICENSE-APACHE](LICENSE-APACHE)).
