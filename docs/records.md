# Company records

A memory answers "what did someone say?". A business also needs answers it
can stand behind: what was decided, what was promised, which policy applies,
what a metric was, what an experiment showed. ECHOMANCER keeps these as
**typed records**. Each record says where it came from, who stood behind it,
and whether it still holds. When a new record disagrees with a confirmed one,
ECHOMANCER opens a contradiction for someone to resolve instead of quietly
replacing the old one.

Records are off unless `ECHOMANCER_RECORDS_ENABLED=true`. The full contract is
in [provider-surface.md](provider-surface.md#typed-records) and the storage in
[data-model.md](data-model.md#typed-records).

## Why records, not memories

Studies of agent memory found that memory products handle corrected facts
worse than plain long context or keyword search (MemoryAgentBench,
arXiv 2507.05257). A store that lets a model decide what to overwrite loses
the history and cannot say which version is right. Records keep that
structural:

- **No quote, no record.** Every record carries a `source` with a `uri` and
  the exact `quote` that states it. A record without one, or with a blank
  quote, is refused with `422`.
- **Nothing is overwritten.** A correction is a new record that points at the
  one it corrects. The original keeps its text and is marked `corrected`.
- **Disagreements are surfaced.** A conflict with a confirmed record opens a
  contradiction item. Both records stay until someone resolves it.
- **Every change is attributed.** Each status change is appended to the
  record's history with who made it, when and why.

## The record

| Field | Meaning |
|---|---|
| `kind` | `decision`, `commitment`, `policy`, `metric`, `experiment_result` or `fact` |
| `subject` | what the record is about: a company, project, product, customer or person. It need not be a user |
| `attribute` | optional: the property it states, such as `refund_window` or `monthly_revenue` |
| `statement` | the record in one sentence |
| `value` | optional structured value: `{value, unit, period}`, for example `{"value": 120000, "unit": "USD", "period": "2026-10"}` |
| `source` | required: `{uri, quote, span?, author?, captured_at?}` |
| `valid_from`, `valid_to` | optional: when the record holds in the world (a date, or a timestamp with an offset) |
| `status` | `proposed`, `confirmed`, `corrected` or `rejected` |

Leave `author` out when the speaker is unknown. Never guess it.

## Status

```
proposed ──> confirmed ──> corrected
    │            │
    │            └──────> rejected
    ├──────────────────> corrected
    └──────────────────> rejected
```

- A record starts `proposed` unless its writer creates it `confirmed`.
  Records an agent **inferred** should stay proposed until a person or a
  source confirms them. A proposed record still shows up in context, marked
  "proposed, unconfirmed", so agents can use it without treating it as
  policy.
- `POST /v1/records/{id}/status` confirms or rejects. It needs a `reason`
  and may cite a `source`.
- `POST /v1/records/{id}/correct` writes the correction. Fields you leave
  out are copied from the original, and the correction needs its own
  `source`.
- `corrected` and `rejected` are final.

## Contradictions

When a record is written or confirmed, ECHOMANCER compares it with the
**confirmed** records of the same subject and kind in the same space. It opens
a contradiction when the two:

1. name the same `attribute` and the same value `period`,
2. hold over overlapping validity (a missing bound is open; a period that
   ends when the next one starts does not overlap), and
3. carry different values. Numbers compare as numbers (`100` equals
   `100.0`), text compares without case or extra spaces, and the unit is
   part of the value.

The rule never flags records that could both be true: different attributes,
different periods, non-overlapping validity, or the same value. Records
written as plain statements, with no attribute or value, are not compared by
the rule. Turn on `ECHOMANCER_RECORDS_MODEL_CHECK_ENABLED` to have one model
call judge those pairs. It can only open contradictions, and if it fails the
write still succeeds.

Each contradiction is `time_varying` or `fixed`:

- `time_varying`: the world can change the answer. Decisions, commitments,
  policies and running metrics are time-varying. Usually the older record
  was right until the newer one began.
- `fixed`: only one value was ever true. Experiment results, a metric for a
  named period, and facts are fixed. One of the two sources is wrong.

List open contradictions with `POST /v1/records/contradictions/list` and
resolve one with `POST /v1/records/contradictions/{id}/resolve`:

| Outcome | Effect |
|---|---|
| `keep_existing` | the new record is rejected |
| `keep_new` | the existing record is marked corrected by the new one, and a proposed new record is confirmed |
| `close_existing` | for time-varying records: a correction of the existing record ends its validity when the new record's begins. It cites your `evidence`, or the new record's source |
| `keep_both` | nothing changes. Use it when the two do not really conflict |

Each resolution records `resolution_source` (`review` for a review step or
agent, `owner` for a person), the reason, who resolved it and when. A
contradiction resolves once.

A contradiction compares two current records. When either of them is
rejected or corrected, by the status route, a correction, or another
contradiction's resolution, ECHOMANCER closes its open contradictions with
outcome `no_longer_applies`, `resolution_source: "rule"`, the user who made
the change, and the change as the reason (for example `record ... became
rejected: the email was a draft`). A correction is then checked on its own,
so a dispute that still holds opens again against the correction. Callers
cannot set `no_longer_applies` or `rule` themselves.

### Concurrent writes

Two agents can write conflicting records at the same moment. The check is
race-safe without a lock around the whole write:

1. **Write, then read.** Every write (create, confirm, correct) is committed
   before the check reads the space's confirmed records. Of two concurrent
   conflicting writes, the one whose check runs second always sees the
   other's committed record, so the pair is never missed.
2. **One open contradiction per pair.** Both checks may see the pair. Each
   open contradiction carries an `open_pair_key` (tenant, space and the two
   record ids, unordered) under a Neo4j unique constraint, and the write is
   a `MERGE` on it, which takes a lock: the second writer gets the existing
   contradiction instead of a duplicate. The key is removed when the
   contradiction is resolved, so the same pair can be disputed again later.
3. **No stale disputes.** After opening a contradiction, both records are
   read again; if either was rejected or corrected meanwhile, the
   contradiction is closed at once. The reject or correct itself closes the
   contradictions it can see, so between the two every interleaving ends
   with none left open for a record that is no longer current.

This relies on Neo4j's read-committed isolation and on each statement
committing before the next starts, which is how the memory SDK runs them.

## Privacy

The privacy erasure routes cover records. `POST /v1/scope/purge` with a
`space_id` deletes the space's records and contradictions; with a `user_id`
it deletes the records that user wrote or changed, with their
contradictions. `POST /v1/scope/erase` deletes the records and
contradictions that name a term anywhere in their text, source, history or
metadata. Records are deleted whole, history included. See
[security.md](security.md#privacy-erasure).

## Reading records

- **Search and context.** With records on, `POST /v1/memories/search` returns
  the matching records of the caller's space in `records`, and
  `POST /v1/memory/context` adds a `records` section. Each line shows the
  status, kind, subject, statement, value, validity, the quoted source and
  the record id. Corrected and rejected records are left out unless the
  request sets `include_record_history: true`. Set `include_records: false`
  to leave records out.
- **List.** `POST /v1/records/list` filters by `subject`, `kind`,
  `attribute`, `status`, `valid_at` (records that hold at that moment) and
  `as_of` (records written by then, with the status they had then).
- **One record.** `POST /v1/records/get` returns the record, its correction
  chain (oldest first) and its contradictions.
- **Markdown.** `POST /v1/records/export` returns one Markdown file of a
  subject's confirmed records, grouped by kind, with each source quote and
  the open contradictions. People and agents can read and diff it. Change
  the records through the API, not the file.

## Scope

Records are stored per **tenant and space**. Every read and write is pinned to
both, so a record never crosses a tenant or a space, and a contradiction only
ever compares records of one space. Within a space, records are shared by
everyone who works there: `user_id` and `agent_id` are stored as who wrote or
changed a record, not used as filters. Give each company its own deployment
and tenant, as with the rest of ECHOMANCER, and use spaces to separate, say,
the company's records from a project's.

Records are never federated: a federated caller gets none, and a fan-out
search never asks a peer for them.

## Who may change records

Anyone holding the service token (`ECHOMANCER_TOKEN`) can write, confirm,
correct, export and resolve. ECHOMANCER records who said they did it, but does
not check it. If only a person should confirm, put that rule in the service
that calls ECHOMANCER. Details: [security.md](security.md#typed-records).

## Over MCP

Records are HTTP only for now. The `/mcp` server's eight tools are memory tools;
none writes, confirms or corrects a record. With records on, MCP
`search_memory` and `get_context` do return records, but only those of the
`mcp` space that the MCP tools are pinned to, and only the HTTP API can write
there.

## Example

```bash
# The founder states a policy in a meeting. The lead records it, confirmed.
curl -fsS "$ECHOMANCER_URL/v1/records" \
  -H "Authorization: Bearer $ECHOMANCER_TOKEN" -H 'Content-Type: application/json' \
  -d '{
    "scope": {"tenant_id":"example-co","space_id":"company","agent_id":"lead",
              "session_id":"meeting-2026-10-30","user_id":"lead","visibility":"tenant"},
    "kind": "policy", "subject": "example-co", "attribute": "refund_window",
    "statement": "Refunds are accepted within 30 days.",
    "value": {"value": 30, "unit": "days"},
    "valid_from": "2026-01-01",
    "source": {"uri": "meeting://example-co/2026-10-30", "span": "00:12:31-00:12:58",
               "quote": "We agreed the refund window is 30 days.", "author": "founder"},
    "status": "confirmed",
    "reason": "stated by the founder"
  }'

# Later an email says 14 days from November. Recording it opens a contradiction.
curl -fsS "$ECHOMANCER_URL/v1/records" ... -d '{ ..., "value": {"value": 14, "unit": "days"},
  "valid_from": "2026-11-01", "source": {"uri": "mail://example-co/1234",
  "quote": "From November, refunds within 14 days."} }'
# -> {"record": {...}, "contradictions": [{"contradiction_id": "...", "kind": "time_varying", ...}]}

# The founder confirms the change: end the old policy when the new one starts.
curl -fsS "$ECHOMANCER_URL/v1/records/contradictions/<id>/resolve" ... \
  -d '{"scope": {...}, "outcome": "close_existing", "resolution_source": "owner",
       "reason": "the policy changed on 1 November"}'
```
