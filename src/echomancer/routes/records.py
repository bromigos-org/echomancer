"""Typed record routes (``/v1/records``), behind ``ECHOMANCER_RECORDS_ENABLED``.

Off, none of these routes is registered (404, absent from the OpenAPI
schema). On, they take the normal service token and the usual request scope:
a scope for another tenant is refused with ``403`` before the backend runs,
and every read and write is confined to the scope's tenant and space. The
federation token is refused (``403``): records have no shareable consent tag.
"""

from collections.abc import Callable
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException

from echomancer.auth import Authenticator
from echomancer.backend import MemoryBackend, RecordsBackend
from echomancer.models import (
    ContradictionListRequest,
    ContradictionListResponse,
    ContradictionResolveRequest,
    ContradictionResolveResponse,
    RecordCorrectRequest,
    RecordCorrectResponse,
    RecordCreateRequest,
    RecordExportRequest,
    RecordExportResponse,
    RecordGetRequest,
    RecordGetResponse,
    RecordListRequest,
    RecordListResponse,
    RecordStatusRequest,
    RecordWriteResponse,
)
from echomancer.records import (
    RecordConflictError,
    RecordNotFoundError,
    RecordRequestError,
    RecordService,
)
from echomancer.settings import Settings


def register_record_routes(  # noqa: C901 - route grouping is intentional.
    app: FastAPI,
    settings: Settings,
    authenticator: Authenticator,
    get_backend: Callable[[], MemoryBackend],
) -> None:
    if not settings.echomancer_records_enabled:
        return

    @app.post(
        "/v1/records",
        dependencies=[Depends(authenticator.require_token)],
    )
    async def create_record(
        request: RecordCreateRequest,
        memory: Annotated[MemoryBackend, Depends(get_backend)],
    ) -> RecordWriteResponse:
        authenticator.require_scope(request.scope)
        try:
            return await _service(memory).create(request)
        except RecordRequestError as error:
            raise HTTPException(status_code=400, detail=error.detail) from error

    @app.post(
        "/v1/records/get",
        dependencies=[Depends(authenticator.require_token)],
    )
    async def get_record(
        request: RecordGetRequest,
        memory: Annotated[MemoryBackend, Depends(get_backend)],
    ) -> RecordGetResponse:
        authenticator.require_scope(request.scope)
        try:
            return await _service(memory).get(request)
        except RecordNotFoundError as error:
            raise HTTPException(status_code=404, detail=error.detail) from error

    @app.post(
        "/v1/records/list",
        dependencies=[Depends(authenticator.require_token)],
    )
    async def list_records(
        request: RecordListRequest,
        memory: Annotated[MemoryBackend, Depends(get_backend)],
    ) -> RecordListResponse:
        authenticator.require_scope(request.scope)
        return await _service(memory).list_records(request)

    @app.post(
        "/v1/records/export",
        dependencies=[Depends(authenticator.require_token)],
    )
    async def export_records(
        request: RecordExportRequest,
        memory: Annotated[MemoryBackend, Depends(get_backend)],
    ) -> RecordExportResponse:
        authenticator.require_scope(request.scope)
        return await _service(memory).export(request)

    @app.post(
        "/v1/records/contradictions/list",
        dependencies=[Depends(authenticator.require_token)],
    )
    async def list_contradictions(
        request: ContradictionListRequest,
        memory: Annotated[MemoryBackend, Depends(get_backend)],
    ) -> ContradictionListResponse:
        authenticator.require_scope(request.scope)
        return await _service(memory).list_contradictions(request)

    @app.post(
        "/v1/records/contradictions/{contradiction_id}/resolve",
        dependencies=[Depends(authenticator.require_token)],
    )
    async def resolve_contradiction(
        contradiction_id: str,
        request: ContradictionResolveRequest,
        memory: Annotated[MemoryBackend, Depends(get_backend)],
    ) -> ContradictionResolveResponse:
        authenticator.require_scope(request.scope)
        try:
            return await _service(memory).resolve_contradiction(
                contradiction_id,
                request,
            )
        except RecordRequestError as error:
            raise HTTPException(status_code=400, detail=error.detail) from error
        except RecordNotFoundError as error:
            raise HTTPException(status_code=404, detail=error.detail) from error
        except RecordConflictError as error:
            raise HTTPException(status_code=409, detail=error.detail) from error

    @app.post(
        "/v1/records/{record_id}/status",
        dependencies=[Depends(authenticator.require_token)],
    )
    async def set_record_status(
        record_id: str,
        request: RecordStatusRequest,
        memory: Annotated[MemoryBackend, Depends(get_backend)],
    ) -> RecordWriteResponse:
        authenticator.require_scope(request.scope)
        try:
            return await _service(memory).set_status(record_id, request)
        except RecordNotFoundError as error:
            raise HTTPException(status_code=404, detail=error.detail) from error
        except RecordConflictError as error:
            raise HTTPException(status_code=409, detail=error.detail) from error

    @app.post(
        "/v1/records/{record_id}/correct",
        dependencies=[Depends(authenticator.require_token)],
    )
    async def correct_record(
        record_id: str,
        request: RecordCorrectRequest,
        memory: Annotated[MemoryBackend, Depends(get_backend)],
    ) -> RecordCorrectResponse:
        authenticator.require_scope(request.scope)
        try:
            return await _service(memory).correct(record_id, request)
        except RecordRequestError as error:
            raise HTTPException(status_code=400, detail=error.detail) from error
        except RecordNotFoundError as error:
            raise HTTPException(status_code=404, detail=error.detail) from error
        except RecordConflictError as error:
            raise HTTPException(status_code=409, detail=error.detail) from error


def _service(memory: MemoryBackend) -> RecordService:
    if not isinstance(memory, RecordsBackend):
        raise HTTPException(status_code=501, detail="Records are unavailable.")
    return memory.records
