"""Portability routes: a scope's memories out, and another tool's in.

``POST /v1/memories/export`` reads the scope's memories page by page (the
same scoped, redacted reads ``/v1/memories/list`` makes) and renders them in
the asked format. ``POST /v1/memories/import`` reads another tool's export
and, unless it is a dry run (the default), writes each memory verbatim
(``infer=false``) with where it came from in its metadata. Both take the
service token only: a federated peer can do neither.
"""

import logging
from collections.abc import Callable
from typing import Annotated, Final

from fastapi import Depends, FastAPI, HTTPException

from echomancer.auth import Authenticator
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
from echomancer.portability import MEDIA_TYPES, PortableFormatError, parse, render

_LOGGER: Final[logging.Logger] = logging.getLogger(__name__)
_PAGE_SIZE: Final[int] = 200
_RESERVED_METADATA: Final[frozenset[str]] = frozenset(
    {"tenant_id", "space_id", "agent_id", "session_id", "user_id", "visibility"},
)


def register_portability_routes(
    app: FastAPI,
    authenticator: Authenticator,
    get_backend: Callable[[], MemoryBackend],
) -> None:
    @app.post(
        "/v1/memories/export",
        dependencies=[Depends(authenticator.require_token)],
    )
    async def export_memories(
        request: MemoryExportRequest,
        memory: Annotated[MemoryBackend, Depends(get_backend)],
    ) -> MemoryExportResponse:
        authenticator.require_scope(request.scope)
        records: list[MemoryRecord] = []
        total = 0
        page = 1
        try:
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
        except BackendRequestError as error:
            raise HTTPException(status_code=400, detail=error.detail) from error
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

    @app.post(
        "/v1/memories/import",
        dependencies=[Depends(authenticator.require_token)],
    )
    async def import_memories(
        request: MemoryImportRequest,
        memory: Annotated[MemoryBackend, Depends(get_backend)],
    ) -> MemoryImportResponse:
        authenticator.require_scope(request.scope)
        try:
            parsed = parse(request.format, request.content)
        except PortableFormatError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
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
