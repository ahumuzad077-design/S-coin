from __future__ import annotations

from datetime import datetime, timezone
from tempfile import TemporaryDirectory
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.events import EventInput, EventType, bind_event_to_tenant
from app.core.tenant_store import TenantDataStore
from app.core.tenancy import Role, TenantContext, TenantContextError
from app.main import app
from app.modules.base import ModuleKey, Severity
from app.modules.enterprise import EnterpriseDetectionModule, EnterprisePolicy
from app.tenant_api import get_store


def make_context(
    tenant_id: str = "enterprise-alpha",
    role: Role = Role.ANALYST,
) -> TenantContext:
    return TenantContext(
        tenant_id=tenant_id,
        actor_id="synthetic-enterprise-analyst",
        roles=frozenset({role}),
        auth_method="unit-test",
    )


def make_event(event_type: EventType, attributes: dict, *, context: TenantContext | None = None):
    owner = context or make_context()
    event = EventInput(
        event_id=uuid4(),
        event_type=event_type,
        occurred_at=datetime.now(timezone.utc),
        source="synthetic-enterprise-test",
        subject_ref="enterprise-subject-token-001",
        attributes=attributes,
    )
    return bind_event_to_tenant(event, context=owner)


def test_vendor_bank_detail_change_without_independent_verification_is_high_priority():
    context = make_context()
    event = make_event(
        EventType.ENTERPRISE_VENDOR_CHANGE_REQUESTED,
        {
            "vendor_ref": "opaque-vendor-token-0001",
            "payment_instruction_ref": "opaque-instruction-token-001",
            "vendor_age_days": 4,
            "new_vendor": True,
            "bank_detail_changed": True,
            "out_of_band_verification": False,
            "approval_chain_changed": True,
            "sender_domain_mismatch": True,
        },
        context=context,
    )

    result = EnterpriseDetectionModule().analyse(event, context)
    codes = {finding.code for finding in result.findings}

    assert result.module == ModuleKey.ENTERPRISE
    assert result.priority_score == 100
    assert result.severity == Severity.CRITICAL
    assert {
        "ENT_BANK_DETAIL_CHANGE",
        "ENT_NEW_OR_UNAPPROVED_VENDOR",
        "ENT_NO_OUT_OF_BAND_VERIFICATION",
        "ENT_APPROVAL_CHAIN_CHANGED",
        "ENT_REQUEST_SENDER_MISMATCH",
    }.issubset(codes)
    assert result.needs_human_review is True
    assert all(finding.evidence_refs == (f"event:{event.event.event_id}",) for finding in result.findings)
    assert "not a probability" in result.explanation


def test_duplicate_invoice_and_approval_chain_change_are_detected():
    context = make_context()
    event = make_event(
        EventType.ENTERPRISE_INVOICE_CHANGE,
        {
            "vendor_age_days": 400,
            "duplicate_invoice_count": 3,
            "approval_chain_changed": True,
            "invoice_ref": "opaque-invoice-token-0001",
            "invoice_amount_minor": 8000000,
            "currency": "UGX",
        },
        context=context,
    )

    result = EnterpriseDetectionModule().analyse(event, context)
    codes = {finding.code for finding in result.findings}

    assert "ENT_POSSIBLE_DUPLICATE_INVOICE" in codes
    assert "ENT_APPROVAL_CHAIN_CHANGED" in codes
    assert result.priority_score == 50
    assert result.severity == Severity.HIGH
    assert result.needs_human_review is True


def test_employee_reported_bec_signals_are_explained():
    context = make_context()
    event = make_event(
        EventType.ENTERPRISE_EMPLOYEE_REPORTED_THREAT,
        {
            "report_category": "bec",
            "reported_channel": "email",
            "urgent_payment_request": True,
            "credential_request": True,
            "sender_domain_mismatch": True,
            "reply_to_mismatch": True,
            "lookalike_domain": True,
            "suspicious_link_count": 1,
        },
        context=context,
    )

    result = EnterpriseDetectionModule().analyse(event, context)
    codes = {finding.code for finding in result.findings}

    assert result.module == ModuleKey.ENTERPRISE
    assert result.priority_score == 100
    assert result.severity == Severity.CRITICAL
    assert {
        "ENT_EMPLOYEE_THREAT_REPORT",
        "ENT_REPORTED_CREDENTIAL_REQUEST",
        "ENT_REPORTED_SENDER_MISMATCH",
        "ENT_REPORTED_REPLY_TO_MISMATCH",
        "ENT_REPORTED_LOOKALIKE_DOMAIN",
        "ENT_REPORTED_SUSPICIOUS_LINKS",
    }.issubset(codes)


def test_identity_activity_reports_bec_related_privilege_and_account_signals():
    context = make_context()
    event = make_event(
        EventType.ENTERPRISE_IDENTITY_ACTIVITY,
        {
            "failed_login_count": 6,
            "new_device": True,
            "mfa_result": "denied",
            "role_change": True,
            "privileged_access": True,
            "credential_request": True,
        },
        context=context,
    )

    result = EnterpriseDetectionModule().analyse(event, context)
    codes = {finding.code for finding in result.findings}

    assert {
        "ENT_IDENTITY_FAILED_LOGIN_BURST",
        "ENT_IDENTITY_NEW_DEVICE",
        "ENT_IDENTITY_MFA_FAILURE",
        "ENT_PRIVILEGE_ROLE_CHANGE",
        "ENT_PRIVILEGED_ACCESS",
        "ENT_CREDENTIAL_REQUEST",
    }.issubset(codes)
    assert result.severity == Severity.CRITICAL


def test_benign_invoice_event_has_no_findings_and_is_not_declared_safe():
    context = make_context()
    event = make_event(
        EventType.ENTERPRISE_INVOICE_CHANGE,
        {
            "vendor_age_days": 900,
            "bank_detail_changed": False,
            "duplicate_invoice_count": 1,
            "approval_chain_changed": False,
            "payment_due_days": 10,
        },
        context=context,
    )

    result = EnterpriseDetectionModule().analyse(event, context)

    assert result.priority_score == 0
    assert result.severity == Severity.INFO
    assert result.findings == ()
    assert "not proof" in result.explanation
    assert result.needs_human_review is True


def test_wrongly_typed_boolean_and_integer_signals_do_not_trigger_rules():
    context = make_context()
    event = make_event(
        EventType.ENTERPRISE_VENDOR_CHANGE_REQUESTED,
        {
            "bank_detail_changed": "true",
            "vendor_age_days": True,
            "out_of_band_verification": "false",
        },
        context=context,
    )

    result = EnterpriseDetectionModule().analyse(event, context)

    assert result.priority_score == 0
    assert result.findings == ()


def test_policy_rejects_non_positive_thresholds():
    with pytest.raises(ValueError):
        EnterpriseDetectionModule(EnterprisePolicy(new_vendor_age_days=0))
    with pytest.raises(ValueError):
        EnterpriseDetectionModule(EnterprisePolicy(duplicate_invoice_min_count=0))


def test_module_rejects_cross_tenant_context():
    owner = make_context("enterprise-alpha")
    other = make_context("enterprise-bravo")
    event = make_event(EventType.ENTERPRISE_PAYMENT_INSTRUCTION_CHANGED, {
        "bank_detail_changed": True,
    }, context=owner)

    with pytest.raises(TenantContextError):
        EnterpriseDetectionModule().analyse(event, other)


def test_read_only_evaluator_cannot_run_enterprise_analysis():
    analyst = make_context(role=Role.ANALYST)
    evaluator = make_context(role=Role.EVALUATOR)
    event = make_event(EventType.ENTERPRISE_EMPLOYEE_REPORTED_THREAT, {
        "report_category": "bec",
    }, context=analyst)

    with pytest.raises(TenantContextError):
        EnterpriseDetectionModule().analyse(event, evaluator)


def test_direct_vendor_invoice_and_instruction_references_must_be_opaque():
    for key in ("vendor_ref", "invoice_ref", "payment_instruction_ref", "payee_ref"):
        with pytest.raises(ValidationError):
            EventInput(
                event_id=uuid4(),
                event_type=EventType.ENTERPRISE_VENDOR_CHANGE_REQUESTED,
                occurred_at=datetime.now(timezone.utc),
                source="synthetic-enterprise-test",
                attributes={key: "12345678"},
            )


def test_raw_email_and_account_details_are_rejected():
    for key in ("email_body", "raw_email", "account_number", "bank_account_number", "iban", "sender_email"):
        with pytest.raises(ValidationError):
            EventInput(
                event_id=uuid4(),
                event_type=EventType.ENTERPRISE_EMPLOYEE_REPORTED_THREAT,
                occurred_at=datetime.now(timezone.utc),
                source="synthetic-enterprise-test",
                attributes={key: "do-not-store"},
            )


@pytest.fixture
def enterprise_api():
    with TemporaryDirectory() as directory:
        store = TenantDataStore(f"{directory}/enterprise-test.db")
        store.initialize()
        store.create_tenant("enterprise-institution-a", "Enterprise Institution A")
        store.create_tenant("enterprise-institution-b", "Enterprise Institution B")
        alpha_key = store.issue_credential(
            tenant_id="enterprise-institution-a",
            actor_id="enterprise-analyst-a",
            role=Role.ANALYST,
            label="enterprise-test",
        )
        bravo_key = store.issue_credential(
            tenant_id="enterprise-institution-b",
            actor_id="enterprise-analyst-b",
            role=Role.ANALYST,
            label="enterprise-test",
        )
        app.dependency_overrides[get_store] = lambda: store
        try:
            yield TestClient(app), store, alpha_key, bravo_key
        finally:
            app.dependency_overrides.pop(get_store, None)


def auth(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def test_enterprise_event_is_assessed_and_tenant_scoped(enterprise_api):
    client, store, alpha_key, bravo_key = enterprise_api
    event_id = str(uuid4())
    response = client.post(
        "/api/v1/events",
        headers=auth(alpha_key),
        json={
            "event_id": event_id,
            "event_type": "enterprise.payment_instruction_changed",
            "occurred_at": datetime.now(timezone.utc).isoformat(),
            "source": "synthetic-ap-connector",
            "subject_ref": "enterprise-case-token-0001",
            "attributes": {
                "vendor_ref": "enterprise-vendor-token-0001",
                "payment_instruction_ref": "enterprise-instruction-token-001",
                "vendor_age_days": 2,
                "bank_detail_changed": True,
                "out_of_band_verification": False,
                "approval_chain_changed": True,
                "sender_domain_mismatch": True,
            },
        },
    )

    assert response.status_code == 202, response.text
    assert response.json()["enterprise_assessment"]["module"] == "enterprise"
    assert response.json()["enterprise_assessment"]["findings"]
    assert response.json()["enterprise_assessment"]["needs_human_review"] is True
    assert "no invoice, vendor or payment instruction was changed" in response.json()["decision_boundary"]

    own = client.get(f"/api/v1/assessments/{event_id}/enterprise", headers=auth(alpha_key))
    other = client.get(f"/api/v1/assessments/{event_id}/enterprise", headers=auth(bravo_key))
    assert own.status_code == 200
    assert own.json()["module"] == "enterprise"
    assert other.status_code == 404

    modules = client.get("/api/v1/modules", headers=auth(alpha_key))
    enterprise = next(item for item in modules.json()["modules"] if item["key"] == "enterprise")
    assert enterprise["status"] == "enabled_for_evaluation"
    assert "vendor_impersonation_and_new_vendor_risk" in enterprise["capabilities"]


def test_new_evaluation_tenants_receive_enterprise_entitlement():
    with TemporaryDirectory() as directory:
        store = TenantDataStore(f"{directory}/enterprise-entitlement.db")
        store.initialize()
        store.create_tenant("enterprise-new-tenant", "Enterprise New Tenant")
        assert "enterprise" in store.enabled_modules("enterprise-new-tenant")


def test_existing_tenant_entitlement_can_be_enabled_using_operator_script(tmp_path):
    import os
    import subprocess
    import sys
    from pathlib import Path

    database = tmp_path / "script-entitlement.db"
    store = TenantDataStore(database)
    store.initialize()
    store.create_tenant("enterprise-legacy-tenant", "Enterprise Legacy Tenant")
    connection = store.connect()
    try:
        connection.execute(
            "UPDATE enterprise_tenant_modules SET enabled=0 WHERE tenant_id=? AND module_key='enterprise'",
            ("enterprise-legacy-tenant",),
        )
        connection.commit()
    finally:
        connection.close()

    script = Path(__file__).resolve().parents[1] / "scripts" / "enable_enterprise_module.py"
    env = dict(os.environ)
    env["FRAUDSTOP_DB"] = str(database)
    # Run outside the repository root, as a local operator would.
    result = subprocess.run(
        [
            sys.executable, str(script),
            "--tenant-id", "enterprise-legacy-tenant",
            "--actor-id", "local-test-operator",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert "Enabled Enterprise Shield" in result.stdout
    assert "enterprise" in store.enabled_modules("enterprise-legacy-tenant")

    connection = store.connect()
    try:
        audit = connection.execute(
            """
            SELECT action, details_json FROM enterprise_tenant_audit
            WHERE tenant_id=? AND actor_id=?
            ORDER BY audit_id DESC LIMIT 1
            """,
            ("enterprise-legacy-tenant", "local-test-operator"),
        ).fetchone()
        assert audit is not None
        assert audit["action"] == "MODULE_ENABLED"
        assert '"module_key": "enterprise"' in audit["details_json"]
    finally:
        connection.close()
