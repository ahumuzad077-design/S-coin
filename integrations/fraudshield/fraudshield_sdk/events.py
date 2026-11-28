from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4
from typing import Any


def synthetic_bank_scenarios() -> list[dict[str, Any]]:
    """Return five fictional, privacy-safe events for testing an evaluation tenant."""
    now = datetime.now(timezone.utc).isoformat()
    return [
        {
            "name": "benign_transfer",
            "event": {
                "event_id": str(uuid4()),
                "event_type": "banking.transaction",
                "occurred_at": now,
                "subject_ref": "sandbox-customer-0001",
                "attributes": {
                    "amount_minor": 180000,
                    "currency": "UGX",
                    "channel": "mobile",
                    "new_beneficiary": False,
                    "velocity_1h": 1,
                    "device_shared": False,
                    "geo_mismatch": False,
                    "beneficiary_ref": "sandbox-beneficiary-0001",
                    "device_ref": "sandbox-device-0001",
                },
            },
        },
        {
            "name": "new_beneficiary_high_value",
            "event": {
                "event_id": str(uuid4()),
                "event_type": "banking.transaction",
                "occurred_at": now,
                "subject_ref": "sandbox-customer-0002",
                "attributes": {
                    "amount_minor": 3500000,
                    "currency": "UGX",
                    "channel": "internet",
                    "new_beneficiary": True,
                    "beneficiary_age_hours": 0.5,
                    "velocity_1h": 1,
                    "device_shared": False,
                    "geo_mismatch": False,
                    "source_account_ref": "sandbox-account-0002",
                    "beneficiary_ref": "sandbox-beneficiary-0002",
                    "device_ref": "sandbox-device-0002",
                },
            },
        },
        {
            "name": "elevated_transfer_velocity",
            "event": {
                "event_id": str(uuid4()),
                "event_type": "banking.transaction",
                "occurred_at": now,
                "subject_ref": "sandbox-customer-0003",
                "attributes": {
                    "amount_minor": 220000,
                    "currency": "UGX",
                    "channel": "mobile",
                    "new_beneficiary": False,
                    "velocity_1h": 7,
                    "device_shared": False,
                    "geo_mismatch": False,
                    "beneficiary_ref": "sandbox-beneficiary-0003",
                    "device_ref": "sandbox-device-0003",
                },
            },
        },
        {
            "name": "shared_device_and_context_mismatch",
            "event": {
                "event_id": str(uuid4()),
                "event_type": "banking.transaction",
                "occurred_at": now,
                "subject_ref": "sandbox-customer-0004",
                "attributes": {
                    "amount_minor": 540000,
                    "currency": "UGX",
                    "channel": "internet",
                    "new_beneficiary": False,
                    "velocity_1h": 2,
                    "device_shared": True,
                    "geo_mismatch": True,
                    "beneficiary_ref": "sandbox-beneficiary-0004",
                    "device_ref": "sandbox-device-shared-0001",
                },
            },
        },
        {
            "name": "account_takeover_pattern",
            "event": {
                "event_id": str(uuid4()),
                "event_type": "banking.account_activity",
                "occurred_at": now,
                "subject_ref": "sandbox-customer-0005",
                "attributes": {
                    "login_failed_count": 6,
                    "new_device": True,
                    "geo_mismatch": True,
                    "password_reset_age_hours": 0.4,
                    "session_age_seconds": 45,
                    "mfa_result": "failed",
                    "privileged_action": True,
                    "device_ref": "sandbox-device-new-0005",
                    "session_ref": "sandbox-session-0005",
                },
            },
        },
    ]
