"""Streamable-HTTP MCP surface for the ECHOMANCER memory gateway.

The MCP module stays thin: every tool builds a server-side scope, delegates to
the shared ``MemoryBackend`` operations, and returns redacted gateway payloads.
Bearer auth is enforced by an ASGI wrapper before the MCP transport runs, and
the whole mount is feature-flagged behind ``ECHOMANCER_MCP_ENABLED``.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Final, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, TypeAdapter, ValidationError
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from echomancer.backend import BackendRequestError, MemoryBackend, MemoryNotFoundError
from echomancer.constant_time import constant_time_equal
from echomancer.models import (
    BackendReadiness,
    JsonObject,
    JsonValue,
    MemoryAddRequest,
    MemoryContextRequest,
    MemoryDeleteRequest,
    MemoryExportRequest,
    MemoryImportRequest,
    MemoryListRequest,
    MemoryMessage,
    MemoryScope,
    MemorySearchRequest,
    MemoryVisibility,
)
from echomancer.portability import PortableFormatError
from echomancer.portability_ops import export_memories, import_memories
from echomancer.redaction import redact_secrets
from echomancer.settings import Settings

_JSON_OBJECT_ADAPTER: Final[TypeAdapter[JsonObject]] = TypeAdapter(JsonObject)
_MCP_SPACE_ID: Final[str] = "mcp"
_EDIT_DISABLED_DETAIL: Final[str] = "Memory editing is disabled by service policy."

# The MCP tools move memories as JSON Lines only; Markdown stays on HTTP.
type McpPortableFormat = Literal["echomancer-jsonl", "mcp-memory"]


def build_mcp_server(  # noqa: C901 - tool grouping is intentional.
    settings: Settings,
    get_backend: Callable[[], MemoryBackend],
) -> MCPServer:
    server = MCPServer(
        name="echomancer",
        instructions="Scoped long-term memory tools backed by the ECHOMANCER gateway.",
    )

    @server.tool(
        description=(
            "Store a memory for a user. Set infer=true to extract from "
            "conversation text instead of storing it verbatim."
        ),
    )
    async def add_memory(
        content: str,
        user_id: str,
        metadata: dict[str, JsonValue] | None = None,
        infer: bool = False,
    ) -> JsonObject:
        request = MemoryAddRequest(
            scope=_mcp_scope(settings, user_id),
            messages=([MemoryMessage(role="user", content=content)] if infer else []),
            content=None if infer else content,
            infer=infer,
            metadata=metadata or {},
        )
        try:
            return _payload(await get_backend().add_memories(request))
        except BackendRequestError as error:
            raise ToolError(error.detail) from error

    @server.tool(
        description="Semantic search over a user's long-term memories.",
    )
    async def search_memory(
        query: str,
        user_id: str,
        limit: int = 8,
    ) -> JsonObject:
        request = MemorySearchRequest(
            scope=_mcp_scope(settings, user_id),
            query=query,
            limit=limit,
        )
        try:
            return _payload(await get_backend().search_memories(request))
        except BackendRequestError as error:
            raise ToolError(error.detail) from error

    @server.tool(
        description="Assemble combined prompt-safe memory context for a query.",
    )
    async def get_context(
        query: str,
        user_id: str,
        max_items: int = 8,
    ) -> JsonObject:
        request = MemoryContextRequest(
            scope=_mcp_scope(settings, user_id),
            query=query,
            max_items=max_items,
        )
        return _payload(await get_backend().get_memory_context(request))

    @server.tool(
        description="List a user's memories, newest first.",
    )
    async def list_memories(user_id: str, page: int = 1) -> JsonObject:
        request = MemoryListRequest(
            scope=_mcp_scope(settings, user_id),
            page=page,
        )
        try:
            return _payload(await get_backend().list_memories(request))
        except BackendRequestError as error:
            raise ToolError(error.detail) from error

    @server.tool(
        description="Delete one memory owned by the user.",
    )
    async def delete_memory(memory_id: str, user_id: str) -> JsonObject:
        if not settings.echomancer_memory_edit_enabled:
            raise ToolError(_EDIT_DISABLED_DETAIL)
        request = MemoryDeleteRequest(scope=_mcp_scope(settings, user_id))
        try:
            return _payload(await get_backend().delete_memory(memory_id, request))
        except MemoryNotFoundError as error:
            raise ToolError(error.detail) from error

    @server.tool(
        description=(
            "Export a user's memories as one JSON Lines string in `content`: "
            "echomancer-jsonl (lossless: a header line, then one line per "
            "memory) or mcp-memory (the MCP memory server's entity file)."
        ),
    )
    async def memory_export(
        user_id: str,
        format: McpPortableFormat = "echomancer-jsonl",  # noqa: A002 - matches HTTP.
        limit: int = 1000,
    ) -> JsonObject:
        try:
            request = MemoryExportRequest(
                scope=_mcp_scope(settings, user_id),
                format=format,
                limit=limit,
            )
            return _payload(await export_memories(get_backend(), request))
        except ValidationError as error:
            raise ToolError(_validation_detail(error)) from error
        except BackendRequestError as error:
            raise ToolError(error.detail) from error

    @server.tool(
        description=(
            "Import memories for a user from a JSON Lines string (echomancer-jsonl "
            "or mcp-memory). dry_run defaults to true: it lists what would be "
            "written and writes nothing. Set dry_run=false to write each memory "
            "verbatim into the user's scope."
        ),
    )
    async def memory_import(
        content: str,
        user_id: str,
        format: McpPortableFormat = "echomancer-jsonl",  # noqa: A002 - matches HTTP.
        source: str = "mcp",
        dry_run: bool = True,
    ) -> JsonObject:
        try:
            request = MemoryImportRequest(
                scope=_mcp_scope(settings, user_id),
                format=format,
                content=content,
                source=source,
                dry_run=dry_run,
            )
            return _payload(await import_memories(get_backend(), request))
        except ValidationError as error:
            raise ToolError(_validation_detail(error)) from error
        except PortableFormatError as error:
            raise ToolError(str(error)) from error

    @server.tool(
        description="Report service readiness and redacted backend diagnostics.",
    )
    async def get_status() -> JsonObject:
        memory = get_backend()
        readiness = await memory.readiness()
        diagnostics = memory.diagnostics(readiness)
        return {
            "service": "echomancer",
            "status": "ready" if _is_ready(readiness) else "unavailable",
            "diagnostics": _redacted_payload(diagnostics),
        }

    return server


def mcp_http_app(server: MCPServer) -> ASGIApp:
    """Build the stateless streamable-HTTP app mounted at ``/mcp``.

    mcp 2 moved the transport options off the server constructor. Rebinding
    protection stays off explicitly: left unset, the SDK enables it for its
    default ``127.0.0.1`` host and would answer 421 to every request that
    reaches the mount through a real hostname.
    """
    return server.streamable_http_app(
        streamable_http_path="/",
        stateless_http=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=False,
        ),
    )


@dataclass(frozen=True, slots=True)
class BearerTokenMiddleware:
    app: ASGIApp
    token: str

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if not self._is_authorized(Headers(scope=scope).get("authorization")):
            response = JSONResponse(
                status_code=401,
                content={"detail": "invalid bearer token"},
            )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)

    def _is_authorized(self, header: str | None) -> bool:
        if header is None:
            return False
        prefix, _, credentials = header.partition(" ")
        return (
            prefix.lower() == "bearer"
            and bool(credentials)
            and constant_time_equal(credentials, self.token)
        )


def _mcp_scope(settings: Settings, user_id: str) -> MemoryScope:
    return MemoryScope(
        tenant_id=settings.echomancer_tenant_id,
        space_id=_MCP_SPACE_ID,
        agent_id=settings.echomancer_mcp_agent_id,
        session_id=f"{_MCP_SPACE_ID}:{user_id}",
        user_id=user_id,
        visibility=MemoryVisibility.PRIVATE_USER,
    )


def _validation_detail(error: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(str(part) for part in issue['loc'])}: {issue['msg']}"
        for issue in error.errors()
    )


def _is_ready(readiness: BackendReadiness) -> bool:
    return (
        readiness.graph == "ready"
        and readiness.schema_status == "ready"
        and readiness.buffer_status == "ready"
    )


def _payload(model: BaseModel) -> JsonObject:
    """Dump a gateway response that the backend already redacted outbound."""
    return _JSON_OBJECT_ADAPTER.validate_python(model.model_dump(mode="json"))


def _redacted_payload(model: BaseModel) -> JsonObject:
    redacted = redact_secrets(_payload(model))
    if isinstance(redacted, dict):
        return redacted
    return {}
