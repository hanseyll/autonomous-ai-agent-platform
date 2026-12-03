"""FastAPI dependencies: container access and authentication."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Header, Request

from app.container import Container
from app.core.security import Principal
from app.domain.errors import Unauthenticated


def get_container(request: Request) -> Container:
    container: Container = request.app.state.container
    return container


def get_principal(
    container: Annotated[Container, Depends(get_container)],
    authorization: Annotated[str | None, Header()] = None,
    x_api_key: Annotated[str | None, Header()] = None,
) -> Principal:
    if not container.authenticator.configured:
        raise Unauthenticated("no API keys are configured (set API_KEYS)")
    presented = x_api_key
    if authorization and authorization.lower().startswith("bearer "):
        presented = authorization[7:].strip()
    return container.authenticator.authenticate(presented)


ContainerDep = Annotated[Container, Depends(get_container)]
PrincipalDep = Annotated[Principal, Depends(get_principal)]
