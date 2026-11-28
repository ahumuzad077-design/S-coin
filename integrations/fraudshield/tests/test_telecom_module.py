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
from app.modules.telecom import TelecomDetectionModule, TelecomPolicy
from app.tenant_api import get_store


def make_context(
    tenant_id: str = "telecom-alpha",
    role: Role = Role.ANALYST,
) -> TenantContext:
    return TenantContext(
        tenant_id=tenant_id,
        actor_id="synthetic-telecom-analyst",
        roles=frozenset({role}),
        auth_method="unit-test",
    )


def make_event(
    event_type: EventType,
    attributes: dict,
    *,
    context: TenantContext | None = None,
):
    owner = context or make_context()
    event = EventInput(
        event_id=uuid4(),
        event_type=event_type,
        occurred_at=datetime.now(timezone.utc),
        source="synthetic-telecom-test",
        subject_ref="telecom-subject-0001",
        attributes=attributes,
    )
    return bind_event_to_tenant(event, context=owner)


def test_sim_change_with_otp_burst_and_account_recovery_is_high_priority():
    context = make_context()
    event = make_event(
        EventType.TELECOM_SIM_CHANGE,
        {
            "sim_age_hours": 0,
            "otp_request_count": 7,
            "otp_failed_count": 4,
            "device_changed": True,
            "recent_account_reset": True,
            "source_account_ref": "subscriber-account-0001",
            "device_ref": "subscriber-device-0001",
        },
        context=context,
    )

    result = TelecomDetectionModule().analyse(event, context)

    codes = {finding.code for finding in result.findings}
    assert result.module == ModuleKey.TELECOM
    assert result.priority_score == 100
    assert result.severity == Severity.CRITICAL
    assert {
        "TEL_OTP_REQUEST_SPIKE",
        "TEL_OTP_FAILURE_BURST",
        "TEL_SIM_CHANGE_OTP_BURST",
        "TEL_SIM_CHANGE_ACCOUNT_RECOVERY",
    }.issubset(codes)
    assert result.needs_human_review is True
    assert all(finding.evidence_refs for finding in result.findings)
    assert "not a probability" in result.explanation


def test_recent_sim_change_plus_mobile_money_activity_is_explained():
    context = make_context()
    event = make_event(
        EventType.TELECOM_MOBILE_MONEY,
        {
            "amount_minor": 1_500_000,
            "currency": "UGX",
            "velocity_1h": 4,
            "sim_age_hours": 3,
            "device_changed": True,
            "new_recipient": True,
            "recipient_age_hours": 2,
            "wallet_sender_ref": "wallet-sender-token-0001",
            "wallet_receiver_ref": "wallet-recipient-token-001",
            "device_ref": "subscriber-device-0002",
        },
        context=context,
    )

    result = TelecomDetectionModule().analyse(event, context)

    codes = {finding.code for finding in result.findings}
    assert "TEL_MOBILE_MONEY_VELOCITY_ELEVATED" in codes
    assert "TEL_NEW_RECIPIENT_HIGH_VALUE" in codes
    assert "TEL_RECENT_SIM_CHANGE_MOBILE_MONEY" in codes
    assert result.severity in {Severity.HIGH, Severity.CRITICAL}
    assert result.needs_human_review is True


def test_topup_velocity_is_detected_with_an_explanation():
    context = make_context()
    event = make_event(
        EventType.TELECOM_TOP_UP,
        {
            "amount_minor": 100_000,
            "currency": "UGX",
            "velocity_1h": 8,
            "wallet_sender_ref": "wallet-topup-account-0001",
            "device_ref": "topup-device-token-0001",
        },
        context=context,
    )

    result = TelecomDetectionModule().analyse(event, context)

    assert any(f.code == "TEL_TOPUP_VELOCITY_HIGH" for f in result.findings)
    assert result.severity == Severity.MEDIUM
    assert result.needs_human_review is True


def test_normal_mobile_money_event_has_no_risk_findings():
    context = make_context()
    event = make_event(
        EventType.TELECOM_MOBILE_MONEY,
        {
            "amount_minor": 25_000,
            "currency": "UGX",
            "velocity_1h": 1,
            "sim_age_hours": 720,
            "device_changed": False,
            "new_recipient": False,
            "recipient_age_hours": 240,
        },
        context=context,
    )

    result = TelecomDetectionModule().analyse(event, context)

    assert result.priority_score == 0
    assert result.severity == Severity.INFO
    assert result.findings == ()
    assert result.needs_human_review is True


def test_amount_rule_does_not_guess_threshold_for_unconfigured_currency():
    context = make_context()
    event = make_event(
        EventType.TELECOM_MOBILE_MONEY,
        {
            "amount_minor": 99_000_000,
            "currency": "KES",
            "velocity_1h": 1,
            "sim_age_hours": 720,
            "new_recipient": True,
            "recipient_age_hours": 1,
        },
        context=context,
    )

    result = TelecomDetectionModule().analyse(event, context)

    assert not any(f.code == "TEL_NEW_RECIPIENT_HIGH_VALUE" for f in result.findings)
    assert any("threshold could not be applied" in item for item in result.explanation.split("Limitations:")[-1].split(";"))


def test_boolean_numeric_values_do_not_trigger_velocity_or_amount_rules():
    context = make_context()
    event = make_event(
        EventType.TELECOM_TOP_UP,
        {
            "amount_minor": True,
            "currency": "UGX",
            "velocity_1h": True,
            "new_recipient": "true",
            "sim_age_hours": 0,
        },
        context=context,
    )

    result = TelecomDetectionModule().analyse(event, context)

    assert result.priority_score == 0
    assert result.findings == ()


def test_module_rejects_cross_tenant_context():
    owner = make_context("telecom-alpha")
    other = make_context("telecom-bravo")
    event = make_event(
        EventType.TELECOM_OTP_ACTIVITY,
        {"otp_request_count": 10, "otp_failed_count": 5},
        context=owner,
    )

    with pytest.raises(TenantContextError):
        TelecomDetectionModule().analyse(event, other)


def test_read_only_evaluator_cannot_run_telecom_analysis():
    analyst = make_context(role=Role.ANALYST)
    evaluator = make_context(role=Role.EVALUATOR)
    event = make_event(
        EventType.TELECOM_OTP_ACTIVITY,
        {"otp_request_count": 10, "otp_failed_count": 5},
        context=analyst,
    )

    with pytest.raises(TenantContextError):
        TelecomDetectionModule().analyse(event, evaluator)


def test_policy_rejects_non_positive_or_inconsistent_thresholds():
    with pytest.raises(ValueError):
        TelecomDetectionModule(TelecomPolicy(high_velocity_per_hour=0))
    with pytest.raises(ValueError):
        TelecomDetectionModule(TelecomPolicy(high_velocity_per_hour=3, elevated_velocity_per_hour=4))


def test_otp_codes_and_other_direct_credentials_are_rejected_at_schema_boundary():
    with pytest.raises(ValidationError):
        EventInput(
            event_id=uuid4(),
            event_type=EventType.TELECOM_OTP_ACTIVITY,
            occurred_at=datetime.now(timezone.utc),
            source="carrier",
            attributes={"otp_code": "123456", "otp_request_count": 1},
        )


@pytest.fixture
def telecom_api():
    with TemporaryDirectory() as directory:
        store = TenantDataStore(f"{directory}/telecom-test.db")
        store.initialize()
        store.create_tenant("telecom-institution-a", "Telecom Institution A")
        store.create_tenant("telecom-institution-b", "Telecom Institution B")
        alpha_key = store.issue_credential(
            tenant_id="telecom-institution-a",
            actor_id="telecom-analyst-a",
            role=Role.ANALYST,
            label="telecom-test",
        )
        bravo_key = store.issue_credential(
            tenant_id="telecom-institution-b",
            actor_id="telecom-analyst-b",
            role=Role.ANALYST,
            label="telecom-test",
        )
        app.dependency_overrides[get_store] = lambda: store
        try:
            yield TestClient(app), store, alpha_key, bravo_key
        finally:
            app.dependency_overrides.pop(get_store, None)


def auth(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def test_telecom_event_is_ingested_assessed_and_tenant_scoped(telecom_api):
    client, store, alpha_key, bravo_key = telecom_api
    event_id = str(uuid4())
    response = client.post(
        "/api/v1/events",
        headers=auth(alpha_key),
        json={
            "event_id": event_id,
            "event_type": "telecom.sim_change",
            "occurred_at": datetime.now(timezone.utc).isoformat(),
            "source": "synthetic-carrier-feed",
            "subject_ref": "telecom-subscriber-token-0001",
            "attributes": {
                "sim_age_hours": 0,
                "otp_request_count": 7,
                "otp_failed_count": 4,
                "device_changed": True,
                "recent_account_reset": True,
                "source_account_ref": "telecom-account-token-0001",
                "device_ref": "telecom-device-token-0001",
            },
        },
    )

    assert response.status_code == 202, response.text
    body = response.json()
    assert body["telecom_assessment"]["module"] == "telecom"
    assert body["telecom_assessment"]["findings"]
    assert body["telecom_assessment"]["needs_human_review"] is True
    assert body["decision_boundary"].find("no payment, SIM or account action") >= 0

    assessment_from_other_tenant = client.get(
        f"/api/v1/assessments/{event_id}/telecom",
        headers=auth(bravo_key),
    )
    assert assessment_from_other_tenant.status_code == 404

    own_assessment = client.get(
        f"/api/v1/assessments/{event_id}/telecom",
        headers=auth(alpha_key),
    )
    assert own_assessment.status_code == 200
    assert own_assessment.json()["module"] == "telecom"

    modules = client.get("/api/v1/modules", headers=auth(alpha_key))
    telecom_module = next(item for item in modules.json()["modules"] if item["key"] == "telecom")
    assert telecom_module["status"] == "enabled_for_evaluation"
    assert "otp_request_and_failure_bursts" in telecom_module["capabilities"]


def test_topup_event_is_accepted_and_runs_telecom_module(telecom_api):
    client, _, alpha_key, _ = telecom_api
    response = client.post(
        "/api/v1/events",
        headers=auth(alpha_key),
        json={
            "event_id": str(uuid4()),
            "event_type": "telecom.top_up",
            "occurred_at": datetime.now(timezone.utc).isoformat(),
            "source": "synthetic-topup-feed",
            "subject_ref": "telecom-subscriber-token-0002",
            "attributes": {
                "amount_minor": 100_000,
                "currency": "UGX",
                "velocity_1h": 8,
                "wallet_sender_ref": "topup-wallet-token-00001",
                "device_ref": "topup-device-token-00001",
            },
        },
    )
    assert response.status_code == 202, response.text
    assert any(
        finding["code"] == "TEL_TOPUP_VELOCITY_HIGH"
        for finding in response.json()["telecom_assessment"]["findings"]
    )
