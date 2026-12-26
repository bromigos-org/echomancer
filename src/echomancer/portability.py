"""Memories in and out of ECHOMANCER, in formats other tools read and write.

There is no agreed format for moving an agent's memory between tools yet
(docs/portability.md says what the open efforts define so far), so this
module speaks the ones that work today:

- ``markdown``: one memory per bullet. Claude's memory import takes pasted
  text like this, and so do ChatGPT and most assistants when asked to
  remember it; their own memory exports are text of the same shape.
- ``mcp-memory``: the JSON Lines file of the MCP reference memory server
  (``@modelcontextprotocol/server-memory``): ``entity`` lines with
  ``observations`` and ``relation`` lines. Every MCP client that runs that
  server can load it.
- ``echomancer-jsonl``: ECHOMANCER's own, lossless: a header line, then one
  line per memory with its id, text, times and metadata.

Parsing and rendering are pure functions; ``portability_ops.py`` does the
reads and writes, for the HTTP routes and the MCP tools alike.
"""

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Final

from pydantic import TypeAdapter, ValidationError

from echomancer.models import JsonObject, MemoryPortableFormat, MemoryRecord

FORMAT_NAME: Final[str] = "echomancer.memories/1"
MAX_ITEMS: Final[int] = 2000
MAX_ITEM_CHARS: Final[int] = 4000
MEDIA_TYPES: Final[dict[MemoryPortableFormat, str]] = {
    "echomancer-jsonl": "application/jsonl",
    "markdown": "text/markdown",
    "mcp-memory": "application/jsonl",
}
SELF_ENTITY: Final[str] = "user"
_JSON_OBJECT: Final[TypeAdapter[JsonObject]] = TypeAdapter(JsonObject)

_BULLET: Final[re.Pattern[str]] = re.compile(r"^\s*(?:[-*+•]|\d{1,3}[.)])\s+(.*)$")
_HEADING: Final[re.Pattern[str]] = re.compile(r"^\s*(?:#{1,6}\s|<!--.*-->\s*$)")


class PortableFormatError(ValueError):
    """Text that is not in the format it was said to be in."""


@dataclass(frozen=True, slots=True)
class PortableMemory:
    """One memory to bring in: its words and what is known about it."""

    content: str
    metadata: JsonObject = field(default_factory=dict)


@dataclass(slots=True)
class ParsedImport:
    items: list[PortableMemory] = field(default_factory=list)
    skipped: int = 0


def render(
    fmt: MemoryPortableFormat,
    records: Sequence[MemoryRecord],
    *,
    now: datetime | None = None,
) -> str:
    """The records as one document in ``fmt``."""
    moment = (now or datetime.now(UTC)).isoformat()
    if fmt == "markdown":
        lines = [
            "# Memories",
            "",
            f"<!-- Exported from ECHOMANCER on {moment[:10]}: one memory a line. -->",
            "",
        ]
        lines += [f"- {_one_line(record.content)}" for record in records]
        return "\n".join(lines) + "\n"
    if fmt == "mcp-memory":
        entity: JsonObject = {
            "type": "entity",
            "name": SELF_ENTITY,
            "entityType": "person",
            "observations": [_one_line(record.content) for record in records],
        }
        return json.dumps(entity, ensure_ascii=False) + "\n" if records else ""
    header: JsonObject = {
        "type": "header",
        "format": FORMAT_NAME,
        "exported_at": moment,
        "count": len(records),
    }
    out = [json.dumps(header, ensure_ascii=False)]
    for record in records:
        line: JsonObject = {
            "type": "memory",
            "id": record.memory_id,
            "content": record.content,
            "created_at": record.created_at,
            "updated_at": record.updated_at,
            "metadata": record.metadata,
        }
        out.append(json.dumps(line, ensure_ascii=False))
    return "\n".join(out) + "\n"


def parse(fmt: MemoryPortableFormat, text: str) -> ParsedImport:
    """The memories in ``text``, read as ``fmt``.

    Raises:
        PortableFormatError: a line that is not the format's own.

    """
    if fmt == "markdown":
        parsed = _parse_markdown(text)
    elif fmt == "mcp-memory":
        parsed = _parse_mcp_memory(text)
    else:
        parsed = _parse_echomancer(text)
    kept: list[PortableMemory] = []
    seen: set[str] = set()
    for item in parsed.items:
        words = item.content.strip()
        if not words or words.casefold() in seen or len(kept) >= MAX_ITEMS:
            parsed.skipped += 1
            continue
        seen.add(words.casefold())
        kept.append(PortableMemory(words[:MAX_ITEM_CHARS], item.metadata))
    parsed.items = kept
    return parsed


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _parse_markdown(text: str) -> ParsedImport:
    """Bullets, numbered items or plain lines; an indented line continues one."""
    out = ParsedImport()
    current: list[str] = []

    def flush() -> None:
        if current:
            out.items.append(PortableMemory(" ".join(current)))
            current.clear()

    for raw in text.replace("\r\n", "\n").split("\n"):
        if not raw.strip() or _HEADING.match(raw) or raw.strip() in {"---", "***"}:
            flush()
            continue
        bullet = _BULLET.match(raw)
        if bullet:
            flush()
            current.append(bullet.group(1).strip())
        elif current and raw[:1] in {" ", "\t"}:
            current.append(raw.strip())
        else:
            flush()
            current.append(raw.strip())
    flush()
    return out


def _json_lines(text: str) -> list[JsonObject]:
    rows: list[JsonObject] = []
    for number, raw in enumerate(text.splitlines(), start=1):
        if not raw.strip():
            continue
        try:
            rows.append(_JSON_OBJECT.validate_json(raw))
        except ValidationError as error:
            message = f"line {number} is not a JSON object"
            raise PortableFormatError(message) from error
    return rows


def _parse_mcp_memory(text: str) -> ParsedImport:
    """Entities' observations and relations, as sentences."""
    out = ParsedImport()
    for row in _json_lines(text):
        kind = row.get("type")
        if kind == "entity":
            name = _text(row.get("name"))
            entity_type = _text(row.get("entityType"))
            observations = row.get("observations")
            if not isinstance(observations, list):
                out.skipped += 1
                continue
            for observation in observations:
                words = _text(observation)
                if not words:
                    out.skipped += 1
                    continue
                about = "" if name in {"", SELF_ENTITY} else f"{name}: "
                metadata: JsonObject = {"entity": name} if name else {}
                if entity_type:
                    metadata["entity_type"] = entity_type
                out.items.append(PortableMemory(f"{about}{words}", metadata))
        elif kind == "relation":
            source, relation, target = (
                _text(row.get("from")),
                _text(row.get("relationType")),
                _text(row.get("to")),
            )
            if source and relation and target:
                words = f"{source} {relation.replace('_', ' ')} {target}"
                out.items.append(PortableMemory(words, {"relation": relation}))
            else:
                out.skipped += 1
        else:
            out.skipped += 1
    return out


def _parse_echomancer(text: str) -> ParsedImport:
    out = ParsedImport()
    rows = _json_lines(text)
    if rows and rows[0].get("type") == "header":
        if rows[0].get("format") != FORMAT_NAME:
            message = f"the header says {rows[0].get('format')!r}, not {FORMAT_NAME}"
            raise PortableFormatError(message)
        rows = rows[1:]
    for row in rows:
        words = _text(row.get("content"))
        if row.get("type") != "memory" or not words:
            out.skipped += 1
            continue
        metadata: JsonObject = {}
        given = row.get("metadata")
        if isinstance(given, dict):
            metadata.update(given)
        for key, target in (
            ("id", "original_id"),
            ("created_at", "original_created_at"),
        ):
            value = _text(row.get(key))
            if value:
                metadata[target] = value
        out.items.append(PortableMemory(words, metadata))
    return out


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""
