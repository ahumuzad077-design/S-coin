from datetime import datetime, timezone
from uuid import uuid4

import pytest

from app.core.events import EventInput, EventType, bind_event_to_tenant
from app.core.tenancy import Role, TenantContext, TenantContextError
from app.modules.banking import BankingDetectionModule, BankingPolicy
from app.modules.base import ModuleKey, Severity


def make_context(tenant_id="bank-demo-alpha", roles=frozenset({Role.ANALYST})):
    return TenantContext(
        tenant_id=tenant_id,
        actor_id="synthetic-analyst-01",
        roles=roles,
        auth_method="unit-test-context",
    )


def make_event(event_type, attributes, context=None):
    context = context or make_context()
    event = EventInput(
        event_id=uuid4(),
        event_type=event_type,
        occurred_at=datetime(2026, 11, 7, 9, 0, tzinfo=timezone.utc),
        source="synthetic-test",
        subject_ref="synthetic-subject-0001",
        attributes=attributes,
    )
    return bind_event_to_tenant(event, context=context)


def test_normal_transaction_has_no_findings_but_still_requires_human_review():
    context = make_context()
    event = make_event(
        EventType.BANKING_TRANSACTION,
        {
            "amount_minor": 150_000,
            "currency": "UGX",
            "velocity_1h": 1,
            "new_beneficiary": False,
            "device_shared": False,
            "geo_mismatch": False,
        },
        context,
    )

    result = BankingDetectionModule().analyse(event, context)

    assert result.module == ModuleKey.BANKING
    assert result.priority_score == 0
    assert result.severity == Severity.INFO
    assert result.findings == ()
    assert result.needs_human_review is True
    assert "not a probability" in result.explanation


def test_new_beneficiary_and_high_value_ugx_transfer_are_explained():
    context = make_context()
    event = make_event(
        EventType.BANKING_TRANSACTION,
        {
            "amount_minor": 3_000_000,
            "currency": "UGX",
            "velocity_1h": 1,
            "new_beneficiary": True,
            "device_shared": False,
            "geo_mismatch": False,
        },
        context,
    )

    result = BankingDetectionModule().analyse(event, context)

    assert result.priority_score == 30
    assert result.severity == Severity.MEDIUM
    assert any(f.code == "BANK_TXN_NEW_BENEFICIARY_HIGH_AMOUNT" for f in result.findings)
    assert all(f.evidence_refs for f in result.findings)
    assert result.needs_human_review is True


def test_velocity_new_beneficiary_and_shared_device_create_combined_alert():
    context = make_context()
    event = make_event(
        EventType.BANKING_TRANSACTION,
        {
            "amount_minor": 3_000_000,
            "currency": "UGX",
            "velocity_1h": 5,
            "new_beneficiary": True,
            "device_shared": True,
            "geo_mismatch": False,
        },
        context,
    )

    result = BankingDetectionModule().analyse(event, context)

    assert result.priority_score == 77
    assert result.severity == Severity.HIGH
    assert any(f.code == "BANK_TXN_COMBINED_RISK_SIGNALS" for f in result.findings)
    assert result.needs_human_review is True


def test_new_beneficiary_alone_is_a_low_weight_signal_not_a_fraud_finding():
    context = make_context()
    event = make_event(
        EventType.BANKING_TRANSACTION,
        {
            "amount_minor": 10_000,
            "currency": "UGX",
            "velocity_1h": 1,
            "new_beneficiary": True,
            "device_shared": False,
            "geo_mismatch": False,
        },
        context,
    )

    result = BankingDetectionModule().analyse(event, context)

    assert result.priority_score == 8
    assert result.severity == Severity.LOW
    assert len(result.findings) == 1
    assert "alone is not evidence of fraud" in result.findings[0].explanation


def test_unsupported_currency_does_not_apply_ugx_amount_threshold():
    context = make_context()
    event = make_event(
        EventType.BANKING_TRANSACTION,
        {
            "amount_minor": 9_000_000,
            "currency": "EUR",
            "velocity_1h": 1,
            "new_beneficiary": True,
            "device_shared": False,
            "geo_mismatch": False,
        },
        context,
    )

    result = BankingDetectionModule().analyse(event, context)

    assert result.priority_score == 8
    assert "amount threshold could not be applied" in result.explanation


def test_account_takeover_pattern_failed_logins_and_new_device():
    context = make_context()
    event = make_event(
        EventType.BANKING_ACCOUNT_ACTIVITY,
        {
            "login_failed_count": 5,
            "new_device": True,
            "geo_mismatch": False,
            "password_reset_age_hours": 24,
            "privileged_action": False,
        },
        context,
    )

    result = BankingDetectionModule().analyse(event, context)

    assert result.priority_score == 35
    assert result.severity == Severity.MEDIUM
    assert any(f.code == "BANK_AUTH_FAILED_LOGINS_NEW_DEVICE" for f in result.findings)
    assert result.needs_human_review is True


def test_recent_password_reset_followed_by_privileged_action_is_explained():
    context = make_context()
    event = make_event(
        EventType.BANKING_ACCOUNT_ACTIVITY,
        {
            "login_failed_count": 0,
            "new_device": False,
            "geo_mismatch": False,
            "password_reset_age_hours": 1,
            "privileged_action": True,
        },
        context,
    )

    result = BankingDetectionModule().analyse(event, context)

    assert result.priority_score == 30
    assert any(f.code == "BANK_AUTH_RECENT_RESET_PRIVILEGED_ACTION" for f in result.findings)


def test_malformed_or_boolean_numeric_values_are_not_treated_as_numeric_signals():
    context = make_context()
    event = make_event(
        EventType.BANKING_TRANSACTION,
        {
            "amount_minor": True,
            "currency": "UGX",
            "velocity_1h": True,
            "new_beneficiary": "true",
            "device_shared": False,
            "geo_mismatch": False,
        },
        context,
    )

    result = BankingDetectionModule().analyse(event, context)

    assert result.priority_score == 0
    assert not any(f.code == "BANK_TXN_NEW_BENEFICIARY_HIGH_AMOUNT" for f in result.findings)
    assert result.needs_human_review is True


def test_cross_tenant_event_is_rejected():
    owner = make_context("bank-a")
    other_bank = make_context("bank-b")
    event = make_event(
        EventType.BANKING_TRANSACTION,
        {"velocity_1h": 5, "new_beneficiary": True},
        owner,
    )

    with pytest.raises(TenantContextError):
        BankingDetectionModule().analyse(event, other_bank)


def test_read_only_evaluator_cannot_run_analysis():
    analyst = make_context()
    evaluator = make_context(roles=frozenset({Role.EVALUATOR}))
    event = make_event(
        EventType.BANKING_TRANSACTION,
        {"velocity_1h": 5, "new_beneficiary": True},
        analyst,
    )

    with pytest.raises(TenantContextError):
        BankingDetectionModule().analyse(event, evaluator)


def test_module_rejects_unsupported_event_type():
    context = make_context()
    event = make_event(
        EventType.PHISHING_URL,
        {"domain_age_days": 1},
        context,
    )

    with pytest.raises(ValueError, match="does not support"):
        BankingDetectionModule().analyse(event, context)


def test_policy_rejects_invalid_thresholds():
    with pytest.raises(ValueError):
        BankingPolicy(amount_thresholds=(("UGX", -1),))
    with pytest.raises(ValueError):
        BankingPolicy(moderate_velocity_per_hour=5, high_velocity_per_hour=5)


def test_high_one_hour_velocity_is_detected_without_other_risk_signals():
    context = make_context()
    event = make_event(
        EventType.BANKING_TRANSACTION,
        {
            "amount_minor": 100_000,
            "currency": "UGX",
            "velocity_1h": 5,
            "new_beneficiary": False,
            "device_shared": False,
            "geo_mismatch": False,
        },
        context,
    )

    result = BankingDetectionModule().analyse(event, context)

    assert result.priority_score == 20
    assert any(f.code == "BANK_TXN_VELOCITY_HIGH" for f in result.findings)
    assert result.needs_human_review is True


def test_location_context_mismatch_is_detected_as_a_review_signal():
    context = make_context()
    event = make_event(
        EventType.BANKING_TRANSACTION,
        {
            "amount_minor": 100_000,
            "currency": "UGX",
            "velocity_1h": 1,
            "new_beneficiary": False,
            "device_shared": False,
            "geo_mismatch": True,
        },
        context,
    )

    result = BankingDetectionModule().analyse(event, context)

    assert result.priority_score == 8
    assert any(f.code == "BANK_TXN_CONTEXT_MISMATCH" for f in result.findings)
    assert result.needs_human_review is True


def test_missing_location_context_is_unknown_not_a_clean_location_signal():
    context = make_context()
    event = make_event(
        EventType.BANKING_TRANSACTION,
        {
            "amount_minor": 100_000,
            "currency": "UGX",
            "velocity_1h": 1,
            "new_beneficiary": False,
            "device_shared": False,
        },
        context,
    )

    result = BankingDetectionModule().analyse(event, context)

    assert result.priority_score == 0
    assert "location/context comparison was not supplied" in result.explanation
    assert result.needs_human_review is True
