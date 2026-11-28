from __future__ import annotations

from collections.abc import Iterable

from app.core.events import TenantBoundEvent
from app.core.tenancy import (
    Permission,
    TenantContext,
    TenantContextError,
    require_permission,
)
from app.modules.base import DetectionModule, DetectionResult, ModuleKey


class ModuleNotEnabledError(PermissionError):
    """Raised when a tenant has not been granted the requested module."""


class UnsupportedEventError(ValueError):
    """Raised when an event is routed to a module that does not support it."""


class ModuleRegistry:
    """In-process registry with server-side entitlement checks.

    The entitlement iterable must be loaded from trusted server-side tenant policy,
    never copied directly from request payloads or frontend state.
    """

    def __init__(self) -> None:
        self._modules: dict[ModuleKey, DetectionModule] = {}

    def register(self, module: DetectionModule) -> None:
        if module.key in self._modules:
            raise ValueError(f"Module already registered: {module.key.value}")
        if not module.detector_version.strip():
            raise ValueError("detector_version must not be empty")
        if not module.supported_event_types:
            raise ValueError("a module must declare at least one supported event type")
        self._modules[module.key] = module

    def registered_modules(self) -> tuple[ModuleKey, ...]:
        return tuple(sorted(self._modules, key=lambda key: key.value))

    def analyse(
        self,
        module_key: ModuleKey,
        event: TenantBoundEvent,
        *,
        context: TenantContext,
        enabled_modules: Iterable[ModuleKey],
    ) -> DetectionResult:
        trusted = require_permission(Permission.EVENT_ANALYSE, context)
        if event.tenant_id != trusted.tenant_id:
            raise TenantContextError("Event tenant does not match authenticated tenant context")

        entitlements = frozenset(enabled_modules)
        if module_key not in entitlements:
            raise ModuleNotEnabledError(f"Module is not enabled for tenant: {module_key.value}")

        module = self._modules.get(module_key)
        if module is None:
            raise KeyError(f"Module is not registered: {module_key.value}")
        if event.event.event_type not in module.supported_event_types:
            raise UnsupportedEventError(
                f"{module_key.value} does not support {event.event.event_type.value}"
            )

        result = module.analyse(event, trusted)
        if result.module != module_key or result.event_id != str(event.event.event_id):
            raise ValueError("Module returned a result that does not match the requested event")
        if result.detector_version != module.detector_version:
            raise ValueError("Module result detector version does not match registered version")
        return result
