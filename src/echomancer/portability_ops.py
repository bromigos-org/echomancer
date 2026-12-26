"""Memory export and import against the backend, shared by HTTP and MCP.

``export_memories`` reads a scope's memories page by page (the same scoped,
redacted reads ``list_memories`` makes) and renders them in the asked format.
``import_memories`` parses another tool's export and, unless it is a dry run,
writes each memory verbatim (``infer=false``) with where it came from in its
metadata. The HTTP routes (``routes/portability.py``) and the MCP tools
(``mcp_server.py``) both call these, so the two surfaces cannot drift.
"""

import logging
from typing import Final

from echomancer.backend import BackendRequestError, MemoryBackend
from echomancer.models import (
    JsonObject,
    MemoryAddRequest,
    MemoryExportRequest,
    MemoryExportResponse,
    MemoryImportItem,
    MemoryImportRequest,
    MemoryImportResponse,
    MemoryListRequest,
    MemoryRecord,
)
from echomancer.portability import MEDIA_TYPES, parse, render

_LOGGER: Final[logging.Logger] = logging.getLogger(__name__)
_PAGE_SIZE: Final[int] = 200
_RESERVED_METADATA: Final[frozenset[str]] = frozenset(
    {"tenant_id", "space_id", "agent_id", "session_id", "user_id", "visibility"},
)


async def export_memories(
    memory: MemoryBackend,
    request: MemoryExportRequest,
) -> MemoryExportResponse:
    """The scope's memories as one document in the asked format.

    Raises:
        BackendRequestError: the backend refused a read (a bad filter).

    """
    records: list[MemoryRecord] = []
    total = 0
    page = 1
    while len(records) < request.limit:
        listing = await memory.list_memories(
            MemoryListRequest(
                scope=request.scope,
                filters=request.filters,
                page=page,
                page_size=_PAGE_SIZE,
            ),
        )
        total = listing.total
        records.extend(listing.results)
        if len(listing.results) < _PAGE_SIZE or page * _PAGE_SIZE >= total:
            break
        page += 1
    kept = records[: request.limit]
    _LOGGER.info(
        "memories exported",
        extra={
            "tenant_id": request.scope.tenant_id,
            "format": request.format,
            "count": len(kept),
        },
    )
    return MemoryExportResponse(
        format=request.format,
        media_type=MEDIA_TYPES[request.format],
        count=len(kept),
        total=max(total, len(kept)),
        truncated=max(total, len(records)) > len(kept),
        content=render(request.format, kept),
    )


async def import_memories(
    memory: MemoryBackend,
    request: MemoryImportRequest,
) -> MemoryImportResponse:
    """Plan, and unless it is a dry run write, the memories in an export.

    Raises:
        PortableFormatError: the content is not in the format it was said to be.

    """
    parsed = parse(request.format, request.content)
    stamp: JsonObject = {
        "imported": True,
        "import_source": request.source,
        "import_format": request.format,
    }
    planned = [
        MemoryImportItem(
            content=item.content,
            metadata={
                key: value
                for key, value in item.metadata.items()
                if key not in _RESERVED_METADATA
            }
            | stamp,
        )
        for item in parsed.items
    ]
    if request.dry_run:
        return MemoryImportResponse(
            format=request.format,
            dry_run=True,
            count=len(planned),
            skipped=parsed.skipped,
            items=planned,
        )
    written: list[MemoryImportItem] = []
    failed: list[str] = []
    for item in planned:
        try:
            added = await memory.add_memories(
                MemoryAddRequest(
                    scope=request.scope,
                    content=item.content,
                    infer=False,
                    metadata=item.metadata,
                ),
            )
        except BackendRequestError as error:
            failed.append(f"{item.content[:60]}: {error.detail}")
            continue
        first = added.results[0] if added.results else None
        written.append(
            item.model_copy(
                update={
                    "memory_id": first.memory_id if first else None,
                    "event": first.event if first else None,
                },
            ),
        )
    _LOGGER.info(
        "memories imported",
        extra={
            "tenant_id": request.scope.tenant_id,
            "format": request.format,
            "source": request.source,
            "written": len(written),
            "failed": len(failed),
        },
    )
    return MemoryImportResponse(
        format=request.format,
        dry_run=False,
        count=len(written),
        skipped=parsed.skipped,
        items=written,
        failed=failed,
    )
