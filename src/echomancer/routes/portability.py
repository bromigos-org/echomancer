"""Portability routes: a scope's memories out, and another tool's in.

``POST /v1/memories/export`` reads the scope's memories page by page (the
same scoped, redacted reads ``/v1/memories/list`` makes) and renders them in
the asked format. ``POST /v1/memories/import`` reads another tool's export
and, unless it is a dry run (the default), writes each memory verbatim
(``infer=false``) with where it came from in its metadata. Both take the
service token only: a federated peer can do neither. The work itself is in
``portability_ops.py``, which the MCP tools share.
"""

from collections.abc import Callable
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException

from echomancer.auth import Authenticator
from echomancer.backend import BackendRequestError, MemoryBackend
from echomancer.models import (
    MemoryExportRequest,
    MemoryExportResponse,
    MemoryImportRequest,
    MemoryImportResponse,
)
from echomancer.portability import PortableFormatError
from echomancer.portability_ops import export_memories as export_scope
from echomancer.portability_ops import import_memories as import_scope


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
        try:
            return await export_scope(memory, request)
        except BackendRequestError as error:
            raise HTTPException(status_code=400, detail=error.detail) from error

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
            return await import_scope(memory, request)
        except PortableFormatError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
