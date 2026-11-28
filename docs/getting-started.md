# Getting started

ECHOMANCER gives your agents durable, cross-session memory behind an auth + scope +
redaction gateway. This guide brings ECHOMANCER up, then writes and reads a first
memory over HTTP, so you finish with a store that remembers across sessions.
The full contract is in [provider-surface.md](provider-surface.md).

## What ECHOMANCER needs

ECHOMANCER is a stateless gateway with two backing services:

- **Neo4j 5.26+** — the graph + vector store. ECHOMANCER holds the only credentials
  to it; clients never touch Bolt.
- **An OpenAI-compatible LLM + embedding endpoint** — [LiteLLM](https://litellm.ai),
  or [ollama](https://ollama.com)'s `/v1` for a fully local setup. Embeddings are
  always used; the write/read LLM features (extraction, routing) want a *capable*
  chat model.

The ECHOMANCER image runs uvicorn on `:8080` and bundles `configs/`, so it
auto-loads the preferred config on start. That config turns on fact extraction,
the entity graph, adaptive routing and Chain-of-Note, so writes and reads call
the chat model (see [Choosing a config](#choosing-a-config)). Build the image
from this checkout, as shown below.

## 1 — Run ECHOMANCER

The repo ships a minimal [`compose.yaml`](../compose.yaml) with Neo4j and
ECHOMANCER. It is the fastest way up. It defaults to ollama on the host. For any
other endpoint, set `OPENAI_BASE_URL`, `OPENAI_API_KEY`, `ECHOMANCER_LLM`,
`ECHOMANCER_EMBEDDING` and `ECHOMANCER_EMBEDDING_DIMENSIONS`.

`compose.yaml` names the image `ghcr.io/bromigos-org/echomancer:latest`. Build it
locally under that tag, and compose uses your build instead of pulling.

```bash
git clone https://github.com/bromigos-org/echomancer && cd echomancer
docker build -t ghcr.io/bromigos-org/echomancer:latest .
# for the local ollama default, pull the models first:
#   ollama pull llama3.2:latest && ollama pull nomic-embed-text
docker compose up -d
```

<details>
<summary>Run the image directly, or from source</summary>

**Image, against your own Neo4j + LLM.** Five token classes are required
(least-privilege — [security.md](security.md)); generate real secrets.
`ECHOMANCER_LLM`, `ECHOMANCER_EMBEDDING` and `ECHOMANCER_EMBEDDING_DIMENSIONS` are
required too and have no default; the models below are examples:

```bash
docker build -t echomancer .
docker run --rm -p 8080:8080 \
  -e ECHOMANCER_TOKEN=$(openssl rand -hex 32) \
  -e ECHOMANCER_READ_OPERATOR_TOKEN=$(openssl rand -hex 32) \
  -e ECHOMANCER_WRITE_OPERATOR_TOKEN=$(openssl rand -hex 32) \
  -e ECHOMANCER_EXPORT_OPERATOR_TOKEN=$(openssl rand -hex 32) \
  -e ECHOMANCER_ADMIN_OPERATOR_TOKEN=$(openssl rand -hex 32) \
  -e ECHOMANCER_TENANT_ID=acme \
  -e NEO4J_URI=bolt://neo4j:7687 -e NEO4J_USERNAME=neo4j -e NEO4J_PASSWORD=... \
  -e LITELLM_BASE_URL=http://litellm:4000/v1 -e LITELLM_API_KEY=... \
  -e ECHOMANCER_LLM=openai/gpt-4o-mini \
  -e ECHOMANCER_EMBEDDING=openai/text-embedding-3-small -e ECHOMANCER_EMBEDDING_DIMENSIONS=1536 \
  echomancer
```

**From source** (Python 3.13 + [uv](https://docs.astral.sh/uv/); see
[development.md](development.md)):

```bash
uv sync
uv run uvicorn echomancer.main:app --host 0.0.0.0 --port 8080   # export the env vars first
```
</details>

`ECHOMANCER_TENANT_ID` (required; `acme` here) is the deployment's isolation boundary:
every request's `scope.tenant_id` **must match it** or the gateway returns `403`
before the backend runs. Keep the tenant consistent between ECHOMANCER and every
client below.

## 2 — Verify it's up

Two unauthenticated probes:

```bash
curl -s localhost:8080/health   # {"status":"ok"}      — liveness
curl -s localhost:8080/ready    # {"status":"ready"}   — deps reachable (503 until they are)
```

Use `/ready` as your orchestrator's readiness probe. Everything past this point
authenticates with the service token (`ECHOMANCER_TOKEN`).

## 3 — The scope, once

Every read and write carries a six-field **scope** — the whole access model:

| Field | Role |
|---|---|
| `tenant_id` | isolation boundary — must equal `ECHOMANCER_TENANT_ID` |
| `space_id` | a namespace within the tenant |
| `agent_id` | which agent wrote it. Does not narrow search or list; narrows `/v1/memory/context` |
| `session_id` | write provenance (a conversation) |
| `user_id` | the subject the memory is *about* |
| `visibility` | `private_user`, `channel`, `guild`, `tenant`, `global`, … |

**Search and list are keyed by `tenant_id`, `user_id` and `space_id`.** Two
agents in the same space asking about the same user find the same memories
through search and list. A
memory written in one space is invisible from another space. `session_id` is
stored for audit and never narrows a read. `agent_id` and `visibility` do not
narrow search or list, but `/v1/memory/context` renders a long-term fact only
when it was written under the same `agent_id` and `visibility` as the request.
Full model: [data-model.md](data-model.md).

## 4 — Write and read a memory

Any HTTP or MCP client can use this surface. A first write (extraction mode —
turns become durable memory and, with the preferred config, extracted facts):

```bash
export ECHOMANCER_URL=http://localhost:8080 TOKEN=<your ECHOMANCER_TOKEN>

curl -s $ECHOMANCER_URL/v1/memories \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{
    "scope": {"tenant_id":"acme","space_id":"demo","agent_id":"assistant",
              "session_id":"sess-1","user_id":"alice","visibility":"private_user"},
    "messages": [
      {"role":"user","content":"I moved from Seattle to Austin last March."},
      {"role":"assistant","content":"Got it — you’re in Austin now."}
    ],
    "infer": true
  }'
# {"results": [{"memory_id":"…","content":"…","event":"ADD","metadata":{}}]}
```

Then read prompt-ready, scope-checked, redacted `sections[]` for a query with
`POST /v1/memory/context`. Use the same `tenant_id`, `space_id`, `user_id`,
`agent_id` and `visibility` as the write. The session need not match.

```bash
curl -s $ECHOMANCER_URL/v1/memory/context \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{
    "scope": {"tenant_id":"acme","space_id":"demo","agent_id":"assistant",
              "session_id":"sess-2","user_id":"alice","visibility":"private_user"},
    "query": "Where does Alice live?", "max_items": 8
  }'
# {"sections": [{"source":"long_term_facts","content":"…Alice lives in Austin…","facts":[…]}]}
```

`POST /v1/memories/search` returns raw ranked hits instead of assembled context.
Full contract — list, edit/delete, promote, the filter DSL, the `/mcp` server:
[provider-surface.md](provider-surface.md).

> Extracted facts and the entity graph are a **write-path** capability: the payoff
> shows up on data ingested with the preferred config on, not retroactively. If a
> first read looks thin, confirm the write used `infer=true` and give background
> extraction a moment to flush.

## 5 — Optional: record a decision

Memories answer "what did someone say?". **Typed records** keep what a team
decided, promised or measured, each with its source quote and a status. They
are off by default. Turn them on and restart:

```bash
# in .env, or the environment of the ECHOMANCER container
ECHOMANCER_RECORDS_ENABLED=true
```

Write a first decision. Every record needs a `source` with a `uri` and the
exact `quote` that states it:

```bash
curl -s $ECHOMANCER_URL/v1/records \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{
    "scope": {"tenant_id":"acme","space_id":"company","agent_id":"assistant",
              "session_id":"sess-3","user_id":"alice","visibility":"tenant"},
    "kind": "decision", "subject": "acme",
    "statement": "We launch the beta in May.",
    "source": {"uri": "meeting://acme/2026-04-02",
               "quote": "Let us ship the beta in May."}
  }'
# {"record": {"record_id":"…","status":"proposed",…}, …}
```

It starts `proposed`. Confirm it with `POST /v1/records/{record_id}/status`.
From then on, search and context in the `company` space include it. The full
guide, with corrections and contradictions, is [records.md](records.md).

## Choosing a config

ECHOMANCER auto-loads **`configs/default.yaml`** — the benchmark-tuned preferred
config — on start. It turns on fact extraction, the entity graph, adaptive
routing and Chain-of-Note: extraction calls the chat model on every
extraction-mode write and routing calls it on every context or search query.
To pick another, point `ECHOMANCER_CONFIG_FILE` at a
`configs/runs/runN.yaml` or your own file; set it to `""` for the code
defaults (those four features off — a good choice on a small local model).
Precedence is **env vars → `.env` → the YAML file → code defaults**, so one env
var still overrides a single key. Catalogue: [`configs/`](../configs/README.md);
full setting reference: [configuration.md](configuration.md).

## Where to next

- [CAPABILITIES.md](CAPABILITIES.md) — what each read/write technique does and why.
- [provider-surface.md](provider-surface.md) — the complete HTTP contract + MCP.
- [operations.md](operations.md) — running it for real: health, the extraction
  worker, backup, scale.
- [security.md](security.md) — token classes, scope enforcement, redaction,
  federation safety.

> Benchmarking rather than integrating? The
> [ECHOMANCER bench](https://github.com/bromigos-org/echomancer-bench) harness
> ships a build-from-source variant of this stack that A/Bs feature flags against
> the official LOCOMO / LongMemEval judges.
