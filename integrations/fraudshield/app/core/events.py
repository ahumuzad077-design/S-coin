from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from enum import StrEnum
from typing import Annotated, TypeAlias
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt, StrictStr, field_validator

from app.core.tenancy import Permission, TenantContext, require_permission


class EventType(StrEnum):
    BANKING_TRANSACTION = "banking.transaction"
    BANKING_ACCOUNT_ACTIVITY = "banking.account_activity"
    TELECOM_MOBILE_MONEY = "telecom.mobile_money"
    TELECOM_SIM_CHANGE = "telecom.sim_change"
    TELECOM_OTP_ACTIVITY = "telecom.otp_activity"
    TELECOM_TOP_UP = "telecom.top_up"
    PHISHING_URL = "phishing.url"
    PHISHING_EMAIL = "phishing.email"
    ENTERPRISE_INVOICE_CHANGE = "enterprise.invoice_change"
    ENTERPRISE_IDENTITY_ACTIVITY = "enterprise.identity_activity"
    ENTERPRISE_VENDOR_CHANGE_REQUESTED = "enterprise.vendor_change_requested"
    ENTERPRISE_PAYMENT_INSTRUCTION_CHANGED = "enterprise.payment_instruction_changed"
    ENTERPRISE_EMPLOYEE_REPORTED_THREAT = "enterprise.employee_reported_threat"
    INSURANCE_CLAIM = "insurance.claim"


Scalar: TypeAlias = StrictStr | StrictInt | StrictFloat | StrictBool | None
EventAttributes = dict[str, Scalar]

_OPAQUE_REFERENCE_ATTRIBUTES = frozenset({
    "source_account_ref", "destination_account_ref", "beneficiary_ref",
    "wallet_sender_ref", "wallet_receiver_ref", "device_ref", "session_ref",
    "agent_ref", "merchant_ref", "vendor_ref", "invoice_ref",
    "payment_instruction_ref", "payee_ref",
})

_SENSITIVE_ATTRIBUTE_NAMES = frozenset({
    "password", "passwd", "secret", "token", "access_token", "refresh_token",
    "pin", "otp", "otp_code", "one_time_password",
    "authorization", "email_body", "raw_email", "raw_url", "phone_number",
    "account_number", "card_number", "national_id", "customer_name",
    "full_name", "attachment_bytes", "bank_account_number", "supplier_account_number",
    "iban", "swift_code", "routing_number", "sort_code", "supplier_bank_details",
    "sender_email", "employee_email", "email_address",
})


class EventInput(BaseModel):
    """Minimised external event input. Tenant identity is intentionally absent."""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    event_id: UUID
    event_type: EventType
    occurred_at: datetime
    source: Annotated[str, Field(min_length=2, max_length=80, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._:-]*$")]
    subject_ref: Annotated[str | None, Field(default=None, min_length=8, max_length=128)]
    correlation_id: UUID | None = None
    attributes: EventAttributes = Field(default_factory=dict)

    @field_validator("occurred_at")
    @classmethod
    def require_timezone_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("occurred_at must include a timezone")
        return value.astimezone(timezone.utc)

    @field_validator("attributes")
    @classmethod
    def validate_minimised_attributes(cls, value: EventAttributes) -> EventAttributes:
        if len(value) > 40:
            raise ValueError("attributes may contain at most 40 entries")
        for key, item in value.items():
            normalised_key = key.strip().lower()
            if not normalised_key or len(normalised_key) > 80:
                raise ValueError("attribute keys must be 1–80 characters")
            if normalised_key in _SENSITIVE_ATTRIBUTE_NAMES:
                raise ValueError(f"attribute '{key}' is not permitted in minimised events")
            if isinstance(item, str) and len(item) > 512:
                raise ValueError("string attribute values may not exceed 512 characters")
            if normalised_key in _OPAQUE_REFERENCE_ATTRIBUTES:
                if not isinstance(item, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9._:-]{7,127}", item):
                    raise ValueError(f"attribute '{key}' must be an opaque token-style reference")
            if isinstance(item, float) and (item != item or item in (float("inf"), float("-inf"))):
                raise ValueError("non-finite numeric values are not permitted")
        encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(encoded) > 8192:
            raise ValueError("attributes payload exceeds 8 KiB")
        return value


class TenantBoundEvent(BaseModel):
    """Internal event carrying tenant identity from trusted server context."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tenant_id: Annotated[str, Field(min_length=1, max_length=128)]
    received_at: datetime
    event: EventInput

    @field_validator("received_at")
    @classmethod
    def normalise_received_at(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("received_at must include a timezone")
        return value.astimezone(timezone.utc)


def bind_event_to_tenant(
    event: EventInput,
    *,
    context: TenantContext | None = None,
    received_at: datetime | None = None,
) -> TenantBoundEvent:
    """Bind the event to authenticated tenant context; never trust a body tenant ID."""

    trusted = require_permission(Permission.EVENT_INGEST, context)
    return TenantBoundEvent(
        tenant_id=trusted.tenant_id,
        received_at=received_at or datetime.now(timezone.utc),
        event=event,
    )
