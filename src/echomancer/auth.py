from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from echomancer.constant_time import constant_time_equal
from echomancer.models import MemoryScope
from echomancer.settings import Settings

_bearer = HTTPBearer(auto_error=False)


class MemoryCaller(StrEnum):
    SERVICE = "service"
    FEDERATED = "federated"


@dataclass(frozen=True, slots=True)
class Authenticator:
    token: str
    federation_token: str
    read_operator_token: str
    export_operator_token: str
    write_operator_token: str
    admin_operator_token: str
    tenant_id: str

    def require_token(
        self,
        credentials: Annotated[
            HTTPAuthorizationCredentials | None,
            Depends(_bearer),
        ],
    ) -> None:
        if credentials is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="invalid bearer token",
            )
        if constant_time_equal(credentials.credentials, self.token):
            return
        if self._matches_federation_token(credentials.credentials):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="federation token is not authorized for this route",
            )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid bearer token",
        )

    def resolve_memory_caller(
        self,
        credentials: Annotated[
            HTTPAuthorizationCredentials | None,
            Depends(_bearer),
        ],
    ) -> MemoryCaller:
        if credentials is not None:
            if constant_time_equal(credentials.credentials, self.token):
                return MemoryCaller.SERVICE
            if self._matches_federation_token(credentials.credentials):
                return MemoryCaller.FEDERATED
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid bearer token",
        )

    def _matches_federation_token(self, candidate: str) -> bool:
        return bool(self.federation_token) and constant_time_equal(
            candidate,
            self.federation_token,
        )

    def require_read_operator(
        self,
        credentials: Annotated[
            HTTPAuthorizationCredentials | None,
            Depends(_bearer),
        ],
    ) -> None:
        self._require_operator_token(credentials, self.read_operator_token)

    def require_export_operator(
        self,
        credentials: Annotated[
            HTTPAuthorizationCredentials | None,
            Depends(_bearer),
        ],
    ) -> None:
        self._require_operator_token(credentials, self.export_operator_token)

    def require_write_operator(
        self,
        credentials: Annotated[
            HTTPAuthorizationCredentials | None,
            Depends(_bearer),
        ],
    ) -> None:
        self._require_operator_token(credentials, self.write_operator_token)

    def require_admin_operator(
        self,
        credentials: Annotated[
            HTTPAuthorizationCredentials | None,
            Depends(_bearer),
        ],
    ) -> None:
        self._require_operator_token(credentials, self.admin_operator_token)

    def require_scope(self, scope: MemoryScope) -> None:
        if not constant_time_equal(scope.tenant_id, self.tenant_id):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="scope is not authorized for this token",
            )

    def require_tenant(self, tenant_id: str) -> None:
        if not constant_time_equal(tenant_id, self.tenant_id):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="scope is not authorized for this token",
            )

    def _require_operator_token(
        self,
        credentials: HTTPAuthorizationCredentials | None,
        token: str,
    ) -> None:
        if credentials is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="invalid bearer token",
            )
        if not constant_time_equal(credentials.credentials, token):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="operator token class is not authorized",
            )


def build_authenticator(settings: Settings) -> Authenticator:
    return Authenticator(
        token=settings.echomancer_token,
        federation_token=settings.echomancer_federation_token,
        read_operator_token=settings.echomancer_read_operator_token,
        export_operator_token=settings.echomancer_export_operator_token,
        write_operator_token=settings.echomancer_write_operator_token,
        admin_operator_token=settings.echomancer_admin_operator_token,
        tenant_id=settings.echomancer_tenant_id,
    )
