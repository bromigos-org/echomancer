# Memories in and out

A person's memories should go with them. ECHOMANCER exports a scope's memories in formats other tools read,
and imports what other tools export, so moving from one assistant to another, or to a self-hosted agent,
doesn't mean starting again.

| Format | `format` | What reads or writes it |
|---|---|---|
| Markdown, one memory per bullet | `markdown` | Claude's memory import takes pasted text like this, and so does ChatGPT, or any assistant you ask to remember it. Their memory exports are text of the same shape: numbered or bulleted lines |
| MCP memory server JSON Lines | `mcp-memory` | The MCP reference memory server (`@modelcontextprotocol/server-memory`): `entity` lines with `observations`, and `relation` lines. Any MCP client that runs that server can load the file |
| ECHOMANCER JSON Lines | `echomancer-jsonl` | ECHOMANCER itself, without loss: a header line (`"format": "echomancer.memories/1"`), then one line per memory with its id, text, times and metadata |

## Export

```http
POST /v1/memories/export
{ "scope": { ... }, "format": "markdown", "filters": { ... }, "limit": 1000 }
```

The response has the document in `content`, its `media_type`, `count`, `total` and `truncated`, which is true
when the scope holds more than `limit` (at most 5000). The reads are the same scoped, redacted reads as
`/v1/memories/list`, and `filters` is the same filter DSL ([provider-surface.md](provider-surface.md)). In
`mcp-memory` every memory becomes an observation of one entity named `user`.

## Import

```http
POST /v1/memories/import
{ "scope": { ... }, "format": "markdown", "content": "- Prefers metric units\n- ...", "source": "claude", "dry_run": true }
```

- **A dry run first.** `dry_run` defaults to `true`: the response lists what would be written and writes
  nothing. Send `"dry_run": false` to write.
- **Verbatim.** Each memory is one add with `infer: false`, so no model rewrites it. The usual write-time
  deduplication applies, so importing the same export twice updates memories rather than doubling them.
- **Marked.** Each memory's metadata says `imported: true`, `import_source` (your `source`, such as `claude`
  or `chatgpt`) and `import_format`. From `echomancer-jsonl`, the original id and creation time are kept as
  `original_id` and `original_created_at`. Scope keys in imported metadata (`user_id`, `tenant_id` and the
  rest) are dropped; the request's scope decides whose memory it is.
- **Limits.** The content is at most 1 MiB. At most 2000 memories per call, each cut to 4000 characters.
  Blank and repeated lines are counted in `skipped`.
- **Who may.** Both routes take the service token only. A federated peer can do neither.

In Markdown, a bullet (`-`, `*`, `+`, `•`) or a number (`1.`, `2)`) starts a memory, an indented line
continues it, and headings, rules and HTML comments are left out. A plain line is a memory too.

## Over MCP

With the MCP server on (`ECHOMANCER_MCP_ENABLED=true`), two tools do the same for an MCP client, in the
JSON Lines formats only (`echomancer-jsonl`, the default, or `mcp-memory`; Markdown stays on HTTP). Like
every MCP tool they work on the user's `mcp` scope, which the server builds itself
([provider-surface.md](provider-surface.md#mcp-server)).

- `memory_export(user_id, format="echomancer-jsonl", limit=1000)` returns the same fields as the HTTP export:
  the JSON Lines document in `content`, with `media_type`, `count`, `total` and `truncated`.
- `memory_import(content, user_id, format="echomancer-jsonl", source="mcp", dry_run=true)` takes a JSON Lines
  string and answers like the HTTP import. It is a dry run unless `dry_run=false`, writes verbatim, marks each
  memory (`import_source` defaults to `mcp`) and keeps the same limits. Text that is not the format's JSON
  Lines is refused with a tool error, and nothing is written.

The two surfaces share one implementation, so an export taken over MCP imports over HTTP and the other way
round.

## The open standards, as of December 2026

There is no agreed format for moving agent memory between tools yet. This is what each open effort defines,
read from its own documents:

- **Interoperable Context** (an open letter from OpenAI, Microsoft, NVIDIA and Notion, 2026-12-07) names MCP,
  AGENTS.md, Agent Skills and Agent Plugins as the foundations. It publishes no format, and it says that
  "conversation histories, memories, personalization, and other internal states" may stay private to a
  platform.
- **W3C AI Agent Memory Interoperability Community Group** has a charter (v1.1, 2026-11-23) and a draft
  catalogue of use cases. It has published no record format. Its charter points to an Internet-Draft for the
  protocol.
- **`draft-saihm-memory-protocol`** (an individual Internet-Draft, revision -03) stores each memory as an
  encrypted, signed cell whose content is one opaque string. It has no export or import operation, and its
  identifiers and signatures do not move to another store. When it settles, a cell's text and timestamp map to
  one ECHOMANCER memory.
- **Stanford's Human Context Protocol** is a position paper (ICML 2026): natural-language preferences with a
  category, read and written through REST or MCP under the person's control. It defines no schema yet. A
  preference maps to one memory, its category to metadata.
- **Claude and ChatGPT** export and import memory as plain text, which is the `markdown` format above.

As any of these publishes a stable record format, it becomes one more `format` here.
