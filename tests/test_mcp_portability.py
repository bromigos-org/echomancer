"""The MCP ``memory_export`` and ``memory_import`` tools.

The stand-in backend keeps what is added and lists it back the way the real
one does: newest first, only the calling scope's memories
(``MemoryBackend.list_memories``, src/echomancer/backend.py), paged by
``page``/``page_size`` (``MemoryListRequest`` refuses a page size over 200).
Adds go through the real ``require_memory_add_mode``
(src/echomancer/ingestion_policy.py), so it refuses what the real add refuses,
and stamp the scope into the metadata with the real ``write_metadata``
(src/echomancer/scope_policy.py).
"""

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from os import environ
from typing import cast

import pytest

_ = environ.setdefault("ECHOMANCER_TOKEN", "mcp-access")
_ = environ.setdefault("ECHOMANCER_READ_OPERATOR_TOKEN", "read-operator-token")
_ = environ.setdefault("ECHOMANCER_EXPORT_OPERATOR_TOKEN", "export-operator-token")
_ = environ.setdefault("ECHOMANCER_WRITE_OPERATOR_TOKEN", "write-operator-token")
_ = environ.setdefault("ECHOMANCER_ADMIN_OPERATOR_TOKEN", "admin-operator-token")
_ = environ.setdefault("NEO4J_URI", "bolt://neo4j.local:7687")
_ = environ.setdefault("NEO4J_PASSWORD", "inert-password")
_ = environ.setdefault("LITELLM_BASE_URL", "http://litellm.local/v1")
_ = environ.setdefault("LITELLM_API_KEY", "inert-litellm-key")

from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402
from mcp.types import CallToolResult  # noqa: E402
from pydantic import TypeAdapter  # noqa: E402

from echomancer.backend import MemoryBackend  # noqa: E402
from echomancer.ingestion_policy import require_memory_add_mode  # noqa: E402
from echomancer.mcp_server import build_mcp_server  # noqa: E402
from echomancer.models import (  # noqa: E402
    JsonObject,
    MemoryAddRequest,
    MemoryAddResponse,
    MemoryAddResult,
    MemoryExportRequest,
    MemoryImportRequest,
    MemoryListRequest,
    MemoryListResponse,
    MemoryRecord,
    MemoryScope,
    MemoryVisibility,
)
from echomancer.portability import FORMAT_NAME  # noqa: E402
from echomancer.portability_ops import export_memories, import_memories  # noqa: E402
from echomancer.scope_policy import write_metadata  # noqa: E402
from echomancer.settings import Settings  # noqa: E402

_JSON_OBJECT: TypeAdapter[JsonObject] = TypeAdapter(JsonObject)


@dataclass(slots=True)
class _Stored:
    scope: MemoryScope
    record: MemoryRecord


@dataclass(slots=True)
class StoringMemoryBackend:
    stored: list[_Stored] = field(default_factory=list)
    add_requests: list[MemoryAddRequest] = field(default_factory=list)
    list_requests: list[MemoryListRequest] = field(default_factory=list)

    async def add_memories(self, request: MemoryAddRequest) -> MemoryAddResponse:
        require_memory_add_mode(request)
        self.add_requests.append(request)
        content = request.content or request.messages[0].content
        memory_id = f"00000000-0000-0000-0000-{len(self.stored) + 1:012d}"
        record = MemoryRecord(
            memory_id=memory_id,
            content=content,
            metadata=write_metadata(request.scope, request.metadata, None),
            created_at=f"2026-12-01T10:00:{len(self.stored):02d}+00:00",
        )
        self.stored.append(_Stored(request.scope, record))
        return MemoryAddResponse(
            results=[
                MemoryAddResult(memory_id=memory_id, content=content, event="ADD")
            ],
        )

    async def list_memories(self, request: MemoryListRequest) -> MemoryListResponse:
        self.list_requests.append(request)
        mine = [
            item.record
            for item in reversed(self.stored)
            if _same_scope(item.scope, request.scope)
        ]
        start = (request.page - 1) * request.page_size
        return MemoryListResponse(
            results=mine[start : start + request.page_size],
            total=len(mine),
            page=request.page,
            page_size=request.page_size,
        )

    async def shutdown(self) -> None:
        return None


def _same_scope(left: MemoryScope, right: MemoryScope) -> bool:
    return (left.tenant_id, left.space_id, left.agent_id, left.user_id) == (
        right.tenant_id,
        right.space_id,
        right.agent_id,
        right.user_id,
    )


def _get_backend(stub: StoringMemoryBackend) -> Callable[[], MemoryBackend]:
    backend = cast("object", stub)
    return lambda: cast("MemoryBackend", backend)


def _structured(result: object) -> JsonObject:
    assert isinstance(result, CallToolResult)
    assert result.is_error is False
    payload = _JSON_OBJECT.validate_python(cast("object", result.structured_content))
    inner = payload.get("result", payload)
    assert isinstance(inner, dict)
    return inner


def _lines(text: str) -> list[JsonObject]:
    return [_JSON_OBJECT.validate_json(line) for line in text.splitlines() if line]


async def _seed(stub: StoringMemoryBackend, user_id: str, *contents: str) -> None:
    server = build_mcp_server(Settings(), _get_backend(stub))
    for content in contents:
        _ = await server.call_tool(
            "add_memory", {"content": content, "user_id": user_id}
        )


@pytest.mark.anyio
async def test_memory_export_returns_the_users_memories_as_json_lines() -> None:
    # Given: two memories for one user and one for somebody else.
    stub = StoringMemoryBackend()
    await _seed(stub, "789", "Prefers metric units", "Works in Python")
    await _seed(stub, "other", "Not Morgan's memory")
    server = build_mcp_server(Settings(), _get_backend(stub))

    # When: the user's memories are exported over MCP.
    result = _structured(await server.call_tool("memory_export", {"user_id": "789"}))

    # Then: content is ECHOMANCER JSON Lines with only that user's memories.
    assert result["format"] == "echomancer-jsonl"
    assert result["media_type"] == "application/jsonl"
    assert result["count"] == 2
    assert result["truncated"] is False
    content = result["content"]
    assert isinstance(content, str)
    rows = _lines(content)
    assert rows[0]["type"] == "header"
    assert rows[0]["format"] == FORMAT_NAME
    assert [row["content"] for row in rows[1:]] == [
        "Works in Python",
        "Prefers metric units",
    ]
    assert all(row["type"] == "memory" for row in rows[1:])
    # And: the read used the server-side MCP scope of that user.
    scope = stub.list_requests[-1].scope
    assert (scope.space_id, scope.session_id, scope.user_id) == (
        "mcp",
        "mcp:789",
        "789",
    )


@pytest.mark.anyio
async def test_memory_export_in_mcp_memory_format_and_with_a_limit() -> None:
    # Given: three memories for a user.
    stub = StoringMemoryBackend()
    await _seed(stub, "789", "One", "Two", "Three")
    server = build_mcp_server(Settings(), _get_backend(stub))

    # When: two are exported as the MCP memory server's JSON Lines.
    result = _structured(
        await server.call_tool(
            "memory_export",
            {"user_id": "789", "format": "mcp-memory", "limit": 2},
        ),
    )

    # Then: one entity line carries them, and the export says it was cut.
    assert result["count"] == 2
    assert result["total"] == 3
    assert result["truncated"] is True
    content = result["content"]
    assert isinstance(content, str)
    assert _lines(content) == [
        {
            "type": "entity",
            "name": "user",
            "entityType": "person",
            "observations": ["Three", "Two"],
        },
    ]


@pytest.mark.anyio
async def test_memory_export_refuses_markdown_and_an_out_of_range_limit() -> None:
    # Given: the MCP server.
    server = build_mcp_server(Settings(), _get_backend(StoringMemoryBackend()))

    # When / Then: a non-JSON-Lines format and a limit over 5000 are refused.
    with pytest.raises(ToolError):
        _ = await server.call_tool(
            "memory_export", {"user_id": "789", "format": "markdown"}
        )
    with pytest.raises(ToolError, match="limit"):
        _ = await server.call_tool("memory_export", {"user_id": "789", "limit": 5001})


@pytest.mark.anyio
async def test_memory_import_is_a_dry_run_by_default_and_writes_nothing() -> None:
    # Given: an ECHOMANCER export with two memories.
    stub = StoringMemoryBackend()
    await _seed(stub, "source", "Prefers metric units", "Works in Python")
    server = build_mcp_server(Settings(), _get_backend(stub))
    exported = _structured(
        await server.call_tool("memory_export", {"user_id": "source"})
    )
    adds_before = len(stub.add_requests)

    # When: it is imported for another user without saying dry_run.
    result = _structured(
        await server.call_tool(
            "memory_import",
            {"content": exported["content"], "user_id": "789"},
        ),
    )

    # Then: the plan lists both memories and nothing was written.
    assert result["dry_run"] is True
    assert result["count"] == 2
    items = result["items"]
    assert isinstance(items, list)
    assert [cast("JsonObject", item)["content"] for item in items] == [
        "Works in Python",
        "Prefers metric units",
    ]
    assert len(stub.add_requests) == adds_before


@pytest.mark.anyio
async def test_memory_import_restores_memories_into_the_users_scope() -> None:
    # Given: one user's memories exported over MCP.
    stub = StoringMemoryBackend()
    await _seed(stub, "source", "Prefers metric units", "Works in Python")
    server = build_mcp_server(Settings(), _get_backend(stub))
    exported = _structured(
        await server.call_tool("memory_export", {"user_id": "source"})
    )

    # When: the JSON Lines are imported for another user with dry_run=false.
    result = _structured(
        await server.call_tool(
            "memory_import",
            {"content": exported["content"], "user_id": "789", "dry_run": False},
        ),
    )

    # Then: each memory was written verbatim into that user's MCP scope.
    assert result["dry_run"] is False
    assert result["count"] == 2
    assert result["failed"] == []
    written = stub.add_requests[-2:]
    for request in written:
        assert request.infer is False
        assert request.scope.user_id == "789"
        assert request.scope.session_id == "mcp:789"
        assert request.scope.space_id == "mcp"
        assert request.metadata["imported"] is True
        assert request.metadata["import_source"] == "mcp"
        assert request.metadata["import_format"] == "echomancer-jsonl"
        assert "original_id" in request.metadata
        # The source scope's keys never ride along: the caller's scope decides.
        assert request.metadata.get("user_id") is None
    # And: listing the user's memories shows them.
    listed = _structured(await server.call_tool("list_memories", {"user_id": "789"}))
    results = listed["results"]
    assert isinstance(results, list)
    assert sorted(str(cast("JsonObject", item)["content"]) for item in results) == [
        "Prefers metric units",
        "Works in Python",
    ]


@pytest.mark.anyio
async def test_memory_import_reads_the_mcp_memory_servers_file() -> None:
    # Given: an entity file from the MCP reference memory server.
    stub = StoringMemoryBackend()
    server = build_mcp_server(Settings(), _get_backend(stub))
    text = "\n".join(
        json.dumps(row)
        for row in (
            {
                "type": "entity",
                "name": "user",
                "entityType": "person",
                "observations": ["Uses Neovim"],
            },
            {
                "type": "relation",
                "from": "Morgan",
                "to": "Acme",
                "relationType": "works_at",
            },
        )
    )

    # When: it is imported for a user.
    result = _structured(
        await server.call_tool(
            "memory_import",
            {
                "content": text,
                "user_id": "789",
                "format": "mcp-memory",
                "dry_run": False,
            },
        ),
    )

    # Then: both lines became memories.
    assert result["count"] == 2
    assert [request.content for request in stub.add_requests] == [
        "Uses Neovim",
        "Morgan works at Acme",
    ]


@pytest.mark.anyio
async def test_memory_import_refuses_text_that_is_not_json_lines() -> None:
    # Given: Markdown handed to the JSON Lines import.
    stub = StoringMemoryBackend()
    server = build_mcp_server(Settings(), _get_backend(stub))

    # When / Then: it is refused with a tool error and nothing is written.
    with pytest.raises(ToolError, match="not a JSON object"):
        _ = await server.call_tool(
            "memory_import",
            {"content": "- Prefers metric units", "user_id": "789", "dry_run": False},
        )
    with pytest.raises(ToolError, match="content"):
        _ = await server.call_tool(
            "memory_import",
            {"content": "", "user_id": "789", "dry_run": False},
        )
    assert stub.add_requests == []


def _http_scope(user_id: str) -> MemoryScope:
    return MemoryScope(
        tenant_id="default",
        space_id="app",
        agent_id="assistant",
        session_id=f"app:{user_id}",
        user_id=user_id,
        visibility=MemoryVisibility.PRIVATE_USER,
    )


@pytest.mark.anyio
async def test_an_mcp_export_imports_over_http_and_the_other_way_round() -> None:
    # Given: one memory added over MCP and one in an HTTP caller's scope.
    stub = StoringMemoryBackend()
    await _seed(stub, "789", "Prefers metric units")
    _ = await stub.add_memories(
        MemoryAddRequest(
            scope=_http_scope("789"), content="Works in Python", infer=False
        ),
    )
    server = build_mcp_server(Settings(), _get_backend(stub))

    # When: the MCP export goes into the import the HTTP route calls,
    exported = _structured(await server.call_tool("memory_export", {"user_id": "789"}))
    content = exported["content"]
    assert isinstance(content, str)
    over_http = await import_memories(
        cast("MemoryBackend", cast("object", stub)),
        MemoryImportRequest(
            scope=_http_scope("new"),
            format="echomancer-jsonl",
            content=content,
            dry_run=False,
        ),
    )
    # and the export the HTTP route calls goes into the MCP import.
    http_export = await export_memories(
        cast("MemoryBackend", cast("object", stub)),
        MemoryExportRequest(scope=_http_scope("789")),
    )
    over_mcp = _structured(
        await server.call_tool(
            "memory_import",
            {"content": http_export.content, "user_id": "new", "dry_run": False},
        ),
    )

    # Then: each side read the other's JSON Lines and wrote into its own scope.
    assert [item.content for item in over_http.items] == ["Prefers metric units"]
    assert over_mcp["count"] == 1
    assert stub.add_requests[-2].scope == _http_scope("new")
    assert stub.add_requests[-2].content == "Prefers metric units"
    assert stub.add_requests[-1].scope.space_id == "mcp"
    assert stub.add_requests[-1].scope.user_id == "new"
    assert stub.add_requests[-1].content == "Works in Python"
