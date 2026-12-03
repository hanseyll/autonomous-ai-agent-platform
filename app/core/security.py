"""Authentication (API keys from the environment) and role-based authorization.

The permission set of an execution is snapshotted from the *human* principal who
created it. The model never sees or edits it, so it cannot grant itself permissions.
"""

from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass, field
from enum import StrEnum

from app.domain.errors import Forbidden, Unauthenticated


class Permission(StrEnum):
    EXECUTIONS_READ = "executions:read"
    EXECUTIONS_CREATE = "executions:create"
    EXECUTIONS_CANCEL = "executions:cancel"
    APPROVALS_DECIDE = "approvals:decide"
    TOOLS_READ = "tools:read"
    MEMORY_MANAGE = "memory:manage"
    ORDERS_READ = "orders:read"
    TICKETS_READ = "tickets:read"
    TICKETS_WRITE = "tickets:write"
    NOTIFICATIONS_SEND = "notifications:send"


_VIEWER = {Permission.EXECUTIONS_READ, Permission.TOOLS_READ}
_OPERATOR = _VIEWER | {
    Permission.EXECUTIONS_CREATE,
    Permission.EXECUTIONS_CANCEL,
    Permission.ORDERS_READ,
    Permission.TICKETS_READ,
    Permission.TICKETS_WRITE,
}
_APPROVER = _VIEWER | {Permission.APPROVALS_DECIDE}
ROLE_PERMISSIONS: dict[str, frozenset[Permission]] = {
    "viewer": frozenset(_VIEWER),
    "operator": frozenset(_OPERATOR),
    "approver": frozenset(_APPROVER),
    "admin": frozenset(Permission),
}


@dataclass(frozen=True)
class Principal:
    subject: str
    roles: tuple[str, ...]
    permissions: frozenset[str] = field(default_factory=frozenset)

    @classmethod
    def from_roles(cls, subject: str, roles: tuple[str, ...]) -> Principal:
        perms: set[str] = set()
        for role in roles:
            perms |= {p.value for p in ROLE_PERMISSIONS.get(role, frozenset())}
        return cls(subject=subject, roles=roles, permissions=frozenset(perms))

    def has(self, permission: Permission | str) -> bool:
        return str(permission) in self.permissions

    def require(self, permission: Permission | str) -> None:
        if not self.has(permission):
            raise Forbidden(f"missing permission '{permission}'")

    def to_dict(self) -> dict[str, object]:
        return {
            "subject": self.subject,
            "roles": list(self.roles),
            "permissions": sorted(self.permissions),
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> Principal:
        roles = tuple(str(r) for r in data.get("roles", []))  # type: ignore[attr-defined]
        perms = frozenset(str(p) for p in data.get("permissions", []))  # type: ignore[attr-defined]
        return cls(subject=str(data["subject"]), roles=roles, permissions=perms)


def _digest(key: str) -> bytes:
    return hashlib.sha256(key.encode()).digest()


class ApiKeyAuthenticator:
    """Maps API keys to principals. Only SHA-256 digests are kept in memory."""

    def __init__(self, spec: str) -> None:
        self._entries: list[tuple[bytes, Principal]] = []
        for raw in (item.strip() for item in spec.split(",")):
            if not raw:
                continue
            parts = raw.split(":", 2)
            if len(parts) != 3 or not all(parts):
                raise ValueError("API_KEYS entries must look like subject:role:key")
            subject, role, key = parts
            roles = tuple(r for r in role.split("+") if r)
            unknown = [r for r in roles if r not in ROLE_PERMISSIONS]
            if unknown:
                raise ValueError(f"unknown role(s) in API_KEYS: {unknown}")
            if len(key) < 16:
                raise ValueError("API keys must be at least 16 characters")
            self._entries.append((_digest(key), Principal.from_roles(subject, roles)))

    @property
    def configured(self) -> bool:
        return bool(self._entries)

    def authenticate(self, presented: str | None) -> Principal:
        if not presented:
            raise Unauthenticated("missing API key")
        digest = _digest(presented)
        match: Principal | None = None
        for stored, principal in self._entries:  # constant-time compare against every entry
            if hmac.compare_digest(stored, digest):
                match = principal
        if match is None:
            raise Unauthenticated("invalid API key")
        return match
