from datetime import datetime, timezone
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.core.events import EventInput, EventType, bind_event_to_tenant
from app.core.tenancy import (
    Permission,
    Role,
    TenantContext,
    TenantContextError,
    bind_tenant_context,
    current_tenant_context,
    require_permission,
)
from app.modules.base import DetectionFinding, DetectionResult, ModuleKey, Severity
from app.modules.registry import ModuleNotEnabledError, ModuleRegistry, UnsupportedEventError


def make_context(tenant_id="tenant-alpha", roles=frozenset({Role.ANALYST})):
    return TenantContext(
        tenant_id=tenant_id,
        actor_id="user-123",
        roles=roles,
        auth_method="test-auth-context",
    )


def make_event(event_type=EventType.BANKING_TRANSACTION):
    return EventInput(
        event_id=uuid4(),
        event_type=event_type,
        occurred_at=datetime(2026, 10, 30, 9, 0, tzinfo=timezone.utc),
        source="synthetic-test",
        subject_ref="opaque-ref-123456",
        attributes={"amount_minor": 250000, "channel": "mobile"},
    )


def test_event_tenant_comes_from_authenticated_context():
    bound = bind_event_to_tenant(make_event(), context=make_context("tenant-trusted"))
    assert bound.tenant_id == "tenant-trusted"


def test_client_cannot_set_tenant_id():
    with pytest.raises(ValidationError):
        EventInput(
            event_id=uuid4(),
            event_type=EventType.BANKING_TRANSACTION,
            occurred_at=datetime.now(timezone.utc),
            source="source-x",
            tenant_id="tenant-attacker",
        )


def test_event_requires_timezone():
    with pytest.raises(ValidationError):
        EventInput(
            event_id=uuid4(),
            event_type=EventType.BANKING_TRANSACTION,
            occurred_at=datetime(2026, 10, 30, 9, 0),
            source="source-x",
        )


def test_event_attributes_are_bounded():
    with pytest.raises(ValidationError):
        EventInput(
            event_id=uuid4(),
            event_type=EventType.BANKING_TRANSACTION,
            occurred_at=datetime.now(timezone.utc),
            source="synthetic-test",
            attributes={"message": "x" * 513},
        )
    with pytest.raises(ValidationError):
        EventInput(
            event_id=uuid4(),
            event_type=EventType.BANKING_TRANSACTION,
            occurred_at=datetime.now(timezone.utc),
            source="synthetic-test",
            attributes={f"field_{n}": n for n in range(41)},
        )


def test_context_scope_restores_previous_value():
    first, second = make_context("one"), make_context("two")
    assert current_tenant_context() is None
    with bind_tenant_context(first):
        assert current_tenant_context() == first
        with bind_tenant_context(second):
            assert current_tenant_context() == second
        assert current_tenant_context() == first
    assert current_tenant_context() is None


def test_evaluator_has_read_only_access():
    evaluator = make_context(roles=frozenset({Role.EVALUATOR}))
    assert evaluator.allows(Permission.ALERT_READ)
    assert not evaluator.allows(Permission.ALERT_REVIEW)
    assert not evaluator.allows(Permission.AUDIT_READ)
    with pytest.raises(TenantContextError):
        require_permission(Permission.ALERT_REVIEW, evaluator)


def test_missing_context_fails_closed():
    with pytest.raises(TenantContextError):
        require_permission(Permission.EVENT_INGEST)


def test_context_rejects_untyped_roles():
    with pytest.raises(ValueError):
        TenantContext(
            tenant_id="tenant-a",
            actor_id="user-a",
            roles=frozenset({"tenant_admin"}),
            auth_method="test",
        )


def test_context_copies_mutable_role_collections_before_authorizing():
    mutable_roles = [Role.ANALYST]
    context = TenantContext(
        tenant_id="tenant-a",
        actor_id="user-a",
        roles=mutable_roles,
        auth_method="test",
    )
    mutable_roles.append(Role.PLATFORM_ADMIN)
    assert context.roles == frozenset({Role.ANALYST})
    assert not context.allows(Permission.TENANT_MANAGE)


class FakeBankingModule:
    key = ModuleKey.BANKING
    supported_event_types = frozenset({EventType.BANKING_TRANSACTION})
    detector_version = "banking-rules-test-1"

    def analyse(self, event, context):
        return DetectionResult(
            module=self.key,
            event_id=str(event.event.event_id),
            detector_version=self.detector_version,
            priority_score=40,
            severity=Severity.MEDIUM,
            findings=(
                DetectionFinding(
                    code="TEST_SIGNAL",
                    severity=Severity.MEDIUM,
                    title="Illustrative test signal",
                    explanation="Synthetic test finding only.",
                ),
            ),
            explanation="Synthetic test result; human review required.",
        )


def test_registry_checks_entitlement_and_returns_explanation():
    registry = ModuleRegistry()
    registry.register(FakeBankingModule())
    context = make_context()
    event = bind_event_to_tenant(make_event(), context=context)

    with pytest.raises(ModuleNotEnabledError):
        registry.analyse(ModuleKey.BANKING, event, context=context, enabled_modules=set())

    result = registry.analyse(
        ModuleKey.BANKING,
        event,
        context=context,
        enabled_modules={ModuleKey.BANKING},
    )
    assert result.module == ModuleKey.BANKING
    assert result.event_id == str(event.event.event_id)
    assert result.priority_score == 40
    assert result.needs_human_review is True


def test_registry_blocks_cross_tenant_event():
    tenant_a, tenant_b = make_context("tenant-a"), make_context("tenant-b")
    event_a = bind_event_to_tenant(make_event(), context=tenant_a)
    registry = ModuleRegistry()
    registry.register(FakeBankingModule())
    with pytest.raises(TenantContextError):
        registry.analyse(
            ModuleKey.BANKING,
            event_a,
            context=tenant_b,
            enabled_modules={ModuleKey.BANKING},
        )


def test_registry_blocks_event_type_not_supported_by_module():
    context = make_context()
    event = bind_event_to_tenant(make_event(EventType.PHISHING_URL), context=context)
    registry = ModuleRegistry()
    registry.register(FakeBankingModule())
    with pytest.raises(UnsupportedEventError):
        registry.analyse(
            ModuleKey.BANKING,
            event,
            context=context,
            enabled_modules={ModuleKey.BANKING},
        )


def test_registry_rejects_duplicate_module():
    registry = ModuleRegistry()
    registry.register(FakeBankingModule())
    with pytest.raises(ValueError):
        registry.register(FakeBankingModule())
