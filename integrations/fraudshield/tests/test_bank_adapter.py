from datetime import datetime, timezone
from uuid import uuid4

import pytest

from app.bank_adapters.base import (
    AdapterNotConfigured,
    BankAdapterRegistry,
    BankIntegrationProfile,
    InvalidBankMessage,
    InvalidBankProfile,
    normalize_message,
)
from app.core.events import EventInput

TRANSPORTS = ("rest_api", "soap", "message_queue", "secure_file", "private_link")


def profile(connection_type="rest_api", configured=False, **overrides):
    values = dict(
        integration_id="integration-123", tenant_id="trusted-tenant",
        connection_type=connection_type, core_banking_platform="CoreBanking",
        core_banking_version="v1", source_environment="sandbox",
        iso8583_version="1987", iso8583_profile="bank-profile-a",
        configured=configured,
    )
    values.update(overrides)
    return BankIntegrationProfile(**values)


def mapped(**extra):
    return {
        "event_id": str(uuid4()), "event_type": "banking.transaction",
        "occurred_at": datetime.now(timezone.utc).isoformat(),
        "source": "client.source", "subject_ref": "subject-12345678",
        "attributes": {}, **extra,
    }


def test_unconfigured_fails_closed_and_registry_has_no_adapter():
    p = profile()
    registry = BankAdapterRegistry()
    assert registry.get(p) is None
    with pytest.raises(AdapterNotConfigured):
        registry.parse_message(p, b"message")
    with pytest.raises(AdapterNotConfigured):
        normalize_message(p, b"message", lambda _: mapped())


@pytest.mark.parametrize("transport", TRANSPORTS)
def test_each_transport_can_be_configured_as_profile_only_without_connection(transport):
    p = profile(connection_type=transport, configured=True)
    p.validate()
    assert p.connection_type == transport
    assert BankAdapterRegistry().get(p) is None


def test_missing_mapping_and_required_profile_values_fail_safely():
    with pytest.raises(InvalidBankMessage):
        normalize_message(profile(configured=True), b"message", None)
    for field in ("integration_id", "iso8583_version", "iso8583_profile"):
        p = profile(configured=True, **{field: ""})
        with pytest.raises(InvalidBankProfile):
            normalize_message(p, b"message", lambda _: mapped())


def test_normalization_validates_event_and_uses_trusted_tenant_and_source():
    p = profile(configured=True, tenant_id="authenticated-tenant", connection_type="soap")
    client_payload = mapped(tenant_id="attacker-tenant", source="attacker-source")
    event = normalize_message(p, b"opaque", lambda _: client_payload)
    assert isinstance(event, EventInput)
    assert event.source == "bank.soap"
    assert not hasattr(event, "tenant_id")
    # Tenant identity remains profile/server context, never message content.
    assert p.tenant_id == "authenticated-tenant"


def test_oversized_message_rejected_without_mapping_call():
    called = False
    def mapping(_):
        nonlocal called
        called = True
        return mapped()
    with pytest.raises(InvalidBankMessage):
        normalize_message(profile(configured=True), b"x" * (1024 * 1024 + 1), mapping)
    assert not called


def test_errors_do_not_echo_input_or_sensitive_values():
    secret_input = b"SECRET-CARD-4111111111111111"
    with pytest.raises(InvalidBankMessage) as exc:
        normalize_message(profile(configured=True), secret_input, lambda _: {"card_number": secret_input.decode()})
    assert "SECRET" not in str(exc.value)
    assert "4111111111111111" not in str(exc.value)


def test_invalid_event_is_rejected_without_echoing_validation_details():
    payload = mapped()
    payload["attributes"] = {"password": "do-not-echo"}
    with pytest.raises(InvalidBankMessage) as exc:
        normalize_message(profile(configured=True), b"opaque", lambda _: payload)
    assert "do-not-echo" not in str(exc.value)
    assert "password" not in str(exc.value)
