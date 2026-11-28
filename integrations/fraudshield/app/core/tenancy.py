from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass
from enum import StrEnum
from typing import Iterator

class Role(StrEnum):
    PLATFORM_ADMIN = "platform_admin"
    TENANT_ADMIN = "tenant_admin"
    ANALYST = "analyst"
    AUDITOR = "auditor"
    EVALUATOR = "evaluator"

class Permission(StrEnum):
    TENANT_READ = "tenant:read"
    TENANT_MANAGE = "tenant:manage"
    USER_MANAGE = "user:manage"
    MODULE_MANAGE = "module:manage"
    CONFIG_MANAGE = "config:manage"
    EVENT_INGEST = "event:ingest"
    EVENT_ANALYSE = "event:analyse"
    ALERT_READ = "alert:read"
    ALERT_REVIEW = "alert:review"
    AUDIT_READ = "audit:read"
    INTELLIGENCE_PROPOSE = "intelligence:propose"
    INTELLIGENCE_APPROVE = "intelligence:approve"
    INTELLIGENCE_QUERY = "intelligence:query"
    INTELLIGENCE_REVOKE = "intelligence:revoke"
    INTELLIGENCE_ADMIN = "intelligence:admin"
    INTELLIGENCE_MEMBERSHIP_REQUEST = "intelligence:membership_request"
    PHISHING_POLICY_MANAGE = "phishing:policy_manage"
    INTEGRATION_MANAGE = "integration:manage"

_ROLE_PERMISSIONS: dict[Role, frozenset[Permission]] = {
    Role.PLATFORM_ADMIN: frozenset(Permission),
    Role.TENANT_ADMIN: frozenset({
        Permission.TENANT_READ, Permission.USER_MANAGE, Permission.MODULE_MANAGE,
        Permission.CONFIG_MANAGE, Permission.EVENT_INGEST, Permission.EVENT_ANALYSE,
        Permission.ALERT_READ, Permission.ALERT_REVIEW, Permission.AUDIT_READ,
        Permission.INTELLIGENCE_PROPOSE, Permission.INTELLIGENCE_APPROVE,
        Permission.INTELLIGENCE_QUERY, Permission.INTELLIGENCE_REVOKE,
        Permission.INTELLIGENCE_MEMBERSHIP_REQUEST,
        Permission.PHISHING_POLICY_MANAGE, Permission.INTEGRATION_MANAGE,
    }),
    Role.ANALYST: frozenset({
        Permission.TENANT_READ, Permission.EVENT_INGEST, Permission.EVENT_ANALYSE,
        Permission.ALERT_READ, Permission.ALERT_REVIEW,
        Permission.INTELLIGENCE_PROPOSE, Permission.INTELLIGENCE_QUERY,
    }),
    Role.AUDITOR: frozenset({Permission.TENANT_READ, Permission.ALERT_READ, Permission.AUDIT_READ}),
    Role.EVALUATOR: frozenset({Permission.TENANT_READ, Permission.ALERT_READ}),
}

@dataclass(frozen=True, slots=True)
class TenantContext:
    """Trusted identity established by authentication middleware, never from request JSON."""
    tenant_id: str
    actor_id: str
    roles: frozenset[Role]
    auth_method: str
    permission_overrides: frozenset[Permission] | None = None
    source_system: str | None = None
    allowed_event_types: frozenset[str] | None = None

    def __post_init__(self) -> None:
        if not self.tenant_id.strip() or not self.actor_id.strip() or not self.auth_method.strip():
            raise ValueError("tenant_id, actor_id and auth_method must be non-empty")
        try:
            immutable_roles = frozenset(self.roles)
        except TypeError as exc:
            raise ValueError("roles must be an iterable of Role values") from exc
        object.__setattr__(self, "roles", immutable_roles)
        if not immutable_roles or any(not isinstance(role, Role) for role in immutable_roles):
            raise ValueError("roles must be a non-empty collection of Role values")
        if self.permission_overrides is not None:
            try:
                immutable_permissions = frozenset(self.permission_overrides)
            except TypeError as exc:
                raise ValueError("permission_overrides must be an iterable of Permission values") from exc
            if any(not isinstance(permission, Permission) for permission in immutable_permissions):
                raise ValueError("permission_overrides must contain Permission values only")
            object.__setattr__(self, "permission_overrides", immutable_permissions)
        if self.source_system is not None:
            if not self.source_system.strip() or len(self.source_system) > 80:
                raise ValueError("source_system must be a non-empty identifier of at most 80 characters")
        if self.allowed_event_types is not None:
            try:
                immutable_event_types = frozenset(self.allowed_event_types)
            except TypeError as exc:
                raise ValueError("allowed_event_types must be an iterable of strings") from exc
            if any(not isinstance(item, str) or not item.strip() for item in immutable_event_types):
                raise ValueError("allowed_event_types must contain non-empty strings only")
            object.__setattr__(self, "allowed_event_types", immutable_event_types)

    def allows(self, permission: Permission) -> bool:
        # A scoped credential may only exercise the explicitly issued permissions.
        # Overrides replace role permissions rather than adding to them.
        if self.permission_overrides is not None:
            return permission in self.permission_overrides
        return any(permission in _ROLE_PERMISSIONS[role] for role in self.roles)

class TenantContextError(PermissionError):
    """Raised when trusted tenant identity or permission is missing."""

_current_tenant: ContextVar[TenantContext | None] = ContextVar("fraudshield_current_tenant", default=None)

def current_tenant_context() -> TenantContext | None:
    return _current_tenant.get()

def require_tenant_context() -> TenantContext:
    context = current_tenant_context()
    if context is None:
        raise TenantContextError("Authenticated tenant context is required")
    return context

def require_permission(permission: Permission, context: TenantContext | None = None) -> TenantContext:
    resolved = context or require_tenant_context()
    if not resolved.allows(permission):
        raise TenantContextError(f"Permission denied: {permission.value}")
    return resolved

@contextmanager
def bind_tenant_context(context: TenantContext) -> Iterator[None]:
    """Bind an authenticated context for one request/task and always restore it."""
    token: Token[TenantContext | None] = _current_tenant.set(context)
    try:
        yield
    finally:
        _current_tenant.reset(token)
