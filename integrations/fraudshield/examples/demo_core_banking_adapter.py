"""Illustrative mapping from an already-minimised demo core-banking record.

This example accepts only opaque tokens created by the institution's approved
tokenisation process. It is not a connector to Temenos, Finacle, Flexcube or
any live bank platform.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from uuid import UUID


def map_demo_transfer(record: Mapping[str, object]) -> dict[str, object]:
    """Map a fictional, pre-tokenised source record to a FraudShield event."""
    required = {
        "event_id", "occurred_at", "customer_token", "source_account_token",
        "beneficiary_token", "amount_minor", "currency",
    }
    missing = required - set(record)
    extra = set(record) - required - {"channel", "new_beneficiary", "velocity_1h"}
    if missing or extra:
        raise ValueError("source record does not match the safe demo adapter contract")

    event_id = record["event_id"]
    occurred_at = record["occurred_at"]
    customer_token = record["customer_token"]
    account_token = record["source_account_token"]
    beneficiary_token = record["beneficiary_token"]
    amount_minor = record["amount_minor"]
    currency = record["currency"]

    if not isinstance(event_id, str):
        raise ValueError("event_id must be a UUID string")
    UUID(event_id)
    if not isinstance(occurred_at, str):
        raise ValueError("occurred_at must be an ISO 8601 string")
    timestamp = datetime.fromisoformat(occurred_at.replace("Z", "+00:00"))
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise ValueError("occurred_at must include a timezone")
    for name, value in (
        ("customer_token", customer_token),
        ("source_account_token", account_token),
        ("beneficiary_token", beneficiary_token),
    ):
        if not isinstance(value, str) or len(value) < 8:
            raise ValueError(name + " must be an opaque, institution-tokenised reference")
    if type(amount_minor) is not int or amount_minor < 0:
        raise ValueError("amount_minor must be a non-negative integer")
    if not isinstance(currency, str) or len(currency) != 3 or not currency.isalpha():
        raise ValueError("currency must be a three-letter ISO 4217 code")

    attributes: dict[str, object] = {
        "amount_minor": amount_minor,
        "currency": currency.upper(),
        "source_account_ref": str(account_token),
        "beneficiary_ref": str(beneficiary_token),
    }
    for optional in ("channel", "new_beneficiary", "velocity_1h"):
        if optional in record:
            attributes[optional] = record[optional]

    return {
        "event_id": event_id,
        "event_type": "banking.transaction",
        "occurred_at": occurred_at,
        "subject_ref": str(customer_token),
        "attributes": attributes,
    }


if __name__ == "__main__":
    from datetime import timezone
    from uuid import uuid4

    sample = {
        "event_id": str(uuid4()),
        "occurred_at": datetime.now(timezone.utc).isoformat(),
        "customer_token": "demo-customer-token-001",
        "source_account_token": "demo-account-token-001",
        "beneficiary_token": "demo-beneficiary-token-001",
        "amount_minor": 250000,
        "currency": "UGX",
        "channel": "mobile",
        "new_beneficiary": True,
        "velocity_1h": 1,
    }
    print(map_demo_transfer(sample))
