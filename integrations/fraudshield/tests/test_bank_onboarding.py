from __future__ import annotations

from tempfile import TemporaryDirectory
import json
from datetime import datetime, timezone
import sqlite3
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.core.tenant_store import TenantDataStore
from app.core.network_worker import ensure_network_outbox
from app.core.tenancy import Permission, Role
from app.tenant_api import get_store
import app.onboarding_api as onboarding_api


@pytest.fixture
def bank_portal(monkeypatch):
    monkeypatch.setenv("TURNSTILE_SITE_KEY", "test-site-public")
    monkeypatch.setenv("TURNSTILE_SECRET_KEY", "test-secret-not-public")
    monkeypatch.setenv("FRAUDSHIELD_RATE_LIMIT_HMAC_KEY", "x" * 40)
    async def accept_challenge(**kwargs):
        assert kwargs["secret"] == "test-secret-not-public"
        return True
    monkeypatch.setattr(onboarding_api, "verify_turnstile", accept_challenge)
    with TemporaryDirectory() as directory:
        store = TenantDataStore(f"{directory}/bank-test.db")
        store.initialize()
        ensure_network_outbox(store)
        store.create_tenant("fraudshield-platform", "Fraud Shield Platform")
        platform_key = store.issue_credential(
            tenant_id="fraudshield-platform",
            actor_id="platform-operator",
            role=Role.PLATFORM_ADMIN,
            label="test-platform-admin",
        )
        app.dependency_overrides[get_store] = lambda: store
        try:
            yield TestClient(app), store, platform_key
        finally:
            app.dependency_overrides.pop(get_store, None)


def test_existing_api_credential_table_is_upgraded_for_scoped_adapter_keys():
    with TemporaryDirectory() as directory:
        database_path = f"{directory}/legacy-credentials.db"
        connection = sqlite3.connect(database_path)
        connection.executescript(
            """
            CREATE TABLE enterprise_tenants (
                tenant_id TEXT PRIMARY KEY,
                display_name TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                created_at TEXT NOT NULL
            );
            CREATE TABLE enterprise_api_credentials (
                credential_id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL REFERENCES enterprise_tenants(tenant_id),
                actor_id TEXT NOT NULL,
                role TEXT NOT NULL CHECK(role IN (
                    'platform_admin', 'tenant_admin', 'analyst', 'auditor', 'evaluator'
                )),
                key_hash TEXT NOT NULL UNIQUE,
                label TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                created_at TEXT NOT NULL,
                expires_at TEXT,
                revoked_at TEXT,
                last_used_at TEXT
            );
            """
        )
        connection.commit()
        connection.close()

        store = TenantDataStore(database_path)
        store.initialize()
        check_connection = store.connect()
        try:
            columns = {
                row["name"]
                for row in check_connection.execute(
                    "PRAGMA table_info(enterprise_api_credentials)"
                ).fetchall()
            }
        finally:
            check_connection.close()
        assert {
            "permission_overrides_json",
            "source_system",
            "allowed_event_types_json",
        }.issubset(columns)
        store.create_tenant("legacy-bank", "Legacy Bank")
        key = store.issue_adapter_credential(
            tenant_id="legacy-bank",
            actor_id="legacy-bank-admin",
            label="Legacy bank adapter",
            source_system="corebanking.legacy",
        )
        context = store.authenticate(key)
        assert context is not None
        assert context.tenant_id == "legacy-bank"
        assert context.source_system == "corebanking.legacy"
        assert context.allows(Permission.EVENT_INGEST)
        assert not context.allows(Permission.ALERT_READ)


def test_platform_admin_can_create_and_move_bank_through_onboarding(bank_portal):
    client, _, platform_key = bank_portal
    headers = {"Authorization": f"Bearer {platform_key}"}
    created = client.post(
        "/api/v1/platform/banks",
        headers=headers,
        json={
            "display_name": "Example Commercial Bank",
            "legal_name": "Example Commercial Bank Limited",
            "country_code": "UGA",
            "licence_reference": "UG-BANK-001",
            "core_banking_platform": "Temenos Transact",
        },
    )
    assert created.status_code == 201
    tenant_id = created.json()["tenant_id"]
    assert created.json()["onboarding_status"] == "submitted"

    assert client.patch(
        f"/api/v1/platform/banks/{tenant_id}/status",
        headers=headers,
        json={"status": "sandbox"},
    ).status_code == 409

    assert client.patch(
        f"/api/v1/platform/banks/{tenant_id}/status",
        headers=headers,
        json={"status": "in_review"},
    ).status_code == 200
    assert client.patch(
        f"/api/v1/platform/banks/{tenant_id}/status",
        headers=headers,
        json={"status": "sandbox"},
    ).status_code == 200

    issued = client.post(
        f"/api/v1/platform/banks/{tenant_id}/credentials",
        headers=headers,
        json={
            "actor_id": "bank-integration-service",
            "role": "tenant_admin",
            "label": "Bank sandbox administrator",
        },
    )
    assert issued.status_code == 201
    assert issued.json()["api_key"].startswith("fs_eval_")
    assert issued.json()["shown_once"] is True
    assert "api_key" not in client.get(
        f"/api/v1/platform/banks/{tenant_id}",
        headers=headers,
    ).json()


def test_bank_can_submit_public_application_but_receives_no_credential(bank_portal):
    client, store, platform_key = bank_portal
    response = client.post(
        "/api/v1/bank/applications",
        json={
            "display_name": "Example Commercial Bank",
            "legal_name": "Example Commercial Bank Limited",
            "country_code": "UGA",
            "licence_reference": "UG-BANK-001",
            "core_banking_platform": "Temenos Transact",
            "turnstile_token": "test-challenge",
        },
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["application_id"].startswith("bank-example-commercial-bank-")
    assert body["onboarding_status"] == "submitted"
    assert body["credentials_issued"] is False
    assert "api_key" not in body

    platform_response = client.get(
        "/api/v1/platform/banks",
        headers={"Authorization": f"Bearer {platform_key}"},
    )
    assert any(item["tenant_id"] == body["application_id"] for item in platform_response.json()["items"])


def test_only_platform_admin_can_create_bank_tenants(bank_portal):
    client, store, _ = bank_portal
    store.create_tenant("ordinary-tenant", "Ordinary Tenant")
    key = store.issue_credential(
        tenant_id="ordinary-tenant",
        actor_id="ordinary-analyst",
        role=Role.ANALYST,
        label="analyst-key",
    )
    response = client.post(
        "/api/v1/platform/banks",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "display_name": "Blocked Bank",
            "legal_name": "Blocked Bank Limited",
            "licence_reference": "UG-BANK-002",
            "core_banking_platform": "Core Banking",
        },
    )
    assert response.status_code == 403


def test_bank_admin_can_configure_sandbox_and_manage_limited_keys(bank_portal):
    client, _, platform_key = bank_portal
    admin_headers = {"Authorization": f"Bearer " + platform_key}
    created = client.post(
        "/api/v1/platform/banks",
        headers=admin_headers,
        json={
            "display_name": "Sandbox Bank",
            "legal_name": "Sandbox Bank Limited",
            "country_code": "UGA",
            "licence_reference": "UG-BANK-003",
            "core_banking_platform": "Oracle FLEXCUBE",
        },
    )
    tenant_id = created.json()["tenant_id"]
    client.patch(f"/api/v1/platform/banks/{tenant_id}/status", headers=admin_headers, json={"status":"in_review"})
    client.patch(f"/api/v1/platform/banks/{tenant_id}/status", headers=admin_headers, json={"status":"sandbox"})
    issued = client.post(
        f"/api/v1/platform/banks/{tenant_id}/credentials",
        headers=admin_headers,
        json={"actor_id":"bank-admin","role":"tenant_admin","label":"Bank admin"},
    )
    bank_key = issued.json()["api_key"]
    headers = {"Authorization": f"Bearer {bank_key}"}

    profile = client.get("/api/v1/bank/me", headers=headers)
    assert profile.status_code == 200
    assert profile.json()["tenant_id"] == tenant_id
    assert profile.json()["production_ready"] is False

    config = client.put(
        "/api/v1/bank/integration",
        headers=headers,
        json={
            "connection_type":"rest_api",
            "core_banking_platform":"Oracle FLEXCUBE",
            "source_environment":"sandbox",
        },
    )
    assert config.status_code == 200
    assert config.json()["status"] == "configured_unverified"

    developer_key = client.post(
        "/api/v1/bank/credentials",
        headers=headers,
        json={"actor_id":"bank-connector","role":"analyst","label":"Core banking connector"},
    )
    assert developer_key.status_code == 201
    assert developer_key.json()["api_key"].startswith("fs_eval_")
    assert client.get("/api/v1/bank/credentials", headers=headers).json()["count"] == 2

    credential_id = developer_key.json()["credential_id"]
    assert client.post(
        f"/api/v1/bank/credentials/{credential_id}/revoke", headers=headers
    ).status_code == 200
    assert client.post(
        f"/api/v1/bank/credentials/{credential_id}/revoke", headers=headers
    ).status_code == 404


def test_bank_admin_can_generate_ingest_only_adapter_key_and_submit_events(bank_portal):
    client, store, platform_key = bank_portal
    platform_headers = {"Authorization": f"Bearer {platform_key}"}
    created = client.post(
        "/api/v1/platform/banks",
        headers=platform_headers,
        json={
            "display_name": "Adapter Sandbox Bank",
            "legal_name": "Adapter Sandbox Bank Limited",
            "country_code": "UGA",
            "licence_reference": "UG-ADAPTER-006",
            "core_banking_platform": "Temenos Transact",
        },
    )
    tenant_id = created.json()["tenant_id"]
    client.patch(
        f"/api/v1/platform/banks/{tenant_id}/status",
        headers=platform_headers,
        json={"status": "in_review"},
    )
    client.patch(
        f"/api/v1/platform/banks/{tenant_id}/status",
        headers=platform_headers,
        json={"status": "sandbox"},
    )
    admin_issued = client.post(
        f"/api/v1/platform/banks/{tenant_id}/credentials",
        headers=platform_headers,
        json={"actor_id": "bank-admin", "role": "tenant_admin", "label": "Bank administrator"},
    )
    bank_headers = {"Authorization": f"Bearer {admin_issued.json()['api_key']}"}

    issued = client.post(
        "/api/v1/bank/adapter-credentials",
        headers=bank_headers,
        json={
            "label": "Primary Temenos adapter",
            "source_system": "temenos.transact",
            "validity_days": 90,
        },
    )
    assert issued.status_code == 201, issued.text
    result = issued.json()
    adapter_key = result["api_key"]
    assert adapter_key.startswith("fs_adapter_")
    assert result["shown_once"] is True
    assert result["credential_type"] == "bank_adapter"
    assert result["permissions"] == ["event:analyse", "event:ingest"]
    assert result["source_system"] == "temenos.transact"
    assert result["endpoint"] == "/api/v1/events"
    assert result["expires_at"]
    assert issued.headers["cache-control"] == "no-store"
    assert issued.headers["pragma"] == "no-cache"
    assert issued.headers["referrer-policy"] == "no-referrer"

    duplicate_key = client.post(
        "/api/v1/bank/adapter-credentials",
        headers=bank_headers,
        json={
            "label": "Duplicate Temenos adapter",
            "source_system": "temenos.transact",
            "validity_days": 90,
        },
    )
    assert duplicate_key.status_code == 422
    assert "already exists" in duplicate_key.json()["detail"]

    adapter_headers = {"Authorization": f"Bearer {adapter_key}"}
    context = store.authenticate(adapter_key)
    assert context is not None
    assert context.tenant_id == tenant_id
    assert context.source_system == "temenos.transact"
    assert context.allowed_event_types == frozenset({
        "banking.transaction", "banking.account_activity"
    })
    assert context.allows(Permission.EVENT_INGEST)
    assert context.allows(Permission.EVENT_ANALYSE)
    assert not context.allows(Permission.ALERT_READ)
    assert not context.allows(Permission.USER_MANAGE)

    event_id = str(uuid4())
    event_payload = {
        "event_id": event_id,
        "event_type": "banking.transaction",
        "occurred_at": "2026-11-07T10:00:00Z",
        "source": "client.attempted.source.spoof",
        "subject_ref": "opaque-bank-subject-0001",
        "attributes": {
            "amount_minor": 250000,
            "currency": "UGX",
            "velocity_1h": 2,
            "new_beneficiary": False,
            "device_shared": False,
            "geo_mismatch": False,
        },
    }
    accepted = client.post(
        "/api/v1/events",
        headers=adapter_headers,
        json=event_payload,
    )
    assert accepted.status_code == 202, accepted.text
    assert accepted.json()["tenant_id"] == tenant_id
    assert accepted.json()["event_id"] == event_id
    assert accepted.json()["status"] == "accepted"

    connection = store.connect()
    try:
        stored = connection.execute(
            "SELECT source FROM enterprise_events WHERE tenant_id=? AND event_id=?",
            (tenant_id, event_id),
        ).fetchone()
        credential = connection.execute(
            """
            SELECT key_hash, source_system, permission_overrides_json,
                   allowed_event_types_json
            FROM enterprise_api_credentials
            WHERE credential_id=?
            """,
            (result["credential_id"],),
        ).fetchone()
        audit = connection.execute(
            """
            SELECT action, details_json FROM enterprise_tenant_audit
            WHERE tenant_id=? AND entity_ref=?
            ORDER BY audit_id DESC LIMIT 1
            """,
            (tenant_id, result["credential_id"]),
        ).fetchone()
    finally:
        connection.close()

    assert stored["source"] == "temenos.transact"
    assert adapter_key not in str(dict(credential))
    assert credential["source_system"] == "temenos.transact"
    assert credential["permission_overrides_json"] == '["event:analyse", "event:ingest"]'
    assert set(json.loads(credential["allowed_event_types_json"])) == {
        "banking.transaction", "banking.account_activity"
    }
    assert audit["action"] == "BANK_ADAPTER_CREDENTIAL_ISSUED"
    assert adapter_key not in audit["details_json"]

    # The adapter can submit bank events, but cannot browse event records or admin APIs.
    assert client.get("/api/v1/events", headers=adapter_headers).status_code == 403
    assert client.get("/api/v1/bank/me", headers=adapter_headers).status_code == 403
    disallowed = client.post(
        "/api/v1/events",
        headers=adapter_headers,
        json={**event_payload, "event_id": str(uuid4()), "event_type": "telecom.sim_change"},
    )
    assert disallowed.status_code == 422
    assert disallowed.json()["detail"]["code"] == "EVENT_TYPE_NOT_ENABLED"

    listed = client.get("/api/v1/bank/credentials", headers=bank_headers)
    assert listed.status_code == 200
    adapter_item = next(
        item for item in listed.json()["items"]
        if item["credential_id"] == result["credential_id"]
    )
    assert adapter_item["credential_type"] == "bank_adapter"
    assert set(adapter_item["permissions"]) == {"event:ingest", "event:analyse"}
    assert adapter_key not in listed.text
    assert "api_key" not in listed.text

    revoked = client.post(
        f"/api/v1/bank/credentials/{result['credential_id']}/revoke",
        headers=bank_headers,
    )
    assert revoked.status_code == 200
    after_revoke = client.post(
        "/api/v1/events",
        headers=adapter_headers,
        json={**event_payload, "event_id": str(uuid4())},
    )
    assert after_revoke.status_code == 401

    replacement = client.post(
        "/api/v1/bank/adapter-credentials",
        headers=bank_headers,
        json={
            "label": "Replacement Temenos adapter",
            "source_system": "temenos.transact",
            "validity_days": 90,
        },
    )
    assert replacement.status_code == 201
    assert replacement.json()["api_key"] != adapter_key
    replacement_response = client.post(
        "/api/v1/events",
        headers={"Authorization": f"Bearer {replacement.json()['api_key']}"},
        json={**event_payload, "event_id": str(uuid4())},
    )
    assert replacement_response.status_code == 202


def test_adapter_key_generation_requires_sandbox_admission_and_bank_admin(bank_portal):
    client, store, platform_key = bank_portal
    platform_headers = {"Authorization": f"Bearer {platform_key}"}
    created = client.post(
        "/api/v1/platform/banks",
        headers=platform_headers,
        json={
            "display_name": "Pending Adapter Bank",
            "legal_name": "Pending Adapter Bank Limited",
            "country_code": "UGA",
            "licence_reference": "UG-ADAPTER-007",
            "core_banking_platform": "Oracle FLEXCUBE",
        },
    )
    tenant_id = created.json()["tenant_id"]
    pending_admin_key = store.issue_credential(
        tenant_id=tenant_id,
        actor_id="pending-admin",
        role=Role.TENANT_ADMIN,
        label="Pending administrator",
    )
    pending_headers = {"Authorization": f"Bearer {pending_admin_key}"}
    payload = {
        "label": "Pending adapter",
        "source_system": "oracle.flexcube",
        "validity_days": 90,
    }
    not_admitted = client.post(
        "/api/v1/bank/adapter-credentials",
        headers=pending_headers,
        json=payload,
    )
    assert not_admitted.status_code == 409

    client.patch(
        f"/api/v1/platform/banks/{tenant_id}/status",
        headers=platform_headers,
        json={"status": "in_review"},
    )
    client.patch(
        f"/api/v1/platform/banks/{tenant_id}/status",
        headers=platform_headers,
        json={"status": "sandbox"},
    )
    analyst_key = store.issue_credential(
        tenant_id=tenant_id,
        actor_id="bank-analyst",
        role=Role.ANALYST,
        label="Analyst",
    )
    analyst_headers = {"Authorization": f"Bearer {analyst_key}"}
    not_admin = client.post(
        "/api/v1/bank/adapter-credentials",
        headers=analyst_headers,
        json=payload,
    )
    assert not_admin.status_code == 403


def test_bank_onboarding_tenant_cannot_read_another_banks_profile(bank_portal):
    client, _, platform_key = bank_portal
    headers = {"Authorization": f"Bearer {platform_key}"}
    created = client.post(
        "/api/v1/platform/banks",
        headers=headers,
        json={
            "display_name": "Alpha Bank",
            "legal_name": "Alpha Bank Limited",
            "licence_reference": "UG-BANK-004",
            "core_banking_platform": "Temenos",
        },
    )
    tenant_id = created.json()["tenant_id"]
    client.patch(f"/api/v1/platform/banks/{tenant_id}/status", headers=headers, json={"status":"in_review"})
    client.patch(f"/api/v1/platform/banks/{tenant_id}/status", headers=headers, json={"status":"sandbox"})
    issued = client.post(
        f"/api/v1/platform/banks/{tenant_id}/credentials",
        headers=headers,
        json={"actor_id":"alpha-admin","role":"tenant_admin","label":"Alpha admin"},
    )
    alpha_key = issued.json()["api_key"]

    other = client.post(
        "/api/v1/platform/banks",
        headers=headers,
        json={
            "display_name": "Bravo Bank",
            "legal_name": "Bravo Bank Limited",
            "licence_reference": "UG-BANK-005",
            "core_banking_platform": "Finacle",
        },
    )
    bravo_tenant = other.json()["tenant_id"]
    client.patch(f"/api/v1/platform/banks/{bravo_tenant}/status", headers=headers, json={"status":"in_review"})
    client.patch(f"/api/v1/platform/banks/{bravo_tenant}/status", headers=headers, json={"status":"sandbox"})
    bravo = client.post(
        f"/api/v1/platform/banks/{bravo_tenant}/credentials",
        headers=headers,
        json={"actor_id":"bravo-admin","role":"tenant_admin","label":"Bravo admin"},
    )
    bravo_headers = {"Authorization": f"Bearer {bravo.json()['api_key']}"}

    assert client.get("/api/v1/bank/me", headers={"Authorization": f"Bearer {alpha_key}"}).json()["tenant_id"] == tenant_id
    assert client.get("/api/v1/bank/me", headers=bravo_headers).json()["tenant_id"] == bravo_tenant


def test_bank_integration_configuration_does_not_accept_unknown_fields(bank_portal):
    client, _, platform_key = bank_portal
    headers = {"Authorization": f"Bearer {platform_key}"}
    created = client.post(
        "/api/v1/platform/banks", headers=headers,
        json={
            "display_name":"Config Bank", "legal_name":"Config Bank Limited",
            "licence_reference":"UG-BANK-006", "core_banking_platform":"Core",
        },
    )
    tenant_id = created.json()["tenant_id"]
    client.patch(f"/api/v1/platform/banks/{tenant_id}/status", headers=headers, json={"status":"in_review"})
    client.patch(f"/api/v1/platform/banks/{tenant_id}/status", headers=headers, json={"status":"sandbox"})
    bank = client.post(
        f"/api/v1/platform/banks/{tenant_id}/credentials", headers=headers,
        json={"actor_id":"bank-admin","role":"tenant_admin","label":"Admin"},
    )
    bank_headers = {"Authorization": f"Bearer {bank.json()['api_key']}"}
    rejected = client.put(
        "/api/v1/bank/integration", headers=bank_headers,
        json={
            "connection_type":"rest_api", "core_banking_platform":"Core",
            "source_environment":"sandbox", "password":"should-not-be-accepted",
        },
    )
    assert rejected.status_code == 422
    assert "should-not-be-accepted" not in rejected.text



def test_bank_transactions_are_persisted_and_pattern_analysis_is_deferred(bank_portal):
    from app.core.network_worker import process_one_network_job

    client, store, platform_key = bank_portal
    admin_headers = {"Authorization": f"Bearer {platform_key}"}
    created = client.post(
        "/api/v1/platform/banks",
        headers=admin_headers,
        json={
            "display_name": "Pattern Bank",
            "legal_name": "Pattern Bank Limited",
            "licence_reference": "UG-BANK-007",
            "core_banking_platform": "Temenos Transact",
        },
    )
    tenant_id = created.json()["tenant_id"]
    client.patch(
        f"/api/v1/platform/banks/{tenant_id}/status",
        headers=admin_headers, json={"status": "in_review"},
    )
    client.patch(
        f"/api/v1/platform/banks/{tenant_id}/status",
        headers=admin_headers, json={"status": "sandbox"},
    )
    issued = client.post(
        f"/api/v1/platform/banks/{tenant_id}/credentials",
        headers=admin_headers,
        json={"actor_id": "pattern-bank-admin", "role": "tenant_admin", "label": "Pattern bank admin"},
    )
    bank_headers = {"Authorization": f"Bearer {issued.json()['api_key']}"}

    responses = []
    for index, minute in enumerate((0, 10, 20), start=1):
        response = client.post(
            "/api/v1/events",
            headers=bank_headers,
            json={
                "event_id": str(uuid4()),
                "event_type": "banking.transaction",
                "occurred_at": f"2026-11-07T10:{minute:02d}:00Z",
                "source": "bank-sandbox-adapter",
                "subject_ref": f"opaque-subject-{index:04d}",
                "attributes": {
                    "amount_minor": 400000,
                    "currency": "UGX",
                    "velocity_1h": 1,
                    "new_beneficiary": True,
                    "device_shared": False,
                    "geo_mismatch": False,
                    "source_account_ref": f"source-account-{index:04d}",
                    "beneficiary_ref": "shared-beneficiary-0001",
                },
            },
        )
        assert response.status_code == 202
        assert response.json()["network_analysis_status"] == "queued"
        assert response.json()["latency_target_ms"] == 200
        assert "X-FraudShield-Processing-Ms" in response.headers
        assert response.headers["X-FraudShield-Latency-Budget"] in {"met", "exceeded"}
        responses.append(response)

    assert store.list_events(tenant_id)["count"] == 3
    connection = store.connect()
    try:
        pending = connection.execute(
            "SELECT COUNT(*) FROM enterprise_network_outbox WHERE tenant_id=? AND status='pending'",
            (tenant_id,),
        ).fetchone()[0]
    finally:
        connection.close()
    assert pending == 3
    # The request path must not create graph records before the worker runs.
    assert store.network_overview(tenant_id)["relationship_count"] == 0

    assert process_one_network_job(store) is True
    assert process_one_network_job(store) is True
    assert process_one_network_job(store) is True

    overview = store.network_overview(tenant_id)
    assert overview["relationship_count"] == 3
    assert overview["pattern_counts"]["NETWORK_BENEFICIARY_FAN_IN"] >= 1
    connection = store.connect()
    try:
        completed = connection.execute(
            "SELECT COUNT(*) FROM enterprise_network_outbox WHERE tenant_id=? AND status='completed'",
            (tenant_id,),
        ).fetchone()[0]
    finally:
        connection.close()
    assert completed == 3


def test_bank_developer_portal_is_served(bank_portal):
    client, _, _ = bank_portal
    response = client.get("/bank-portal")
    assert response.status_code == 200
    assert "Bank Developer Portal" in response.text
    assert "platformWorkspace" in response.text
    assert "bankApplicationForm" in response.text
    assert 'id="publicBankApplicationForm"' in response.text
    assert "Submit bank application" in response.text
    assert "Submission is review-only and never issues a key" in response.text
    assert 'id="approvalPanel"' in response.text
    assert "Request access for your approved adapter" in response.text
    assert 'id="connectorApprovalAcknowledgement"' in response.text
    assert "No production access is created by this action" in response.text
    assert 'id="startApprovalBtn"' in response.text



def test_storage_contention_returns_sanitized_retryable_response(bank_portal, monkeypatch):
    client, store, platform_key = bank_portal

    def locked_database(_api_key: str):
        raise sqlite3.OperationalError("database is locked; internal path /secret")

    monkeypatch.setattr(store, "authenticate", locked_database)
    response = client.get(
        "/api/v1/platform/banks",
        headers={"Authorization": f"Bearer {platform_key}"},
    )

    assert response.status_code == 503
    assert response.headers["Retry-After"] == "1"
    assert "database is locked" not in response.text
    assert "/secret" not in response.text
    assert response.json()["detail"]["code"] == "TEMPORARY_STORAGE_UNAVAILABLE"


def test_tenant_store_sqlite_busy_timeout_is_bounded(bank_portal):
    _, store, _ = bank_portal
    connection = store.connect()
    try:
        busy_timeout = connection.execute("PRAGMA busy_timeout").fetchone()[0]
    finally:
        connection.close()
    assert 5 <= busy_timeout <= 150


def _insert_outbox_job(store, tenant_id, event_id, *, status="pending", attempts=0):
    now = datetime.now(timezone.utc).isoformat()
    connection = store.connect()
    try:
        connection.execute(
            """
            INSERT INTO enterprise_network_outbox(
                tenant_id, event_id, status, attempts, created_at, updated_at, last_error
            ) VALUES(?, ?, ?, ?, ?, ?, ?)
            """,
            (
                tenant_id, event_id, status, attempts, now, now,
                "OperationalError" if status == "failed" else None,
            ),
        )
        connection.commit()
    finally:
        connection.close()


def test_bank_outbox_monitoring_is_tenant_scoped_and_role_gated(bank_portal):
    client, store, _ = bank_portal
    store.create_tenant("outbox-bank-alpha", "Outbox Bank Alpha")
    store.create_tenant("outbox-bank-bravo", "Outbox Bank Bravo")
    alpha_key = store.issue_credential(
        tenant_id="outbox-bank-alpha",
        actor_id="alpha-bank-admin",
        role=Role.TENANT_ADMIN,
        label="alpha-admin",
    )
    bravo_key = store.issue_credential(
        tenant_id="outbox-bank-bravo",
        actor_id="bravo-bank-admin",
        role=Role.TENANT_ADMIN,
        label="bravo-admin",
    )
    alpha_event = str(uuid4())
    bravo_event = str(uuid4())
    _insert_outbox_job(store, "outbox-bank-alpha", alpha_event, status="failed", attempts=3)
    _insert_outbox_job(store, "outbox-bank-bravo", bravo_event)

    alpha = client.get(
        "/api/v1/bank/network/outbox",
        headers={"Authorization": f"Bearer {alpha_key}"},
    )
    assert alpha.status_code == 200
    payload = alpha.json()
    assert payload["tenant_id"] == "outbox-bank-alpha"
    assert payload["counts"]["failed"] == 1
    assert payload["counts"]["pending"] == 0
    assert [item["event_id"] for item in payload["items"]] == [alpha_event]
    assert payload["items"][0]["last_error_class"] == "OperationalError"
    assert bravo_event not in alpha.text
    assert "attributes_json" not in alpha.text
    assert "raw payload" not in alpha.text

    # A bank admin cannot infer or retry another tenant's event ID.
    foreign_retry = client.post(
        f"/api/v1/bank/network/outbox/{bravo_event}/retry",
        headers={"Authorization": f"Bearer {alpha_key}"},
    )
    assert foreign_retry.status_code == 404

    analyst_key = store.issue_credential(
        tenant_id="outbox-bank-alpha",
        actor_id="alpha-analyst",
        role=Role.ANALYST,
        label="alpha-analyst",
    )
    denied = client.get(
        "/api/v1/bank/network/outbox",
        headers={"Authorization": f"Bearer {analyst_key}"},
    )
    assert denied.status_code == 403


def test_bank_admin_can_retry_failed_outbox_job_with_audit_and_limit(bank_portal):
    client, store, _ = bank_portal
    store.create_tenant("outbox-retry-bank", "Outbox Retry Bank")
    admin_key = store.issue_credential(
        tenant_id="outbox-retry-bank",
        actor_id="retry-bank-admin",
        role=Role.TENANT_ADMIN,
        label="retry-admin",
    )
    event_id = str(uuid4())
    _insert_outbox_job(store, "outbox-retry-bank", event_id, status="failed", attempts=3)
    headers = {"Authorization": f"Bearer {admin_key}"}

    accepted = client.post(f"/api/v1/bank/network/outbox/{event_id}/retry", headers=headers)
    assert accepted.status_code == 200
    assert accepted.json()["status"] == "pending"
    assert accepted.json()["attempts"] == 0
    assert accepted.json()["manual_retry_count"] == 1

    pending = client.post(f"/api/v1/bank/network/outbox/{event_id}/retry", headers=headers)
    assert pending.status_code == 409
    assert pending.json()["detail"]["code"] == "OUTBOX_JOB_NOT_FAILED"

    connection = store.connect()
    try:
        row = connection.execute(
            """
            SELECT status, attempts, manual_retry_count, last_requeued_by
            FROM enterprise_network_outbox WHERE tenant_id=? AND event_id=?
            """,
            ("outbox-retry-bank", event_id),
        ).fetchone()
        audit = connection.execute(
            """
            SELECT action, entity_ref, details_json
            FROM enterprise_tenant_audit
            WHERE tenant_id=? AND actor_id=? AND entity_ref=?
            ORDER BY audit_id DESC LIMIT 1
            """,
            ("outbox-retry-bank", "retry-bank-admin", event_id),
        ).fetchone()
    finally:
        connection.close()
    assert row["status"] == "pending"
    assert row["attempts"] == 0
    assert row["manual_retry_count"] == 1
    assert row["last_requeued_by"] == "retry-bank-admin"
    assert audit["action"] == "NETWORK_OUTBOX_MANUAL_REQUEUE"
    assert audit["entity_ref"] == event_id

    # Each retry batch is bounded; the fourth operator requeue is refused.
    for expected_count in (2, 3):
        connection = store.connect()
        try:
            connection.execute(
                "UPDATE enterprise_network_outbox SET status='failed', attempts=3 "
                "WHERE tenant_id=? AND event_id=?",
                ("outbox-retry-bank", event_id),
            )
            connection.commit()
        finally:
            connection.close()
        retry = client.post(f"/api/v1/bank/network/outbox/{event_id}/retry", headers=headers)
        assert retry.status_code == 200
        assert retry.json()["manual_retry_count"] == expected_count

    connection = store.connect()
    try:
        connection.execute(
            "UPDATE enterprise_network_outbox SET status='failed', attempts=3 "
            "WHERE tenant_id=? AND event_id=?",
            ("outbox-retry-bank", event_id),
        )
        connection.commit()
    finally:
        connection.close()
    exhausted = client.post(f"/api/v1/bank/network/outbox/{event_id}/retry", headers=headers)
    assert exhausted.status_code == 409
    assert exhausted.json()["detail"]["code"] == "OUTBOX_MANUAL_RETRY_LIMIT"


def test_platform_admin_can_monitor_all_tenants_and_retry_a_specific_bank_job(bank_portal):
    client, store, platform_key = bank_portal
    store.create_tenant("outbox-platform-bank", "Outbox Platform Bank")
    bank_admin_key = store.issue_credential(
        tenant_id="outbox-platform-bank",
        actor_id="platform-bank-admin",
        role=Role.TENANT_ADMIN,
        label="bank-admin",
    )
    event_id = str(uuid4())
    _insert_outbox_job(store, "outbox-platform-bank", event_id, status="failed", attempts=3)

    headers = {"Authorization": f"Bearer {platform_key}"}
    aggregate = client.get("/api/v1/platform/network/outbox", headers=headers)
    assert aggregate.status_code == 200
    result = aggregate.json()
    assert result["counts"]["failed"] == 1
    assert any(
        item["tenant_id"] == "outbox-platform-bank" and item["counts"]["failed"] == 1
        for item in result["tenants"]
    )

    specific = client.get(
        "/api/v1/platform/network/outbox?tenant_id=outbox-platform-bank",
        headers=headers,
    )
    assert specific.status_code == 200
    assert specific.json()["items"][0]["event_id"] == event_id

    retried = client.post(
        f"/api/v1/platform/network/outbox/outbox-platform-bank/{event_id}/retry",
        headers=headers,
    )
    assert retried.status_code == 200
    assert retried.json()["tenant_id"] == "outbox-platform-bank"

    bank_headers = {"Authorization": f"Bearer {bank_admin_key}"}
    unauthorised_global = client.get("/api/v1/platform/network/outbox", headers=bank_headers)
    assert unauthorised_global.status_code == 403


def _sandbox_bank(client, store, platform_key, tenant_id):
    store.create_tenant(tenant_id, tenant_id)
    # Provision an onboarding profile using the existing platform workflow.
    headers = {"Authorization": f"Bearer {platform_key}"}
    created = client.post("/api/v1/platform/banks", headers=headers, json={
        "display_name": tenant_id, "legal_name": tenant_id + " Limited",
        "country_code": "UGA", "licence_reference": "UG-" + tenant_id[:20],
        "core_banking_platform": "Test Core"})
    assert created.status_code == 201
    tid = created.json()["tenant_id"]
    client.patch(f"/api/v1/platform/banks/{tid}/status", headers=headers, json={"status":"in_review"})
    client.patch(f"/api/v1/platform/banks/{tid}/status", headers=headers, json={"status":"sandbox"})
    key = store.issue_credential(tenant_id=tid, actor_id="bank-admin", role=Role.TENANT_ADMIN, label="bank-admin")
    return tid, {"Authorization": f"Bearer {key}"}, headers

def test_bank_document_upload_list_download_privacy_and_limits(bank_portal):
    client, store, platform_key = bank_portal
    tenant, headers, platform_headers = _sandbox_bank(client, store, platform_key, "document-bank")
    uploaded = client.post("/api/v1/bank/integration/documents", headers=headers,
        data={"kind":"documentation"}, files=[("files", ("guide.txt", b"harmless fixture", "text/plain"))])
    assert uploaded.status_code == 201, uploaded.text
    assert uploaded.headers["cache-control"] == "no-store"
    doc_id = uploaded.json()["items"][0]["document_id"]
    assert client.get("/api/v1/bank/integration/documents", headers=headers).json()["count"] == 1
    downloaded = client.get(f"/api/v1/bank/integration/documents/{doc_id}", headers=headers)
    assert downloaded.content == b"harmless fixture"
    assert downloaded.headers["cache-control"] == "no-store"
    assert downloaded.headers["x-content-type-options"] == "nosniff"
    assert "attachment" in downloaded.headers["content-disposition"]
    # Other bank tenant cannot infer the document.
    other, other_headers, _ = _sandbox_bank(client, store, platform_key, "other-document-bank")
    assert client.get(f"/api/v1/bank/integration/documents/{doc_id}", headers=other_headers).status_code == 404
    # Platform retrieval requires an explicit tenant target.
    assert client.get(f"/api/v1/bank/integration/documents/{doc_id}", headers=platform_headers).status_code == 422
    assert client.get(f"/api/v1/bank/integration/documents/{doc_id}?tenant_id={tenant}", headers=platform_headers).content == b"harmless fixture"
    bad = client.post("/api/v1/bank/integration/documents", headers=headers, data={"kind":"documentation"},
        files=[("files", ("x.exe", b"harmless", "application/octet-stream"))])
    assert bad.status_code == 422
    too_many = client.post("/api/v1/bank/integration/documents", headers=headers, data={"kind":"documentation"},
        files=[("files", (f"{i}.txt", b"x", "text/plain")) for i in range(6)])
    assert too_many.status_code == 422
    analyst = store.issue_credential(tenant_id=tenant, actor_id="analyst", role=Role.ANALYST, label="analyst")
    denied = client.post("/api/v1/bank/integration/documents", headers={"Authorization":f"Bearer {analyst}"},
        data={"kind":"documentation"}, files=[("files", ("x.txt", b"x", "text/plain"))])
    assert denied.status_code == 403

def test_environment_bound_credentials_and_production_issuance(bank_portal, monkeypatch):
    client, store, platform_key = bank_portal
    tenant, _, platform_headers = _sandbox_bank(client, store, platform_key, "environment-bank")
    key = store.issue_credential(tenant_id=tenant, actor_id="admin", role=Role.TENANT_ADMIN, label="dev")
    assert store.authenticate(key) is not None
    store.environment = "staging"
    assert store.authenticate(key) is None
    store.environment = "development"
    approved = client.patch(f"/api/v1/platform/banks/{tenant}/status", headers=platform_headers, json={"status":"approved"})
    assert approved.status_code == 200
    blocked = client.post(f"/api/v1/platform/banks/{tenant}/production-credentials", headers=platform_headers, json={})
    assert blocked.status_code == 409
    store.environment = "production"
    production_platform_key = store.issue_credential(tenant_id="fraudshield-platform", actor_id="platform-operator", role=Role.PLATFORM_ADMIN, label="production-platform", environment="production")
    production_headers = {"Authorization": f"Bearer {production_platform_key}"}
    issued = client.post(f"/api/v1/platform/banks/{tenant}/production-credentials", headers=production_headers, json={})
    assert issued.status_code == 201
    assert issued.headers["cache-control"] == "no-store"
    assert store.authenticate(issued.json()["api_key"]) is not None

def test_public_application_fail_closed_rate_limit_and_safe_config(bank_portal, monkeypatch):
    client, store, _ = bank_portal
    config = client.get("/api/v1/bank/portal-config")
    assert config.status_code == 200
    assert "test-secret-not-public" not in config.text
    assert config.json()["turnstile_site_key"] == "test-site-public"
    payload = {"display_name":"Fail Closed Bank", "legal_name":"Fail Closed Bank Limited",
        "country_code":"UGA", "licence_reference":"UG-FAIL-001", "core_banking_platform":"Core"}
    monkeypatch.delenv("TURNSTILE_SECRET_KEY")
    assert client.post("/api/v1/bank/applications", json={**payload,"turnstile_token":"token"}).status_code == 503
    monkeypatch.setenv("TURNSTILE_SECRET_KEY", "test-secret-not-public")
    async def reject(**kwargs):
        from app.security.turnstile import TurnstileRejected
        raise TurnstileRejected("no")
    monkeypatch.setattr(onboarding_api, "verify_turnstile", reject)
    assert client.post("/api/v1/bank/applications", json={**payload,"turnstile_token":"invalid"}).status_code == 403
    async def accept(**kwargs): return True
    monkeypatch.setattr(onboarding_api, "verify_turnstile", accept)
    for index in range(5):
        response = client.post("/api/v1/bank/applications", json={**payload,
            "display_name":f"Rate Limit Bank {index}", "legal_name":f"Rate Limit Bank {index} Ltd",
            "licence_reference":f"UG-RATE-{index:03d}", "turnstile_token":"valid"})
        assert response.status_code == 201, response.text
    limited = client.post("/api/v1/bank/applications", json={**payload,"turnstile_token":"valid"})
    assert limited.status_code == 429
    assert int(limited.headers["retry-after"]) > 0

def test_document_size_limit_and_bank_profile_persistence(bank_portal):
    client, store, platform_key = bank_portal
    tenant, headers, _ = _sandbox_bank(client, store, platform_key, "profile-persistence-bank")
    profile = client.get("/api/v1/platform/banks/" + tenant,
        headers={"Authorization":f"Bearer {platform_key}"}).json()
    assert profile["legal_name"] == "profile-persistence-bank Limited"
    assert profile["licence_reference"] == "UG-profile-persistence-"
    oversize = client.post("/api/v1/bank/integration/documents", headers=headers,
        data={"kind":"redacted_sample"},
        files=[("files", ("sample.txt", b"x" * (5 * 1024 * 1024 + 1), "text/plain"))])
    assert oversize.status_code == 413
    config = {"connection_type":"rest_api", "core_banking_platform":"Test Core", "source_environment":"sandbox"}
    first = client.put("/api/v1/bank/integration", headers=headers, json=config)
    second = client.put("/api/v1/bank/integration", headers=headers, json=config)
    assert first.status_code == second.status_code == 200
    assert first.json()["integration_id"] == second.json()["integration_id"]


def test_sandbox_admission_assigns_stable_integration_id_and_admin_capability(bank_portal):
    client, store, platform_key = bank_portal
    tenant_id, bank_headers, _ = _sandbox_bank(client, store, platform_key, "stable-integration-bank")

    bank_profile = client.get("/api/v1/bank/me", headers=bank_headers)
    assert bank_profile.status_code == 200
    assert bank_profile.json()["can_manage_credentials"] is True

    first = client.get("/api/v1/bank/integration", headers=bank_headers)
    second = client.get("/api/v1/bank/integration", headers=bank_headers)
    assert first.status_code == second.status_code == 200
    integration_id = first.json()["integration_id"]
    assert integration_id
    assert second.json()["integration_id"] == integration_id

    connection = store.connect()
    try:
        count = connection.execute(
            "SELECT COUNT(*) FROM enterprise_bank_integrations WHERE integration_id=?",
            (integration_id,),
        ).fetchone()[0]
    finally:
        connection.close()
    assert count == 1
